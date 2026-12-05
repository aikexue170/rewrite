"""维护模式 / 优雅重启状态（进程内，单 worker 部署）。

``draining=True`` 时改写主链路入口返回 503 + ``Retry-After``；
``/health``、``/admin/*``、只读列表接口与静态资源不受影响。

重启流程（``POST /api/admin/restart``）：
置 draining → 等队列清空 → 延迟几秒 → 给自身发 SIGTERM，
由 systemd（``Restart=always``）拉起新进程。
"""
from __future__ import annotations

import time

# 需要被维护模式拦下的「会吃算力」的入口（精确匹配）
_HEAVY_PATHS = frozenset({
    "/api/rewrite",
    "/v1/chat/completions",
    "/rw/v1/chat/completions",
    "/core/v1/chat/completions",
})

_state = {"draining": False, "since": None, "reason": ""}


def is_draining() -> bool:
    """当前是否处于维护模式。"""
    return bool(_state["draining"])


def is_heavy_path(path: str) -> bool:
    """这个路径是否属于需要被维护模式拦下的改写入口。"""
    return path.rstrip("/") in _HEAVY_PATHS


def enter(reason: str = "manual") -> dict:
    """进入维护模式（可重复调用，保留首次时间）。"""
    if not _state["draining"]:
        _state.update(draining=True, since=time.time(),
                      reason=str(reason or "manual"))
    return snapshot()


def exit() -> dict:
    """退出维护模式。"""
    _state.update(draining=False, since=None, reason="")
    return snapshot()


def snapshot() -> dict:
    """只读快照（给状态页 / 接口用）。"""
    data = dict(_state)
    data["seconds"] = (round(time.time() - data["since"], 1)
                       if data.get("since") else 0.0)
    return data


def reset() -> None:
    """测试用：强制回到正常模式。"""
    _state.update(draining=False, since=None, reason="")
