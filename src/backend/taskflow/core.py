"""統一任務佇列的決策核心。

狀態機（route_runs.status）：
    queued → offline_running → completed / failed / cancelled / interrupted

kiosk 只有一台機器人（`_active` 固定一個 key），本專案有 robots 表：`_active` 是
`{robot_id: run_id}`，凍結窗與 stuck 也都 per-robot。派工與離線回報這兩條路徑
在此收成同一個佇列。

本檔只留「決策」；固定管線的另外三段各自成模組：
    guard（丟棄決策）→ ledger（DB）→ events（廣播）→ narrator（推播／系統紀錄）

幾條在現場踩出來的鐵律：
- **機器人才是忙碌與否的權威**：部署前不看自己的帳本，看機器人上有沒有活著的執行器
  （deployer 兩個 pattern 都算）。忙碌＝把 run 塞回佇列頭，絕不 pre-kill 別人的任務。
- **取消後有 15 秒凍結窗**：殘餘事件會 re-seed 殭屍 active，守衛的唯一實作在
  taskflow.guard，且只凍住被取消的那一台。
- **不可達 ≠ 空閒**：pgrep 查不到（WiFi 死區）回 None，一律不動作繼續等。
- **釘機的 run 只等自己那台**：別台空出來也不搶。
"""

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone

from services import deployer, executor_config, robot_ref
from services.aio_util import spawn
from taskflow import events, ledger, narrator, projections
from taskflow.guard import Guard
from utils.logger import get_logger

logger = get_logger("taskflow")

WATCH_INTERVAL_SEC = 15.0       # watcher tick
HEARTBEAT_GRACE_SEC = 90.0      # 心跳斷多久才去問機器人
DEPLOY_CLAIM_MAX_SEC = 180.0    # 佔位寫了卻遲遲沒 mark_running：多久算孤兒
CANCEL_KILL_GRACE_SEC = 10.0    # 取消收尾上限之外再寬限這麼久，還活著＝連 SIGALRM 都殺不掉的殭屍
DEFAULT_GRPC_ADDRESS = "100.94.1.1:26400"

# 取消凍結窗的顯式白名單。這些事件**只做通知投影**（推播／後台推送），永遠不進任務
# 追蹤：不 `ledger.touch` 續心跳、不收養、不改狀態，所以也不必先過守衛。
#
# 凍結窗擋的是「殘餘事件被當成心跳 → re-seed 殭屍 active → watcher 90 秒後誤報
# interrupted」——它擋的是心跳，不是資訊。而取消收尾歸位失敗時貨架被就地放在哪一區，
# 只有這一則事件講得出來（執行器依規範不回終態），被凍結窗吃掉就等於要維運到現場一
# 台台找貨架。
NOTIFY_ONLY_EVENTS = ("shelf_left_behind",)

# 回報位址沒設＝執行器 REPORT_URL 空＝整趟靜默零回報的殭屍 run（新 Pi
# 實證）。kiosk 的 report_base 空即 _fail 是同一道防線。
PI_URL_MISSING = "未設定回報位址：請至設定頁「系統」填入 Pi 在機器人網段的 http://<ip>:8530"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age_seconds(text: str | None) -> float | None:
    """時間字串距今幾秒。None／無法解析回 None（呼叫端一律當「不確定」處理）。"""
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    # DB 裡兩種寫法都可能（ISO 帶時區、舊列的 datetime('now') naive UTC），統一拿掉
    # 時區再比——不統一的話相減會丟 TypeError，watcher 整輪靜默失效。
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return (now - dt).total_seconds()


