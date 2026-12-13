"""网页 API（单用户本地版）：改写、历史记录、模型/状态、本地云端配置与 locate 设置。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import (config, locate, logs, models, pipeline, queue, records)
from app.context import LOCAL_USER, SOURCE_WEB, build_context
from app.webcore import (
    ApiError, NO_STORE, SSE_HEADERS, VERSION,
    _cloud_settings, _config_str, _json_body, _mask_secret,
    _max_chars, _min_chars, _web_sse,
)

logger = logging.getLogger(__name__)

MAX_CUSTOM_INSTRUCTION_CHARS = 4000


async def _save_web_log(ctx, text: str, content: str, reasoning: str, *,
                        error: str | None, duration_s: float) -> None:
    try:
        req_info: dict = {"text": text}
        custom_inst = getattr(ctx, "custom_instruction", None)
        use_jev_flag = getattr(ctx, "use_jev", True)
        if custom_inst is not None:
            req_info["custom_instruction"] = custom_inst
        if not use_jev_flag:
            req_info["use_jev"] = False
        payload = {
            "request": req_info,
            "pipeline": dict(getattr(ctx, "trace", {}) or {}),
            "response": {"content": content, "reasoning": reasoning},
        }
        await asyncio.to_thread(
            logs.save, user=ctx.user, source=ctx.source, payload=payload,
            cloud_model=ctx.cloud_model, rewrite_model=ctx.rewrite_model,
            status="error" if error is not None else "ok",
            error=str(error) if error is not None else "",
            duration_s=duration_s)
    except Exception:
        logger.exception("请求日志写入失败（已忽略）")


async def api_rewrite(request: Request):
    """网页改写（SSE）：kind = reasoning / content / stage / stats / done / error。"""
    body = await _json_body(request)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError("贴一段要改的文本", 400, code="text_required")
    text = text.strip()
    max_chars = _max_chars()
    if len(text) > max_chars:
        raise ApiError(f"太长了：单次最多 {max_chars} 字，请分段贴", 400,
                       code="text_too_long")
    min_chars = _min_chars()
    if len(text) < min_chars:
        raise ApiError(f"太短了：至少 {min_chars} 字", 400, code="text_too_short")
    model = body.get("model")
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise ApiError("model 必须是非空字符串", 400, code="invalid_model")
        model = model.strip()
    save = body.get("save", True)
    if not isinstance(save, bool):
        raise ApiError("save 必须是布尔值", 400, code="invalid_parameter")

    raw_instruction = body.get("instruction")
    custom_instruction: str | None = None
    if raw_instruction is not None:
        if not isinstance(raw_instruction, str):
            raise ApiError("instruction 必须是字符串", 400, code="invalid_parameter")
        normalized_inst = raw_instruction.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not normalized_inst:
            raise ApiError("自定义提示词不能为空；如需恢复默认请不要传 instruction",
                           400, code="invalid_parameter")
        if len(normalized_inst) > MAX_CUSTOM_INSTRUCTION_CHARS:
            raise ApiError(
                f"自定义提示词过长：最多 {MAX_CUSTOM_INSTRUCTION_CHARS} 字",
                400, code="instruction_too_long")
        custom_instruction = normalized_inst

    use_jev = body.get("use_jev", True)
    if not isinstance(use_jev, bool):
        raise ApiError("use_jev 必须是布尔值", 400, code="invalid_parameter")

    user = dict(LOCAL_USER)
    ctx = await build_context(user, rewrite_model=model, source=SOURCE_WEB)
    ctx.custom_instruction = custom_instruction
    ctx.use_jev = use_jev

    async def gen():
        started = time.time()
        events: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        result: dict = {}
        reasoning_parts: list[str] = []
        content_parts: list[str] = []

        async def emit(kind: str, text_piece: str) -> None:
            await events.put((kind, text_piece))

        async def runner() -> None:
            try:
                result["stats"] = await pipeline.rewrite_text(ctx, text, emit)
            except Exception as exc:
                logger.warning("网页改写失败：%s", exc)
                result["error"] = str(exc).strip() or "改写失败，请稍后重试"
            finally:
                await events.put(("__end__", ""))

        task = asyncio.create_task(runner())
        try:
            while True:
                kind, payload = await events.get()
                if kind == "__end__":
                    break
                if kind == "reasoning":
                    reasoning_parts.append(str(payload))
                    yield _web_sse({"kind": "reasoning", "text": payload})
                elif kind == "content":
                    content_parts.append(str(payload))
                    yield _web_sse({"kind": "content", "text": payload})
                elif kind == "stage":
                    yield _web_sse({"kind": "stage", "text": payload})
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

        if "error" in result:
            await _save_web_log(ctx, text, "".join(content_parts),
                                "".join(reasoning_parts),
                                error=result["error"],
                                duration_s=time.time() - started)
            yield _web_sse({"kind": "error", "message": result["error"]})
            yield _web_sse({"kind": "done", "ok": False})
            return

        stats = result.get("stats") or {}
        content = "".join(content_parts).strip()
        record = None
        if save and content:
            try:
                record_meta: dict = {"model": model, "source": SOURCE_WEB, "stats": stats}
                if custom_instruction is not None:
                    record_meta["custom_instruction"] = True
                if not use_jev:
                    record_meta["use_jev"] = False
                record = await asyncio.to_thread(
                    records.save, user["id"], "rewrite", text, content,
                    record_meta)
            except Exception:
                logger.exception("历史记录保存失败")
        await _save_web_log(ctx, text, content, "".join(reasoning_parts),
                            error=None, duration_s=time.time() - started)
        yield _web_sse({"kind": "stats", "stats": stats})
        yield _web_sse({"kind": "done", "ok": True, "saved": record is not None,
                        "record": record, "stats": stats})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers=SSE_HEADERS)


async def api_records_list():
    items = await asyncio.to_thread(records.list_for_user, LOCAL_USER["id"])
    return JSONResponse({"records": items}, headers=NO_STORE)


async def api_record_get(record_id: str):
    item = await asyncio.to_thread(records.get, LOCAL_USER["id"], record_id)
    if item is None:
        raise ApiError("记录不存在", 404, code="record_not_found")
    return JSONResponse({"record": item}, headers=NO_STORE)


async def api_record_rename(record_id: str, request: Request):
    body = await _json_body(request)
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ApiError("标题不能为空", 400, code="invalid_title")
    updated = await asyncio.to_thread(
        records.rename, LOCAL_USER["id"], record_id, title.strip())
    if not updated:
        raise ApiError("记录不存在", 404, code="record_not_found")
    return JSONResponse({"ok": True, "title": title.strip()}, headers=NO_STORE)


async def api_record_delete(record_id: str):
    deleted = await asyncio.to_thread(records.delete, LOCAL_USER["id"], record_id)
    if not deleted:
        raise ApiError("记录不存在", 404, code="record_not_found")
    return JSONResponse({"ok": True}, headers=NO_STORE)


async def api_models_online():
    api_key, base_url, model_list = _cloud_settings()
    rewrite_list = await models.rewrite_models()
    cloud_list = await models.cloud_models(api_key, base_url, model_list)
    return JSONResponse({
        "rewrite_models": rewrite_list,
        "cloud_models": cloud_list,
    }, headers=NO_STORE)


async def api_info():
    rewrite_list = await models.rewrite_models()
    return JSONResponse({
        "title": _config_str("site.title", "薯饼路由器"),
        "version": VERSION,
        "rewrite_models": rewrite_list,
        "online": bool(rewrite_list),
        "queue": queue.get_queue().stats(),
        "locate_enabled": locate.is_enabled(),
        "locate_mode": "locate" if locate.is_enabled() else "regex",
        "max_chars": _max_chars(),
    }, headers=NO_STORE)


def _parse_models_input(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items = [str(m).strip() for m in raw if str(m).strip()]
    elif isinstance(raw, str):
        items = [m.strip() for m in raw.replace("\n", ",").split(",") if m.strip()]
    else:
        raise ApiError("models 必须是字符串或列表", 400, code="invalid_parameter")
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


async def api_cloud_key_get():
    api_key, base_url, model_list = _cloud_settings()
    return JSONResponse({
        "configured": bool(api_key),
        "masked": _mask_secret(api_key),
        "base_url": base_url,
        "model": _config_str("cloud.model", ""),
        "models": model_list,
    }, headers=NO_STORE)


async def api_cloud_key_upsert(request: Request):
    """保存本机云端配置到 config.local.json（单用户免登录，不拦内网地址）。"""
    body = await _json_body(request)
    cur_key, cur_base, _ = _cloud_settings()

    raw_key = body.get("api_key")
    api_key = str(raw_key).strip() if isinstance(raw_key, str) else ""
    if not api_key:
        api_key = cur_key or ""
    if not api_key:
        raise ApiError("请填写云端 API Key", 400, code="api_key_required")

    raw_base = body.get("base_url")
    base_url = (str(raw_base).strip().rstrip("/")
                if isinstance(raw_base, str) and raw_base.strip()
                else cur_base or "https://api.deepseek.com/v1")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ApiError("Base URL 必须以 http:// 或 https:// 开头", 400,
                       code="invalid_base_url")

    manual_models = _parse_models_input(body.get("models"))
    default_model = str(body.get("model") or "").strip()
    if not default_model and manual_models:
        default_model = manual_models[0]

    cloud_patch: dict = {
        "api_key": api_key,
        "base_url": base_url,
        "models": manual_models,
    }
    if default_model:
        cloud_patch["model"] = default_model

    await asyncio.to_thread(config.save_local, {"cloud": cloud_patch})
    models.clear_cache()
    return JSONResponse({
        "ok": True,
        "configured": True,
        "masked": _mask_secret(api_key),
        "base_url": base_url,
        "model": _config_str("cloud.model", ""),
        "models": manual_models,
    }, headers=NO_STORE)


async def api_cloud_key_delete():
    await asyncio.to_thread(config.save_local, {"cloud": {"api_key": ""}})
    models.clear_cache()
    return JSONResponse({"ok": True}, headers=NO_STORE)


async def api_cloud_key_test(request: Request):
    """测试云端连通性：发 `GET {base_url}/models`（不消耗额度）。"""
    body = await _json_body(request)
    cur_key, cur_base, cur_models = _cloud_settings()
    api_key = str(body.get("api_key") or "").strip() or (cur_key or "")
    base_url = (str(body.get("base_url") or "").strip().rstrip("/")
                or cur_base or "https://api.deepseek.com/v1")
    manual_models = _parse_models_input(body.get("models")) or cur_models

    if not api_key:
        raise ApiError("请先填写云端 API Key", 400, code="api_key_required")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ApiError("Base URL 必须以 http:// 或 https:// 开头", 400,
                       code="invalid_base_url")

    headers = {"Authorization": f"Bearer {api_key}"}
    url = base_url + "/models"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
        if 200 <= resp.status_code < 300:
            found = models._extract_models(resp.json())
            if found:
                return JSONResponse({"ok": True, "models": found,
                                     "base_url": base_url}, headers=NO_STORE)
            if manual_models:
                return JSONResponse({
                    "ok": True, "models": manual_models, "base_url": base_url,
                    "warning": "/models 返回为空，已使用手动填写的模型名",
                }, headers=NO_STORE)
            raise ApiError("/models 返回为空，请检查地址或手动填写模型名", 400,
                           code="empty_models")
        if manual_models:
            return JSONResponse({
                "ok": True, "models": manual_models, "base_url": base_url,
                "warning": f"/models 返回 HTTP {resp.status_code}，已使用手动模型名",
            }, headers=NO_STORE)
        raise ApiError(f"云端返回 HTTP {resp.status_code}：{resp.text[:160]}",
                       400, code="upstream_error")
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(f"无法连接 {url}：{exc}", 400,
                       code="upstream_unreachable") from exc


async def api_locate_settings_get():
    enabled = locate.is_enabled()
    base_url = _config_str("locate.base_url", "http://127.0.0.1:8894")
    ok, detail = ((await locate.health(base_url=base_url, timeout=2.0))
                  if enabled else (False, "未启用（默认正则切分）"))
    return JSONResponse({
        "enabled": enabled,
        "base_url": base_url,
        "fallback_to_regex": locate.fallback_to_regex(),
        "ok": ok,
        "detail": detail,
    }, headers=NO_STORE)


async def api_locate_settings_save(request: Request):
    body = await _json_body(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ApiError("enabled 必须是布尔值", 400, code="invalid_parameter")
    base_url = str(body.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        base_url = "http://127.0.0.1:8894"
    fallback_to_regex = body.get("fallback_to_regex", True)
    if not isinstance(fallback_to_regex, bool):
        raise ApiError("fallback_to_regex 必须是布尔值", 400,
                       code="invalid_parameter")

    await asyncio.to_thread(config.save_local, {
        "locate": {
            "enabled": enabled,
            "base_url": base_url,
            "fallback_to_regex": fallback_to_regex,
        }
    })
    ok, detail = ((await locate.health(base_url=base_url, timeout=2.0))
                  if enabled else (False, "未启用（默认正则切分）"))
    return JSONResponse({
        "ok": True,
        "enabled": enabled,
        "base_url": base_url,
        "fallback_to_regex": fallback_to_regex,
        "service_ok": ok,
        "detail": detail,
    }, headers=NO_STORE)
