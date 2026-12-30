"""世代快照的共用機制（斷電韌性）。

原本只服務 z2m（`zigbee/snapshot.py`），後來抽成可參數化的類：一組來源檔 →
一代 `gen-<epochms>/`，每檔 fsync、meta.json 落地後才 rename 成正式代，內容與最新
一代相同就不存，超過 `keep` 代輪替。

代的完整性靠 rename 的原子性：先寫 `gen-*.tmp/`，meta.json 落地後才 rename——
所以「目錄裡有 meta.json」＝這一代寫完了，還原端（deploy/z2m-restore.sh、
settings 壞檔回退）據此挑選。

未 configure 或路徑不存在（本機 dev）→ disabled，所有操作 no-op。
"""

import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class SnapshotStore:
    """子類只需宣告 label／files（或改寫 `_collect`）。"""

    label = "快照"
    files: tuple[str, ...] = ()
    keep = 5

    def __init__(self):
        self._src_dir: Path | None = None
        self._snap_dir: Path | None = None
        self._last: dict | None = None
        self._last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._src_dir is not None

    def configure(self, src_dir: str = "", snap_dir: str = "") -> None:
        """注入路徑；任一項缺失就停用（本機 dev 不炸）。"""
        self._src_dir = self._snap_dir = None
        if not src_dir or not snap_dir or not Path(src_dir).is_dir():
            logger.info("%s未啟用（來源=%r）", self.label, src_dir)
            return
        try:
            Path(snap_dir).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("%s目錄建立失敗：%s", self.label, e)
            return
        self._src_dir, self._snap_dir = Path(src_dir), Path(snap_dir)
        logger.info("%s已啟用：%s → %s", self.label, src_dir, snap_dir)

    # ── 存一代 ──────────────────────────────────────────────────────────

    def take(self, reason: str) -> dict | None:
        """存一代快照；內容與最新一代相同則不存。失敗只記錄不拋（快照不能擋主線）。"""
        if not self.enabled:
            return None
        try:
            return self._take(reason)
        except Exception as e:
            self._last_error = f"{reason}：{e}"
            logger.warning("%s失敗（%s）：%s", self.label, reason, e)
            return None

    def _collect(self) -> dict[str, bytes]:
        """要入代的內容（檔名 → bytes）。子類可改寫（熱檔需先做一致副本）。"""
        return {n: (self._src_dir / n).read_bytes()
                for n in self.files if (self._src_dir / n).is_file()}

    def _take(self, reason: str) -> dict | None:
        blobs = self._collect()
        if not blobs:
            raise FileNotFoundError(f"{self._src_dir} 沒有可快照的檔案")
        hashes = {n: hashlib.sha256(b).hexdigest() for n, b in blobs.items()}

        latest = self._latest()
        if latest and latest[1].get("hashes") == hashes:
            self._last_error = None
            return None

        # 同一毫秒內連存兩次會撞名，而 rename 到既有目錄是會失敗的——往後挪到空位
        # （名稱的字典序＝時間序，這條性質要保住：挑最新一代、輪替都靠它）。
        ts_ms = int(time.time() * 1000)
        while (self._snap_dir / f"gen-{ts_ms}").exists():
            ts_ms += 1
        gen = f"gen-{ts_ms}"
        tmp = self._snap_dir / f"{gen}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for name, blob in blobs.items():
            _write(tmp / name, blob)
        meta = {"ts": int(time.time()), "reason": reason, "hashes": hashes}
        _write(tmp / "meta.json",
               json.dumps(meta, ensure_ascii=False).encode())
        _fsync_dir(tmp)
        os.rename(tmp, self._snap_dir / gen)
        _fsync_dir(self._snap_dir)

        self._rotate()
        self._last_error = None
        self._last = {"ts": meta["ts"], "reason": reason, "gen": gen}
        logger.info("%s %s（%s，%d 檔）", self.label, gen, reason, len(blobs))
        return self._last

    def _rotate(self) -> None:
        for tmp in self._snap_dir.glob("*.tmp"):
            shutil.rmtree(tmp, ignore_errors=True)
        for old in self._gens()[:-self.keep]:
            shutil.rmtree(old, ignore_errors=True)

    def _gens(self) -> list[Path]:
        """完成的代，由舊到新。gen-<epochms> 的字典序＝時間序。"""
        return sorted((p for p in self._snap_dir.glob("gen-*")
                       if p.is_dir() and not p.name.endswith(".tmp")
                       and (p / "meta.json").is_file()),
                      key=lambda p: p.name)

    def _latest(self) -> tuple[Path, dict] | None:
        for path in reversed(self._gens()):
            try:
                return path, json.loads((path / "meta.json").read_text())
            except (OSError, json.JSONDecodeError):
                continue
        return None

    # ── 取用 ────────────────────────────────────────────────────────────

    def latest_dir(self) -> Path | None:
        """最新完整代的目錄（下載／還原用）。"""
        if not self.enabled:
            return None
        latest = self._latest()
        return latest[0] if latest else None

    def latest_file(self, name: str) -> bytes | None:
        """最新完整代裡的某一檔；讀不到回 None（呼叫端自行驗內容）。"""
        gen = self.latest_dir()
        if gen is None:
            return None
        try:
            return (gen / name).read_bytes()
        except OSError:
            return None

    # ── 狀態 ────────────────────────────────────────────────────────────

    def status(self) -> dict:
        """ts 一律 epoch 秒，時區換算交給前端。"""
        if not self.enabled:
            return {"enabled": False, "last_snapshot": None, "generations": 0,
                    "last_error": self._last_error, "last_restore": None}
        last = self._last
        if last is None:
            latest = self._latest()
            if latest:
                last = {"ts": latest[1].get("ts"),
                        "reason": latest[1].get("reason"), "gen": latest[0].name}
        return {"enabled": True, "last_snapshot": last,
                "generations": len(self._gens()),
                "last_error": self._last_error,
                "last_restore": self._last_restore()}

    def _last_restore(self) -> dict | None:
        """還原端每次啟動 append 一行 restore-log.jsonl；取最後一行（沒有則 None）。"""
        try:
            lines = [ln for ln in
                     (self._src_dir / "restore-log.jsonl").read_text().splitlines()
                     if ln.strip()]
            return json.loads(lines[-1]) if lines else None
        except (OSError, ValueError):
            return None


def _write(path: Path, blob: bytes) -> None:
    with open(path, "wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
