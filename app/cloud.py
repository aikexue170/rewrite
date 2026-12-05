"""云端模型客户端（多租户版）：一次请求一份 key / base_url / model。

从薯饼路由器 `app/cloud.py` 移植。差别只在于**不再读全局 CFG**：
- key / 端点 / 模型名全部由调用方（流水线，经 `RequestContext`）显式传入；
- 超时 / 采样等默认值仍可从站点配置 `config.get()` 取（点路径）。
- 思维链回调可以为 `None`（内部退化成 no-op），不再出现「默认 None 被当函数调」的崩溃。

按用户要的体验：云端模型的思维链实时转发给前端（ST 的灰色思考框），
正文一律**不转发**，只在后台攒起来，等整个响应结束后交给改文流水线。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Awaitable, Callable

import httpx

from . import config

logger = logging.getLogger(__name__)

THINK_RE = re.compile(r"<think>(.*?)</think>", re.S)

_DEFAULT_TIMEOUT_S = 600.0
_DEFAULT_LIST_TIMEOUT_S = 8.0
_DEFAULT_HEALTH_TIMEOUT_S = 5.0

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


def _headers(api_key: str | None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _normalize_base_url(base_url: str | None) -> str:
    text = (base_url or "").strip().rstrip("/")
    if not text:
        raise CloudError("云端地址未配置")
    return text


def _backfill_reasoning_content(messages: list[dict]) -> list[dict]:
    """给「带 tool_calls 的 assistant 消息」补一个空 reasoning_content。

    DeepSeek 思考模式的硬要求：历史里只要出现过工具调用轮，带 tool_calls 的
    assistant 消息就必须**存在** ``reasoning_content`` 字段（空字符串即可），
    否则整条请求 400「The reasoning_content in the thinking mode must be
    passed back」。ST 回放历史时只带 content / tool_calls，正好踩这条。

    只补这几条消息：普通 assistant 消息保持不带该字段（对别的服务方更安全）；
    不修改调用方传进来的对象（请求日志里留下的仍是客户端原文）。
    """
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
    url = _normalize_base_url(base_url) + "/models"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5)) as client:
            resp = await client.get(url, headers=_headers(api_key))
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
) -> tuple[str, bool]:
    """流式调云端模型。

    Args:
        messages: OpenAI 兼容 messages。
        api_key: 本请求用户的云端 key（可为空 → 不带 Authorization）。
        base_url: 云端 OpenAI 兼容端点，如 ``https://api.deepseek.com/v1``。
        model: 云端模型名。
        forwarded_params: 透传给上游的采样参数（值为 None 的键丢弃）。
        on_reasoning: 原生思维链增量回调，可为 None。

    Returns:
        ``(完整正文, 是否出现过原生思维链)``
    """
    url = _normalize_base_url(base_url) + "/chat/completions"
    if not model:
        raise CloudError("未指定云端模型")
    callback = _callback(on_reasoning)

    payload: dict = {"model": model,
                     "messages": _backfill_reasoning_content(messages),
                     "stream": True}
    for key, value in (forwarded_params or {}).items():
        if value is not None:
            payload[key] = value

    timeout = httpx.Timeout(_config_float("cloud.timeout_s", _DEFAULT_TIMEOUT_S),
                            connect=30)
    body_parts: list[str] = []
    had_reasoning = False

    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            async with client.stream("POST", url, json=payload,
                                     headers=_headers(api_key)) as resp:
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", "replace")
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
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(reasoning, str) and reasoning:
                            had_reasoning = True
                            await callback(reasoning)
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            body_parts.append(content)
        except httpx.HTTPError as exc:
            raise CloudError(f"云端模型请求失败：{exc}") from exc

    body = "".join(body_parts)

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


async def health(base_url: str, api_key: str | None = None,
                 timeout: float = _DEFAULT_HEALTH_TIMEOUT_S) -> tuple[bool, str]:
    """探测云端地址是否可达（只打 /models，不消耗额度）；不抛异常。"""
    text = (base_url or "").strip().rstrip("/")
    if not text:
        return False, "云端地址未配置"
    url = text + "/models"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=_headers(api_key))
        if resp.status_code < 400:
            return True, f"HTTP {resp.status_code}"
        if resp.status_code in (401, 403):
            return False, f"HTTP {resp.status_code}（key 可能不对）"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:               # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]
