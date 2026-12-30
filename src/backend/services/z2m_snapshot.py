"""z2m 設定快照（斷電韌性）。

現場 Pi 天天被硬斷電，而 zigbee2mqtt 寫 configuration.yaml 用的是非原子的
fs.writeFileSync——斷在寫入中就清零，等於 Zigbee 網路重生（network_key 換了、
裝置清單沒了），現場每顆按鈕都要重配。database.db 雖然已是原子寫，但讀取端遇到
壞行是靜默忽略，壞掉會變成一個沒人察覺的空庫。

對策：裝置清單一變動就把 z2m 的三個檔存成一「代」快照（gen-<epochms>/），
容器下次啟動時由 deploy/z2m-restore.sh 無條件蓋回最新完整代。正常開機蓋回的內容
與現況相同，壞掉的那次開機才救得回來。

存代／輪替／挑代的機制在 `snapshot_store.SnapshotStore`（與 app 快照共用），
這裡只剩 z2m 專屬的觸發：bridge/devices 去抖。

env 未設或路徑不存在（本機 dev 沒掛 z2m 資料夾）→ disabled，所有操作 no-op。
"""

import asyncio

from services.aio_util import spawn
from services.snapshot_store import SnapshotStore

# 快照的檔案（存在者才收）：網路身分＋裝置清單＋協調器備份。
FILES = ("configuration.yaml", "database.db", "coordinator_backup.json")
KEEP = 5            # 保留幾代
DEBOUNCE_S = 5.0    # bridge/devices 常一次來好幾則（配對／改名），等它安靜再存

# configuration.yaml 沒有這兩鍵就不是一份能開機的設定（serial＝dongle 與 network_key
# 所在，mqtt＝broker）。斷電清零、或還原尚未完成時盤上的殘檔都缺它們。
REQUIRED_KEYS = ("serial:", "mqtt:")


class SnapshotService(SnapshotStore):
    label = "z2m 快照"
    files = FILES
    keep = KEEP

    def __init__(self):
        super().__init__()
        self._task: asyncio.Task | None = None
        self._seen_bridge = False
        self._pending = "startup"

    def _collect(self) -> dict[str, bytes]:
        """壞檔不入代。

        斷電把 configuration.yaml 清零之後，app 可能比 z2m 容器的 entrypoint 還原
        更早收到 retained 的 bridge/devices——那一刻盤上是零位元組的殘檔，存下去就
        變成「最新一代」，之後每次開機都被它蓋回，故障就此永久化。
        """
        blobs = super()._collect()
        config = blobs.get("configuration.yaml")
        if config is not None:
            text = config.decode("utf-8", "replace")
            missing = [k for k in REQUIRED_KEYS if k not in text]
            if not config or missing:
                raise ValueError(
                    "z2m 檔案疑似損毀（configuration.yaml "
                    + ("是空的" if not config else f"缺 {'／'.join(missing)}")
                    + "），不入代")
        if "database.db" in blobs and not blobs["database.db"]:
            raise ValueError("z2m 檔案疑似損毀（database.db 是空的），不入代")
        return blobs

    # ── 觸發 ────────────────────────────────────────────────────────────

    def notify_bridge_devices(self) -> None:
        """收到 bridge/devices（裝置清單變動）→ 去抖後存一代。"""
        if not self.enabled:
            return
        if self._task and not self._task.done():
            self._task.cancel()      # 併進同一批，reason 沿用批中第一則訊息的
        else:
            self._pending = "devices_changed" if self._seen_bridge else "startup"
        self._seen_bridge = True
        self._task = spawn(self._debounced(self._pending), name="z2m_snapshot")

    async def _debounced(self, reason: str) -> None:
        try:
            await asyncio.sleep(DEBOUNCE_S)
        except asyncio.CancelledError:
            return
        await asyncio.to_thread(self.take, reason)


snapshot_service = SnapshotService()
