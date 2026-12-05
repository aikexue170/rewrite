"""OpenAI 兼容 SSE 的公共实现：chunk 格式 / 通用事件流 / 非流式聚合。

原 `webcore._openai_sse` 与 `sse.py` 的 chunk 构造在这里收口，
`/v1`、`/rw/v1`、`/core/v1` 共用同一种 SSE 文本格式。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Awaitable, Callable

from app import config, logs

logger = logging.getLogger(__name__)

SSE_DONE = "data: [DONE]\n\n"


def sse_line(obj: dict) -> str:
    """一行 SSE data。"""
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def chunk_line(created: int, completion_id: str, model_name: str, *,
               delta: dict | None = None, finish_reason: str | None = None,
               error: dict | None = None) -> str:
    """一条 OpenAI 兼容 chat.completion.chunk。"""
    payload: dict = {"id": completion_id, "object": "chat.completion.chunk",
                     "created": created, "model": model_name}
    if error is not None:
        payload["error"] = error
    payload["choices"] = [{"index": 0, "delta": delta or {},
                           "finish_reason": finish_reason}]
    return sse_line(payload)


def error_sse(message: str, model_name: str = "") -> str:
    """完整错误响应体：error chunk + finish + [DONE]。"""
    created = int(time.time())
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    return (chunk_line(created, completion_id, model_name,
                       error={"message": message,
                              "type": "rewrite_router_error"},
                       finish_reason="stop")
            + chunk_line(created, completion_id, model_name,
                         finish_reason="stop")
            + SSE_DONE)


def _cfg_float(key: str, default: float) -> float:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _cfg_int(key: str, default: int) -> int:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _completion_payload(model_name: str, content: str,
                        reasoning: str = "") -> dict:
    """非流式 chat.completion 响应体（reasoning_content 附在 message 上）。"""
    message: dict = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }

def _chunk(created: int, model_name: str, completion_id: str, *,
           delta: dict | None = None, finish_reason: str | None = None,
           error: dict | None = None) -> str:
    """OpenAI 兼容 SSE chunk（原始 API 用；格式与 app/sse.py 保持一致）。"""
    payload: dict = {"id": completion_id, "object": "chat.completion.chunk",
                     "created": created, "model": model_name}
    if error is not None:
        payload["error"] = error
    payload["choices"] = [{"index": 0, "delta": delta or {},
                           "finish_reason": finish_reason}]
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

async def _collect_completion(stream) -> tuple[str, str, str | None]:
    """收完 ``sse.stream_completion``，拼出 (正文, 思维链, 错误信息)。

    非流式请求靠它把 SSE 流组装成普通 JSON；错误 chunk 里的 message 原样带回。
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    error: str | None = None
    async for piece in stream:
        if not isinstance(piece, str):
            continue
        for line in piece.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if isinstance(obj.get("error"), dict):
                message = obj["error"].get("message")
                if isinstance(message, str) and message:
                    error = message
                continue
            for choice in obj.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                reasoning = delta.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning:
                    reasoning_parts.append(reasoning)
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content_parts.append(text)
    return "".join(content_parts), "".join(reasoning_parts), error

async def _openai_sse(run: Callable[[Callable[[str, str], Awaitable[None]]],
                                    Awaitable[object]],
                      model_label: str,
                      request_log: dict | None = None):
    """把 ``run(emit)`` 的 reasoning/content 事件转成 OpenAI 兼容 SSE 流。

    用于原始 API（不走 pipeline / sse.stream_completion，自己选节点直发）。
    错误在流内以 error chunk 收尾，再发 finish + ``[DONE]``，客户端聊天不断。
    """
    heartbeat = max(0.05, _cfg_float("sse.heartbeat_interval_s", 5.0))
    chunk_size = max(1, _cfg_int("sse.chunk_size", 16))
    chunk_interval = max(0.0, _cfg_float("sse.chunk_interval_s", 0.0))
    created = int(time.time())
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    events: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    failure: dict = {}
    started_at = time.time()
    content_parts: list[str] = []
    reasoning_parts: list[str] = []

    async def emit(kind: str, text: str) -> None:
        await events.put((kind, text))

    async def runner() -> None:
        try:
            await run(emit)
        except Exception as exc:  # noqa: BLE001 - 错误要转成 SSE error chunk
            failure["error"] = exc
            logger.warning("OpenAI 兼容 API 请求失败（%s）：%s",
                           (request_log or {}).get("source") or "raw_api", exc)
        finally:
            await events.put(("__end__", ""))

    task = asyncio.create_task(runner())
    try:
        while True:
            try:
                kind, text = await asyncio.wait_for(events.get(), timeout=heartbeat)
            except TimeoutError:
                yield _chunk(created, model_label, completion_id,
                             delta={"content": ""})
                continue
            if kind == "__end__":
                break
            if kind == "reasoning":
                reasoning_parts.append(text)
                yield _chunk(created, model_label, completion_id,
                             delta={"reasoning_content": text})
            elif kind == "content":
                content_parts.append(text)
                for offset in range(0, len(text), chunk_size):
                    yield _chunk(created, model_label, completion_id,
                                 delta={"content": text[offset:offset + chunk_size]})
                    if chunk_interval > 0:
                        await asyncio.sleep(chunk_interval)
        if request_log is not None:
            try:
                payload: dict = {
                    "request": {"prompt": request_log.get("prompt") or ""},
                    "response": {"content": "".join(content_parts),
                                 "reasoning": "".join(reasoning_parts)},
                }
                extra = request_log.get("extra")
                if isinstance(extra, dict):
                    payload.update(extra)
                await asyncio.to_thread(
                    logs.save, user=request_log.get("user"),
                    source=request_log.get("source") or "raw_api",
                    payload=payload,
                    rewrite_model=request_log.get("rewrite_model") or model_label,
                    status="error" if "error" in failure else "ok",
                    error=str(failure["error"]) if "error" in failure else "",
                    duration_s=time.time() - started_at)
            except Exception:              # noqa: BLE001 - 日志失败不能毁响应
                logger.exception("请求日志写入失败（已忽略）")

        if "error" in failure:
            yield _chunk(created, model_label, completion_id,
                         finish_reason="stop",
                         error={"message": str(failure["error"]),
                                "type": "rewrite_router_error"})
        yield _chunk(created, model_label, completion_id, finish_reason="stop")
        yield "data: [DONE]\n\n"
    finally:
        task.cancel()