class TaskQueue:
    """多機器人離線路線佇列。呼叫面沿用 route_dispatcher（dispatch／cancel／
    get_status／set_*），routers 與 ButtonManager 不必改。"""

    WATCH_INTERVAL_SEC = WATCH_INTERVAL_SEC
    HEARTBEAT_GRACE_SEC = HEARTBEAT_GRACE_SEC

    def __init__(self, db, ws_manager, notifier=None, liveness=None,
                 sounds_dir="data/sounds"):
        self._db = db
        self._ws = ws_manager
        self._notifier = notifier
        self._liveness = liveness
        self._sounds_dir = sounds_dir
        self._queue: list[str] = []          # 等待中的 run_id（順序即出發順序）
        self._active: dict[str, str] = {}    # robot_id → run_id
        self._deploying: dict[str, str] = {}  # robot_id → 正在部署中的 run_id
        self._claimed_at: dict[str, float] = {}  # robot_id → 佔位時刻（monotonic）
        self._pinned: dict[str, str] = {}    # run_id → 釘住的 robot_id
        self.stuck: dict[str, str] = {}      # robot_id → 停不掉的執行器
        self.guard = Guard(self)
        self._last_assigned: str | None = None
        self._pi_url = ""
        self._grpc_address = DEFAULT_GRPC_ADDRESS
        self._return_retries = 2
        self._reset_shelf_before_move = False
        self._run_max_duration_s = 0         # 0＝停用（與 kiosk 的刻意差異）
        self._watch_task = None
        self._kill_tasks: set = set()         # 排定中的取消後強停（關機時要收掉）
        self._lock = None
        self._lock_loop = None
        if ws_manager is not None:
            events.bus.configure(broadcast=ws_manager.broadcast)

    def _critical(self) -> asyncio.Lock:
        """佇列狀態（_queue／_active）複合操作的臨界區。

        「哪台空閒 → 撈一筆 → 佔住」中間隔著 await（DB），只靠 if 把關時兩個進入點會
        各撈一筆、各自部署，最後兩個執行器同時上同一台機器人。鎖只圈決策，部署那十幾
        秒的網路 IO 一律在鎖外。

        換 loop 就換一把鎖：asyncio.Lock 會綁定第一次「等鎖」時的 loop，跨 loop 再等
        就炸 "bound to a different event loop"（測試每個 case 一個 loop）。
        """
        loop = asyncio.get_running_loop()
        if self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    # ── Wiring ───────────────────────────────────────────────────────────

    def set_liveness(self, probe) -> None:
        self._liveness = probe

    def set_pi_url(self, url: str) -> None:
        self._pi_url = url or ""

    def set_grpc_address(self, address: str) -> None:
        self._grpc_address = address or DEFAULT_GRPC_ADDRESS

    def set_return_retries(self, retries: int) -> None:
        """Extra attempts the offline script makes for return_shelf / return_home."""
        self._return_retries = max(0, int(retries))

    def set_reset_shelf_before_move(self, enabled: bool) -> None:
        """Whether the offline script resets the shelf pose before the first move."""
        self._reset_shelf_before_move = bool(enabled)

    def set_run_max_duration(self, seconds: int) -> None:
        """一趟 run 的絕對上限（秒）；0＝停用（預設）。"""
        self._run_max_duration_s = max(0, int(seconds))

    # ── 佔用帳本 ──────────────────────────────────────────────────────────

    def active_of(self, robot_id: str) -> str | None:
        return self._active.get(robot_id)

    def robot_of(self, run_id: str) -> str | None:
        for robot_id, active in self._active.items():
            if active == run_id:
                return robot_id
        return None

    def has_pinned_queued(self, robot_id: str) -> bool:
        """佇列裡有 run 釘住這台機器人。釘機只活在記憶體，機器人被刪掉之後那筆
        `_pinned` 指向一個不存在的 id，永遠出不了隊——刪除前據此擋下。"""
        return any(self._pinned.get(run_id) == robot_id for run_id in self._queue)

    def seize(self, robot_id: str, run_id: str) -> None:
        """接手為 active（收養用）：佔住機器人並清掉佇列裡的同一筆。"""
        self._active[robot_id] = run_id
        self._queue = [r for r in self._queue if r != run_id]

    async def _enabled_robot_ids(self) -> list[str]:
        async with self._db.execute(
            "SELECT id FROM robots WHERE enabled = 1 ORDER BY created_at"
        ) as cursor:
            rows = await cursor.fetchall()
        return [r[0] for r in rows]

    def _available(self, robot_ids: list[str]) -> list[str]:
        """現在派得出去的機器人：沒在跑、沒卡住殭屍、liveness 沒明確說離線。"""
        return [rid for rid in robot_ids
                if rid not in self._active and rid not in self.stuck
                and not (self._liveness and self._liveness.is_online(rid) is False)]

    def _reserved(self, robot_ids: list[str]) -> set[str]:
        """已經有人在等的機器人——新派工不得直接佔走（插到等更久的人前面）。

        `_close` 與 `_dequeue_next` 之間有 await 空窗（機器人已放掉但下一個還沒撈出
        來），這時進來的新任務若直接部署就繞過了優先序。等待中的 run 沒釘機＝它接得下
        任何一台，全部視為已被預約；釘機的只預約自己那台。
        """
        reserved = set()
        for run_id in self._queue:
            pinned = self._pinned.get(run_id)
            if not pinned:
                return set(robot_ids)
            reserved.add(pinned)
        return reserved

    async def _pick_robot(self, pinned_robot_id: str | None) -> str | None:
        robot_ids = await self._enabled_robot_ids()
        reserved = self._reserved(robot_ids)
        available = [rid for rid in self._available(robot_ids) if rid not in reserved]
        if pinned_robot_id:
            return pinned_robot_id if pinned_robot_id in available else None
        if self._last_assigned and self._last_assigned in robot_ids:
            idx = robot_ids.index(self._last_assigned)
            order = robot_ids[idx + 1:] + robot_ids[:idx + 1]
        else:
            order = robot_ids
        for rid in order:
            if rid in available:
                return rid
        return None

    # ── 對外派工 ──────────────────────────────────────────────────────────

    async def dispatch(
        self,
        template_id: str | None = None,
        stops: list[dict] | None = None,
        route_type: str | None = None,
        shelf_name: str | None = None,
        default_timeout: int | None = None,
        total_laps: int | None = None,
        pinned_robot_id: str | None = None,
    ) -> dict:
        # 建 run 之前擋掉：run 都不該存在，否則後台留下一筆無從追蹤的 failed。
        if not self._pi_url:
            return {"ok": False, "error": PI_URL_MISSING}

        if template_id:
            row = await ledger.get_template_defaults(template_id)
            if not row:
                return {"ok": False, "error": f"Template '{template_id}' not found"}
            if stops is None:
                stops = json.loads(row[0])
            if route_type is None:
                route_type = row[1]
            if shelf_name is None:
                shelf_name = row[2]
            if default_timeout is None:
                default_timeout = row[3]
            if total_laps is None:          # dispatch-time override of loop_laps
                total_laps = row[4]
            if pinned_robot_id is None:     # dispatch-time override
                pinned_robot_id = row[5]

        if not stops:
            return {"ok": False, "error": "No stops provided"}
        route_type = route_type or "shelf"
        if default_timeout is None:
            default_timeout = 120
        if total_laps is None:
            total_laps = 1

        run_id = str(uuid.uuid4())
        return await self._admit(run_id, pinned_robot_id, template_id, route_type,
                                 shelf_name, stops, default_timeout, total_laps)

    async def _admit(self, run_id, pinned_robot_id, template_id, route_type,
                     shelf_name, stops, default_timeout, total_laps) -> dict:
        """挑機並佔位（臨界區內），沒機器人就入列。

        判斷與佔位在同一個臨界區內做完，部署（十幾秒的網路 IO）在鎖外——否則兩個派工
        入口同時進來會雙雙看到「空閒」而各自部署到同一台。
        """
        async with self._critical():
            if pinned_robot_id:
                self._pinned[run_id] = pinned_robot_id
            robot_id = await self._pick_robot(pinned_robot_id)
            await ledger.create_route_run(run_id, template_id, robot_id, route_type,
                                          shelf_name, stops, default_timeout, total_laps)
            if robot_id:
                self._active[robot_id] = run_id
                self._last_assigned = robot_id
            else:
                self._queue.append(run_id)

        if not robot_id:
            logger.info(f"Route {run_id} queued (no free robot)")
            await events.bus.route_queued(run_id)
            return {"ok": True, "run_id": run_id, "robot_id": None, "status": "queued"}
        return await self._deploy(run_id, robot_id)

    # ── 出隊 ──────────────────────────────────────────────────────────────

    async def _dequeue_next(self, robot_id: str) -> None:
        """放行下一個排隊中、且這台機器人接得下的 run。

        多個進入點（部署失敗、終態回報、取消、watcher tick、殭屍對帳、超限強停）會在
        同一個 event loop 上交錯，所以「空閒？→ 撈一筆 → 佔住」在鎖內，部署放鎖外。
        這台機器人有 stuck（pkill 停不掉的殭屍）時一律停手：派下去只會每輪撞一次 busy。
        """
        while True:
            async with self._critical():
                if robot_id in self.stuck or robot_id in self._active or not self._queue:
                    return
                # 釘別台的 run 跳過、留在原位（它只等自己那台）。
                index = next(
                    (i for i, rid in enumerate(self._queue)
                     if self._pinned.get(rid, robot_id) == robot_id), None)
                if index is None:
                    return
                run_id = self._queue.pop(index)
                if not await ledger.is_queued(run_id):
                    continue                  # 已終態的殘留項目，跳過
                self._active[robot_id] = run_id
                self._last_assigned = robot_id
            result = await self._deploy(run_id, robot_id, from_queue=True)
            if result.get("ok"):
                return                        # 起飛了，或機器人忙著已塞回佇列頭
            # 部署失敗（該 run 已標 failed）→ 換下一個。`_fail` 在這條路徑上不再
            # 自己出隊：那會與這個迴圈互相遞迴，N 筆連續失敗疊 N 層、佇列走兩遍。

    # ── 部署 ──────────────────────────────────────────────────────────────

    async def _release(self, run_id: str, robot_id: str) -> None:
        """放掉這一趟的佔位（只放自己的那一筆）。"""
        async with self._critical():
            if self._active.get(robot_id) == run_id:
                self._active.pop(robot_id, None)
                self._claimed_at.pop(robot_id, None)

    async def _requeue_head(self, run_id: str, robot_id: str) -> dict:
        """沒起飛但不是失敗（忙碌／機器人離線）：放掉佔位並塞回佇列頭，等下一輪。"""
        async with self._critical():
            if self._active.get(robot_id) == run_id:
                self._active.pop(robot_id, None)
            if run_id not in self._queue:
                self._queue.insert(0, run_id)
        await events.bus.route_queued(run_id)
        return {"ok": True, "run_id": run_id, "robot_id": None, "status": "queued"}

    async def _deploy(self, run_id: str, robot_id: str,
                      from_queue: bool = False) -> dict:
        """把一趟 run 送上機器人。

        **前提：呼叫端已在臨界區內佔住機器人**（`_admit`／`_dequeue_next`）——部署要
        數秒，期間進來的派工必須看到「忙碌」而排隊。

        `from_queue`＝來自 `_dequeue_next` 的迴圈：這條路徑上失敗與中止都不自己出隊，
        交給外層迴圈續撈（否則兩邊互相遞迴）。
        """
        # 佔位的年齡（`_reconcile_active` 的部署窗守衛靠它分辨「還在部署」與「協程被
        # 砍留下的孤兒佔位」）。第一個 await 之前就記，watcher 才不會看到沒有年齡的佔位。
        self._claimed_at[robot_id] = time.monotonic()
        row = await ledger.get_dispatch_row(run_id)
        if not row:
            await self._release(run_id, robot_id)
            return {"ok": False, "run_id": run_id, "robot_id": robot_id,
                    "error": f"Run '{run_id}' not found"}
        route_type, shelf_name, stops_json, default_timeout, total_laps = row
        stops = json.loads(stops_json)

        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            return await self._fail(run_id, robot_id, f"Robot '{robot_id}' not found",
                                    dequeue=not from_queue)

        # 排隊期間回報位址被清空也算數：派下去只會得到一個零回報的殭屍執行器。
        if not self._pi_url:
            return await self._fail(run_id, robot_id, PI_URL_MISSING,
                                    dequeue=not from_queue)

        # Known-offline robot (liveness cache): hold instead of burning a deploy
        # timeout into a failed run — the watcher deploys once it comes back.
        if self._liveness and self._liveness.is_online(robot_id) is False:
            logger.info(f"Robot {robot_id} offline (liveness) — run {run_id} held in queue")
            return await self._requeue_head(run_id, robot_id)

        await ledger.assign_robot(run_id, robot_id)
        sounds = await executor_config.resolve_sounds(self._db, stops, self._sounds_dir)
        config = executor_config.build_route(
            run_id=run_id, stops=stops, route_type=route_type,
            shelf_name=shelf_name or "", default_timeout=default_timeout,
            total_laps=total_laps, pi_url=self._pi_url,
            grpc_address=self._grpc_address, sounds=sounds,
            ingest_token=await self._ingest_token(),
            return_retries=self._return_retries,
            reset_shelf_before_move=self._reset_shelf_before_move,
            **await self._run_policy())
        # 部署窗：這段期間進來的取消不得放掉佔位（見 `_cancel_active`）。
        self._deploying[robot_id] = run_id
        try:
            result = await asyncio.to_thread(deployer.deploy, ref, "route", config, sounds)
        except Exception as exc:
            logger.error(f"Deploy {run_id} crashed: {exc}")
            result = {"ok": False, "error": str(exc)}
        finally:
            if self._deploying.get(robot_id) == run_id:
                self._deploying.pop(robot_id, None)

        if result.get("ok"):
            # 狀態守衛（rowcount）在 ledger.mark_running：部署要數秒，期間的取消可能
            # 已把這趟標 cancelled（並立好凍結窗）。無守衛的 UPDATE 會把它復活成
            # offline_running，變成「取消沒有取消」。
            applied = await ledger.mark_running(run_id)
            if not applied or self.guard.armed_for(run_id):
                return await self._abort_cancelled(run_id, robot_id,
                                                   dequeue=not from_queue)
            # 新任務上場＝清掉這台機器人上一次取消留下的凍結窗（否則新任務的事件會被
            # 誤丟）。守衛若正是為這趟立的就不能清——上面已擋掉。
            self.guard.disarm(robot_id)
            await events.bus.route_started(run_id, robot_id)
            logger.info(f"Route {run_id} deployed to {robot_id}")
            return {"ok": True, "run_id": run_id, "robot_id": robot_id,
                    "status": "offline_running"}

        if result.get("busy"):
            # 機器人上還有活著的執行器（我們的帳本沒跟上）——等下一輪，絕不 pre-kill。
            logger.info(f"Robot {robot_id} still busy — run {run_id} held in queue")
            return await self._requeue_head(run_id, robot_id)
        return await self._fail(run_id, robot_id, result.get("error", "Deploy failed"),
                                dequeue=not from_queue)

    async def _abort_cancelled(self, run_id: str, robot_id: str,
                               dequeue: bool = True) -> dict:
        """部署成功了、但這趟在部署期間已被取消：把剛上機的執行器停掉。

        取消當下腳本可能還沒起來（pkill 撲空），不停就會留下一個沒人認領的執行器擋住
        後續派工。不廣播 offline_started（這趟從未真正開始），也不清取消守衛——凍結窗
        正是為這趟立的，殘餘事件還要靠它擋。

        部署窗內的取消把整套收尾都留給這裡（`_cancel_active` 只立守衛與收帳），所以
        佇列也要在這裡才接下去——出隊若提早到取消當下，下一趟會在這一發 pkill 之前
        上機器人，然後被它順手殺掉。
        """
        await self._release(run_id, robot_id)
        await self._signal_cancel(robot_id, run_id)
        logger.warning(f"Run {run_id} cancelled while deploying: executor stopped")
        if dequeue:
            await self._dequeue_next(robot_id)
        return {"ok": False, "run_id": run_id, "robot_id": robot_id, "cancelled": True,
                "error": "任務已在部署期間被取消"}

    async def _fail(self, run_id: str, robot_id: str, error: str,
                    dequeue: bool = True) -> dict:
        await self._release(run_id, robot_id)
        label = await self._label(run_id)
        await self._close(run_id, "failed")
        logger.warning(f"Deploy failed for {run_id} on {robot_id}: {error}")
        await narrator.deploy_failed(self._db, self._notifier, label, robot_id, error)
        if dequeue:
            # 機器人已放掉，後面排隊的不必等到 watcher tick（最壞 15 秒）才出發。
            await self._dequeue_next(robot_id)
        return {"ok": False, "error": error, "run_id": run_id, "robot_id": robot_id}

    async def _close(self, run_id: str, status: str,
                     completed_at: str | None = None) -> None:
        """收束一個 run：DB 只動非終態的列（ledger 守），帳本與佇列一起收。"""
        await ledger.close(run_id, status, completed_at=completed_at)
        robot_id = self.robot_of(run_id)
        if robot_id:
            self._active.pop(robot_id, None)
            self._claimed_at.pop(robot_id, None)
        self._pinned.pop(run_id, None)

    async def _label(self, run_id: str) -> str:
        context = await ledger.route_context(run_id)
        return context[2] if context else f"路線 {run_id[:8]}"

    async def _ingest_token(self) -> str:
        """機器回報 token（settings 表；空＝不下發，維持舊行為）。"""
        async with self._db.execute(
            "SELECT value FROM settings WHERE key = 'ingest_token'"
        ) as cursor:
            row = await cursor.fetchone()
        return (row[0] if row else "") or ""

    async def _run_policy(self) -> dict:
        """收尾政策與 run pack 的派工端欄位（settings 表；沒設就用預設）。

        容器裡讀不到 settings，這幾個只能隨 config.json 下發（見
        `executor_config.build_route`）。`run_pack_verifies` 存的是 JSON 陣列——壞掉
        就當空清單：執行器不猜自己驗了哪些 finding，寧可讓 run pack 的 verifies 是空
        的，也不能塞一個猜出來的 ID 進證據層。
        """
        async with self._db.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('auto_homing_restore', 'cleanup_max_s', 'run_pack_target', "
            "'run_pack_verifies', 'stop_move_retries')"
        ) as cursor:
            values = {k: v for k, v in await cursor.fetchall()}
        raw_verifies = values.get("run_pack_verifies") or ""
        try:
            verifies = json.loads(raw_verifies) if raw_verifies else []
        except (TypeError, ValueError):
            logger.warning(f"run_pack_verifies 不是合法 JSON，當空清單：{raw_verifies!r}")
            verifies = []
        try:
            cleanup = float(values.get("cleanup_max_s") or 0) or 120.0
        except (TypeError, ValueError):
            cleanup = 120.0
        # 到站移動失敗的額外重試次數（用完＝整趟 failed）；壞值／沒設＝1，夾在 0–5
        raw_retries = values.get("stop_move_retries") or ""
        retries = min(max(int(raw_retries), 0), 5) if raw_retries.isdigit() else 1
        return {
            # 站點期望值：沒設＝True（出廠就是開著自動回充）
            "auto_homing_restore": values.get("auto_homing_restore", "true") != "false",
            "cleanup_max_s": cleanup,
            "stop_move_retries": retries,
            "target": values.get("run_pack_target", "") or "",
            "verifies": verifies if isinstance(verifies, list) else [],
        }

    # ── 取消 ──────────────────────────────────────────────────────────────

    async def cancel(self, run_id: str) -> dict:
        if run_id in self._queue:
            self._queue.remove(run_id)
            await self._close(run_id, "cancelled")
            await events.bus.route_cancelled(run_id)
            return {"ok": True, "run_id": run_id, "was": "queued"}
        robot_id = self.robot_of(run_id)
        if robot_id:
            return await self._cancel_active(run_id, robot_id)
        return {"ok": False, "error": "Run not found"}

    async def cancel_active(self, robot_id: str | None = None) -> dict:
        """停掉執行中的任務（沒有 active 也照樣送一次停止指令）。

        帳本沒 active 時機器人上仍可能有前一次開機留下的腳本在跑，「停下來」必須真的
        讓機器人停。`robot_id=None`＝所有 active 逐一取消；一台都沒有時對所有已啟用的
        機器人各送一次——但**只送 route**：同一台機器人上 kiosk 的互動任務不歸這裡
        管（部署路徑刻意不 pre-kill 對方，取消也不該無條件殺）。

        那一輪盲送是 N 台 × 一趟 Jupyter 來回，實體按鈕的 MQTT handler 等不起：背景
        送出後立刻返回，`signalled` 說的是「已排定送給誰」。
        """
        targets = [robot_id] if robot_id else list(self._active)
        results = {}
        for rid in targets:
            run_id = self._active.get(rid)
            if run_id:
                results[run_id] = await self._cancel_active(run_id, rid)
        if results:
            return {"ok": all(r.get("ok") for r in results.values()),
                    "cancelled": list(results)}
        robot_ids = targets or await self._enabled_robot_ids()
        spawn(self._signal_cancel_all(robot_ids), name="taskflow_cancel_fallback")
        return {"ok": True, "cancelled": [], "signalled": list(robot_ids)}

    async def _signal_cancel_all(self, robot_ids: list[str]) -> None:
        for rid in robot_ids:
            await self._signal_cancel(rid)

    async def _cancel_active(self, run_id: str, robot_id: str) -> dict:
        """停掉執行中的這一趟。"""
        # 先立守衛再動手：pkill 之後才會冒出殘餘事件，凍結窗必須早於停止動作生效。
        self.guard.arm(run_id, robot_id)
        if self._deploying.get(robot_id) == run_id:
            # 部署窗內：腳本還沒起來（這一發 pkill 只會撲空），而佔位一放掉、佇列一
            # 出隊，下一趟就會在這一趟的部署返回前上機器人——然後被返回後
            # `_abort_cancelled` 補送的那一發 pkill 殺掉（同名腳本），兩趟的
            # config.json 還會在機器人上互相覆寫。停止與出隊全部交給 `_abort_cancelled`。
            await ledger.close(run_id, "cancelled")
            self._pinned.pop(run_id, None)
            await events.bus.route_cancelled(run_id)
            return {"ok": True, "run_id": run_id, "was": "deploying"}
        self._active.pop(robot_id, None)
        await self._close(run_id, "cancelled")
        await events.bus.route_cancelled(run_id)
        # 只送訊號、不驗死透：收尾（貨架歸位）期間執行器活著是預期的，驗證會誤判成
        # 殭屍。下一趟照常放行，撞到 busy 就塞回佇列頭等 watcher 重試。
        await self._signal_cancel(robot_id, run_id)
        await self._dequeue_next(robot_id)
        return {"ok": True, "run_id": run_id, "was": "running"}

    async def _signal_cancel(self, robot_id: str, run_id: str | None = None) -> None:
        """送一發 SIGTERM，並排定「收尾上限過了這一趟還活著就 SIGKILL」的背景收尾。

        強停綁 run_id（`deployer.kill_run`）：不知道是哪一趟（帳上沒 active 的盲送）就
        不排——沒有 run_id 只能全殺，而那會打到之後上機的下一趟（kiosk HIL
        2026-09-30 T7）；那種殘留交給 `_stop_executor`／`_recheck_stuck` 的路徑。
        """
        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            return
        # 上限只讀一次（SIGKILL 不可逆，等的秒數與 log 宣告的秒數不得是兩個時刻讀到的
        # 兩個值），而且要在 sleep 之前讀——之後只剩機器人端呼叫，不再碰 DB。
        cap = (await self._run_policy())["cleanup_max_s"] + CANCEL_KILL_GRACE_SEC
        result = await asyncio.to_thread(deployer.signal_cancel, ref, "route")
        if not result.get("ok"):
            logger.warning(f"signal_cancel on {robot_id} failed: {result.get('error')}")
        if not run_id:
            return
        task = spawn(self._kill_after_cleanup(robot_id, run_id, cap),
                     name=f"taskflow_kill_after_cleanup_{robot_id}")
        # 它要睡到收尾上限才動手：關機時收掉，否則 uvicorn 退出後還會冒一發 SIGKILL。
        self._kill_tasks.add(task)
        task.add_done_callback(self._kill_tasks.discard)

    async def _kill_after_cleanup(self, robot_id: str, run_id: str, cap: float) -> None:
        """取消收尾的上限過了還活著＝殭屍，SIGKILL 它。

        執行器收到 SIGTERM 後最多 `cleanup_max_s` 秒就該退場（收尾每一步走
        `bounded_command` 帶期限，總上限由它自己的 SIGALRM 保底）。再寬限
        CANCEL_KILL_GRACE_SEC 還在跑的是連 SIGALRM 都收不掉的那一型——HIL 2026-09-25
        兩輪各出現一次（收尾的 blocking return_home 卡死，只有 pkill -9 收得掉），而
        `signal_cancel` 只送一發 SIGTERM、`_stop_executor` 只看帳上還在跑的 run（取消
        已經收帳了，永遠輪不到它），機器人與那台的佇列就這樣一起掛著。
        """
        await asyncio.sleep(cap)
        # 只認「這一趟」：醒來時機器人上跑的可能已是下一趟（也可能正在它自己的取消
        # 收尾裡，帳上 active 已清）——舊版以 any_executor_running＋kill_orphans 全殺，
        # kiosk HIL 2026-09-30 第一趟的計時器就這樣把第二趟 SIGKILL 掉。
        # kill_run 以 argv 的 run_id 精準比對：這趟已退場＝撲空，別趟一律不碰。
        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            return
        killed = await asyncio.to_thread(deployer.kill_run, ref, "route", run_id)
        if not killed.get("ok"):
            # 不可達（死區）→ 交給 watcher；SIGKILL 後仍在 → 記錯
            logger.error(f"{robot_id}: 強停 {run_id} 失敗：{killed.get('error')}")
            return
        if not killed.get("killed"):
            logger.info(f"{robot_id}: 取消計時器 {run_id}：執行器已退場")
            return          # 乾淨退場（常態）
        logger.error(f"{robot_id}: 取消後 {cap:.0f} 秒 {run_id} 執行器仍在，已 SIGKILL")
        # 機器人空了：擋回佇列頭的那一趟不必等下一個 watcher tick
        await self._dequeue_next(robot_id)

    async def _stop_executor(self, run_id: str, robot_id: str) -> None:
        """殭屍強停（`_enforce_max_duration` 專用）：停掉執行器，並認真看待「停不掉」。

        pkill 送不到（WiFi 死區／Jupyter 打嗝）時舊行為只記一句 warning 就往下走：佇列
        放行下一趟 → deployer 探到殭屍回 busy → 每 15 秒重試一次，永遠 busy。現在記下
        卡住的機器人，`_dequeue_next` 對它停手，watcher 每輪重探，殭屍消失就恢復。

        SIGTERM 沒殺掉就升級 SIGKILL（`kill_orphans`）：這一型殭屍要嘛卡在 gRPC／鎖上
        （SIGTERM handler 輪不到執行），要嘛在取消收尾中（之後的 SIGTERM 一律忽略）——
        再送 SIGTERM 對它永遠無效，而帳上這趟早就收束了，沒有收尾可保護（HIL 2026-09-25
        兩個殭屍只能手動 `pkill -9`）。
        """
        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            return
        result = await asyncio.to_thread(deployer.stop, ref, "route")
        if result.get("ok"):
            return
        if not result.get("alive"):
            logger.warning(f"stop {run_id} on {robot_id} failed: {result.get('error')}")
            return
        logger.error(f"Run {run_id}: SIGTERM 殺不掉，升級 SIGKILL")
        killed = await asyncio.to_thread(deployer.kill_orphans, ref)
        if killed.get("ok"):
            # 強停成功＝機器人上什麼都沒了，但 auto-homing／層架位置都是未知（收尾沒跑
            # 完）：不清 stuck，讓現場的人看到告警並自己確認機器人狀態。
            logger.error(f"Run {run_id}: SIGKILL 已清掉執行器（機器人狀態需人工確認）")
        self.stuck[robot_id] = "route"
        logger.error(f"Run {run_id}: {result.get('error')} — {robot_id} 暫停派工")
        await narrator.executor_stuck(self._db, self._notifier, robot_id)

    # ── 回報入口 ──────────────────────────────────────────────────────────

    async def _accept_report(self, run_id: str) -> bool:
        """機器回報的前置守衛：殘餘判定 → 收養 → 心跳。

        回 False＝這筆是殘餘事件（取消凍結窗內／已終態／查無此 run），呼叫端整包丟棄；
        回 True＝可以繼續處理，last_report_at 已蓋章。
        """
        if await self.guard.adopt_if_orphan(run_id) is None:
            return False
        await ledger.touch(run_id)
        return True

    async def on_route_report(self, report: dict) -> dict:
        """離線路線的回報（`/api/routes/offline/report` 轉進來）。

        這裡只做決策：守衛（殘餘／收養／心跳）→ 終態收束（放行機器人、推播）→ 廣播；
        逐事件的欄位投影在 taskflow.projections。未知 run_id 安全忽略（不丟例外）。
        """
        run_id = report.get("run_id") or ""
        event = report.get("event") or ""
        stop_index = report.get("stop_index")
        lap = report.get("lap")

        # 白名單（見 NOTIFY_ONLY_EVENTS）：只做通知投影，不進帳本，故不必過守衛。
        if event in NOTIFY_ONLY_EVENTS:
            return await self._notify_only(run_id, event, stop_index, lap, report)

        # 沒有這道守衛時，取消後的遲到 moving 會把 status 復活回 offline_running。
        if not await self._accept_report(run_id):
            logger.warning(f"offline report for stale/cancelled run {run_id} "
                           f"({event}) ignored")
            return {"ok": False, "error": "stale run"}

        context = await ledger.route_context(run_id)
        if context is None:
            logger.warning(f"offline report for unknown run {run_id} ({event})")
            return {"ok": False, "error": "Run not found"}
        stops, robot_id, label = context
        now = report.get("timestamp") or _now()

        if event in ("completed", "failed"):
            await self._close(run_id, event, completed_at=now)
            await narrator.route_terminal(
                self._db, self._notifier, event, label, robot_id,
                error=report.get("error") or "", shelf_at=report.get("shelf_at") or "")
            await self.on_route_done(robot_id)
        else:
            await projections.route_report(self._db, self._notifier, run_id, event,
                                           stop_index, lap, now, stops, label, robot_id)

        await events.bus.route_report(run_id, event, stop_index, lap, now)
        return {"ok": True}

    async def _notify_only(self, run_id: str, event: str, stop_index, lap,
                           report: dict) -> dict:
        """白名單事件的通知投影：推播＋系統紀錄＋後台推送，帳本零副作用。

        查無此 run 這道守衛得自己擋——白名單事件刻意不過 `_accept_report`（它要穿過
        取消凍結窗），少了這道的話任何 LAN 端都能拿假 run_id 洗 Telegram 與系統紀錄。
        """
        context = await ledger.route_context(run_id)
        if context is None:
            logger.warning(f"notify-only report for unknown run {run_id} ({event})")
            return {"ok": False, "error": "Run not found"}
        label = context[2]
        robot_id = context[1]
        await narrator.shelf_left_behind(self._db, self._notifier, label, robot_id,
                                         report.get("zone") or "")
        await events.bus.route_report(run_id, event, stop_index, lap,
                                      report.get("timestamp") or _now())
        return {"ok": True, "notified": True}

    async def on_route_done(self, robot_id: str | None) -> None:
        """終態放行機器人（狀態已由 `_close` 寫好，這裡只接下一趟）。"""
        if robot_id:
            await self._dequeue_next(robot_id)

    # ── 狀態 / 重建 ───────────────────────────────────────────────────────

    def get_status(self) -> dict:
        return {
            "last_assigned": self._last_assigned,
            "queue_length": len(self._queue),
            "queue": list(self._queue),
            "active": dict(self._active),
            "stuck": dict(self.stuck),
        }

    async def rebuild_from_db(self) -> None:
        """重啟後接手現場：機器人上的執行器活過後端重啟，會繼續回報事件。"""
        self._queue = []
        self._active = {}
        self._pinned = {}

        # 每台機器人最多只可能有一趟真的在跑，取最新一筆接手（依 started_at 排序，
        # 最後一筆最新）；同一台的其餘列無法追蹤，標 interrupted。
        for run_id, robot_id in await ledger.list_runs_by_status("offline_running"):
            if not robot_id:
                await ledger.mark_interrupted(run_id)
                logger.warning(f"offline_running run {run_id} has no robot — interrupted")
                continue
            stale = self._active.get(robot_id)
            if stale:
                await ledger.mark_interrupted(stale)
                logger.warning(f"stale offline_running run {stale} marked interrupted")
            self._active[robot_id] = run_id
        if self._active:
            self._last_assigned = list(self._active)[-1]
        # 接手的那幾趟不預判生死（可能只是在死區）——交給 watcher 對帳。

        interrupted = await ledger.mark_legacy_interrupted()
        if interrupted:
            logger.warning(f"Marked {interrupted} interrupted run(s) after restart")

        for run_id, pinned in await ledger.list_queued_with_pins():
            if pinned:
                self._pinned[run_id] = pinned
            self._queue.append(run_id)

        logger.info(f"Rebuilt queue: {len(self._queue)} queued, "
                    f"{len(self._active)} active")

    # ── Watcher（殭屍對帳＋佇列排空） ──────────────────────────────────────

    def start_watcher(self) -> None:
        self._watch_task = spawn(self._watch_loop(), name="taskflow_watcher")
        logger.info(f"Queue watcher started (every {WATCH_INTERVAL_SEC}s)")

    async def stop_watcher(self) -> None:
        for task in list(self._kill_tasks):
            task.cancel()                    # 排定中的取消後強停：關機就不必再動手
        self._kill_tasks.clear()
        if self._watch_task:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            self._watch_task = None

    async def _watch_loop(self) -> None:
        while True:
            await asyncio.sleep(WATCH_INTERVAL_SEC)
            try:
                await self.tick()
            except Exception as exc:
                logger.warning(f"Queue watcher tick failed: {exc}")

    async def tick(self) -> None:
        for robot_id in list(self.stuck):
            await self._recheck_stuck(robot_id)
        # 對帳一台含 Jupyter 來回（1–3 秒），彼此互不相干；序列相加會把整輪 tick
        # 拖成 N 倍長。例外只記 log，不得中斷其餘機器人的對帳與後面的出隊。
        robots = list(self._active)
        if robots:
            outcomes = await asyncio.gather(
                *(self._reconcile_active(rid) for rid in robots),
                return_exceptions=True)
            for rid, outcome in zip(robots, outcomes):
                if isinstance(outcome, Exception):
                    logger.warning(f"Reconcile {rid} failed: {outcome}")
        for robot_id in await self._enabled_robot_ids():
            if not self._queue:
                break
            if robot_id in self._active or robot_id in self.stuck:
                continue
            await self._dequeue_next(robot_id)

    async def _recheck_stuck(self, robot_id: str) -> None:
        """被停不掉的殭屍執行器凍住的機器人每輪重探：確定沒行程了就解凍。"""
        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            self.stuck.pop(robot_id, None)          # 機器人已被刪除
            return
        alive = await asyncio.to_thread(deployer.any_executor_running, ref)
        if alive is False:                          # None＝不可達，維持凍結
            logger.warning(f"stuck executor on {robot_id} is gone, dispatch resumed")
            self.stuck.pop(robot_id, None)

    async def _reconcile_active(self, robot_id: str) -> None:
        """心跳斷了才去問機器人：行程明確不在＝中斷；不可達（死區）＝不動作。

        run_id 一律現讀、不吃 tick 的快照：對帳中間隔著好幾個 await（DB、Jupyter），
        這台機器人可能已經換人接手（終態回報 → 出隊），拿舊快照往下走會刪掉新那趟的
        佔位、甚至對一趟已完成的 run 發假中斷告警。
        """
        run_id = self._active.get(robot_id)
        if not run_id or self.guard.frozen(robot_id):
            return
        row = await ledger.get_heartbeat(run_id)
        if row and row[0] == "queued":
            # 部署窗：佔位已寫、`mark_running` 還沒（deploy 一趟十幾秒，watcher 每 15
            # 秒一輪，必然撞上）。這時放掉佔位，同一個 tick 的出隊迴圈會把下一筆派上
            # 同一台機器人——兩支執行器同時下移動指令。
            claimed = self._claimed_at.get(robot_id)
            if claimed is not None and time.monotonic() - claimed < DEPLOY_CLAIM_MAX_SEC:
                return
            # 久到不可能還在部署＝`_deploy` 的協程在 to_thread 期間被砍（關機／取消），
            # 佔位成了孤兒。不放掉的話這台每輪都在這裡 return，永遠不再派工也毫無跡象。
            logger.warning(f"stale deploy claim on {robot_id} (run {run_id}) — released")
            async with self._critical():
                if self._active.get(robot_id) == run_id:
                    self._active.pop(robot_id, None)
                self._claimed_at.pop(robot_id, None)
            await self._dequeue_next(robot_id)
            return
        if not row or row[0] != "offline_running":
            if self._active.get(robot_id) == run_id:
                self._active.pop(robot_id, None)    # 已被別處收束
            return
        age = _age_seconds(row[1])
        if age is not None and age < HEARTBEAT_GRACE_SEC:
            return                                  # 剛回報過，殘局還沒到判生死的時候

        ref = await robot_ref.resolve(self._db, robot_id, self._grpc_address)
        if ref is None:
            return
        alive = await asyncio.to_thread(deployer.any_executor_running, ref)
        if self._active.get(robot_id) != run_id:
            return                                  # 探測期間已換人接手，別動新佔位
        if alive:
            # 行程還在＝還在跑，唯一的例外是絕對上限。
            await self._enforce_max_duration(run_id, robot_id, row[2], row[3])
            return
        if alive is None:
            return                                  # 不可達（死區），不得當成空閒

        label = await self._label(run_id)
        await ledger.mark_interrupted(run_id)
        if self._active.get(robot_id) == run_id:
            self._active.pop(robot_id, None)
        self._pinned.pop(run_id, None)
        logger.warning(f"Zombie run {run_id} on {robot_id}: executor gone, "
                       "no terminal report — marking interrupted")
        await events.bus.route_cancelled(run_id)
        await narrator.route_interrupted(self._db, self._notifier, label, robot_id)
        await self._dequeue_next(robot_id)

    async def _enforce_max_duration(self, run_id: str, robot_id: str,
                                    started_at: str | None, total_laps) -> None:
        """run 的絕對上限（settings `run_max_duration_s`；預設 0＝停用）。

        「行程還在」以前等於無條件健康，但有一型卡死正是行程活著卻什麼都不做（腳本邏輯
        跑完、process 因 gRPC 執行緒掛住而不退出）：pgrep 恆真、心跳永遠不再更新、佇列
        永遠等不到放行。心跳已經斷了（呼叫端保證）又跑掉整個上限就是這一型。

        無限圈（total_laps == 0）一律跳過——那種路線本來就會跑一整天，時間到就強停等於
        誤殺（與 kiosk 的刻意差異，kiosk 預設 1800 秒且沒有無限圈）。
        """
        limit = self._run_max_duration_s
        if not limit or not total_laps:
            return
        age = _age_seconds(started_at)
        if age is None or age < limit:
            return
        label = await self._label(run_id)
        logger.error(f"Run {run_id} on {robot_id} exceeded max duration {limit}s "
                     f"({age:.0f}s, heartbeat stale): stopping executor")
        await self._close(run_id, "failed")
        # 強停也是「這趟不再進行中」：沒有這一發，前端的執行中卡片會一直掛著
        # （殭屍中斷／取消／終態三條路徑都有廣播，只有這裡漏了）。
        await events.bus.route_cancelled(run_id)
        await self._stop_executor(run_id, robot_id)
        await narrator.run_timeout(self._db, self._notifier, label, robot_id, limit)
        await self._dequeue_next(robot_id)
