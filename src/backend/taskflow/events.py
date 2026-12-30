"""路線生命週期廣播的統一出口。

決策層（core）不再各自持有 broadcast 參照：`route:*` 四個事件都從這裡發。事件名是
前端契約的一部分（`js/app.js` 依名字更新畫面），移植時逐字沿用：

    route:queued {run_id}
    route:offline_started {run_id, robot_id}
    route:cancelled {run_id}                ← 取消與中斷共用
    route:offline_report {run_id, event, stop_index, lap, timestamp}

出口由 `TaskQueue` 建構時注入（`bus.configure(broadcast=ws_manager.broadcast)`），
未接時全部靜默略過。
"""

import asyncio
import logging

logger = logging.getLogger(__name__)


async def call_safely(fn, *args):
    """呼叫注入的出口（sync/async 皆可）；失敗只記錄，不讓事件處理整包失敗。"""
    if fn is None:
        return
    try:
        result = fn(*args)
        if asyncio.iscoroutine(result):
            await result
    except Exception as e:
        logger.warning("taskflow callback failed: %s", e)


class EventBus:
    def __init__(self):
        self._broadcast = None

    def configure(self, broadcast=None):
        self._broadcast = broadcast

    async def route_queued(self, run_id: str) -> None:
        await call_safely(self._broadcast, "route:queued", {"run_id": run_id})

    async def route_started(self, run_id: str, robot_id: str) -> None:
        await call_safely(self._broadcast, "route:offline_started",
                          {"run_id": run_id, "robot_id": robot_id})

    async def route_cancelled(self, run_id: str) -> None:
        """取消與殭屍中斷共用同一個事件（前端只需要「這趟不再進行中」）。"""
        await call_safely(self._broadcast, "route:cancelled", {"run_id": run_id})

    async def route_report(self, run_id: str, event: str, stop_index, lap,
                           timestamp: str) -> None:
        await call_safely(self._broadcast, "route:offline_report", {
            "run_id": run_id,
            "event": event,
            "stop_index": stop_index,
            "lap": lap,
            "timestamp": timestamp,
        })


bus = EventBus()
