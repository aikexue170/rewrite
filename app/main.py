"""薯饼路由器主应用入口：应用工厂 + 异常处理 + 路由表（单用户本地版）。

运行
----
    .venv/bin/python main.py
    .venv/bin/python -m app.main
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8011
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app import (cloud, config, logs, records, rewrite, runtime)
from app.routes.admin import (
    admin_log_detail_page, admin_logs_page, admin_purge_page,
    api_admin_log, api_admin_log_delete, api_admin_logs,
    api_admin_purge, api_admin_status,
)
from app.routes.cloud_proxy import cloud_chat_completions, cloud_models
from app.routes.openai import (
    core_chat_completions, core_models, raw_chat_completions, raw_models,
    v1_chat_completions, v1_models,
)
from app.routes.retrieval import v1_embeddings, v1_rerank
from app.routes.pages import health, index_page, keys_page, tutorial_page
from app.routes.user_api import (
    api_cloud_key_delete, api_cloud_key_get, api_cloud_key_test,
    api_cloud_key_upsert, api_info, api_locate_settings_get,
    api_locate_settings_save, api_models_online, api_record_delete,
    api_record_get, api_record_rename, api_records_list, api_rewrite,
)
from app.webcore import (
    ApiError, NO_STORE, STATIC_DIR, VERSION, _config_int, _config_str,
    _openai_error,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    records.init_schema()
    logs.init_schema()
    logger.info("薯饼路由器启动：数据表就绪")
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title=_config_str("site.title", "薯饼路由器"),
        version=VERSION,
        lifespan=_lifespan,
    )

    @application.exception_handler(ApiError)
    async def _on_api_error(request: Request, exc: ApiError):
        return _openai_error(exc.message, exc.status_code, exc.type, exc.code,
                             exc.headers)

    @application.exception_handler(rewrite.RewriteError)
    async def _on_rewrite_error(request: Request, exc: rewrite.RewriteError):
        logger.warning("改文调用异常：%s", exc)
        return _openai_error(str(exc) or "改写模型调用失败", 502,
                             type_="rewrite_error", code="rewrite_failed")

    @application.exception_handler(cloud.CloudError)
    async def _on_cloud_error(request: Request, exc: cloud.CloudError):
        logger.warning("云端调用异常：%s", exc)
        return _openai_error(str(exc) or "云端模型调用失败", 502,
                             type_="cloud_error", code="cloud_failed")

    @application.exception_handler(Exception)
    async def _on_unexpected(request: Request, exc: Exception):
        logger.exception("未捕获异常：%s %s", request.method, request.url.path)
        return _openai_error("服务器内部错误，请稍后重试", 500,
                             type_="server_error", code="internal_error")

    _API_CORS_PREFIXES = ("/v1/", "/cloud/v1/", "/rw/v1/", "/core/v1/")

    def _is_cors_api_path(path: str) -> bool:
        return any(path.startswith(prefix) for prefix in _API_CORS_PREFIXES)

    def _apply_api_cors(response: Response, request: Request) -> None:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        req_headers = (request.headers.get("access-control-request-headers") or "").strip()
        response.headers["Access-Control-Allow-Headers"] = (
            req_headers or "Authorization, Content-Type, X-Api-Key, X-OpenCode-Session"
        )
        response.headers["Access-Control-Max-Age"] = "86400"

    @application.middleware("http")
    async def _headers_middleware(request: Request, call_next):
        is_cors_api = _is_cors_api_path(request.url.path)
        if is_cors_api and request.method == "OPTIONS":
            resp = Response(status_code=204)
            _apply_api_cors(resp, request)
            return resp
        response = await call_next(request)
        runtime.note_request(request.url.path, response.status_code)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if is_cors_api:
            _apply_api_cors(response, request)
        return response

    # ---- 网页
    application.add_api_route("/", index_page, methods=["GET"],
                              response_class=HTMLResponse)
    application.add_api_route("/keys", keys_page, methods=["GET"],
                              response_class=HTMLResponse)
    application.add_api_route("/tutorial", tutorial_page, methods=["GET"],
                              response_class=HTMLResponse)
    application.add_api_route("/admin/logs", admin_logs_page, methods=["GET"],
                              response_class=HTMLResponse)
    application.add_api_route("/admin/logs/purge", admin_purge_page,
                              methods=["POST"])
    application.add_api_route("/admin/logs/{log_id}", admin_log_detail_page,
                              methods=["GET"], response_class=HTMLResponse)

    # ---- 网页 API
    application.add_api_route("/api/rewrite", api_rewrite, methods=["POST"])
    application.add_api_route("/api/records", api_records_list, methods=["GET"])
    application.add_api_route("/api/records/{record_id}", api_record_get,
                              methods=["GET"])
    application.add_api_route("/api/records/{record_id}/rename",
                              api_record_rename, methods=["POST"])
    application.add_api_route("/api/records/{record_id}/delete",
                              api_record_delete, methods=["POST"])
    application.add_api_route("/api/models/online", api_models_online,
                              methods=["GET"])
    application.add_api_route("/api/info", api_info, methods=["GET"])
    application.add_api_route("/api/cloud-key", api_cloud_key_get, methods=["GET"])
    application.add_api_route("/api/cloud-key", api_cloud_key_upsert,
                              methods=["POST"])
    application.add_api_route("/api/cloud-key", api_cloud_key_delete,
                              methods=["DELETE"])
    application.add_api_route("/api/cloud-key/test", api_cloud_key_test,
                              methods=["POST"])
    application.add_api_route("/api/locate-settings", api_locate_settings_get,
                              methods=["GET"])
    application.add_api_route("/api/locate-settings", api_locate_settings_save,
                              methods=["POST"])

    # ---- 运行状态与日志 API
    application.add_api_route("/api/admin/logs", api_admin_logs, methods=["GET"])
    application.add_api_route("/api/admin/logs/{log_id}", api_admin_log,
                              methods=["GET"])
    application.add_api_route("/api/admin/logs/{log_id}", api_admin_log_delete,
                              methods=["DELETE"])
    application.add_api_route("/api/admin/purge", api_admin_purge,
                              methods=["POST"])
    application.add_api_route("/api/admin/status", api_admin_status,
                              methods=["GET"])

    # ---- 健康检查
    application.add_api_route("/health", health, methods=["GET"])

    # ---- OpenAI 兼容入口：ST 托管改写 / 检索 / 纯云端直通 / 裸改写 / 原文改写
    application.add_api_route("/v1/models", v1_models, methods=["GET"])
    application.add_api_route("/v1/chat/completions", v1_chat_completions,
                              methods=["POST"])
    application.add_api_route("/v1/embeddings", v1_embeddings, methods=["POST"])
    application.add_api_route("/v1/rerank", v1_rerank, methods=["POST"])
    application.add_api_route("/v1/reranks", v1_rerank, methods=["POST"])
    application.add_api_route("/cloud/v1/models", cloud_models, methods=["GET"])
    application.add_api_route("/cloud/v1/chat/completions",
                              cloud_chat_completions, methods=["POST"])
    application.add_api_route("/rw/v1/models", raw_models, methods=["GET"])
    application.add_api_route("/rw/v1/chat/completions", raw_chat_completions,
                              methods=["POST"])
    application.add_api_route("/core/v1/models", core_models, methods=["GET"])
    application.add_api_route("/core/v1/chat/completions",
                              core_chat_completions, methods=["POST"])

    # ---- 静态资源
    if STATIC_DIR.is_dir():
        application.mount("/static",
                          StaticFiles(directory=str(STATIC_DIR)), name="static")
    return application


app = create_app()


def _listen_host_port() -> tuple[str, int]:
    """同时兼容旧版顶层 host/port 与新版 site.host/site.port，默认 0.0.0.0:8011。"""
    host = (config.get("site.host") or config.get("host") or "0.0.0.0")
    raw_port = config.get("site.port")
    if raw_port is None:
        raw_port = config.get("port")
    try:
        port = int(raw_port) if raw_port is not None else 8011
    except (TypeError, ValueError):
        port = 8011
    return str(host).strip() or "0.0.0.0", port


def run_server() -> None:
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        datefmt="%H:%M:%S")
    host, port = _listen_host_port()
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
