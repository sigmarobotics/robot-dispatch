"""統一任務佇列：派工與離線回報收成同一條管線。

模組邊界＝固定管線 guard → ledger → events → narrator：

| 模組          | 職責                                                          |
|---------------|---------------------------------------------------------------|
| `core`        | 決策：挑機／入列／出隊／取消語意／部署入口／重建／watcher tick |
| `ledger`      | route_runs／route_stop_logs 的唯一 DB 寫入（含 rowcount 守衛） |
| `projections` | 離線回報 → 欄位變更的投影（非終態；終態是決策，留在 core）     |
| `guard`       | 凍結窗／cancelled／收養 adopt_if_orphan——殘餘事件的唯一守點    |
| `events`      | `route:*` 廣播的統一出口（事件名是前端契約）                   |
| `narrator`    | 事件 → Telegram 推播＋action_logs 系統紀錄的唯一實作           |

kiosk 的同名套件是單機版；本專案多機器人化：`_active` 是 {robot_id: run_id}，
凍結窗與 stuck 也都 per-robot。兩邊的修正會互相同步。
"""

from taskflow import core, events, guard, ledger, narrator, projections
from taskflow.core import (
    HEARTBEAT_GRACE_SEC,
    NOTIFY_ONLY_EVENTS,
    WATCH_INTERVAL_SEC,
    TaskQueue,
)
from taskflow.guard import CANCEL_FREEZE_SEC

__all__ = [
    "core", "events", "guard", "ledger", "narrator", "projections",
    "TaskQueue", "NOTIFY_ONLY_EVENTS",
    "WATCH_INTERVAL_SEC", "HEARTBEAT_GRACE_SEC", "CANCEL_FREEZE_SEC",
]
