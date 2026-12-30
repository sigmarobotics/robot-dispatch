"""背景 task 的統一出口（fire-and-forget 不再靜默失敗）。

裸 `asyncio.create_task(...)` 的例外沒有出口：沒人 await 就消失，現場症狀是
「快照沒存／checkpoint 沒跑」而 log 一片乾淨。`spawn` 只多做一件事——done callback
把例外記成 log（帶 name 指出是哪條背景線）。不做 registry、不管 cancel。
"""

import asyncio
import logging

logger = logging.getLogger(__name__)


def spawn(coro, *, name: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    task.add_done_callback(lambda t: _log_exception(t, name))
    return task


def _log_exception(task: asyncio.Task, name: str) -> None:
    if task.cancelled():        # 關機／去抖取消不是錯誤
        return
    exc = task.exception()
    if exc is not None:
        logger.exception("背景任務 %s 失敗：%s", name, exc, exc_info=exc)
