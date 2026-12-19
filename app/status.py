"""运行状态快照：进程 / 队列 / 节点 / JEV / locate / 数据库。"""
from __future__ import annotations

import time
from contextlib import closing

from app import db, embed, jev, locate, nodes, queue, rerank, runtime


def _human_bytes(value: int) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def _database_stats() -> dict:
    path = getattr(db, "DB_PATH", None)
    size = 0
    try:
        size = path.stat().st_size if path is not None else 0
    except OSError:
        size = 0
    rows = errors = 0
    try:
        with closing(db.connect()) as conn:
            rows = conn.execute("SELECT COUNT(*) FROM request_logs").fetchone()[0]
            errors = conn.execute(
                "SELECT COUNT(*) FROM request_logs"
                " WHERE status = 'error' AND created_at >= ?",
                (time.time() - 3600,)).fetchone()[0]
    except Exception:
        pass
    return {"bytes": size, "size_human": _human_bytes(size),
            "request_logs": int(rows or 0),
            "errors_last_hour": int(errors or 0)}


def _node_rows(online: list[nodes.NodeInfo]) -> list[dict]:
    online_urls = {node.base_url for node in online}
    rows: list[dict] = []
    for node in nodes.configured_nodes():
        is_online = node.base_url in online_urls
        rows.append({
            "name": node.name,
            "base_url": node.base_url,
            "online": is_online,
            "models": list(node.models or []),
            "slots": int(node.slots or 0),
            "free": nodes.node_free(node) if is_online else 0,
            "schedule": node.schedule,
        })
    return rows


async def snapshot() -> dict:
    rewrite_queue = queue.get_queue()
    queue_stats = dict(rewrite_queue.stats())
    queue_stats["concurrency"] = rewrite_queue.capacity()
    try:
        online = await nodes.online_nodes()
    except Exception:
        online = []
    try:
        jev_ok, jev_detail = await jev.health(timeout=2.0)
    except Exception:
        jev_ok, jev_detail = False, "探活异常"

    locate_enabled = locate.is_enabled()
    if locate_enabled:
        try:
            locate_ok, locate_detail = await locate.health(timeout=2.0)
        except Exception:
            locate_ok, locate_detail = False, "探活异常"
    else:
        locate_ok, locate_detail = False, "未启用（默认正则切分）"

    embed_enabled = embed.is_enabled()
    if embed_enabled:
        try:
            embed_ok, embed_detail = await embed.health(timeout=2.0)
        except Exception:
            embed_ok, embed_detail = False, "探活异常"
    else:
        embed_ok, embed_detail = False, "未启用"

    rerank_enabled = rerank.is_enabled()
    if rerank_enabled:
        try:
            rerank_ok, rerank_detail = await rerank.health(timeout=2.0)
        except Exception:
            rerank_ok, rerank_detail = False, "探活异常"
    else:
        rerank_ok, rerank_detail = False, "未启用"

    rewrite_models = sorted({model for node in online
                             for model in (node.models or [])})
    return {
        "ok": True,
        "uptime_s": runtime.uptime_s(),
        "queue": queue_stats,
        "nodes": _node_rows(online),
        "rewrite_models": rewrite_models,
        "jev": {"ok": bool(jev_ok), "detail": str(jev_detail or "")},
        "locate": {
            "enabled": locate_enabled,
            "ok": bool(locate_ok),
            "detail": str(locate_detail or ""),
            "mode": "locate" if locate_enabled else "regex",
        },
        "embed": {
            "enabled": embed_enabled,
            "ok": bool(embed_ok),
            "model": embed.model_name() if embed_enabled else "",
            "detail": str(embed_detail or ""),
        },
        "rerank": {
            "enabled": rerank_enabled,
            "ok": bool(rerank_ok),
            "model": rerank.model_name() if rerank_enabled else "",
            "detail": str(rerank_detail or ""),
        },
        "database": _database_stats(),
        "requests": runtime.counters(),
        "now": time.time(),
    }
