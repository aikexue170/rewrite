"""SSE 输出（多租户版）：把流水线事件包装成 OpenAI 兼容的 chat.completion.chunk 流。

从薯饼路由器 `app/sse.py` 移植。差别：
- 请求级上下文 ``RequestContext`` 由调用方传入，流水线不再读全局 key/model；
- SSE 里展示的 model 名与真正发给云端的模型名解耦：``model_label``（E 波次传组合名
  或改写名），None 时用 ``ctx.cloud_model``；
- 错误路径沿用路由器模式：先发 error chunk，再发 finish + [DONE]
  （``sse_error()`` 供 E 波次非流式错误场景直接使用）。

- reasoning 事件 → delta.reasoning_content（ST 显示为灰色思考块）
- content 事件 → delta.content（正文，按 ``sse.chunk_size`` 打字机切片）
- 长时间没有事件（比如云端正在写正文、改文模型在憋思维链）→ 发空心跳保活
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import AsyncGenerator

from . import config, logs, pipeline
from .openai_stream import SSE_DONE, chunk_line, error_sse

logger = logging.getLogger(__name__)

_DEFAULT_HEARTBEAT_S = 5.0
_DEFAULT_CHUNK_SIZE = 16
_DEFAULT_CHUNK_INTERVAL_S = 0.0


def _should_emit_usage(forwarded_params: dict | None) -> bool:
    """客户端显式传 stream_options.include_usage=false 时不发 SSE usage chunk；其余情况透传。"""
    if not isinstance(forwarded_params, dict):
        return True
    stream_options = forwarded_params.get("stream_options")
    if isinstance(stream_options, dict) and stream_options.get("include_usage") is False:
        return False
    return True


def sse_error(message: str, model: str = "") -> str:
    """单发错误 SSE 串（error chunk + finish + [DONE]）。

    返回的是**完整一段** SSE 响应体，可直接塞进 ``StreamingResponse``。
    """
    return error_sse(message, model)


async def stream_completion(ctx, messages: list[dict],
                            forwarded_params: dict | None,
                            model_label: str | None = None,
                            request_log: dict | None = None,
                            ) -> AsyncGenerator[str, None]:
    """跑完整流水线并把事件转成 OpenAI 兼容 SSE 流。

    Args:
        ctx: `context.RequestContext`。
        messages: OpenAI 兼容 messages。
        forwarded_params: 透传给云端的采样参数。
        model_label: SSE 里展示的 model 名（E 传组合名或改写名）；
            None 时用 ``ctx.cloud_model``。
        request_log: 非 None 时把本次请求/中间态/回复写入 request_logs 表
            （dict 可带 user/source/cloud_model/rewrite_model）。

    Yields:
        SSE 文本块；正常以 ``data: [DONE]`` 结束，异常先发 error chunk 再收尾。
    """
    log_user = (request_log or {}).get("user")
    log_source = (request_log or {}).get("source") or getattr(ctx, "source", "st_api")
    log_cloud = (request_log or {}).get("cloud_model") or ctx.cloud_model
    log_rewrite = (request_log or {}).get("rewrite_model") or ctx.rewrite_model
    heartbeat = _as_float(_config_value("sse.heartbeat_interval_s"),
                          _DEFAULT_HEARTBEAT_S)
    heartbeat = max(0.05, heartbeat)
    chunk_size = max(1, _as_int(_config_value("sse.chunk_size"),
                                _DEFAULT_CHUNK_SIZE))
    chunk_interval = max(0.0, _as_float(_config_value("sse.chunk_interval_s"),
                                        _DEFAULT_CHUNK_INTERVAL_S))
    display_model = model_label or ctx.cloud_model or ""
    created = int(time.time())
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]

    event_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    done = asyncio.Event()
    errors: dict = {}
    started = time.time()
    content_parts: list[str] = []
    reasoning_parts: list[str] = []

    async def emit(kind: str, text: str) -> None:
        await event_queue.put((kind, text))

    async def runner() -> None:
        try:
            await pipeline.run(ctx, messages, forwarded_params, emit)
        except Exception as exc:  # noqa: BLE001 - 错误要转成 SSE error chunk
            errors["error"] = exc
            logger.exception("流水线异常")
        finally:
            done.set()

    task = asyncio.create_task(runner())
    try:
        while True:
            try:
                kind, text = await asyncio.wait_for(event_queue.get(),
                                                    timeout=heartbeat)
            except asyncio.TimeoutError:
                if done.is_set() and event_queue.empty():
                    break
                yield chunk_line(created, completion_id, display_model,
                             delta={"content": ""})
                continue

            if kind == "reasoning":
                reasoning_parts.append(text)
                yield chunk_line(created, completion_id, display_model,
                             delta={"reasoning_content": text})
            elif kind != "content":
                continue                      # stage/marked 之类只给内部/测试前端用
            else:
                content_parts.append(text)
                for index in range(0, len(text), chunk_size):
                    yield chunk_line(created, completion_id, display_model,
                                         delta={"content": text[index:index + chunk_size]})
                    if chunk_interval > 0:
                        await asyncio.sleep(chunk_interval)

        if request_log is not None:
            await _save_request_log(
                user=log_user, source=log_source, ctx=ctx,
                cloud_model=log_cloud, rewrite_model=log_rewrite,
                messages=messages, params=forwarded_params,
                content="".join(content_parts),
                reasoning="".join(reasoning_parts),
                error=errors.get("error"), duration_s=time.time() - started)

        if "error" in errors:
            yield chunk_line(created, completion_id, display_model,
                             error={"message": str(errors["error"]),
                                    "type": "rewrite_router_error"},
                             finish_reason="stop")
        cloud_meta = getattr(ctx, "cloud_meta", None)
        usage = (cloud_meta.get("usage")
                 if isinstance(cloud_meta, dict) else None)
        extra_meta = (
            {k: v for k, v in cloud_meta.items() if k != "usage" and v is not None}
            if isinstance(cloud_meta, dict) else {}
        )
        yield chunk_line(created, completion_id, display_model,
                         finish_reason="stop", extra=extra_meta or None)
        if (isinstance(usage, dict) and usage
                and _should_emit_usage(forwarded_params)):
            yield chunk_line(created, completion_id, display_model,
                             choices=[], usage=usage, extra=extra_meta or None)
        yield SSE_DONE
    finally:
        task.cancel()


async def _save_request_log(*, user, source, ctx, cloud_model, rewrite_model,
                            messages, params, content, reasoning,
                            error, duration_s) -> None:
    """把一次 ST 托管请求写进 request_logs（失败不影响响应）。"""
    try:
        trace = dict(getattr(ctx, "trace", {}) or {})
        locate_trace = trace.get("locate") or {}
        cloud_meta = getattr(ctx, "cloud_meta", None)
        response_log: dict = {"content": content, "reasoning": reasoning}
        if isinstance(cloud_meta, dict) and isinstance(cloud_meta.get("usage"), dict) and cloud_meta["usage"]:
            response_log["usage"] = dict(cloud_meta["usage"])
        payload = {
            "request": {"messages": messages, "params": params or {}},
            "pipeline": trace,
            "response": response_log,
        }
        await asyncio.to_thread(
            logs.save, user=user, source=source, payload=payload,
            cloud_model=cloud_model, rewrite_model=rewrite_model,
            locator="locate2" if locate_trace else None,
            locate_status=locate_trace.get("status"),
            status="error" if error is not None else "ok",
            error=str(error) if error is not None else "",
            duration_s=duration_s)
    except Exception:                      # noqa: BLE001 - 日志失败不能毁响应
        logger.exception("请求日志写入失败（已忽略）")


def _config_value(key: str, default=None):
    """config.get 的容错包装。"""
    try:
        return config.get(key, default)
    except Exception:                      # noqa: BLE001
        return default


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
