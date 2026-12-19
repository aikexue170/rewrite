"""正文定位（locate2）：只给 ST 托管路径用。

调用本机 8894 的 0.8B 定位服务，把一条云端回复切成
``[正文之前][正文][正文之后]``：前缀/后缀原样保留（状态栏、规划块、
变量块都留在内容里），正文区内部再交给 ``protection.plan_reply`` 做二级
切分（正文中段夹的 HTML 面板 / 变量块仍然原样保留）。

网页在线体验、``/rw/v1``、``/core/v1`` 不调用本模块：那几个入口的正文
由调用方自己负责，本站只做改写。

定位状态（会写进请求日志 ``locate_status``）：

===========  ==========================================================
``ok``       找到正文，区间可用
``no_body``  模型没给出可用边界（解析失败 / 引文匹配不上 / end<=begin）
``filtered`` 边界有了，但正文不可改写（< 200 字 / 标签残留 / JSON 卡片）
``error``    定位服务连不上 / 超时 / 返回异常
===========  ==========================================================
"""
from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field

import httpx

from . import config, plugin_tags, protection

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "http://127.0.0.1:8894"
_DEFAULT_TIMEOUT_S = 30.0

# 正文下限：低于这个长度基本是拒答/寒暄/JSON 卡片，不值得改
MIN_BODY_CHARS = 200

# 句末标点（结尾吸附用）
END_CHARS = set("。！？…\"”」』】）'\n")

# 思考模板：模型把思考写进 content 时，这几对标记之间的内容当思维链发
THINKING_PAIRS = (
    ("<｜begin▁of▁thinking｜>", "<｜end▁of▁thinking｜>"),
    ("<thinking>", "</thinking>"),
    ("<think>", "</think>"),
)

# 正文尾巴上常见的「非正文块」：定位模型偶尔把最后一段结构也切进来
_TAIL_BLOCKS = (
    "\n```", "\n<StatusBar", "\n<StatusBlocks", "\n<状态栏", "\n<UpdateVariable",
    "\n<htmlcontent", "\n<道友收录", "\n<插图", "\n（正文完）", "\n[/GCHAT]",
    "\n</content>", "\n</正文>",
) + plugin_tags.PLUGIN_TAIL_MARKERS

# 零宽 / 格式控制字符：模型输出里偶尔混进来，会让逐字定位失败
_INVISIBLE = set("\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\u00ad")

# 正文里出现这些标签 = 结构没切干净（插件标签统一由 app/plugin_tags.py 维护）
_TAG_RESIDUE = re.compile(
    r"</(content|details|narrative_snapshot|UpdateVariable|status|summary"
    r"|scene|choices|branches)>"
    r"|<(UpdateVariable|narrative_snapshot|details|status|summary"
    r"|choices|branches)\b|<!--",
    re.I,
)
_JSON_KEY = re.compile(r'"[a-z_][a-z0-9_]{2,}"\s*:')

_SKIP_REASONS = {
    "no_body": "未定位到正文",
    "filtered": "定位到的内容不像正文",
    "error": "定位服务不可用",
}


@dataclass
class LocateResult:
    """一次定位的结果（``begin``/``end`` 是原文里的字符区间）。"""

    status: str = "no_body"
    begin: int = 0
    end: int = 0
    begin_quote: str = ""
    end_quote: str = ""
    gens: list[str] = field(default_factory=list)
    split: bool = False
    tokens: int = 0
    seconds: float = 0.0
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def trace(self) -> dict:
        """写进请求日志的精简版（不含原始 gen，gen 单独给 trace 用）。"""
        return {"status": self.status, "begin": self.begin, "end": self.end,
                "quote_begin": self.begin_quote, "quote_end": self.end_quote,
                "split": self.split, "tokens": self.tokens,
                "seconds": self.seconds, "reason": self.reason}


# ---------------------------------------------------------------- 配置

def _config_str(key: str, default: str) -> str:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001 - 配置坏了不拖垮请求
        return default
    return str(value) if value else default


