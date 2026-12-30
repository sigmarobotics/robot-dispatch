"""殘餘事件的唯一守點。

離線回報（`/api/routes/offline/report`）都必須先過這裡，才輪得到 ledger 動 DB。

- **取消後有 15 秒凍結窗**：執行器收到 SIGTERM 依規範不回終態，但 pkill 前送出的
  殘餘事件會遲到。這些事件若被當成新任務的心跳，會 re-seed 一個殭屍 active，害
  watcher 90 秒後誤報 interrupted。故：記住被取消的 run_id ＋ 開凍結窗，兩道守衛都
  丟棄殘餘事件。
- **凍結窗是 per-robot 的**（kiosk 單機是整個佇列一個窗）：取消 K1 那一趟不得凍住
  K2 的回報，否則多機場域一次取消會讓另一台的心跳斷 15 秒。
- **凍結窗走 time.monotonic()**：NTP 校時把牆鐘往前撥也不會提早失效。
"""

import logging
import time

from taskflow import ledger

logger = logging.getLogger(__name__)

CANCEL_FREEZE_SEC = 15.0        # 取消後的遲到事件凍結窗


class Guard:
    """依附在一個 TaskQueue 上——收養要回寫它的 active 帳本。"""

    def __init__(self, queue):
        self._q = queue
        self.cancelled: dict[str, float] = {}      # run_id → 失效時刻（monotonic）
        self.frozen_until: dict[str, float] = {}   # robot_id → 失效時刻（monotonic）

    # ── 取消守衛 ──────────────────────────────────────────────────────────

    def arm(self, run_id: str, robot_id: str) -> None:
        """立守衛：記住被取消的 run_id 並對那台機器人開凍結窗。必須早於 pkill 生效。"""
        deadline = time.monotonic() + CANCEL_FREEZE_SEC
        self.cancelled[run_id] = deadline
        if robot_id:
            self.frozen_until[robot_id] = deadline

    def disarm(self, robot_id: str) -> None:
        """新任務上場＝清掉這台機器人的凍結窗（否則新任務的事件會被誤丟）。

        被取消的 run_id 不清：它的殘餘事件到過期為止都該丟棄，而新任務有自己的 id。
        """
        self.frozen_until.pop(robot_id, None)

    def armed_for(self, run_id: str) -> bool:
        """守衛正是為這趟立的（取消與部署交錯）——此時不得清守衛。"""
        return time.monotonic() < self.cancelled.get(run_id, 0.0)

    def frozen(self, robot_id: str) -> bool:
        """這台機器人還在凍結窗內：殘局沒收完，不判生死。"""
        return time.monotonic() < self.frozen_until.get(robot_id, 0.0)

    # ── 收養 ──────────────────────────────────────────────────────────────

    async def adopt_if_orphan(self, run_id: str | None) -> str | None:
        """事件證明機器人正在跑 run_id、但帳本沒有它 → 收養。

        回 robot_id＝事件應繼續處理；回 None＝殘餘/已取消事件，呼叫端丟棄。
        事件的 run_id 只有部署出去的腳本才知道，收到即證明「真的部署過」：
        - DB offline_running → 帳本弄丟（reload race）→ re-seed active。
        - DB 停在 queued → 部署 commit 前撞 reload，連狀態都沒寫到——補寫
          offline_running 再收養（否則 _dequeue_next 會再部署一次撞 busy 空轉）。
        - DB 終態／查無 → 真殘餘，丟棄。取消守衛優先於一切。
        """
        if not run_id or self.armed_for(run_id):
            return None
        row = await ledger.get_robot_status(run_id)
        if not row:
            return None
        robot_id, status = row
        if self.frozen(robot_id or ""):
            return None
        if status not in ("queued", "offline_running"):
            return None
        if not robot_id:
            # 沒有主人的 run 收養不了（多機下 active 是 robot_id → run_id）——
            # 事件照常處理，只是不進佔用帳本。
            return ""
        if status == "queued":
            await ledger.promote_queued(run_id)
        active = self._q.active_of(robot_id)
        if active == run_id:
            return robot_id
        if active:
            # 帳本已有別趟 active 卻又冒出第二趟在跑？不該發生——記警告，仍處理事件
            # （機器人才是事實），但不搶 active。
            logger.warning("adopt-conflict: event run %s while %s runs %s",
                           run_id, robot_id, active)
        else:
            self._q.seize(robot_id, run_id)
            logger.warning("adopted orphan run %s on %s from robot report",
                           run_id, robot_id)
        return robot_id
