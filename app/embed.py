"""本地向量嵌入服务客户端（bge-m3，默认 http://127.0.0.1:8895）。

面向 OpenAI 兼容入口：
- ``GET /v1/models``：服务在线时以独立模型（如 ``bge-m3``）暴露，不与云端做笛卡尔积；
- ``POST /v1/embeddings``：透传到本地嵌入服务，返回标准 OpenAI embeddings 响应。
"""
from __future__ import annotations

import logging
import time

import httpx

from . import config

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "bge-m3"
_DEFAULT_TIMEOUT_S = 180.0
_DEFAULT_MAX_INPUTS = 512
_DEFAULT_MAX_CHARS = 32000
_PROBE_TTL_S = 5.0

# base_url -> (过期时刻 monotonic, 是否在线)
_probe_cache: dict[str, tuple[float, bool]] = {}


class EmbedError(RuntimeError):
    """本地嵌入服务不可用或返回异常。"""


def clear_cache() -> None:
    """清空探活缓存（由 app.runtime.reset_runtime_state 统一调用）。"""
    _probe_cache.clear()


def _config_str(key: str, default: str) -> str:
    try:
        value = config.get(key)
    except Exception:  # noqa: BLE001
        return default
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _config_int(key: str, default: int) -> int:
    try:
        value = config.get(key)
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def _config_float(key: str, default: float) -> float:
    try:
        value = config.get(key)
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def base_url() -> str:
    """配置的本地嵌入服务根地址（无尾斜杠）；未配置返回空串。"""
    return _config_str("embed.base_url", "").rstrip("/")


def is_enabled() -> bool:
    """是否已启用且配置了嵌入服务地址。"""
    return bool(config.get("embed.enabled", False)) and bool(base_url())


def model_name() -> str:
    """对外展示的独立模型名（默认 bge-m3）。"""
    return _config_str("embed.model", _DEFAULT_MODEL)


def accepted_models() -> set[str]:
    """允许在 /v1/embeddings 里传入的模型名集合（含别名）。"""
    primary = model_name()
    names = {primary}
    if primary.lower() == "bge-m3":
        names.add("BAAI/bge-m3")
    raw_aliases = config.get("embed.aliases")
    if isinstance(raw_aliases, list):
        for item in raw_aliases:
            text = str(item or "").strip()
            if text:
                names.add(text)
    return names


def max_inputs() -> int:
    """单次 /v1/embeddings 允许的最大文本条数。"""
    return max(1, _config_int("embed.max_inputs", _DEFAULT_MAX_INPUTS))


def max_chars() -> int:
    """单条输入文本允许的最大字符数。"""
    return max(1, _config_int("embed.max_chars", _DEFAULT_MAX_CHARS))


async def health(target_url: str | None = None,
                 timeout: float = 3.0) -> tuple[bool, str]:
    """探活嵌入服务（管理面板 / 巡检用）；不抛异常。"""
    target = (target_url if target_url is not None else base_url()).rstrip("/")
    if not target:
        return False, "未配置"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(target + "/health")
        if resp.status_code < 400:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("ok") is False:
                return False, str(data.get("status") or "loading")
            dim = data.get("dim", "?") if isinstance(data, dict) else "?"
            name = data.get("model", model_name()) if isinstance(data, dict) else model_name()
            return True, f"{name} ({dim}d)"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]


async def online_model(timeout: float = 2.0) -> str | None:
    """服务启用且在线时返回模型名，否则返回 None（带 5s 探活缓存）。"""
    if not is_enabled():
        return None
    target = base_url()
    now = time.monotonic()
    cached = _probe_cache.get(target)
    if cached is not None and cached[0] > now:
        return model_name() if cached[1] else None
    ok, _ = await health(target, timeout=timeout)
    _probe_cache[target] = (now + _PROBE_TTL_S, ok)
    return model_name() if ok else None


async def create_embeddings(
    inputs: list[str],
    *,
    model: str | None = None,
    encoding_format: str = "float",
    dimensions: int | None = None,
    target_url: str | None = None,
    timeout_s: float | None = None,
) -> dict:
    """调用本地嵌入服务 POST /v1/embeddings，返回 OpenAI 兼容响应对象。"""
    target = (target_url if target_url is not None else base_url()).rstrip("/")
    if not target:
        raise EmbedError("向量嵌入服务未配置")
    timeout = (float(timeout_s) if timeout_s is not None
               else _config_float("embed.timeout_s", _DEFAULT_TIMEOUT_S))
    payload: dict = {
        "model": (model or model_name()).strip() or model_name(),
        "input": inputs,
        "encoding_format": encoding_format,
    }
    if dimensions is not None:
        payload["dimensions"] = int(dimensions)

    url = target + "/v1/embeddings"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5)) as client:
            resp = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise EmbedError(f"连不上向量嵌入服务（{url}）：{exc}") from exc

    if resp.status_code >= 400:
        raise EmbedError(f"向量嵌入服务返回 {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise EmbedError(f"向量嵌入服务返回的不是 JSON：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise EmbedError("向量嵌入服务返回格式不对")
    return data
