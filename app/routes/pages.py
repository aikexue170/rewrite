"""网页路由（单用户本地版）：改写台 / 设置与 API / 接入教程 / 健康检查。"""
from __future__ import annotations

import json
import logging

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import config, locate, models, rewrite
from app.webcore import (
    NO_STORE, VERSION, _cloud_settings, _config_str,
    _mask_secret, _max_chars, _render,
)

logger = logging.getLogger(__name__)


def _origin(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def index_page(request: Request) -> HTMLResponse:
    """改写台：左侧输入 / 右侧流式输出 / 历史侧栏。"""
    rewrite_model_list = await models.rewrite_models()
    max_chars = _max_chars()
    default_instructions: dict[str, str] = {}
    fallback_instruction = ""
    try:
        fallback_instruction = rewrite.load_instruction()
    except rewrite.RewriteError:
        fallback_instruction = ""
    for m in rewrite_model_list:
        try:
            default_instructions[m] = rewrite.load_instruction(m)
        except rewrite.RewriteError:
            default_instructions[m] = fallback_instruction
    instructions_payload = {
        "default": fallback_instruction,
        "models": default_instructions,
    }
    return _render(
        request, "index.html", active="rewrite",
        rewrite_models=rewrite_model_list,
        rewrite_online=bool(rewrite_model_list),
        offline_hint=(
            "本地改写模型未连接，请先启动改写服务（llama.cpp / vLLM）后再试。"
            if not rewrite_model_list else ""
        ),
        default_instructions_json=json.dumps(instructions_payload, ensure_ascii=False),
        max_instruction_chars=4000,
        max_instruction_chars_display="4,000",
        max_chars=max_chars, max_chars_display=f"{max_chars:,}")


def keys_page(request: Request) -> HTMLResponse:
    """设置 / API 接入页：配置云端端点与 Key、切换正则/locate 模式、查看接入地址。"""
    api_key, base_url, model_list = _cloud_settings()
    instruction_text = ""
    try:
        instruction_text = rewrite.load_instruction()
    except rewrite.RewriteError as exc:
        logger.warning("设置页读取改文指令失败：%s", exc)

    origin = _origin(request)
    cloud_summary = {
        "configured": bool(api_key),
        "masked": _mask_secret(api_key),
        "base_url": base_url,
        "model": _config_str("cloud.model", ""),
        "models": model_list,
    }
    locate_cfg = {
        "enabled": locate.is_enabled(),
        "base_url": _config_str("locate.base_url", "http://127.0.0.1:8894"),
        "fallback_to_regex": locate.fallback_to_regex(),
    }
    return _render(
        request, "keys.html", active="keys",
        cloud_key=cloud_summary,
        default_cloud_base_url="https://api.deepseek.com/v1",
        locate_cfg=locate_cfg,
        st_base_url=f"{origin}/v1",
        raw_base_url=f"{origin}/rw/v1",
        core_base_url=f"{origin}/core/v1",
        instruction_text=instruction_text)


def tutorial_page(request: Request) -> HTMLResponse:
    """接入教程页。"""
    origin = _origin(request)
    return _render(request, "tutorial.html", active="tutorial",
                   st_base_url=f"{origin}/v1",
                   raw_base_url=f"{origin}/rw/v1",
                   core_base_url=f"{origin}/core/v1")


async def health():
    """健康检查。"""
    return JSONResponse({"ok": True, "service": "hashbrown-router",
                         "version": VERSION}, headers=NO_STORE)
