"""进程级运行时状态的收口：缓存 / 单例 / 计数。"""
from __future__ import annotations

import time

from app import config, embed, models, nodes, queue, rerank, rewrite

STARTED_AT = time.time()

REQUESTS: dict[str, int] = {}
STATUSES: dict[int, int] = {}


def note_request(path: str, status: int) -> None:
    prefix = "/" + (path.lstrip("/").split("/")[0] if path.strip("/") else "")
    REQUESTS[prefix] = REQUESTS.get(prefix, 0) + 1
    STATUSES[status] = STATUSES.get(status, 0) + 1


def counters() -> dict:
    return {"total": sum(REQUESTS.values()),
            "by_prefix": dict(sorted(REQUESTS.items())),
            "by_status": {str(code): count
                          for code, count in sorted(STATUSES.items())}}


def reset_runtime_state(*, reload_config: bool = True) -> None:
    if reload_config:
        config.reload()
    rewrite.clear_instruction_cache()
    nodes.clear_cache()
    models.clear_cache()
    embed.clear_cache()
    rerank.clear_cache()
    queue.reset_queue()
    REQUESTS.clear()
    STATUSES.clear()


def uptime_s() -> float:
    return round(time.time() - STARTED_AT, 1)
