"""云端工具调用（tool_calls）流式拼装与正文/思考提取。

纯无状态数据解析模块（零 httpx / 配置依赖），专为 ST 抗截断 / 防拒答的工具封装预设
（如小猫之神 ``soliumbra_reply``、Transam ``transam_content``、梦鲸 ``publish_story`` 等）
服务：

- ``ToolCallAccumulator``：按 OpenAI SSE 增量协议拼装 ``delta.tool_calls`` 与旧版
  ``delta.function_call``，兼容缺省 ``index``、重复完整工具名与 dict 类型参数；
- ``extract_from_tool_calls``：纯函数提取 ``(body, thinking, tool_name)``，不修改入参；
  支持常见字段优先级、未知字段兜底（过滤查询类元字段）以及截断 JSON 容错恢复；
- ``resolve_cloud_output``：统一裁决「普通 content 与 tool_calls 如何合并」
  （空正文采用工具正文、极短过渡语移入思考链、已有完整正文则原样保留）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Sequence

# 常见正文承载字段（按语义特异性从高到低排）
BODY_KEY_PRIORITY: tuple[str, ...] = (
    "game_content",
    "story_content",
    "story",
    "narrative",
    "prose",
    "content",
    "body",
    "reply",
    "response",
    "text",
    "output",
    "chapter",
    "message",
    "draft",
    "final_response",
    "reply_text",
    "story_text",
    "markdown",
    "html",
)
_BODY_KEY_RANK: dict[str, int] = {k: i for i, k in enumerate(BODY_KEY_PRIORITY)}

# 思考链承载字段（与正文并存时分离至 reasoning）
THINKING_EXACT_KEYS: frozenset[str] = frozenset({
    "think", "thinking", "thought", "thoughts",
    "reasoning", "reasoning_content", "think_nya",
    "cot", "chain_of_thought", "scratchpad",
    "inner_thought", "internal_thought", "monologue",
    "deliberation",
})

# 查询 / 控制类元信息字段（未知 schema 兜底扫描时跳过，避免把 context(query="sync") 当正文）
NON_BODY_META_KEYS: frozenset[str] = frozenset({
    "query", "slot", "format", "id", "type", "mode", "status",
    "acknowledged", "action", "command", "tool", "name", "url",
    "path", "method", "model", "role", "session_id", "call_id",
})

# 兜底与过渡语判别阈值
FALLBACK_MIN_BODY_CHARS = 20
PREAMBLE_MAX_CHARS = 100
PREAMBLE_MIN_TOOL_BODY_CHARS = 200
PREAMBLE_RATIO = 4


class _MatchTier(IntEnum):
    """候选正文的命中层级（越大越优先）。"""

    RAW_TEXT = 0        # arguments 本身不是 JSON，而是长纯文本
    FALLBACK_FIELD = 1  # 未知 JSON 字段名，兜底命中非元信息长字符串
    KNOWN_BODY_KEY = 2  # 命中 BODY_KEY_PRIORITY 里的明确正文字段


@dataclass(frozen=True, order=True)
class _CandidateScore:
    """单个工具调用候选正文的排序键。"""

    tier: _MatchTier
    key_priority: int   # KNOWN_BODY_KEY 时越大越优先（取 -rank），其余为 0
    length: int         # 剥离空白后的正文字符数


@dataclass(frozen=True)
class ToolCall:
    """一条拼装完成的云端工具调用。"""

    id: str
    name: str
    arguments: str

    def summary(self) -> dict:
        return {"name": self.name, "chars": len(self.arguments)}


@dataclass(frozen=True)
class ToolCallExtraction:
    """从一组工具调用里纯函数提取出的结果（不修改任何入参）。"""

    body: str = ""
    thinking: str = ""
    tool_name: str = ""
    source_index: int | None = None


@dataclass(frozen=True)
class ResolvedOutput:
    """合并云端普通 content 与 tool_calls 后的最终输出裁决。"""

    body: str
    extra_reasoning: tuple[str, ...] = ()
    used_tool_name: str = ""


@dataclass
class ToolCallCapture:
    """单次 ``stream_cloud`` 调用的工具调用观测容器（供流水线记 trace 与报错）。"""

    calls: list[ToolCall] = field(default_factory=list)
    used_tool_name: str = ""

    def trace_summary(self) -> list[dict]:
        return [call.summary() for call in self.calls]


def _normalize_calls(calls: Sequence[ToolCall | dict]) -> list[ToolCall]:
    out: list[ToolCall] = []
    for item in calls or ():
        if isinstance(item, ToolCall):
            out.append(item)
        elif isinstance(item, dict):
            out.append(ToolCall(
                id=str(item.get("id") or ""),
                name=str(item.get("name") or ""),
                arguments=str(item.get("arguments") or ""),
            ))
    return out


def _is_thinking_key(key: str) -> bool:
    norm = key.strip().lower()
    if norm in _BODY_KEY_RANK:
        return False
    if norm in THINKING_EXACT_KEYS:
        return True
    return any(tok in norm for tok in ("think", "thought", "reasoning", "scratchpad"))


class ToolCallAccumulator:
    """按 OpenAI 流式增量协议拼装 ``delta.tool_calls`` 与旧版 ``delta.function_call``。"""

    def __init__(self) -> None:
        self._by_index: dict[int, dict] = {}
        self._id_to_index: dict[str, int] = {}
        self._legacy: dict | None = None

    def _entry(self, index: int) -> dict:
        entry = self._by_index.get(index)
        if entry is None:
            entry = {"id": "", "name": "", "arguments": []}
            self._by_index[index] = entry
        return entry

    @staticmethod
    def _merge_name(entry: dict, name: str) -> None:
        if not name:
            return
        cur = entry["name"]
        if not cur:
            entry["name"] = name
        elif name == cur or cur.endswith(name):
            return
        elif name.startswith(cur):
            entry["name"] = name
        else:
            entry["name"] = cur + name

    @staticmethod
    def _merge_args(entry: dict, args: object) -> None:
        if isinstance(args, str) and args:
            entry["arguments"].append(args)
        elif isinstance(args, dict):
            entry["arguments"].append(json.dumps(args, ensure_ascii=False))

    def _resolve_index(self, raw_idx: object, call_id: str, name: str) -> int:
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 0:
            return raw_idx
        if call_id and call_id in self._id_to_index:
            return self._id_to_index[call_id]
        if not self._by_index:
            return 0
        last_idx = max(self._by_index)
        last = self._by_index[last_idx]
        starts_new = (
            (call_id and last["id"] and call_id != last["id"])
            or (name and last["name"] and name != last["name"]
                and not name.startswith(last["name"])
                and bool(last["arguments"]))
        )
        return last_idx + 1 if starts_new else last_idx

    def feed_tool_calls(self, items: object) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            call_id = raw_id.strip() if isinstance(raw_id, str) else ""
            fn = item.get("function") if isinstance(item.get("function"), dict) else {}
            raw_name = fn.get("name")
            name = raw_name if isinstance(raw_name, str) else ""

            idx = self._resolve_index(item.get("index"), call_id, name)
            entry = self._entry(idx)
            if call_id:
                if not entry["id"]:
                    entry["id"] = call_id
                self._id_to_index[call_id] = idx
            self._merge_name(entry, name)
            self._merge_args(entry, fn.get("arguments"))

    def feed_function_call(self, fn: object) -> None:
        if not isinstance(fn, dict):
            return
        if self._legacy is None:
            self._legacy = {"id": "", "name": "", "arguments": []}
        raw_name = fn.get("name")
        if isinstance(raw_name, str):
            self._merge_name(self._legacy, raw_name)
        self._merge_args(self._legacy, fn.get("arguments"))

    def build(self) -> list[ToolCall]:
        out: list[ToolCall] = []
        for idx in sorted(self._by_index):
            entry = self._by_index[idx]
            args = "".join(entry["arguments"])
            if entry["name"] or args:
                out.append(ToolCall(id=entry["id"], name=entry["name"], arguments=args))
        if self._legacy is not None:
            args = "".join(self._legacy["arguments"])
            if self._legacy["name"] or args:
                out.append(ToolCall(id="", name=self._legacy["name"], arguments=args))
        return out


# ---------------------------------------------------------------- 容错 JSON 参数解析

_SIMPLE_ESCAPES: dict[str, str] = {
    '"': '"', "\\": "\\", "/": "/",
    "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
}


def _read_json_string(raw: str, pos: int) -> tuple[str, int]:
    """从 ``raw[pos] == '"'`` 起读取一个 JSON 字符串；遇流式截断 EOF 保留已读内容。"""
    n = len(raw)
    i = pos + 1
    out: list[str] = []
    while i < n:
        ch = raw[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            i += 1
            if i >= n:
                break
            esc = raw[i]
            if esc in _SIMPLE_ESCAPES:
                out.append(_SIMPLE_ESCAPES[esc])
                i += 1
            elif esc == "u" and i + 4 < n:
                try:
                    code = int(raw[i + 1:i + 5], 16)
                    if (0xD800 <= code <= 0xDBFF
                            and i + 10 < n and raw[i + 5:i + 7] == "\\u"):
                        low = int(raw[i + 7:i + 11], 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            cp = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                            out.append(chr(cp))
                            i += 11
                            continue
                    out.append(chr(code))
                    i += 5
                except ValueError:
                    out.append("\\u")
                    i += 1
            else:
                out.append(esc)
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), n


def _extract_json_string_fields(raw: str) -> dict[str, str]:
    """O(N) 扫描 JSON 对象里的字符串键值对，兼容上游截断导致的未闭合引号/大括号。"""
    fields: dict[str, str] = {}
    n = len(raw)
    i = 0
    while i < n:
        if raw[i] != '"':
            i += 1
            continue
        key, next_i = _read_json_string(raw, i)
        j = next_i
        while j < n and raw[j] in " \t\r\n":
            j += 1
        if j < n and raw[j] == ":":
            j += 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] == '"':
                val, end_i = _read_json_string(raw, j)
                if key:
                    fields[key] = val
                i = end_i
                continue
            i = j
            continue
        i = next_i
    return fields


def parse_arguments(raw: str) -> dict | None:
    """解析工具调用 ``arguments``：兼容标准 JSON、双重转义、原始控制符与截断 JSON。"""
    text = (raw or "").strip()
    if not text:
        return None
    for strict in (True, False):
        try:
            obj = json.loads(text, strict=strict)
            if isinstance(obj, str):
                inner = json.loads(obj, strict=strict)
                if isinstance(inner, dict):
                    return inner
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    if text.startswith("{"):
        return _extract_json_string_fields(text) or None
    return None


def _collect_string_fields(obj: object, *, depth: int = 0) -> list[tuple[str, str]]:
    if depth > 4 or not isinstance(obj, dict):
        return []
    pairs: list[tuple[str, str]] = []
    for k, v in obj.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, str):
            if v.strip():
                pairs.append((k, v))
        elif isinstance(v, dict):
            pairs.extend(_collect_string_fields(v, depth=depth + 1))
    return pairs


# ---------------------------------------------------------------- 正文提取与裁决

def _score_single_call(call: ToolCall) -> tuple[_CandidateScore | None, str, str]:
    """评估单条工具调用，返回 ``(候选分值或 None, 正文, 思考链)``。"""
    parsed = parse_arguments(call.arguments)
    if parsed is None:
        stripped = call.arguments.strip()
        if (not stripped or stripped.startswith(("{", "["))
                or len(stripped) < FALLBACK_MIN_BODY_CHARS):
            return None, "", ""
        score = _CandidateScore(_MatchTier.RAW_TEXT, 0, len(stripped))
        return score, stripped, ""

    thinking_parts: list[str] = []
    best_known: tuple[_CandidateScore, str] | None = None
    best_fallback: tuple[_CandidateScore, str] | None = None

    for key, val in _collect_string_fields(parsed):
        norm = key.strip().lower()
        val_len = len(val.strip())
        if norm in _BODY_KEY_RANK:
            score = _CandidateScore(_MatchTier.KNOWN_BODY_KEY, -_BODY_KEY_RANK[norm], val_len)
            if best_known is None or score > best_known[0]:
                best_known = (score, val)
        elif _is_thinking_key(norm):
            thinking_parts.append(val.strip())
        elif norm not in NON_BODY_META_KEYS and val_len >= FALLBACK_MIN_BODY_CHARS:
            score = _CandidateScore(_MatchTier.FALLBACK_FIELD, 0, val_len)
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = (score, val)

    thinking = "\n\n".join(p for p in thinking_parts if p)
    winner = best_known or best_fallback
    if winner is None:
        return None, "", thinking
    return winner[0], winner[1], thinking


def extract_from_tool_calls(calls: Sequence[ToolCall | dict]) -> ToolCallExtraction:
    """从一组工具调用里提取最可能的正文与思考链（纯函数，不修改入参）。"""
    normalized = _normalize_calls(calls)
    best_score: _CandidateScore | None = None
    best_extraction = ToolCallExtraction()
    fallback_thinking: list[str] = []

    for idx, call in enumerate(normalized):
        score, body, thinking = _score_single_call(call)
        if thinking:
            fallback_thinking.append(thinking)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best_score = score
            best_extraction = ToolCallExtraction(
                body=body,
                thinking=thinking,
                tool_name=call.name.strip(),
                source_index=idx,
            )

    if best_score is not None:
        return best_extraction
    if fallback_thinking:
        return ToolCallExtraction(thinking="\n\n".join(fallback_thinking))
    return ToolCallExtraction()


def resolve_cloud_output(content: str, calls: Sequence[ToolCall | dict]) -> ResolvedOutput:
    """裁决云端普通 ``content`` 与 ``tool_calls`` 的最终合并策略。

    规则：
    1. 没有工具调用 → 原样保留 ``content``；
    2. ``content`` 为空，或仅为极短过渡语（<100 字）且工具正文显著更长（≥200 字且 ≥4 倍）
       → 采用工具正文，并把过渡语（如有）与工具内思考字段按顺序产出到 ``extra_reasoning``；
    3. ``content`` 为空、工具里只来得及生成思考字段（如中途截断）→ 保留 ``extra_reasoning``；
    4. ``content`` 本身已有完整正文 → 原样保留 ``content``，不被辅助工具覆盖。
    """
    normalized = _normalize_calls(calls)
    stripped = (content or "").strip()
    if not normalized or (stripped and len(stripped) >= PREAMBLE_MAX_CHARS):
        return ResolvedOutput(body=content)

    extracted = extract_from_tool_calls(normalized)
    adopt_tool_body = bool(extracted.body) and (
        not stripped
        or len(extracted.body.strip()) >= max(PREAMBLE_MIN_TOOL_BODY_CHARS,
                                              len(stripped) * PREAMBLE_RATIO)
    )
    if adopt_tool_body:
        extras: list[str] = []
        if stripped:
            extras.append(stripped)
        if extracted.thinking:
            extras.append(extracted.thinking)
        return ResolvedOutput(
            body=extracted.body,
            extra_reasoning=tuple(extras),
            used_tool_name=extracted.tool_name or "<unnamed>",
        )

    if not stripped and extracted.thinking:
        return ResolvedOutput(body=content, extra_reasoning=(extracted.thinking,))
    return ResolvedOutput(body=content)


def format_empty_body_error(calls: Sequence[ToolCall | dict]) -> str:
    """构造云端空正文时的清晰报错文案（如仅返回非正文工具调用则指出工具名）。"""
    normalized = _normalize_calls(calls)
    if not normalized:
        return "云端模型没有返回正文"
    names = ", ".join(c.name or "unknown" for c in normalized)
    return f"云端模型没有返回正文（仅返回工具调用：{names}）"
