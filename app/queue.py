"""全局 FIFO 队列调度器（P1-D）。

站点同时进行的改写数由配置 `queue.concurrency`（默认 8）限制；超出的请求拿到
`Ticket` 后按先来后到等待，`wait()` 阻塞到被授予槽位或 `queue.wait_timeout_s`
（默认 60s）超时（流水线随后降级透传云端原文，不报 503）。

并发模型
--------
- 状态只在同步方法（`new_ticket` / `release` / `position` / `stats`）里修改，
  且中途不 `await`，因此在 asyncio 单事件循环中天然原子；等待用 `asyncio.Event`
  唤醒，不轮询、不忙等。
- 超时 / 取消不占槽位：`wait()` 超时后把 ticket 移出等待队列；任务取消时同样
  清理，若取消时已拿到槽位则立即 release 归还。
- `get_queue()` 为进程级单例，配置在首次创建时读取（测试可置
  `app.queue._queue = None` 重置）。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from . import config

_DEFAULT_CONCURRENCY = 8
_DEFAULT_WAIT_TIMEOUT_S = 60.0
_DEFAULT_MAX_WAITING = 100


def _config_int(key: str, default: int) -> int:
    """读配置整数；缺失 / 类型不对时回退 default。"""
    try:
        return int(config.get(key, default))
    except (TypeError, ValueError):
        return default


def _config_float(key: str, default: float) -> float:
    """读配置浮点数；缺失 / 类型不对时回退 default。"""
    try:
        return float(config.get(key, default))
    except (TypeError, ValueError):
        return default


@dataclass
class Ticket:
    """一张排队券：`granted=True` 表示已拿到槽位，用完须 `release()`。"""
    granted: bool = False


class RewriteQueue:
    """进程内 FIFO 并发闸门。

    用法：`ticket = queue.new_ticket()`；`if await queue.wait(ticket): ...`；
    结束后 `queue.release(ticket)`（建议 finally）。`new_ticket()` 时若有空槽位
    会立即授予（`ticket.granted` 直接为 True），`wait()` 随即返回 True。
    """

    def __init__(self, concurrency: int | None = None,
                 wait_timeout_s: float | None = None) -> None:
        if concurrency is None:
            concurrency = _config_int("queue.concurrency", _DEFAULT_CONCURRENCY)
        if wait_timeout_s is None:
            wait_timeout_s = _config_float("queue.wait_timeout_s",
                                           _DEFAULT_WAIT_TIMEOUT_S)
        self._concurrency = max(0, int(concurrency))
        self._wait_timeout_s = max(0.0, float(wait_timeout_s))
        self._max_waiting = max(0, _config_int("queue.max_waiting",
                                               _DEFAULT_MAX_WAITING))
        self._active = 0
        # 等待队列：deque 语义用 list 即可（只在队尾 append / 队首 pop(0)）。
        self._waiting: list[Ticket] = []
        # ticket 用 id() 关联唤醒事件：Ticket 是 dataclass（eq=True 不可哈希），
        # 且等待期间 _waiting 持有强引用，id() 不会复用。
        self._waiters: dict[int, asyncio.Event] = {}

    # ---------------------------------------------------------------- 授予派发

    def _dispatch(self) -> None:
        """把空槽位按 FIFO 授予等待队首（同步、原子）。"""
        while self._waiting and self._active < self._concurrency:
            ticket = self._waiting.pop(0)
            self._active += 1
            ticket.granted = True
            event = self._waiters.pop(id(ticket), None)
            if event is not None:
                event.set()

    def _discard(self, ticket: Ticket) -> None:
        """把 ticket 移出等待队列（超时 / 取消用），不改变槽位计数。"""
        for index, waiting_ticket in enumerate(self._waiting):
            if waiting_ticket is ticket:
                del self._waiting[index]
                break
        self._waiters.pop(id(ticket), None)

    # -------------------------------------------------------------------- 接口

    def new_ticket(self) -> Ticket:
        """立即返回一张排队券；真正需要排队且等待队列已满时抛错（管理员熔断）。"""
        if (self._active >= self._concurrency
                and len(self._waiting) >= self._max_waiting):
            raise RuntimeError("队列已满")
        ticket = Ticket()
        self._waiting.append(ticket)
        self._waiters[id(ticket)] = asyncio.Event()
        self._dispatch()
        return ticket

    async def wait(self, ticket: Ticket) -> bool:
        """等待授予或超时。

        返回 True = 已拿到槽位（`ticket.granted` 为 True，须 release）；
        False = 超时 / 该 ticket 已不在等待队列（不占槽位）。
        """
        if ticket.granted:
            return True
        event = self._waiters.get(id(ticket))
        if event is None:                       # 已超时 / 已释放 / 非本队列的券
            return False
        try:
            await asyncio.wait_for(event.wait(), timeout=self._wait_timeout_s)
        except TimeoutError:
            # 边界：超时与授予几乎同时发生，授予优先（槽位已计入 active）。
            if ticket.granted:
                return True
            self._discard(ticket)
            return False
        except asyncio.CancelledError:
            # 取消不占槽位；若恰好已授予则归还槽位。
            if ticket.granted:
                self.release(ticket)
            else:
                self._discard(ticket)
            raise
        return ticket.granted

    def position(self, ticket: Ticket) -> int | None:
        """等待队列名次（1 起）；已授予 / 超时 / 取消 → None。"""
        if ticket.granted:
            return None
        for index, waiting_ticket in enumerate(self._waiting, start=1):
            if waiting_ticket is ticket:
                return index
        return None

    def release(self, ticket: Ticket) -> None:
        """释放槽位并立即授予队首；对未授予的 ticket 调用无副作用（含重复调用）。"""
        if not ticket.granted:
            return
        ticket.granted = False
        if self._active > 0:
            self._active -= 1
        self._dispatch()

    def stats(self) -> dict:
        """当前占用 / 排队数量，供 UI 与排队播报使用。"""
        return {"active": self._active, "waiting": len(self._waiting)}

    def capacity(self) -> int:
        """并发上限（config queue.concurrency）。"""
        return self._concurrency


_queue: RewriteQueue | None = None


def reset_queue() -> None:
    """销毁进程级队列单例（测试 / 运行时重置用）。"""
    global _queue
    _queue = None


def get_queue() -> RewriteQueue:
    """进程级单例队列（首次调用时按配置创建）。"""
    global _queue
    if _queue is None:
        _queue = RewriteQueue()
    return _queue
