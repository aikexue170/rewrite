"""请求日志与运行状态路由（单用户本地版）。"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import logs, maintenance, queue, status
from app.webcore import ApiError, NO_STORE, VERSION, _fmt_ts, _render

logger = logging.getLogger(__name__)


def _fmt_seconds(value) -> str:
    try:
        return f"{float(value):.1f}s"
    except (TypeError, ValueError):
        return "—"


def _fmt_bytes(value) -> str:
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        return "—"
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f}MB"
    if size >= 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size}B"


def _admin_filters(request: Request) -> tuple[dict, int, int]:
    filters = {
        "user_id": (request.query_params.get("user_id") or "").strip() or None,
        "source": (request.query_params.get("source") or "").strip() or None,
        "locator": (request.query_params.get("locator") or "").strip() or None,
        "locate_status": (request.query_params.get("locate_status") or "").strip() or None,
        "status": (request.query_params.get("status") or "").strip() or None,
    }
    try:
        offset = max(0, int(request.query_params.get("offset") or 0))
    except ValueError:
        offset = 0
    try:
        limit = max(1, min(int(request.query_params.get("limit") or 100), 500))
    except ValueError:
        limit = 100
    return filters, limit, offset


async def admin_logs_page(request: Request):
    filters, limit, offset = _admin_filters(request)
    page = await asyncio.to_thread(logs.list_recent, limit=limit, offset=offset,
                                   **filters)
    for row in page["items"]:
        row["created_text"] = _fmt_ts(row.get("created_at"))
        row["duration_text"] = _fmt_seconds(row.get("duration_s"))
        row["size_text"] = _fmt_bytes(row.get("payload_size"))
    summary = await asyncio.to_thread(logs.summary)
    return _render(request, "admin_logs.html", active="admin",
                   page=page, summary=summary, filters=filters,
                   retention_days=logs.retention_days(),
                   max_rows=logs.max_rows(), logging_enabled=logs.enabled())


async def admin_log_detail_page(request: Request, log_id: str):
    item = await asyncio.to_thread(logs.get, log_id)
    if item is None:
        raise ApiError("日志不存在", 404, code="log_not_found")
    item["created_text"] = _fmt_ts(item.get("created_at"))
    item["duration_text"] = _fmt_seconds(item.get("duration_s"))
    item["size_text"] = _fmt_bytes(item.get("payload_size"))
    payload = item.get("payload") or {}
    return _render(request, "admin_log_detail.html", active="admin",
                   item=item,
                   request_payload=payload.get("request") or {},
                   pipeline_payload=payload.get("pipeline") or {},
                   response_payload=payload.get("response") or {},
                   payload=payload)


async def admin_purge_page(request: Request):
    await asyncio.to_thread(logs.purge)
    return RedirectResponse("/admin/logs", status_code=303)


async def api_admin_logs(request: Request):
    filters, limit, offset = _admin_filters(request)
    page = await asyncio.to_thread(logs.list_recent, limit=limit, offset=offset,
                                   **filters)
    return JSONResponse({**page, "summary": await asyncio.to_thread(logs.summary)},
                        headers=NO_STORE)


async def api_admin_log(log_id: str):
    item = await asyncio.to_thread(logs.get, log_id)
    if item is None:
        raise ApiError("日志不存在", 404, code="log_not_found")
    return JSONResponse(item, headers=NO_STORE)


async def api_admin_log_delete(log_id: str):
    removed = await asyncio.to_thread(logs.delete, log_id)
    if not removed:
        raise ApiError("日志不存在", 404, code="log_not_found")
    return JSONResponse({"ok": True}, headers=NO_STORE)


async def api_admin_purge(request: Request):
    result = await asyncio.to_thread(logs.purge)
    return JSONResponse({"ok": True, **result}, headers=NO_STORE)


_RESTART_DEFAULT_WAIT_S = 120.0
_RESTART_MAX_WAIT_S = 600.0
_RESTART_GRACE_S = 5.0


async def api_admin_status():
    data = await status.snapshot()
    data["version"] = VERSION
    return JSONResponse(data, headers=NO_STORE)


async def _optional_json(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


async def api_admin_maintenance(request: Request):
    body = await _optional_json(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ApiError("enabled 必须是布尔值", 400, code="invalid_parameter")
    snap = maintenance.enter("manual") if enabled else maintenance.exit()
    logger.warning("维护模式：%s", "进入" if enabled else "退出")
    return JSONResponse({"ok": True, "maintenance": snap}, headers=NO_STORE)


async def _wait_queue_idle(timeout_s: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        stats = queue.get_queue().stats()
        if not stats.get("active") and not stats.get("waiting"):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(1.0)


def _schedule_shutdown(delay_s: float) -> None:
    async def _run() -> None:
        await asyncio.sleep(max(0.5, float(delay_s)))
        logger.warning("维护重启：向自身发送 SIGTERM（pid=%s）", os.getpid())
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_run())


async def api_admin_restart(request: Request):
    body = await _optional_json(request)
    raw_wait = body.get("drain_timeout_s", _RESTART_DEFAULT_WAIT_S)
    try:
        wait_s = float(raw_wait)
    except (TypeError, ValueError):
        raise ApiError("drain_timeout_s 必须是数字", 400,
                       code="invalid_parameter")
    wait_s = max(0.0, min(_RESTART_MAX_WAIT_S, wait_s))

    if maintenance.snapshot().get("reason") == "restart":
        raise ApiError("已经在重启流程里", 409, code="already_draining")
    maintenance.enter("restart")
    started = time.monotonic()
    if not await _wait_queue_idle(wait_s):
        maintenance.exit()
        raise ApiError(f"队列在 {int(wait_s)}s 内没有清空，已取消重启",
                       409, code="drain_timeout")
    waited = round(time.monotonic() - started, 1)
    _schedule_shutdown(_RESTART_GRACE_S)
    return JSONResponse(
        {"ok": True, "draining": maintenance.snapshot(),
         "waited_s": waited, "restart_in_s": _RESTART_GRACE_S},
        status_code=202, headers=NO_STORE)