def _config_float(key: str, default: float) -> float:
    try:
        return float(config.get(key))
    except (TypeError, ValueError):
        return default


def _config_bool(key: str, default: bool) -> bool:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def is_enabled() -> bool:
    """是否启用 locate 模型定位。默认 False（走正则切分预设适配）。"""
    if not _config_bool("locate.enabled", False):
        return False
    base = str(config.get("locate.base_url") or "").strip()
    return bool(base)


def fallback_to_regex() -> bool:
    """locate 服务不可用时是否自动回退到正则切分（默认 True）。"""
    return _config_bool("locate.fallback_to_regex", True)


# ---------------------------------------------------------------- 解析

def parse_quote(gen: str, tag: str) -> str:
    """从生成文本里取 ``<begin>…</begin>`` / ``<end>…</end>`` 的内容。"""
    match = re.search(rf"<{tag}>(.*?)</{tag}>", gen or "", re.S)
    return match.group(1).strip() if match else ""


def normalize(text: str) -> tuple[str, list[int]]:
    """去掉所有空白，返回 (压缩文本, 每个字符在原文里的下标)。"""
    chars: list[str] = []
    positions: list[int] = []
    for index, char in enumerate(text):
        if char.isspace() or char in _INVISIBLE:
            continue
        chars.append(char)
        positions.append(index)
    return "".join(chars), positions


