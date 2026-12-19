"""本地重排服务客户端（Qwen3-Reranker-4B，默认 http://127.0.0.1:8896）。

面向 OpenAI / Cohere / Jina 兼容入口：
- ``GET /v1/models``：服务在线时以独立模型（如 ``qwen3-reranker-4b``）暴露，不与云端做笛卡尔积；
- ``POST /v1/rerank``（兼容 ``/v1/reranks``）：透传到本地重排服务，按相关性降序返回结果。
"""
from __future__ import annotations

import logging
import time

import httpx

from . import config

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "qwen3-reranker-4b"
_DEFAULT_TIMEOUT_S = 120.0
_DEFAULT_MAX_DOCUMENTS = 256
_DEFAULT_MAX_CHARS = 120000
_PROBE_TTL_S = 5.0

# base_url -> (过期时刻 monotonic, 是否在线)
_probe_cache: dict[str, tuple[float, bool]] = {}


class RerankError(RuntimeError):
    """本地重排服务不可用或返回异常。"""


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
    """配置的本地重排服务根地址（无尾斜杠）；未配置返回空串。"""
    return _config_str("rerank.base_url", "").rstrip("/")


def is_enabled() -> bool:
    """是否已启用且配置了重排服务地址。"""
    return bool(config.get("rerank.enabled", False)) and bool(base_url())


def model_name() -> str:
    """对外展示的独立模型名（默认 qwen3-reranker-4b）。"""
    return _config_str("rerank.model", _DEFAULT_MODEL)


def accepted_models() -> set[str]:
    """允许在 /v1/rerank 里传入的模型名集合（含常见大小写 / HF 仓库别名）。"""
    primary = model_name()
    names = {primary}
    if primary.lower() == "qwen3-reranker-4b":
        names.update({"Qwen3-Reranker-4B", "Qwen/Qwen3-Reranker-4B"})
    raw_aliases = config.get("rerank.aliases")
    if isinstance(raw_aliases, list):
        for item in raw_aliases:
            text = str(item or "").strip()
            if text:
                names.add(text)
    return names


def max_documents() -> int:
    """单次 /v1/rerank 允许的最大文档条数。"""
    return max(1, _config_int("rerank.max_documents", _DEFAULT_MAX_DOCUMENTS))


def max_chars() -> int:
    """单条 query / document 允许的最大字符数。"""
    return max(1, _config_int("rerank.max_chars", _DEFAULT_MAX_CHARS))


async def health(target_url: str | None = None,
                 timeout: float = 3.0) -> tuple[bool, str]:
    """探活重排服务（管理面板 / 巡检用）；不抛异常。"""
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
            name = data.get("model", model_name()) if isinstance(data, dict) else model_name()
            return True, str(name)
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


async def rerank(
    query: str,
    documents: list[str],
    *,
    model: str | None = None,
    top_n: int | None = None,
    return_documents: bool = True,
    instruction: str | None = None,
    target_url: str | None = None,
    timeout_s: float | None = None,
) -> dict:
    """调用本地重排服务 POST /v1/rerank，返回标准兼容响应对象。"""
    target = (target_url if target_url is not None else base_url()).rstrip("/")
    if not target:
        raise RerankError("重排服务未配置")
    timeout = (float(timeout_s) if timeout_s is not None
               else _config_float("rerank.timeout_s", _DEFAULT_TIMEOUT_S))
    payload: dict = {
        "model": (model or model_name()).strip() or model_name(),
        "query": query,
        "documents": documents,
        "return_documents": bool(return_documents),
    }
    if top_n is not None:
        payload["top_n"] = int(top_n)
    if instruction is not None and instruction.strip():
        payload["instruction"] = instruction.strip()

    url = target + "/v1/rerank"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5)) as client:
            resp = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise RerankError(f"连不上重排服务（{url}）：{exc}") from exc

    if resp.status_code >= 400:
        raise RerankError(f"重排服务返回 {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RerankError(f"重排服务返回的不是 JSON：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise RerankError("重排服务返回格式不对")
    return data
