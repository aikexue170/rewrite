"""节点注册表（支持多节点 `rewrite_nodes`，并兼容单节点 `rewrite.base_url`）。

- 优先读取配置 `rewrite_nodes`（enabled=true 的节点）；
- 若 `rewrite_nodes` 未配置或为空，则自动从 `rewrite.base_url` + `rewrite.model`
  合成一个默认节点 `local`，无缝兼容旧版薯饼路由器 `config.json`。
- 在线判定：对每个节点发 `GET {base_url}/models` 探活（httpx，3s 超时），
  2xx 视为在线；结果（含失败）TTL 缓存 30s。
- 活动计数纯内存（threading.Lock，线程/协程安全），不落库。
"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass

import httpx

from . import config

_PROBE_TIMEOUT_S = 3.0
_PROBE_CACHE_TTL_S = 30.0

_probe_cache: dict[str, tuple[float, bool]] = {}
_active: dict[str, int] = {}
_active_lock = threading.Lock()


@dataclass
class NodeInfo:
    """一个改写节点。"""
    name: str
    base_url: str
    models: list[str]
    slots: int
    schedule: str | None = None
    enabled: bool = True


def _configured_nodes() -> list[NodeInfo]:
    """从配置读 enabled=true 的节点；未配 `rewrite_nodes` 时回退 `rewrite.*`。"""
    raw = config.get("rewrite_nodes") or []
    result: list[NodeInfo] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            if not item.get("enabled", True):
                continue
            base_url = str(item.get("base_url") or "").rstrip("/")
            if not base_url:
                continue
            name = str(item.get("name") or base_url)
            model_list = [str(m) for m in (item.get("models") or []) if m]
            try:
                slots = int(item.get("slots") or 0)
            except (TypeError, ValueError):
                slots = 0
            schedule = item.get("schedule")
            result.append(NodeInfo(
                name=name, base_url=base_url, models=model_list,
                slots=slots or 4,
                schedule=str(schedule) if schedule else None,
                enabled=True))
    if result:
        return result

    # 兼容单节点配置：rewrite.base_url + rewrite.display_models / rewrite.model
    legacy_url = str(config.get("rewrite.base_url") or "").strip().rstrip("/")
    if not legacy_url:
        return []
    legacy_models: list[str] = []
    display = config.get("rewrite.display_models")
    if isinstance(display, list):
        for m in display:
            text = str(m or "").strip()
            if text and text not in legacy_models:
                legacy_models.append(text)
    legacy_model = str(config.get("rewrite.model") or "").strip()
    if legacy_model and legacy_model not in legacy_models:
        legacy_models.append(legacy_model)
    if not legacy_models:
        legacy_models = ["rewrite"]
    try:
        legacy_slots = int(config.get("queue.concurrency") or 4)
    except (TypeError, ValueError):
        legacy_slots = 4
    return [NodeInfo(
        name="local",
        base_url=legacy_url,
        models=legacy_models,
        slots=max(1, legacy_slots),
        schedule=None,
        enabled=True,
    )]


async def _probe(client: httpx.AsyncClient, base_url: str) -> bool:
    """GET {base_url}/models 探活；任何异常/非 2xx 都算离线。"""
    url = base_url.rstrip("/") + "/models"
    try:
        response = await client.get(url)
    except Exception:
        return False
    try:
        return 200 <= int(response.status_code) < 300
    except (TypeError, ValueError):
        return False


def clear_cache() -> None:
    """清空探活缓存（配置热更新 / 测试用）。"""
    _probe_cache.clear()


def configured_nodes() -> list[NodeInfo]:
    """配置里 enabled=true 的节点（不探活；状态页用）。"""
    return _configured_nodes()


async def online_nodes() -> list[NodeInfo]:
    """返回当前在线的节点（探活结果 TTL 缓存，失败也缓存）。"""
    node_list = _configured_nodes()
    if not node_list:
        return []

    now = time.monotonic()
    health: dict[str, bool] = {}
    pending: list[str] = []
    for node in node_list:
        cached = _probe_cache.get(node.base_url)
        if cached is not None and cached[0] > now:
            health[node.base_url] = cached[1]
        elif node.base_url not in pending:
            pending.append(node.base_url)

    if pending:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S) as client:
            results = await asyncio.gather(
                *(_probe(client, base_url) for base_url in pending))
        expires_at = time.monotonic() + _PROBE_CACHE_TTL_S
        for base_url, online in zip(pending, results):
            _probe_cache[base_url] = (expires_at, online)
            health[base_url] = online

    return [node for node in node_list if health.get(node.base_url, False)]


async def pick_node(rewrite_model: str) -> NodeInfo | None:
    """在在线节点中选 models 包含该模型、剩余槽位最多者；无候选返回 None。"""
    candidates = [node for node in await online_nodes()
                  if rewrite_model in node.models]
    if not candidates:
        return None
    return max(candidates, key=node_free)


def _node_key(node: NodeInfo) -> str:
    return node.name or node.base_url


def node_begin(node: NodeInfo) -> None:
    key = _node_key(node)
    with _active_lock:
        _active[key] = _active.get(key, 0) + 1


def node_end(node: NodeInfo) -> None:
    key = _node_key(node)
    with _active_lock:
        current = _active.get(key, 0)
        if current <= 1:
            _active.pop(key, None)
        else:
            _active[key] = current - 1


def node_free(node: NodeInfo) -> int:
    key = _node_key(node)
    with _active_lock:
        active = _active.get(key, 0)
    try:
        return int(node.slots) - active
    except (TypeError, ValueError):
        return -active


def node_reset(node: NodeInfo) -> None:
    key = _node_key(node)
    with _active_lock:
        _active.pop(key, None)
