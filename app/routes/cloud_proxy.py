"""纯云端直通 API（`/cloud/v1`，单用户本地版，免鉴权）：
不改写、不进 locate/JEV/队列、零 GPU 占用。

专为 ST《数据库》的「填表 API / 剧情推进召回 / Agent 接管世界书」与 Horae「辅助 API」
设计：直接复用本路由器配置好的云端端点与 Key，原样透传 `response_format`、
`thinking`、`tools` 及流式/非流式响应，彻底避免结构化 JSON / SQL / 摘要误入改文流水线。
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app import cloud, embed, logs, models, rerank
from app.context import LOCAL_USER, SOURCE_CLOUD_PROXY
from app.webcore import (
    ApiError, NO_STORE, SSE_HEADERS, _cloud_settings, _json_body,
    _validated_messages,
)

logger = logging.getLogger(__name__)


async def cloud_models():
    """纯云端模型列表（不与改写模型做笛卡尔积，也不混入向量/重排模型）。"""
    cloud_secret, cloud_base_url, cloud_model_list = _cloud_settings()
    names = await models.cloud_models(cloud_secret, cloud_base_url,
                                      cloud_model_list)
    data = [{"id": name, "object": "model", "created": 0, "owned_by": "cloud"}
            for name in names]
    payload: dict = {"object": "list", "data": data}
    if not data:
        payload["notice"] = "未获取到可用云端模型"
    return JSONResponse(payload, headers=NO_STORE)


def _save_proxy_log(*, cloud_model: str, stream: bool, status: str,
                    status_code: int, duration_s: float,
                    error: str = "") -> None:
    try:
        logs.save(
            user=dict(LOCAL_USER),
            source=SOURCE_CLOUD_PROXY,
            payload={
                "request": {"stream": stream, "mode": "cloud_passthrough"},
                "response": {"status_code": status_code},
            },
            cloud_model=cloud_model,
            rewrite_model=None,
            status=status,
            error=error,
            duration_s=duration_s,
        )
    except Exception:  # noqa: BLE001
        logger.exception("纯云端直通日志写入失败（已忽略）")


async def cloud_chat_completions(request: Request):
    """纯云端直通 POST `/cloud/v1/chat/completions`（流式 / 非流式原样透传）。"""
    body = await _json_body(request)
    raw_model = body.get("model")
    if raw_model is not None and not isinstance(raw_model, str):
        raise ApiError("model 必须是字符串", 400, code="invalid_model")

    cloud_model = (raw_model or "").strip()
    if not cloud_model:
        cloud_model, _ = models.resolve_st_model(None)
    if not cloud_model:
        raise ApiError("未指定云端模型，且 config.json 中未配置 cloud.model",
                       400, code="invalid_model")

    if embed.is_enabled() and cloud_model in embed.accepted_models():
        raise ApiError(f"{cloud_model} 是向量嵌入模型，请调用 /v1/embeddings 接口",
                       400, code="invalid_model")
    if rerank.is_enabled() and cloud_model in rerank.accepted_models():
        raise ApiError(f"{cloud_model} 是重排模型，请调用 /v1/rerank 接口",
                       400, code="invalid_model")

    known_rewrites = await models.rewrite_models()
    parsed = models.parse_combo(cloud_model)
    known_set = set(known_rewrites) | set(models.configured_rewrite_models())
    if parsed is not None and parsed[1] in known_set:
        raise ApiError(
            f"{cloud_model} 是改写组合模型名；/cloud/v1 只接受纯云端模型名"
            f"（如 {parsed[0]}），如需改文请使用 /v1",
            400, code="invalid_model")

    cloud_secret, cloud_base_url, _ = _cloud_settings()
    if not cloud_secret:
        raise ApiError("尚未配置云端 API Key，请先在 config.json 或「设置 / API」页填写。",
                       400, type_="missing_cloud_key", code="missing_cloud_key")
    if not cloud_base_url:
        raise ApiError("尚未配置云端 Base URL，请先在 config.json 或「设置 / API」页填写。",
                       400, type_="missing_cloud_url", code="missing_cloud_url")

    _validated_messages(body)
    incoming_session = (request.headers.get("x-opencode-session") or "").strip() or None
    stream = bool(body.get("stream", False))
    started = time.time()

    if not stream:
        status_code, media_type, raw_bytes = await cloud.passthrough_chat(
            body,
            api_key=cloud_secret,
            base_url=cloud_base_url,
            model=cloud_model,
            session_id=incoming_session,
            user_id=LOCAL_USER["id"],
        )
        ok = status_code < 400
        err_preview = "" if ok else raw_bytes.decode("utf-8", "replace")[:200]
        await asyncio.to_thread(
            _save_proxy_log,
            cloud_model=cloud_model, stream=False,
            status="ok" if ok else "error",
            status_code=status_code,
            duration_s=time.time() - started,
            error=err_preview,
        )
        return Response(
            content=raw_bytes,
            status_code=status_code,
            media_type=media_type,
            headers=NO_STORE,
        )

    status_code, media_type, stream_or_bytes, closer = await cloud.open_passthrough_stream(
        body,
        api_key=cloud_secret,
        base_url=cloud_base_url,
        model=cloud_model,
        session_id=incoming_session,
        user_id=LOCAL_USER["id"],
    )
    if closer is None:
        raw_err = stream_or_bytes if isinstance(stream_or_bytes, (bytes, bytearray)) else b""
        await asyncio.to_thread(
            _save_proxy_log,
            cloud_model=cloud_model, stream=True,
            status="error",
            status_code=status_code,
            duration_s=time.time() - started,
            error=bytes(raw_err).decode("utf-8", "replace")[:200],
        )
        return Response(
            content=bytes(raw_err),
            status_code=status_code,
            media_type=media_type,
            headers=NO_STORE,
        )

    async def _gen():
        log_status = "ok"
        log_err = ""
        try:
            async for chunk in stream_or_bytes:
                if chunk:
                    yield chunk
        except Exception as exc:  # noqa: BLE001
            log_status = "error"
            log_err = str(exc)[:200]
            logger.warning("纯云端直通流式传输中断：%s", exc)
        finally:
            try:
                await closer()
            finally:
                await asyncio.to_thread(
                    _save_proxy_log,
                    cloud_model=cloud_model, stream=True,
                    status=log_status,
                    status_code=status_code,
                    duration_s=time.time() - started,
                    error=log_err,
                )

    return StreamingResponse(
        _gen(),
        status_code=status_code,
        media_type=media_type,
        headers=SSE_HEADERS,
    )
