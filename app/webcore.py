"""共享基础设施（单用户本地版）：模板渲染、请求/响应工具、OpenAI 兼容 SSE。"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates

from app import config
from app.context import LOCAL_USER
from app.openai_stream import (_collect_completion,
                               _collect_completion_with_meta,
                               _completion_payload, _openai_sse)

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

VERSION = "2.0.0"
SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive",
               "X-Accel-Buffering": "no"}
NO_STORE = {"Cache-Control": "no-store"}

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


class ApiError(Exception):
    """可预期的 API 错误（统一 OpenAI 风格错误体返回）。"""

    def __init__(self, message: str, status_code: int = 400,
                 type_: str = "invalid_request_error", code: str | None = None,
                 headers: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.type = type_
        self.code = code
        self.headers = headers or {}


def _config_str(key: str, default: str) -> str:
    value = config.get(key, default)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _config_int(key: str, default: int) -> int:
    try:
        value = config.get(key, default)
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def _config_float(key: str, default: float) -> float:
    try:
        value = config.get(key, default)
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _max_chars() -> int:
    return max(1, _config_int("limits.max_chars", 20000))


def _min_chars() -> int:
    return max(0, _config_int("protection.min_rewrite_chars", 60))


def _asset_version(name: str) -> str:
    try:
        return str(int((STATIC_DIR / name).stat().st_mtime))
    except OSError:
        return "0"


def _fmt_ts(value) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return "—"


def _mask_secret(secret: str | None) -> str:
    text = str(secret or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return text[:2] + "…" + text[-2:] if len(text) > 4 else "••••"
    return text[:6] + "…" + text[-4:]


def _render(request: Request, name: str, *, active: str = "",
            status_code: int = 200, headers: dict | None = None, **context):
    payload = {
        "request": request,
        "site_title": _config_str("site.title", "薯饼路由器"),
        "version": VERSION,
        "user": dict(LOCAL_USER),
        "active": active,
        "is_admin": True,
        "max_chars": _max_chars(),
        "nav_extra": [],
        **context,
    }
    out_headers = dict(NO_STORE)
    if headers:
        out_headers.update(headers)
    return templates.TemplateResponse(request, name, payload,
                                      status_code=status_code,
                                      headers=out_headers)


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError("请求体不是合法 JSON", 400, code="invalid_json") from exc
    if not isinstance(body, dict):
        raise ApiError("请求体必须是 JSON 对象", 400, code="invalid_json")
    return body


def _validated_messages(body: dict) -> list[dict]:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ApiError("messages 不能为空", 400, code="invalid_messages")
    if not all(isinstance(item, dict) for item in messages):
        raise ApiError("messages 格式不对", 400, code="invalid_messages")
    return messages


def _forward_params(body: dict) -> dict:
    """ST 请求参数透传（默认透传 tools/tool_choice 以兼容抗截断工具调用预设）。"""
    allowed = config.get("cloud.forward_params")
    skip = {"messages", "model", "stream"}
    if config.get("cloud.drop_tool_params", False):
        skip |= {"tools", "tool_choice", "parallel_tool_calls"}
    if isinstance(allowed, list):
        forwarded = {key: body[key] for key in allowed
                     if key in body and body[key] is not None}
    else:
        forwarded = {key: value for key, value in body.items()
                     if key not in skip and value is not None}
    raw_stream_options = forwarded.get("stream_options")
    if "stream_options" in forwarded:
        if isinstance(raw_stream_options, dict) and raw_stream_options:
            forwarded["stream_options"] = dict(raw_stream_options)
        else:
            forwarded.pop("stream_options", None)
    forwarded = {key: value for key, value in forwarded.items()
                 if not (isinstance(value, str) and not value.strip())}
    if "tools" in forwarded and (not isinstance(forwarded["tools"], list) or not forwarded["tools"]):
        forwarded.pop("tools", None)
    if "tools" not in forwarded:
        forwarded.pop("tool_choice", None)
        forwarded.pop("parallel_tool_calls", None)
    floor = max(0, _config_int("cloud.min_max_tokens", 0))
    max_tokens = forwarded.get("max_tokens")
    if floor and isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
        forwarded["max_tokens"] = max(max_tokens, floor)
    return forwarded


def _last_user_prompt(body: dict) -> str:
    """取最后一条 user 消息 content 原文作为 prompt。"""
    messages = _validated_messages(body)
    prompt = ""
    for item in messages:
        if item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            prompt = content
        elif isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if (isinstance(part, dict)
                        and part.get("type") in (None, "text")
                        and isinstance(part.get("text"), str)):
                    parts.append(part["text"])
            prompt = "".join(parts)
    if not prompt.strip():
        raise ApiError("messages 里没有可用的 user 内容", 400,
                       code="invalid_messages")
    return prompt


def _cloud_settings() -> tuple[str | None, str, list[str]]:
    """读取本机云端配置：(api_key, base_url, manual_models)。"""
    api_key = config.secret("cloud.api_key", "") or None
    base_url = _config_str("cloud.base_url", "")
    raw_models = config.get("cloud.models") or []
    if isinstance(raw_models, str):
        model_list = [m.strip() for m in raw_models.split(",") if m.strip()]
    elif isinstance(raw_models, list):
        model_list = [str(m).strip() for m in raw_models if str(m).strip()]
    else:
        model_list = []
    return api_key, base_url, model_list


def _openai_error(message: str, status_code: int = 400,
                  type_: str = "invalid_request_error",
                  code: str | None = None,
                  headers: dict | None = None) -> JSONResponse:
    out_headers = dict(NO_STORE)
    if headers:
        out_headers.update(headers)
    return JSONResponse(
        {"error": {"message": message, "type": type_, "param": None,
                   "code": code}},
        status_code=status_code, headers=out_headers)


def _web_sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


templates.env.globals["asset_version"] = _asset_version
templates.env.globals["ts"] = _fmt_ts
templates.env.filters["ts"] = _fmt_ts