def find_quote(quote: str, text: str) -> tuple[int, int] | None:
    """把逐字引文对回原文；完全匹配不上时按 82% 相似度滑窗兜底。"""
    needle, _ = normalize(quote or "")
    haystack, positions = normalize(text)
    if not needle:
        return None
    index = haystack.find(needle)
    if index < 0 and len(haystack.lower()) == len(haystack):
        # 英文常见大小写不一致（模型引用时改了首字母）：先做一次忽略大小写
        index = haystack.lower().find(needle.lower())
    if index >= 0:
        return positions[index], positions[index + len(needle) - 1] + 1
    length = len(needle)
    if length > len(haystack):
        return None
    best = (0.0, -1)
    step = max(1, length // 4)
    for start in range(0, len(haystack) - length + 1, step):
        ratio = difflib.SequenceMatcher(
            None, needle, haystack[start:start + length]).ratio()
        if ratio > best[0]:
            best = (ratio, start)
    if best[0] < 0.82 or best[1] < 0:
        return None
    start = best[1]
    return positions[start], positions[start + length - 1] + 1


def snap_begin(pos: int, text: str, window: int = 2) -> int:
    """开头吸行首：距行首 ≤window 字就吸过去，否则看下一行开头。"""
    j = pos - 1
    while j >= 0 and text[j] != "\n":
        j -= 1
    line_start = j + 1
    while line_start < len(text) and text[line_start] in " \t\u3000":
        line_start += 1
    if abs(line_start - pos) <= window:
        return line_start
    j = pos
    while j < len(text) and j <= pos + window:
        if text[j] == "\n":
            k = j + 1
            while k < len(text) and text[k] in " \t\u3000":
                k += 1
            return k
        j += 1
    return pos


def snap_end(pos: int, text: str) -> int:
    """结尾吸句末：不在句末标点就向后最多 10 字、不跨行吸过去。"""
    if pos <= 0:
        return pos
    if text[pos - 1] in END_CHARS:
        return pos
    for index in range(pos, min(len(text), pos + 10)):
        char = text[index]
        if char == "\n":
            return pos
        if char in END_CHARS:
            return index + 1
    return pos


def repair_end(text: str, end: int) -> int:
    """结构修尾：end 之后下一个非空白必须是 ``<`` 或文末，否则推到下一个 ``\\n<``。"""
    index = end
    while index < len(text) and text[index] in " \t\r\n\u3000":
        index += 1
    if index >= len(text) or text[index] == "<":
        return end
    cut = text.find("\n<", end)
    return len(text) if cut < 0 else cut


def trim_tail(text: str, begin: int, end: int) -> int:
    """尾巴块截断：正文尾部遇到总结围栏 / 状态块 / 插件块就切掉。"""
    cut = end
    for marker in _TAIL_BLOCKS:
        index = text.find(marker, begin, end)
        if index >= 0:
            cut = min(cut, index)
    for match in plugin_tags.PLUGIN_BLOCK_RE.finditer(text):
        # 尾部贴着插件标签（即使前面没换行）且后面没有正文，直接截在标签前
        if begin < match.start() < cut and cut <= match.end():
            cut = min(cut, match.start())
    return cut


def strict_reason(body: str) -> str:
    """正文可用性校验；返回空串表示可用，否则是原因。"""
    if len(body) < MIN_BODY_CHARS:
        return "len"
    if _TAG_RESIDUE.search(body) or plugin_tags.PLUGIN_TAG_RESIDUE_RE.search(body):
        return "tag"
    if len(_JSON_KEY.findall(body)) >= 5:
        return "json"
    return ""


# ---------------------------------------------------------------- 后处理

def postprocess(text: str, data: dict) -> LocateResult:
    """把服务返回的原始生成文本变成可信的正文区间（纯函数，好测）。"""
    gens = [str(item) for item in (data.get("gens") or [])]
    result = LocateResult(
        status="no_body", gens=gens, split=bool(data.get("split")),
        tokens=int(data.get("tokens") or 0),
        seconds=float(data.get("seconds") or 0.0))
    if not gens:
        result.reason = "empty_gen"
        return result
    begin_quote = parse_quote(gens[0], "begin")
    end_quote = parse_quote(gens[-1], "end")
    result.begin_quote, result.end_quote = begin_quote, end_quote
    if not begin_quote or not end_quote:
        result.reason = "parse_fail"
        return result
    if begin_quote.upper() == "NO_BODY" or end_quote.upper() == "NO_BODY":
        result.reason = "no_body"
        return result
    begin_span = find_quote(begin_quote, text)
    end_span = find_quote(end_quote, text)
    if begin_span is None or end_span is None:
        result.reason = "miss"
        return result
    begin = snap_begin(begin_span[0], text)
    end = snap_end(end_span[1], text)
    if end <= begin:
        result.reason = "empty_span"
        return result
    end = trim_tail(text, begin, repair_end(text, end))
    if end <= begin:
        result.reason = "empty_span"
        return result
    body = text[begin:end]
    reason = ("tag" if plugin_tags.inside_plugin_block(text, begin, end)
              else strict_reason(body))
    result.begin, result.end = begin, end
    if reason:
        result.status = "filtered"
        result.reason = reason
    else:
        result.status = "ok"
    return result


# ---------------------------------------------------------------- 调用服务

class LocateError(RuntimeError):
    """定位服务不可用 / 返回异常。"""


async def _post(text: str, *, base_url: str | None = None,
                timeout_s: float | None = None) -> dict:
    target = (base_url or _config_str("locate.base_url", _DEFAULT_BASE_URL)).rstrip("/")
    timeout = timeout_s if timeout_s is not None else _config_float(
        "locate.timeout_s", _DEFAULT_TIMEOUT_S)
    url = target + "/v1/locate"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5)) as client:
            resp = await client.post(url, json={"text": text})
    except httpx.HTTPError as exc:
        raise LocateError(f"连不上定位服务（{url}）：{exc}") from exc
    if resp.status_code >= 400:
        raise LocateError(f"定位服务返回 {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise LocateError(f"定位服务返回的不是 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise LocateError("定位服务返回格式不对")
    return data


async def health(base_url: str | None = None,
                 timeout: float = 3.0) -> tuple[bool, str]:
    """探活定位服务（管理面板用）；不抛异常。"""
    target = (base_url or _config_str("locate.base_url", _DEFAULT_BASE_URL)).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(target + "/health")
        if resp.status_code < 400:
            data = resp.json()
            return True, f"{data.get('budget', '?')} token 预算"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:               # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]


async def locate(text: str, *, base_url: str | None = None,
                 timeout_s: float | None = None) -> LocateResult:
    """调服务 + 后处理；任何失败都收敛成 ``status=error``，不抛异常。"""
    try:
        data = await _post(text, base_url=base_url, timeout_s=timeout_s)
    except LocateError as exc:
        logger.warning("定位失败：%s", exc)
        return LocateResult(status="error", reason=str(exc)[:200])
    return postprocess(text, data)


# ---------------------------------------------------------------- 切分

def split_leading_thinking(text: str) -> tuple[str, str]:
    """把开头那段思考模板摘出来，返回 ``(thinking, 剩下的)``。

    成对标记：取中间内容；只有开头没有结尾：整段都算思考（正文起点由定位
    给出的 ``begin`` 兜底，不再像预设那样靠锚点猜）。
    """
    stripped = text.lstrip()
    if not stripped:
        return "", text
    leading = text[:len(text) - len(stripped)]
    for open_token, close_token in THINKING_PAIRS:
        if not stripped.startswith(open_token):
            continue
        close_at = stripped.find(close_token, len(open_token))
        if close_at >= 0:
            thinking = stripped[len(open_token):close_at].strip()
            rest = stripped[close_at + len(close_token):].lstrip("\n")
            return thinking, leading + rest
        return stripped[len(open_token):].strip(), leading
    return "", text


def _region_parts(region: str, protection_cfg: dict | None,
                  min_rewrite_chars: int) -> list[protection.Part]:
    """正文区内部再过一遍保护层（HTML 面板 / 变量块仍然原样保留）。"""
    if not region.strip():
        return [protection.Part("keep", region)]
    cfg = dict(protection_cfg or {})
    cfg.pop("min_rewrite_chars", None)
    try:
        plan = protection.plan_reply(region, **cfg)
    except TypeError:                      # 配置字段和签名不匹配时退回最保守调用
        plan = protection.plan_reply(region)
    if plan.skipped or not plan.parts:
        if len(region.strip()) >= min_rewrite_chars:
            return [protection.Part("prose", region)]
        return [protection.Part("keep", region)]
    return plan.parts


def build_plan(text: str, result: LocateResult, *,
               protection_cfg: dict | None = None,
               min_rewrite_chars: int = 60) -> tuple[protection.Plan, str]:
    """定位结果 → ``(Plan, thinking)``；定位失败时返回 skipped 的 Plan。"""
    if not result.ok:
        return protection.Plan(parts=[], skipped=True,
                               reason=_SKIP_REASONS.get(result.status, "未定位到正文"),
                               prose_chars=0, total_chars=len(text)), ""
    prefix = text[:result.begin]
    region = text[result.begin:result.end]
    suffix = text[result.end:]
    thinking, prefix = split_leading_thinking(prefix)
    parts: list[protection.Part] = []
    if prefix:
        parts.append(protection.Part("keep", prefix))
    parts.extend(_region_parts(region, protection_cfg, min_rewrite_chars))
    if suffix:
        parts.append(protection.Part("keep", suffix))
    prose_chars = sum(len(part.text.strip()) for part in parts
                      if part.kind == "prose" and len(part.text.strip()) >= min_rewrite_chars)
    if prose_chars <= 0:
        return protection.Plan(parts=[], skipped=True,
                               reason="正文太短，没有可改写的内容",
                               prose_chars=0, total_chars=len(text)), thinking
    return protection.Plan(parts=parts, skipped=False, reason="",
                           prose_chars=prose_chars, total_chars=len(text)), thinking


def whole_plan(text: str) -> protection.Plan:
    """整段都是正文（网页 / core）：不做任何结构检测。"""
    return protection.Plan(parts=[protection.Part("prose", text)], skipped=False,
                           reason="", prose_chars=len(text.strip()),
                           total_chars=len(text))
