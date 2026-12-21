"""OpenAI 兼容 API（单用户本地版，免鉴权）：
- `/v1`：ST 托管（云端生成 + 正则/locate 切分 + JEV 打分 + 改文）；
  模型名沿用现版本薯饼路由器习惯，直接透传云端模型名，也兼容 `cloud/rewrite` 组合名；
- `/rw/v1`：裸改写模型端点（prompt 原样直发节点）；
- `/core/v1`：原文改写端点（只发原文，服务端拼 INSTRUCTION + JEV 打分）。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import (config, embed, logs, models, nodes, pipeline, queue, rerank,
                 rewrite, sse)
from app.context import (LOCAL_USER, SOURCE_CORE_API, SOURCE_RAW_API,
                         SOURCE_ST_API, build_context)
from app.routes.retrieval import v1_embeddings, v1_rerank  # noqa: F401 - 兼容导出
from app.webcore import (
    ApiError, NO_STORE, SSE_HEADERS, _cloud_settings,
    _collect_completion_with_meta, _completion_payload, _forward_params,
    _json_body, _last_user_prompt, _max_chars, _openai_sse,
    _validated_messages,
)

logger = logging.getLogger(__name__)


class _RawOffline(RuntimeError):
    """原始 API：没有在线节点支持该改写模型。"""


class _RawQueueBusy(RuntimeError):
    """原始 API：排队满 / 排队超时。"""


async def v1_models():
    """ST 托管 API 模型列表：暴露「云端模型 × 在线改写模型（含温度档位）」组合
    + 在线的独立嵌入 / 重排模型；若本地改写节点离线，则温和回退列出云端模型名。
    """
    cloud_secret, cloud_base_url, cloud_model_list = _cloud_settings()
    combo_list = await models.combos(cloud_secret, cloud_base_url,
                                     cloud_model_list)
    notice = ""
    if combo_list:
        data = [{"id": m, "object": "model", "created": 0, "owned_by": "revnovel"}
                for m in combo_list]
    else:
        cloud_list = await models.cloud_models(cloud_secret, cloud_base_url,
                                               cloud_model_list)
        data = [{"id": m, "object": "model", "created": 0, "owned_by": "cloud"}
                for m in cloud_list]
        notice = "本地改写模型未连接，当前仅列出云端模型"

    for standalone_id in (await embed.online_model(), await rerank.online_model()):
        if standalone_id and all(item["id"] != standalone_id for item in data):
            data.append({"id": standalone_id, "object": "model", "created": 0,
                         "owned_by": "revnovel"})

    payload: dict = {"object": "list", "data": data}
    if notice:
        payload["notice"] = notice
    return JSONResponse(payload, headers=NO_STORE)


async def v1_chat_completions(request: Request):
    """ST 托管：云端模型 + 正则/locate + JEV 打分 + 改文，流式 / 非流式均兼容。"""
    body = await _json_body(request)
    requested_model = body.get("model")
    if requested_model is not None and not isinstance(requested_model, str):
        raise ApiError("model 必须是字符串", 400, code="invalid_model")
    if isinstance(requested_model, str):
        stripped = requested_model.strip()
        if embed.is_enabled() and stripped in embed.accepted_models():
            raise ApiError(f"{stripped} 是向量嵌入模型，请调用 /v1/embeddings 接口",
                           400, code="invalid_model")
        if rerank.is_enabled() and stripped in rerank.accepted_models():
            raise ApiError(f"{stripped} 是重排模型，请调用 /v1/rerank 接口",
                           400, code="invalid_model")

    known_rewrites = await models.rewrite_models()
    cloud_model, rewrite_model = models.resolve_st_model(requested_model,
                                                         known_rewrites)
    if not cloud_model:
        raise ApiError("未指定云端模型，且 config.json 中未配置 cloud.model",
                       400, code="invalid_model")

    cloud_secret, cloud_base_url, _ = _cloud_settings()
    if not cloud_secret:
        raise ApiError("尚未配置云端 API Key，请先在 config.json 或「设置 / API」页填写。",
                       400, type_="missing_cloud_key", code="missing_cloud_key")
    if not cloud_base_url:
        raise ApiError("尚未配置云端 Base URL，请先在 config.json 或「设置 / API」页填写。",
                       400, type_="missing_cloud_url", code="missing_cloud_url")

    messages = _validated_messages(body)
    forwarded = _forward_params(body)

    ctx = await build_context(user=dict(LOCAL_USER),
                              cloud_model=cloud_model,
                              rewrite_model=rewrite_model,
                              cloud_base_url=cloud_base_url,
                              cloud_key=cloud_secret,
                              source=SOURCE_ST_API)
    incoming_session = (request.headers.get("x-opencode-session") or "").strip()
    if incoming_session:
        ctx.cloud_session_id = incoming_session
    model_label = str(requested_model or cloud_model)
    request_log = {"user": dict(LOCAL_USER),
                   "source": SOURCE_ST_API,
                   "cloud_model": cloud_model,
                   "rewrite_model": rewrite_model}

    stream = bool(body.get("stream", False))
    if stream:
        return StreamingResponse(
            sse.stream_completion(ctx, messages, forwarded,
                                  model_label=model_label,
                                  request_log=request_log),
            media_type="text/event-stream", headers=SSE_HEADERS)

    forwarded.pop("stream_options", None)
    content, reasoning, error, usage, extra = await _collect_completion_with_meta(
        sse.stream_completion(ctx, messages, forwarded,
                              model_label=model_label,
                              request_log=request_log))
    if error is not None:
        raise ApiError(error, 502, type_="upstream_error", code="upstream_error")
    return JSONResponse(
        _completion_payload(model_label, content, reasoning,
                            usage=usage, extra=extra),
        headers=NO_STORE)


async def raw_models():
    """原始 API 模型列表：只列在线改写模型（无云端）。"""
    rewrite_model_list = await models.rewrite_models()
    data = [{"id": model_name, "object": "model", "created": 0,
             "owned_by": "revnovel"}
            for model_name in rewrite_model_list]
    payload: dict = {"object": "list", "data": data}
    if not data:
        payload["notice"] = "模型均不在线"
    return JSONResponse(payload, headers=NO_STORE)


def _node_key(node: nodes.NodeInfo) -> str:
    return node.name or node.base_url


async def _raw_other_node(rewrite_model: str,
                          excluded: set[str]) -> nodes.NodeInfo | None:
    candidates = [node for node in await nodes.online_nodes()
                  if rewrite_model in (node.models or [])
                  and _node_key(node) not in excluded]
    if not candidates:
        return None
    return max(candidates, key=nodes.node_free)


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _want_stream_usage(body: dict) -> bool:
    stream_options = body.get("stream_options")
    if isinstance(stream_options, dict) and stream_options.get("include_usage") is False:
        return False
    return True


async def _raw_stream_with_nodes(rewrite_model: str, prompt: str,
                                 emit: Callable[[str, str], Awaitable[None]],
                                 *, meta_out: dict | None = None) -> str:
    node = await nodes.pick_node(rewrite_model)
    if node is None:
        raise _RawOffline("改写模型均不在线")

    async def on_reasoning(text: str) -> None:
        await emit("reasoning", text)

    async def on_content(text: str) -> None:
        await emit("content", text)

    extra_kw: dict = {}
    if meta_out is not None and _accepts_kwarg(rewrite.stream_rewrite, "meta_out"):
        extra_kw["meta_out"] = meta_out

    nodes.node_begin(node)
    try:
        try:
            return await rewrite.stream_rewrite(
                prompt, base_url=node.base_url, model=rewrite_model,
                on_reasoning=on_reasoning, on_content=on_content, **extra_kw)
        except Exception as exc:
            logger.warning("原始 API 节点 %s 改写失败：%s", node.name, exc)
            other = await _raw_other_node(rewrite_model, {_node_key(node)})
            if other is None:
                raise
            await emit("reasoning",
                       f"\n\n〔算力节点切换：{node.name} → {other.name}〕\n")
            if meta_out is not None:
                meta_out.clear()
            nodes.node_begin(other)
            try:
                return await rewrite.stream_rewrite(
                    prompt, base_url=other.base_url, model=rewrite_model,
                    on_reasoning=on_reasoning, on_content=on_content, **extra_kw)
            finally:
                nodes.node_end(other)
    finally:
        nodes.node_end(node)


async def _raw_complete(rewrite_model: str, prompt: str,
                        emit: Callable[[str, str], Awaitable[None]],
                        *, meta_out: dict | None = None) -> str:
    q = queue.get_queue()
    try:
        ticket = q.new_ticket()
    except RuntimeError as exc:
        raise _RawQueueBusy("排队请求过多，请稍后再试") from exc
    try:
        if not await q.wait(ticket):
            raise _RawQueueBusy("排队超时，请稍后再试")
        return await _raw_stream_with_nodes(rewrite_model, prompt, emit,
                                            meta_out=meta_out)
    finally:
        q.release(ticket)


async def raw_chat_completions(request: Request):
    """原始 API：托管改写模型裸端点（prompt 原样直发节点）。"""
    body = await _json_body(request)
    model = body.get("model")
    if model is None:
        online = await models.rewrite_models()
        if not online:
            raise ApiError("改写模型均不在线，请稍后再试", 503,
                           type_="model_offline", code="model_offline")
        model = online[0]
    elif not isinstance(model, str) or not model.strip():
        raise ApiError("缺少 model（改写模型名）", 400, code="invalid_model")
    else:
        model = model.strip()
        if "/" in model and not models.is_tiered_rewrite_model(model):
            raise ApiError("原始 API 的 model 应为改写模型名（不含 /，温度档位后缀除外）；"
                           "酒馆托管请使用 /v1", 400, code="invalid_model")

    prompt = _last_user_prompt(body)
    stream = bool(body.get("stream", False))
    request_log = {"user": dict(LOCAL_USER),
                   "source": SOURCE_RAW_API, "rewrite_model": model,
                   "prompt": prompt}
    raw_meta: dict = {}

    if stream:
        return StreamingResponse(
            _openai_sse(lambda emit: _raw_complete(model, prompt, emit,
                                                   meta_out=raw_meta),
                        model, request_log=request_log,
                        meta_provider=lambda: raw_meta,
                        include_usage=_want_stream_usage(body)),
            media_type="text/event-stream", headers=SSE_HEADERS)

    started_at = time.time()
    reasoning_parts: list[str] = []
    content_parts: list[str] = []

    async def emit(kind: str, text: str) -> None:
        if kind == "reasoning":
            reasoning_parts.append(text)
        elif kind == "content":
            content_parts.append(text)

    try:
        body_text = await _raw_complete(model, prompt, emit, meta_out=raw_meta)
    except _RawOffline as exc:
        raise ApiError(str(exc), 503, type_="model_offline",
                       code="model_offline") from exc
    except _RawQueueBusy as exc:
        raise ApiError(str(exc), 503, type_="queue_busy", code="queue_busy") from exc
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(f"改写请求失败：{exc}", 502, type_="upstream_error",
                       code="rewrite_error") from exc
    content = "".join(content_parts) or body_text
    raw_usage = raw_meta.get("usage") if isinstance(raw_meta.get("usage"), dict) else None
    raw_extra = {k: v for k, v in raw_meta.items() if k != "usage" and v is not None}
    try:
        response_log: dict = {"content": content,
                              "reasoning": "".join(reasoning_parts)}
        if raw_usage:
            response_log["usage"] = dict(raw_usage)
        await asyncio.to_thread(
            logs.save, user=request_log["user"], source=SOURCE_RAW_API,
            payload={"request": {"prompt": prompt},
                     "response": response_log},
            rewrite_model=model, status="ok",
            duration_s=time.time() - started_at)
    except Exception:
        logger.exception("请求日志写入失败（已忽略）")
    return JSONResponse(_completion_payload(model, content,
                                            "".join(reasoning_parts),
                                            usage=raw_usage,
                                            extra=raw_extra or None),
                        headers=NO_STORE)


def _core_min_chars() -> int:
    try:
        value = int(config.get("protection.min_rewrite_chars", 60))
    except (TypeError, ValueError):
        value = 60
    return max(0, value)


async def core_models():
    """原文改写 API 的模型列表：只列在线改写模型（无云端）。"""
    rewrite_model_list = await models.rewrite_models()
    data = [{"id": name, "object": "model", "created": 0,
             "owned_by": "revnovel"}
            for name in rewrite_model_list]
    payload: dict = {"object": "list", "data": data}
    if not data:
        payload["notice"] = "模型均不在线"
    return JSONResponse(payload, headers=NO_STORE)


async def core_chat_completions(request: Request):
    """原文改写 API（`/core/v1`）：只收原文，本机拼 INSTRUCTION + JEV 打分。"""
    body = await _json_body(request)
    stream = bool(body.get("stream", False))

    model = body.get("model")
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise ApiError("model 必须是非空字符串", 400, code="invalid_model")
        model = model.strip()
        if "/" in model and not models.is_tiered_rewrite_model(model):
            raise ApiError("这里填改写模型名（如 rewrite4-flash/中温）；酒馆托管请用 /v1",
                           400, code="invalid_model")

    text = _last_user_prompt(body)
    max_chars = _max_chars()
    if len(text) > max_chars:
        raise ApiError(f"太长了：单次最多 {max_chars} 字，请分段发",
                       400, code="text_too_long")
    min_chars = _core_min_chars()
    if len(text) < min_chars:
        raise ApiError(
            f"太短了：至少 {min_chars} 字（更短的文本流水线会原样放过）",
            400, code="text_too_short")

    online = await models.rewrite_models()
    if not online:
        raise ApiError("改写模型均不在线，请稍后再试", 503,
                       type_="model_offline", code="model_offline")
    if model is None:
        model = online[0]
    elif model not in online:
        raise ApiError(f"改写模型不在线：{model}（在线：{' / '.join(online)}）",
                       400, code="model_not_found")

    ctx = await build_context(dict(LOCAL_USER), rewrite_model=model,
                              source=SOURCE_CORE_API)
    request_log = {"user": dict(LOCAL_USER), "source": SOURCE_CORE_API,
                   "prompt": text, "rewrite_model": model}

    async def run(emit) -> dict:
        stats: dict = {}
        try:
            stats = await pipeline.rewrite_text(ctx, text, emit, fallback=False)
            return stats
        finally:
            trace = dict(getattr(ctx, "trace", {}) or {})
            request_log["extra"] = {
                "pipeline": trace,
                "stats": stats or dict(trace.get("stats") or {}),
            }

    if stream:
        return StreamingResponse(
            _openai_sse(run, model, request_log=request_log,
                        meta_provider=lambda: ctx.rewrite_meta,
                        include_usage=_want_stream_usage(body)),
            media_type="text/event-stream", headers=SSE_HEADERS)

    content, reasoning, error, usage, extra = await _collect_completion_with_meta(
        _openai_sse(run, model, request_log=request_log,
                    meta_provider=lambda: ctx.rewrite_meta,
                    include_usage=True))
    if error is not None:
        raise ApiError(error, 502, type_="upstream_error", code="rewrite_error")
    return JSONResponse(_completion_payload(model, content, reasoning,
                                            usage=usage, extra=extra),
                        headers=NO_STORE)
