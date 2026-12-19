"""模型列表与解析：云端 `/models` + 在线改写模型。

- 薯饼路由器 `/v1/models` 沿用现版本习惯：直接暴露云端模型列表（如 `deepseek-v4-pro`），
  方便酒馆直接选云端模型，无需改配置。
- `/v1/chat/completions` 也同时兼容 `cloud/rewrite` 组合名（仅当 `/` 后段命中已配置/在线
  改写模型时才拆出改写模型，避免误拆 OpenRouter 风格的 `deepseek/deepseek-r1`）。
- `/rw/v1` 和 `/core/v1` 暴露在线改写模型列表。
"""
from __future__ import annotations

import hashlib
import time

import httpx

from . import cloud, config, nodes

_CLOUD_CACHE_TTL_S = 60.0
_CLOUD_TIMEOUT_S = 10.0

_cloud_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}


def _fallback_models() -> list[str]:
    """配置里的云端兜底模型（失败 / 空结果时用）。"""
    raw = config.get("cloud.fallback_models") or []
    out: list[str] = []
    if isinstance(raw, list):
        out.extend(str(m).strip() for m in raw if str(m).strip())
    default_model = str(config.get("cloud.model") or "").strip()
    if default_model and default_model not in out:
        out.insert(0, default_model)
    return out


def _key_fingerprint(api_key: str | None) -> str:
    if not api_key:
        return ""
    return hashlib.sha256(str(api_key).encode("utf-8")).hexdigest()[:16]


def _effective_base_url(base_url: str | None) -> str:
    text = str(base_url or "").strip()
    if text:
        return cloud.normalize_base_url(text)
    return cloud.normalize_base_url(str(config.get("cloud.base_url") or ""))


def _extract_models(payload) -> list[str]:
    if isinstance(payload, dict):
        items = payload.get("data")
    else:
        items = payload
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        if isinstance(item, dict) and not cloud.is_chat_model_item(item):
            continue
        model_id = item.get("id") if isinstance(item, dict) else item
        if isinstance(model_id, str) and model_id and model_id not in result:
            result.append(model_id)
    return result


async def _fetch_cloud_models(base_url: str,
                              api_key: str | None) -> list[str]:
    normalized = cloud.normalize_base_url(base_url)
    headers = cloud._headers(api_key, base_url=normalized)
    headers.pop("Content-Type", None)
    try:
        async with httpx.AsyncClient(timeout=_CLOUD_TIMEOUT_S) as client:
            response = await client.get(normalized + "/models",
                                        headers=headers)
            if not 200 <= int(response.status_code) < 300:
                return []
            payload = response.json()
    except Exception:
        return []
    return _extract_models(payload)


def clear_cache() -> None:
    _cloud_cache.clear()


async def cloud_models(api_key: str | None = None,
                       base_url: str | None = None,
                       model_list: list[str] | None = None) -> list[str]:
    """云端可用模型列表；失败 / 空结果回退 `cloud.fallback_models` / `cloud.model`。"""
    if model_list:
        return [str(m).strip() for m in model_list if str(m).strip()]

    effective = _effective_base_url(base_url)
    if not effective:
        return _fallback_models()

    cache_key = (effective, _key_fingerprint(api_key))
    cached = _cloud_cache.get(cache_key)
    if cached is not None and cached[0] > time.monotonic():
        return list(cached[1])

    fetched = await _fetch_cloud_models(effective, api_key)
    if not fetched:
        fetched = _fallback_models()
    _cloud_cache[cache_key] = (time.monotonic() + _CLOUD_CACHE_TTL_S,
                               list(fetched))
    return list(fetched)


TEMP_TIER_SUFFIXES = ("/低温(最推荐)", "/低温（最推荐）", "/低温", "/中温", "/高温")


def is_tiered_rewrite_model(model_id: str) -> bool:
    """判断是否为单改写模型带温度档位后缀（如 `rewrite4-flash/低温`），而非 `cloud/rewrite` 组合。"""
    if not isinstance(model_id, str):
        return False
    for sfx in TEMP_TIER_SUFFIXES:
        if model_id.endswith(sfx):
            base = model_id[: -len(sfx)]
            return bool(base) and ("/" not in base)
    return False


def configured_rewrite_models() -> list[str]:
    """配置中所有启用的改写模型名（不探活，保序去重）。"""
    out: list[str] = []
    for node in nodes.configured_nodes():
        for m in (node.models or []):
            if m and m not in out:
                out.append(m)
    return out


async def rewrite_models() -> list[str]:
    """当前在线节点上报的改写模型名（若配置了 rewrite.display_models 则按该顺序展示在线项，否则去重排序）。"""
    online_set: set[str] = set()
    for node in await nodes.online_nodes():
        online_set.update(node.models or [])
    if not online_set:
        return []
    display = config.get("rewrite.display_models")
    if isinstance(display, list) and display:
        ordered = [str(m) for m in display if str(m) in online_set]
        if ordered:
            return ordered
    return sorted(online_set)


async def combos(cloud_key: str | None = None,
                 base_url: str | None = None,
                 model_list: list[str] | None = None) -> list[str]:
    clouds = await cloud_models(cloud_key, base_url, model_list)
    rewrites = await rewrite_models()
    return [f"{c}/{r}" for c in clouds for r in rewrites]


def parse_combo(model_id: str) -> tuple[str, str] | None:
    """解析 `"<cloud>/<rewrite>"`（兼容 `"<cloud>/<rewrite>/低温|中温|高温"`）→ (cloud, rewrite)。"""
    if not isinstance(model_id, str):
        return None
    for sfx in TEMP_TIER_SUFFIXES:
        if model_id.endswith(sfx):
            head = model_id[: -len(sfx)]
            cloud, separator, base_rewrite = head.rpartition("/")
            if not separator or not cloud or not base_rewrite:
                return None
            return cloud, base_rewrite + sfx
    cloud, separator, rewrite = model_id.rpartition("/")
    if not separator or not cloud or not rewrite:
        return None
    return cloud, rewrite


def resolve_st_model(requested_model: str | None,
                     known_rewrites: list[str] | None = None) -> tuple[str, str | None]:
    """解析 `/v1` 请求的 model 字段 → `(cloud_model, rewrite_model)`。

    - 支持公益站风格的 `cloud/rewrite` 及 `cloud/rewrite/低温|中温|高温`（后段命中已知改写模型时拆分）；
    - 也兼容直接传云端模型名（`rewrite_model` 为 None，由流水线自动选默认/首个在线改写模型）；
    - `requested_model` 为空时回退配置 `cloud.model`。
    """
    text = (requested_model or "").strip()
    if not text:
        default_cloud = str(config.get("cloud.model") or "").strip()
        return default_cloud, None

    known = set(known_rewrites or []) | set(configured_rewrite_models())
    presets = config.get("rewrite.presets")
    if isinstance(presets, dict):
        known.update(str(k) for k in presets.keys() if k)
    parsed = parse_combo(text)
    if parsed is not None and parsed[1] in known:
        return parsed[0], parsed[1]
    return text, None
