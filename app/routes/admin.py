"""请求日志与运行状态路由（单用户本地版）。"""
from __future__ import annotations

import asyncio
import logging

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import logs, status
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


async def api_admin_status():
    data = await status.snapshot()
    data["version"] = VERSION
    return JSONResponse(data, headers=NO_STORE)
