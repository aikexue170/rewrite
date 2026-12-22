"""云端模型客户端：一次请求一份 key / base_url / model。

支持流式改文前置生成、纯云端直通（`/cloud/v1`，完整透传 response_format / thinking /
tools / 流式与非流式）以及 OpenCode Go 端点规整与会话头注入。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import config, tool_calls as tc_mod

logger = logging.getLogger(__name__)

THINK_RE = re.compile(r"<think>(.*?)</think>", re.S)

_DEFAULT_TIMEOUT_S = 600.0
_DEFAULT_LIST_TIMEOUT_S = 8.0
_DEFAULT_HEALTH_TIMEOUT_S = 5.0

PASSTHROUGH_META_KEYS = (
    "system_fingerprint",
    "service_tier",
    "provider",
    "timings",
    "x_groq",
)


def _should_retry_without_stream_options(status_code: int, raw_error: str) -> bool:
    """个别严格上游不认自动注入的 stream_options 时，400/422 回退去掉再试一次。"""
    return status_code in (400, 422) and "stream_options" in (raw_error or "").lower()

ReasoningCallback = Callable[[str], Awaitable[None]]


class CloudError(RuntimeError):
    """云端调用失败（网络 / HTTP / 协议 / 未配置）。"""


async def _noop(_text: str) -> None:
    """空回调：调用方没给 on_reasoning 时用。"""


def _callback(callback: ReasoningCallback | None) -> ReasoningCallback:
    """把可空的思维链回调归一成可 await 的函数。"""
    return callback if callback is not None else _noop


def _config_float(key: str, default: float) -> float:
    """读配置浮点数；缺失 / 类型不对时回退 default。"""
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001 - 配置坏了也不该拖垮请求
        return default
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
_OPENCODE_DEFAULT_UA = "revnovel/1.0"
_OPENCODE_GO_PATH_PREFIXES = ("/inference/go", "/zen/go")


def is_opencode_go(base_url: str | None) -> bool:
    """判断是否为 OpenCode Go 端点（opencode.ai 的 /inference/go 或 /zen/go）。"""
    text = (base_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host != "opencode.ai" and not host.endswith(".opencode.ai"):
        return False
    path = (parsed.path or "").rstrip("/")
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in _OPENCODE_GO_PATH_PREFIXES
    )


def normalize_base_url(base_url: str | None) -> str:
    """规范化云端 Base URL；OpenCode Go 各入口统一规整到 OpenAI 兼容端点。"""
    text = (base_url or "").strip().rstrip("/")
    if not text:
        return ""
    if not is_opencode_go(text):
        return text
    parsed = urlsplit(text)
    return urlunsplit((parsed.scheme or "https", parsed.netloc,
                       "/inference/go/openai/v1", "", ""))


def _opencode_user_agent() -> str:
    value = config.get("cloud.opencode_user_agent", _OPENCODE_DEFAULT_UA)
    text = str(value).strip() if value is not None else ""
    return text or _OPENCODE_DEFAULT_UA


def _message_text_prefix(content: object, limit: int = 512) -> str:
    """抽取单条 message 的文本前缀（兼容 str 与多模态 list），用于稳定会话哈希。"""
    if isinstance(content, str):
        return content[:limit]
    if isinstance(content, list):
        parts: list[str] = []
        total = 0
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                piece = part["text"]
                parts.append(piece[: max(0, limit - total)])
                total += len(piece)
                if total >= limit:
                    break
        return "".join(parts)
    return ""


def opencode_session_id(*, explicit_session: str | None = None,
                        user_id: str | None = None,
                        messages: list[dict] | None = None) -> str:
    """生成稳定的 OpenCode Go 会话 ID（ses_...）。"""
    if isinstance(explicit_session, str) and explicit_session.strip():
        return explicit_session.strip()
    first_system = ""
    first_user = ""
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system" and not first_system:
            first_system = _message_text_prefix(msg.get("content"))
        elif role == "user" and not first_user:
            first_user = _message_text_prefix(msg.get("content"))
        if first_system and first_user:
            break
    seed = f"{user_id or 'anon'} {first_system} {first_user}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    return f"ses_{digest}"


def is_chat_model_item(item: object) -> bool:
    """判断 /models 条目是否为对话模型（过滤 OCG 的 decision / embedding 等）。"""
    if not isinstance(item, dict):
        return True
    model_type = item.get("type")
    if isinstance(model_type, str) and model_type.strip():
        return model_type.strip().lower() == "chat"
    return True


def _headers(api_key: str | None, *, base_url: str | None = None,
             session_id: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if is_opencode_go(base_url):
        headers["User-Agent"] = _opencode_user_agent()
        if session_id:
            headers["x-opencode-session"] = session_id
    elif session_id:
        headers["x-opencode-session"] = session_id
    return headers


def _normalize_base_url(base_url: str | None) -> str:
    text = normalize_base_url(base_url)
    if not text:
        raise CloudError("云端地址未配置")
    return text


def _backfill_reasoning_content(messages: list[dict]) -> list[dict]:
    """给「带 tool_calls 的 assistant 消息」补一个空 reasoning_content。"""
    if not config.get("cloud.backfill_reasoning_content", True):
        return messages
    patched: list[dict] = []
    changed = False
    for message in messages:
        if (isinstance(message, dict)
                and message.get("role") == "assistant"
                and message.get("tool_calls")
                and message.get("reasoning_content") is None):
            message = {**message, "reasoning_content": ""}
            changed = True
        patched.append(message)
    return patched if changed else messages


async def list_models(base_url: str, api_key: str | None = None,
                      timeout: float = _DEFAULT_LIST_TIMEOUT_S) -> list[dict]:
    """透传云端模型的 /models 列表（不要自己维护一份）。"""
    normalized = _normalize_base_url(base_url)
    url = normalized + "/models"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5)) as client:
            resp = await client.get(url, headers=_headers(api_key, base_url=normalized))
    except httpx.HTTPError as exc:
        raise CloudError(f"拉云端模型列表失败：{exc}") from exc
    if resp.status_code >= 400:
        raise CloudError(f"云端模型列表返回 {resp.status_code}：{resp.text[:200]}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise CloudError(f"云端模型列表不是 JSON：{exc}") from exc
    raw = payload.get("data") if isinstance(payload, dict) else payload
    models: list[dict] = []
    for item in raw or []:
        if isinstance(item, dict) and item.get("id"):
            if not is_chat_model_item(item):
                continue
            models.append({"id": str(item["id"]), "object": "model",
                           "owned_by": str(item.get("owned_by") or "cloud")})
        elif isinstance(item, str):
            models.append({"id": item, "object": "model", "owned_by": "cloud"})
    if not models:
        raise CloudError("云端模型列表是空的")
    return models


async def stream_cloud(
    messages: list[dict],
    *,
    api_key: str | None,
    base_url: str,
    model: str | None,
    forwarded_params: dict | None = None,
    on_reasoning: ReasoningCallback | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    meta_out: dict | None = None,
    tool_capture_out: tc_mod.ToolCallCapture | None = None,
) -> tuple[str, bool]:
    """流式调云端模型，返回 ``(完整正文, 是否出现过原生思维链)``。"""
    normalized = _normalize_base_url(base_url)
    url = normalized + "/chat/completions"
    if not model:
        raise CloudError("未指定云端模型")
    callback = _callback(on_reasoning)
    effective_session = (
        opencode_session_id(explicit_session=session_id,
                            user_id=user_id, messages=messages)
        if is_opencode_go(normalized)
        else (session_id.strip() if isinstance(session_id, str) and session_id.strip() else None)
    )

    payload: dict = {"model": model,
                     "messages": _backfill_reasoning_content(messages),
                     "stream": True}
    for key, value in (forwarded_params or {}).items():
        if value is not None:
            payload[key] = value
    auto_injected_stream_options = False
    if "stream_options" not in payload and config.get("cloud.include_usage", True):
        payload["stream_options"] = {"include_usage": True}
        auto_injected_stream_options = True

    timeout = httpx.Timeout(_config_float("cloud.timeout_s", _DEFAULT_TIMEOUT_S),
                            connect=30)
    body_parts: list[str] = []
    tool_acc = tc_mod.ToolCallAccumulator()
    had_reasoning = False
    captured_usage: dict | None = None
    captured_meta: dict = {}

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(2):
            try:
                async with client.stream(
                    "POST", url, json=payload,
                    headers=_headers(api_key, base_url=normalized,
                                     session_id=effective_session),
                ) as resp:
                    if resp.status_code >= 400:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        if (attempt == 0 and auto_injected_stream_options
                                and _should_retry_without_stream_options(
                                    resp.status_code, raw)):
                            logger.warning(
                                "云端上游拒绝自动注入的 stream_options（HTTP %d），去掉后重试一次",
                                resp.status_code)
                            payload.pop("stream_options", None)
                            auto_injected_stream_options = False
                            continue
                        raise CloudError(f"云端模型返回 {resp.status_code}：{raw[:500]}")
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
                            raise CloudError(f"云端模型报错：{str(obj['error'])[:300]}")
                        usage = obj.get("usage")
                        if isinstance(usage, dict) and usage:
                            captured_usage = dict(usage)
                        for meta_key in PASSTHROUGH_META_KEYS:
                            meta_val = obj.get(meta_key)
                            if meta_val is not None and meta_val != "":
                                captured_meta[meta_key] = meta_val
                        for choice in obj.get("choices") or []:
                            delta = choice.get("delta")
                            if not isinstance(delta, dict) or not delta:
                                msg = choice.get("message")
                                delta = msg if isinstance(msg, dict) else {}
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(reasoning, str) and reasoning:
                                had_reasoning = True
                                await callback(reasoning)
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                body_parts.append(content)
                            if delta.get("tool_calls"):
                                tool_acc.feed_tool_calls(delta.get("tool_calls"))
                            if delta.get("function_call"):
                                tool_acc.feed_function_call(delta.get("function_call"))
                    break
            except httpx.HTTPError as exc:
                raise CloudError(f"云端模型请求失败：{exc}") from exc

    if meta_out is not None:
        if captured_usage is not None:
            meta_out["usage"] = captured_usage
        for meta_key, meta_val in captured_meta.items():
            meta_out[meta_key] = meta_val

    body = "".join(body_parts)
    captured_calls = tool_acc.build()
    resolved = tc_mod.resolve_cloud_output(body, captured_calls)
    for piece in resolved.extra_reasoning:
        await callback(("\n\n" if had_reasoning else "") + piece)
        had_reasoning = True
    if resolved.used_tool_name:
        body = resolved.body
        logger.info("云端正文来自工具调用 %s，已提取正文 %d 字符",
                    resolved.used_tool_name, len(body))
    if tool_capture_out is not None:
        tool_capture_out.calls.extend(captured_calls)
        tool_capture_out.used_tool_name = resolved.used_tool_name

    # 兜底：个别供应商不给 reasoning 字段，而是把思考塞在 content 的 <think> 里
    if not had_reasoning:
        match = THINK_RE.search(body)
        if match:
            await callback(match.group(1).strip())
            body = (body[:match.start()] + body[match.end():]).strip()
            had_reasoning = True
            logger.info("云端思维链藏在正文 <think> 里，已拆出 %d 字符",
                        len(match.group(1)))

    return body, had_reasoning


def _prepare_passthrough_payload(body: dict, model: str) -> dict:
    """整理纯云端直通请求体：保留 response_format/thinking/tools 等全部字段，仅补全 reasoning_content 并清理空串枚举。"""
    payload: dict = {}
    for key, value in body.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip() and key not in ("model",):
            continue
        payload[key] = value
    payload["model"] = model
    if isinstance(payload.get("messages"), list):
        payload["messages"] = _backfill_reasoning_content(payload["messages"])
    return payload


def _passthrough_session(normalized: str, *, session_id: str | None,
                         user_id: str | None, messages: object) -> str | None:
    if is_opencode_go(normalized):
        return opencode_session_id(
            explicit_session=session_id,
            user_id=user_id,
            messages=messages if isinstance(messages, list) else None,
        )
    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    return None


async def passthrough_chat(
    body: dict,
    *,
    api_key: str | None,
    base_url: str,
    model: str,
    session_id: str | None = None,
    user_id: str | None = None,
) -> tuple[int, str, bytes]:
    """非流式纯云端直通 POST /chat/completions，原样返回 (status_code, media_type, raw_bytes)。"""
    normalized = _normalize_base_url(base_url)
    url = normalized + "/chat/completions"
    payload = _prepare_passthrough_payload(body, model)
    payload["stream"] = False
    effective_session = _passthrough_session(
        normalized, session_id=session_id, user_id=user_id,
        messages=payload.get("messages"))
    timeout = httpx.Timeout(_config_float("cloud.timeout_s", _DEFAULT_TIMEOUT_S),
                            connect=30)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                json=payload,
                headers=_headers(api_key, base_url=normalized,
                                 session_id=effective_session),
            )
    except httpx.HTTPError as exc:
        raise CloudError(f"云端直通请求失败：{exc}") from exc
    media_type = (resp.headers.get("content-type") or "application/json").split(";", 1)[0].strip()
    return int(resp.status_code), media_type or "application/json", resp.content


async def open_passthrough_stream(
    body: dict,
    *,
    api_key: str | None,
    base_url: str,
    model: str,
    session_id: str | None = None,
    user_id: str | None = None,
):
    """流式纯云端直通：先拿响应头，返回 ``(status_code, media_type, body_bytes_or_aiter, closer)``。"""
    normalized = _normalize_base_url(base_url)
    url = normalized + "/chat/completions"
    payload = _prepare_passthrough_payload(body, model)
    payload["stream"] = True
    effective_session = _passthrough_session(
        normalized, session_id=session_id, user_id=user_id,
        messages=payload.get("messages"))
    timeout = httpx.Timeout(_config_float("cloud.timeout_s", _DEFAULT_TIMEOUT_S),
                            connect=30)
    client = httpx.AsyncClient(timeout=timeout)
    stream_cm = client.stream(
        "POST",
        url,
        json=payload,
        headers=_headers(api_key, base_url=normalized,
                         session_id=effective_session),
    )
    try:
        resp = await stream_cm.__aenter__()
    except httpx.HTTPError as exc:
        await client.aclose()
        raise CloudError(f"云端直通流式连接失败：{exc}") from exc
    except Exception:
        await client.aclose()
        raise

    media_type = (resp.headers.get("content-type") or "text/event-stream").split(";", 1)[0].strip()
    if resp.status_code >= 400:
        try:
            raw = await resp.aread()
        finally:
            await stream_cm.__aexit__(None, None, None)
            await client.aclose()
        return int(resp.status_code), media_type or "application/json", raw, None

    async def _close() -> None:
        try:
            await stream_cm.__aexit__(None, None, None)
        finally:
            await client.aclose()

    return int(resp.status_code), media_type or "text/event-stream", resp.aiter_bytes(), _close


async def health(base_url: str, api_key: str | None = None,
                 timeout: float = _DEFAULT_HEALTH_TIMEOUT_S) -> tuple[bool, str]:
    """探测云端地址是否可达（只打 /models，不消耗额度）；不抛异常。"""
    text = normalize_base_url(base_url)
    if not text:
        return False, "云端地址未配置"
    url = text + "/models"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=_headers(api_key, base_url=text))
        if resp.status_code < 400:
            return True, f"HTTP {resp.status_code}"
        if resp.status_code in (401, 403):
            return False, f"HTTP {resp.status_code}（key 可能不对）"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:               # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]
