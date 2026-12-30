"""app 資料的世代快照（斷電韌性）。

保護的是 `data/app.db`——機器人清單、路線範本、按鈕綁定、系統設定全在裡面
（本專案的設定權威是 DB 的 settings 表，沒有 settings.json）。寫入端已是原子的
（SQLite WAL＋synchronous=FULL），快照解的是另一半：檔案「寫壞了／被誤刪／SD 卡
壞掉」時手上還有東西可以拿回來。機制與 z2m 快照同一份
（`snapshot_store.SnapshotStore`）：一代一目錄、內容未變不存代、留最新 5 代。

app.db 是熱檔（執行中的連線隨時在寫 WAL），直接 copy 會拿到撕裂的副本，所以走
`VACUUM INTO` 產出一致的整檔副本再入代。

還原刻意不自動化：把舊的任務／綁定蓋回去比壞掉更糟，要救就由人走
`GET /api/snapshot/download` 取 tar 到裝置外處理。

env `APP_SNAPSHOT_DIR` 未設（本機 dev／測試）→ disabled，所有操作 no-op。
"""

import asyncio
import logging
import sqlite3
import threading
from pathlib import Path

from services.aio_util import spawn
from services.snapshot_store import SnapshotStore

logger = logging.getLogger(__name__)

DB_NAME = "app.db"
FILES = (DB_NAME,)
KEEP = 5
DEBOUNCE_S = 5.0          # 後台一頁多欄連續存檔壓成一代
PERIODIC_S = 24 * 3600    # 定期一代：抓不經寫入端點的變動（run 帳、人工改檔）


class AppSnapshotService(SnapshotStore):
    label = "app 快照"
    files = FILES
    keep = KEEP

    def __init__(self):
        super().__init__()
        self._task: asyncio.Task | None = None
        self._periodic: asyncio.Task | None = None
        self._lock = threading.Lock()

    def configure(self, src_dir: str = "", snap_dir: str = "",
                  db_name: str = "") -> None:
        # 檔名跟著 DB_PATH 走：現場把 DB 改名（或多站共用一個 image）時寫死 app.db
        # 會變成永遠「沒有可快照的檔案」，UI 一路紅著卻一代都沒有。
        self.files = (db_name or DB_NAME,)
        # data/ 可能還沒被任何人建（首次啟動）——不能因此停用整個快照。
        if src_dir and snap_dir:
            try:
                Path(src_dir).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                logger.warning("%s：資料目錄建立失敗：%s", self.label, e)
        super().configure(src_dir, snap_dir)

    def take(self, reason: str) -> dict | None:
        """存一代（同一時間只有一條）。

        去抖那條與手動／定期 take 都走 `asyncio.to_thread`，可能真的同時進來：
        `VACUUM INTO` 的暫存檔若共用一條路徑，兩邊會互刪 inode，存進代裡的是截斷的
        DB（或整批失敗）。暫存檔名帶執行緒 id 只解一半——代與代的比對也要照順序來。
        """
        with self._lock:
            return super().take(reason)

    def _collect(self) -> dict[str, bytes]:
        name = self.files[0]
        db = self._src_dir / name
        return {name: self._db_bytes(db)} if db.is_file() else {}

    def _db_bytes(self, db: Path) -> bytes:
        """熱 DB 的一致副本：VACUUM INTO 走 SQLite 自己的鎖，不會拿到撕裂的檔。"""
        tmp = self._snap_dir / f"{self.files[0]}.vacuum-{threading.get_ident()}"
        tmp.unlink(missing_ok=True)
        con = sqlite3.connect(str(db))
        try:
            con.execute("VACUUM INTO ?", (str(tmp),))
        finally:
            con.close()
        try:
            return tmp.read_bytes()
        finally:
            tmp.unlink(missing_ok=True)

    # ── 觸發 ────────────────────────────────────────────────────────────

    def notify_changed(self) -> None:
        """寫入端點成功之後：去抖存一代（同一批寫入只存一次）。"""
        if not self.enabled:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return               # 非 async 情境（腳本／測試）：跳過，交給定期那條
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = spawn(self._debounced("data_changed"), name="app_snapshot")

    async def _debounced(self, reason: str) -> None:
        try:
            await asyncio.sleep(DEBOUNCE_S)
        except asyncio.CancelledError:
            return
        await asyncio.to_thread(self.take, reason)

    def start_periodic(self) -> None:
        """每 24h 一代（內容沒變就不會真的存）。lifespan 呼叫一次。"""
        if not self.enabled or (self._periodic and not self._periodic.done()):
            return
        self._periodic = spawn(self._periodic_loop(), name="app_snapshot_periodic")

    async def _periodic_loop(self) -> None:
        while True:
            await asyncio.sleep(PERIODIC_S)
            await asyncio.to_thread(self.take, "periodic")


app_snapshot = AppSnapshotService()
