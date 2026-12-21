"""改文模型客户端（多租户版）：一次请求显式传入节点 base_url / 采样参数。

从薯饼路由器 `app/rewrite.py` 移植。差别只在于**不再读全局 CFG**：

- 节点地址由流水线按节点注册表选好后传入（``base_url``），key 可选；
- 采样参数 / max_tokens / 超时由调用方传入，缺省回退站点 config ``rewrite.*``；
- ``on_reasoning`` / ``on_content`` 都可以为 None（内部退化成 no-op）；
- ``load_instruction()`` 从站点根目录读 INSTRUCTION.txt 并进程内缓存。

输入 = INSTRUCTION.txt 全文 + 带【】标记的原文（中间不加分隔，和训练/评测脚本一致）。
输出 = 改文思维链 + `</think>` + 改写正文。思维链增量实时转发，正文增量直接流给调用方。

服务端不需要开 reasoning parser：这里自己按 `</think>` 增量切。如果服务端已经把
思维链拆到 reasoning_content 字段里（llama.cpp --jinja 常见），也兼容。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from . import config

logger = logging.getLogger(__name__)

THINK_END = "</think>"
THINK_START = "<think>"

_DEFAULT_TIMEOUT_S = 900.0
_DEFAULT_MAX_TOKENS = 10240
_DEFAULT_TEMPERATURE = 1.0
_DEFAULT_TOP_P = 1.0
_DEFAULT_REPETITION_PENALTY = 1.0
_DEFAULT_INSTRUCTION_FILE = "INSTRUCTION.txt"

_instruction_cache: dict[str, str] | str | None = None

TextCallback = Callable[[str], Awaitable[None]]


class RewriteError(RuntimeError):
    """改写调用失败（网络 / HTTP / 协议 / 指令文件读不到）。"""


async def _noop(_text: str) -> None:
    """空回调：调用方没给 on_reasoning / on_content 时用。"""


def _callback(callback: TextCallback | None) -> TextCallback:
    return callback if callback is not None else _noop


def _config_float(key: str, default: float) -> float:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _config_int(key: str, default: int) -> int:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def resolve_instruction_path(model: str | None = None) -> Path:
    """按改文模型名解析提示词文件路径。

    优先查 ``config.rewrite.instruction_files``（支持精确匹配与前缀匹配，如
    ``"rewrite4-"`` / ``"rewrite3-"``），未命中则回退 ``rewrite.instruction_file``。
    """
    raw = None
    mapping = config.get("rewrite.instruction_files")
    if model and isinstance(mapping, dict):
        if model in mapping and mapping[model]:
            raw = mapping[model]
        else:
            # 按前缀长度降序匹配，更具体的规则优先
            for prefix in sorted(mapping.keys(), key=len, reverse=True):
                if prefix and model.startswith(prefix) and mapping[prefix]:
                    raw = mapping[prefix]
                    break
    if not raw:
        raw = config.get("rewrite.instruction_file") or _DEFAULT_INSTRUCTION_FILE
    path = Path(str(raw))
    if not path.is_absolute():
        path = Path(config.ROOT) / path
    return path


def load_instruction(model: str | None = None) -> str:
    """读改文指令（支持按模型匹配提示词文件），进程内按路径缓存；失败抛 RewriteError。"""
    global _instruction_cache
    # 兼容测试直接 monkeypatch _instruction_cache 为字符串
    if isinstance(_instruction_cache, str):
        return _instruction_cache
    path = resolve_instruction_path(model)
    key = str(path)
    if _instruction_cache is None:
        _instruction_cache = {}
    if key not in _instruction_cache:
        try:
            _instruction_cache[key] = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RewriteError(f"读不到改文指令文件 {path}：{exc}") from exc
    return _instruction_cache[key]


def clear_instruction_cache() -> None:
    """丢弃指令文件缓存（运行时重置 / 改 INSTRUCTION.txt 后热加载用）。"""
    global _instruction_cache
    _instruction_cache = None


def _headers(api_key: str | None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _payload(marked_text: str, sampling: dict | None,
             max_tokens: int | None, model: str | None = None) -> dict:
    """拼改文请求体；优先取显式 sampling，其次取 rewrite.presets[model] 档位预设，最后回退 config rewrite.*。"""
    over = sampling or {}
    req_model = str(model or config.get("rewrite.model") or "rewrite")
    presets = config.get("rewrite.presets")
    preset = presets.get(req_model, {}) if isinstance(presets, dict) else {}
    if not isinstance(preset, dict):
        preset = {}

    temperature = over.get("temperature")
    if temperature is None and preset.get("temperature") is not None:
        temperature = float(preset["temperature"])
    if temperature is None:
        temperature = _config_float("rewrite.temperature", _DEFAULT_TEMPERATURE)

    top_p = over.get("top_p")
    if top_p is None and preset.get("top_p") is not None:
        top_p = float(preset["top_p"])
    if top_p is None:
        top_p = _config_float("rewrite.top_p", _DEFAULT_TOP_P)

    repetition_penalty = over.get("repetition_penalty")
    if repetition_penalty is None and preset.get("repetition_penalty") is not None:
        repetition_penalty = float(preset["repetition_penalty"])
    if repetition_penalty is None:
        repetition_penalty = _config_float("rewrite.repetition_penalty",
                                           _DEFAULT_REPETITION_PENALTY)

    min_p = over.get("min_p")
    if min_p is None and preset.get("min_p") is not None:
        min_p = float(preset["min_p"])
    if min_p is None:
        raw_min_p = config.get("rewrite.min_p")
        if raw_min_p is not None:
            try:
                min_p = float(raw_min_p)
            except (TypeError, ValueError):
                min_p = None

    top_k = over.get("top_k")
    if top_k is None and preset.get("top_k") is not None:
        top_k = int(preset["top_k"])
    if top_k is None:
        raw_top_k = config.get("rewrite.top_k")
        if raw_top_k is not None:
            try:
                top_k = int(raw_top_k)
            except (TypeError, ValueError):
                top_k = None

    if max_tokens is None:
        max_tokens = _config_int("rewrite.max_tokens", _DEFAULT_MAX_TOKENS)
    upstream_model = str(preset.get("upstream_model") or req_model)
    body = {
        "model": upstream_model,
        "messages": [{"role": "user", "content": marked_text}],
        "stream": True,
        "temperature": temperature,
        "top_p": top_p,
        "repetition_penalty": repetition_penalty,
        "max_tokens": max_tokens,
    }
    if min_p is not None:
        body["min_p"] = float(min_p)
    if top_k is not None:
        body["top_k"] = int(top_k)

    skip_special = over.get("skip_special_tokens")
    if skip_special is None and preset.get("skip_special_tokens") is not None:
        skip_special = preset["skip_special_tokens"]
    if skip_special is None:
        skip_special = config.get("rewrite.skip_special_tokens")
    if isinstance(skip_special, bool):
        body["skip_special_tokens"] = skip_special
    if config.get("rewrite.include_usage", True):
        body["stream_options"] = {"include_usage": True}
    return body


_PASSTHROUGH_META_KEYS = (
    "system_fingerprint",
    "service_tier",
    "provider",
    "timings",
    "x_groq",
)


async def stream_rewrite(
    prompt: str,
    *,
    base_url: str,
    api_key: str | None = None,
    on_reasoning: TextCallback | None = None,
    on_content: TextCallback | None = None,
    sampling: dict | None = None,
    max_tokens: int | None = None,
    timeout_s: float | None = None,
    model: str | None = None,
    meta_out: dict | None = None,
) -> str:
    """流式改文。

    Args:
        prompt: 完整提示词（INSTRUCTION + 带【】标记原文，中间不加分隔）。
        base_url: 节点 OpenAI 兼容端点，如 ``http://127.0.0.1:8893/v1``。
        api_key: 节点鉴定 key，可为空。
        on_reasoning: 改文思维链增量回调，可为 None。
        on_content: 改写正文增量回调，可为 None。
        sampling: ``{"temperature","top_p","repetition_penalty"}``；缺省读 config。
        max_tokens: 输出上限；缺省读 config。
        timeout_s: 超时秒数；缺省读 config。

    Returns:
        完整改写正文（已 strip）。
    """
    target = (base_url or "").strip().rstrip("/")
    if not target:
        raise RewriteError("改写节点地址未配置")
    reasoning_cb = _callback(on_reasoning)
    content_cb = _callback(on_content)
    payload = _payload(prompt, sampling, max_tokens, model=model)
    if timeout_s is None:
        timeout_s = _config_float("rewrite.timeout_s", _DEFAULT_TIMEOUT_S)
    timeout = httpx.Timeout(float(timeout_s), connect=15)
    url = target + "/chat/completions"

    body_parts: list[str] = []
    pending = ""            # 还没遇到 </think> 的尾巴（留几个字符防止半截 </think> 被当正文）
    split_done = False      # 已经切出正文
    had_reasoning = False   # 服务端把思维链拆到 reasoning_content 了
    reasoning_started = False   # 已经处理过开头的 <think>（或确认没有它）
    reasoning_emitted: list[str] = []   # 已流出的思维链（</think> 兜底时去重用）

    captured_usage: dict | None = None
    captured_meta: dict = {}

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(2):
            try:
                async with client.stream("POST", url, json=payload,
                                         headers=_headers(api_key)) as resp:
                    if resp.status_code >= 400:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        if (attempt == 0 and "stream_options" in payload
                                and resp.status_code in (400, 422)
                                and "stream_options" in raw.lower()):
                            logger.warning(
                                "改写节点拒绝 stream_options（HTTP %d），去掉后重试一次",
                                resp.status_code)
                            payload.pop("stream_options", None)
                            continue
                        raise RewriteError(f"改文模型返回 {resp.status_code}：{raw[:500]}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data:
                            continue
                        if data == "[DONE]":
                            break
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("error"):
                            raise RewriteError(f"改文模型报错：{str(obj['error'])[:300]}")
                        usage = obj.get("usage")
                        if isinstance(usage, dict) and usage:
                            captured_usage = dict(usage)
                        for meta_key in _PASSTHROUGH_META_KEYS:
                            meta_val = obj.get(meta_key)
                            if meta_val is not None and meta_val != "":
                                captured_meta[meta_key] = meta_val
                        for choice in obj.get("choices") or []:
                            delta = choice.get("delta") or {}
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(reasoning, str) and reasoning:
                                had_reasoning = True
                                await reasoning_cb(reasoning)
                            content = delta.get("content")
                            if not isinstance(content, str) or not content:
                                continue
                            if had_reasoning:
                                # 服务端已经拆好思维链了，content 就是正文，直接流出去
                                body_parts.append(content)
                                await content_cb(content)
                                continue
                            if split_done:
                                body_parts.append(content)
                                await content_cb(content)
                                continue
                            pending += content
                            idx = pending.find(THINK_END)
                            if idx >= 0:
                                cot = pending[:idx]
                                if THINK_START in cot:
                                    cot = cot.split(THINK_START)[-1]
                                cot = cot.strip("\n")
                                body = pending[idx + len(THINK_END):]
                                split_done = True
                                pending = ""
                                if cot:
                                    reasoning_emitted.append(cot)
                                    await reasoning_cb(cot)
                                if body:
                                    body = body.lstrip("\n")
                                    if body:
                                        body_parts.append(body)
                                        await content_cb(body)
                                continue
                            # 还没出现 </think>：思维链是流式的，边收边吐（真流式）；
                            # 只留 len(THINK_END)-1 个字符的尾巴，避免半截 </think> 被判成正文。
                            if not reasoning_started:
                                if len(pending) <= len(THINK_START) and \
                                        THINK_START.startswith(pending):
                                    # 还在凑开头的 <think> 前缀，先别发
                                    continue
                                if pending.startswith(THINK_START):
                                    pending = pending[len(THINK_START):]
                                reasoning_started = True
                            emit_len = len(pending) - (len(THINK_END) - 1)
                            if emit_len > 0:
                                piece = pending[:emit_len]
                                pending = pending[emit_len:]
                                reasoning_emitted.append(piece)
                                await reasoning_cb(piece)
                    break
            except httpx.HTTPError as exc:
                raise RewriteError(f"改文模型请求失败：{exc}") from exc

    if meta_out is not None:
        if captured_usage is not None:
            meta_out["usage"] = captured_usage
        for meta_key, meta_val in captured_meta.items():
            meta_out[meta_key] = meta_val

    # 模型没吐 </think>（异常情况）：整段输出当正文兜底。
    # 已经作为思维链流出去的前缀不重复发正文，只把剩余尾巴补进 content。
    if not split_done and (pending.strip() or reasoning_emitted):
        full = "".join(reasoning_emitted) + pending
        logger.warning("改文模型输出里没有 </think>，按纯正文处理（%d 字符）",
                       len(full))
        body_parts.append(full)
        if pending:
            await content_cb(pending)

    body = "".join(body_parts).strip()
    if had_reasoning and not split_done and not body:
        raise RewriteError("改文模型只返回了思维链，没有正文（max_tokens 可能给小了）")
    return body


async def health(base_url: str, api_key: str | None = None,
                 timeout: float = 3.0) -> tuple[bool, str]:
    """探测改写节点是否可达；不抛异常。"""
    target = (base_url or "").strip().rstrip("/")
    if not target:
        return False, "节点地址未配置"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(target + "/models", headers=_headers(api_key))
        if resp.status_code < 400:
            return True, f"HTTP {resp.status_code}"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:               # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]
