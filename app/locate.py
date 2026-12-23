"""正文定位（locate3）：只给 ST 托管路径用。

调用本机 8894 的 locate3（ModernBERT-base + Line-CRF）行级五分类定位服务，
单次前向识别整篇回复的 ``OTHER / PROSE / STATUS / VAR_UPDATE / CODE_CARD``：
- 首尾思考、状态栏、变量更新与杂项原样保留；
- 从第一段 PROSE 起点到最后一段 PROSE 终点提取单一连续正文送改写（正文中段若夹带状态栏，
  随正文一次送入改写模型，由改写模型自身格式保持能力留存，保证叙事连贯且单次改写完成）；
- 纯总结/设定/拒答等无正文回复直接跳过改写。

本仓库默认 ``locate.enabled = false``（走内置正则/预设切分），部署
``beileng/locate3-bf16`` 并开启 ``locate.enabled = true`` 后即切到 locate3 端到端定位。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

from . import config, protection

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "http://127.0.0.1:8894"
_DEFAULT_TIMEOUT_S = 30.0

# 整篇正文有效字符下限：低于此值通常是简短寒暄或拒答，不值得送改写
MIN_BODY_CHARS = 200

# 思考模板：上游模型把思考写进 content 开头时，摘出转进思维链通道
THINKING_PAIRS = (
    ("<｜begin▁of▁thinking｜>", "<｜end▁of▁thinking｜>"),
    ("<thinking>", "</thinking>"),
    ("<think>", "</think>"),
)

_SKIP_REASONS = {
    "no_body": "未定位到正文",
    "filtered": "正文过短，无需改写",
    "error": "定位服务不可用",
}


@dataclass
class LocateResult:
    """一次定位的结果（``spans`` 为一段或多段原文字符区间 ``(start, end)``）。"""

    status: str = "no_body"
    begin: int = 0
    end: int = 0
    spans: list[tuple[int, int]] = field(default_factory=list)
    segments: list[dict] = field(default_factory=list)
    tokens: int = 0
    seconds: float = 0.0
    reason: str = ""

    def __post_init__(self) -> None:
        if self.spans:
            norm: list[tuple[int, int]] = []
            for item in self.spans:
                s, e = int(item[0]), int(item[1])
                if e > s:
                    norm.append((s, e))
            self.spans = norm
            if self.spans:
                self.begin = self.spans[0][0]
                self.end = self.spans[-1][1]
        elif self.end > self.begin:
            self.spans = [(int(self.begin), int(self.end))]

    @property
    def ok(self) -> bool:
        return self.status == "ok" and bool(self.spans)

    def trace(self) -> dict:
        """写进请求日志的定位摘要。"""
        label_counts: dict[str, int] = {}
        for seg in self.segments:
            if isinstance(seg, dict) and seg.get("label"):
                lbl = str(seg["label"])
                label_counts[lbl] = label_counts.get(lbl, 0) + 1
        return {
            "status": self.status,
            "begin": self.begin,
            "end": self.end,
            "spans": [[s, e] for s, e in self.spans],
            "span_count": len(self.spans),
            "label_counts": label_counts,
            "tokens": self.tokens,
            "seconds": self.seconds,
            "reason": self.reason,
        }


# ---------------------------------------------------------------- 配置

def _config_str(key: str, default: str) -> str:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001 - 配置坏了不拖垮请求
        return default
    return str(value).strip() if value else default


def _config_float(key: str, default: float) -> float:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _config_bool(key: str, default: bool) -> bool:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def is_enabled() -> bool:
    """是否启用 locate3 模型定位。默认 False（走正则切分预设适配）。"""
    if not _config_bool("locate.enabled", False):
        return False
    base = str(config.get("locate.base_url") or "").strip()
    return bool(base)


def fallback_to_regex() -> bool:
    """locate3 服务不可用时是否自动回退到正则切分（默认 True）。"""
    return _config_bool("locate.fallback_to_regex", True)


def base_url() -> str:
    return _config_str("locate.base_url", _DEFAULT_BASE_URL).rstrip("/")


# ---------------------------------------------------------------- 后处理

def _normalize_spans(raw_spans: object, text_len: int) -> list[tuple[int, int]]:
    """清洗并排序服务端返回的 prose_spans，合并重叠区间，保留独立分段。"""
    if not isinstance(raw_spans, list) or text_len <= 0:
        return []
    cleaned: list[tuple[int, int]] = []
    for item in raw_spans:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            s = max(0, min(text_len, int(item[0])))
            e = max(0, min(text_len, int(item[1])))
        except (TypeError, ValueError):
            continue
        if e > s:
            cleaned.append((s, e))
    if not cleaned:
        return []
    cleaned.sort()
    merged: list[tuple[int, int]] = [cleaned[0]]
    for s, e in cleaned[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def postprocess(text: str, data: dict) -> LocateResult:
    """将 locate3 服务返回转换为 ``LocateResult``（端到端零正则兜底）。"""
    if not isinstance(data, dict):
        return LocateResult(status="error", reason="invalid_response")

    tokens = int(data.get("tokens") or 0)
    seconds = float(data.get("seconds") or 0.0)
    raw_segments = data.get("segments")
    segments = raw_segments if isinstance(raw_segments, list) else []

    spans = _normalize_spans(data.get("prose_spans"), len(text))
    has_prose = bool(data.get("has_prose", bool(spans)))

    if not has_prose or not spans:
        return LocateResult(
            status="no_body",
            segments=segments,
            tokens=tokens,
            seconds=seconds,
            reason="no_prose",
        )

    prose_chars = sum(len(text[s:e].strip()) for s, e in spans)
    if prose_chars < MIN_BODY_CHARS:
        return LocateResult(
            status="filtered",
            spans=spans,
            segments=segments,
            tokens=tokens,
            seconds=seconds,
            reason="len",
        )

    return LocateResult(
        status="ok",
        spans=spans,
        segments=segments,
        tokens=tokens,
        seconds=seconds,
    )


# ---------------------------------------------------------------- HTTP 客户端

class LocateError(RuntimeError):
    """定位服务不可达或返回异常。"""


async def _post(text: str, *, base_url: str | None = None,
                timeout_s: float | None = None) -> dict:
    target = (base_url or _config_str("locate.base_url", _DEFAULT_BASE_URL)).rstrip("/")
    timeout = timeout_s if timeout_s is not None else _config_float(
        "locate.timeout_s", _DEFAULT_TIMEOUT_S)
    url = target + "/v1/locate"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json={"text": text})
    except httpx.HTTPError as exc:
        raise LocateError(f"定位服务连不上：{exc}") from exc
    if resp.status_code >= 400:
        raise LocateError(f"定位服务返回 {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise LocateError(f"定位服务响应不是 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise LocateError("定位服务响应格式异常")
    return data


async def health(timeout: float = 2.0, *, base_url: str | None = None) -> tuple[bool, str]:
    """管理页状态检查用。"""
    target = (base_url or _config_str("locate.base_url", _DEFAULT_BASE_URL)).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{target}/health")
        if resp.status_code == 200:
            data = resp.json()
            model = data.get("model", "locate3")
            device = data.get("device", "?")
            max_len = data.get("max_len", "?")
            return True, f"{model} · {device} · {max_len} ctx"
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
    """把开头那段思考模板摘出来，返回 ``(thinking, 剩下的)``。"""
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


def build_plan(text: str, result: LocateResult, *,
               protection_cfg: dict | None = None,
               min_rewrite_chars: int = 60) -> tuple[protection.Plan, str]:
    """定位结果 → ``(Plan, thinking)``。

    一篇回复只提取出一段连续正文 ``text[result.begin:result.end]``（从第一段 PROSE
    起点到最后一段 PROSE 终点），中间若穿插状态栏或卡片一并随正文整体送改写，由改写模型
    自身的格式保持能力原样保留；首尾非正文保留在 ``keep``。
    """
    del protection_cfg  # locate3 端到端切分，不再叠加二级正则保护
    if not result.ok:
        return protection.Plan(
            parts=[],
            skipped=True,
            reason=_SKIP_REASONS.get(result.status, "未定位到正文"),
            prose_chars=0,
            total_chars=len(text),
        ), ""

    prefix = text[:result.begin]
    region = text[result.begin:result.end]
    suffix = text[result.end:]
    thinking, prefix = split_leading_thinking(prefix)

    prose_chars = len(region.strip())
    if prose_chars < min_rewrite_chars:
        return protection.Plan(
            parts=[],
            skipped=True,
            reason="正文太短，没有可改写的内容",
            prose_chars=0,
            total_chars=len(text),
        ), thinking

    local_spans = [
        (max(0, s - result.begin), min(len(region), e - result.begin))
        for s, e in result.spans
        if e > s
    ]
    local_spans = [(s, e) for s, e in local_spans if e > s]

    parts: list[protection.Part] = []
    if prefix:
        parts.append(protection.Part("keep", prefix))
    parts.append(protection.Part("prose", region, prose_spans=local_spans))
    if suffix:
        parts.append(protection.Part("keep", suffix))

    return protection.Plan(
        parts=parts,
        skipped=False,
        reason="",
        prose_chars=prose_chars,
        total_chars=len(text),
    ), thinking


def whole_plan(text: str) -> protection.Plan:
    """整段都是正文（网页 / core）：不做任何定位切分。"""
    return protection.Plan(
        parts=[protection.Part("prose", text)],
        skipped=False,
        reason="",
        prose_chars=len(text.strip()),
        total_chars=len(text),
    )
