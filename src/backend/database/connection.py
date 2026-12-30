import asyncio
import logging

import aiosqlite

from services.aio_util import spawn

logger = logging.getLogger(__name__)

_db: aiosqlite.Connection | None = None
_db_path: str = "data/app.db"
_checkpoint_task: asyncio.Task | None = None

CHECKPOINT_INTERVAL_S = 300


async def connect(db_path: str | None = None) -> None:
    global _db, _db_path, _checkpoint_task
    if db_path:
        _db_path = db_path
    _db = await aiosqlite.connect(_db_path)
    await _db.execute("PRAGMA journal_mode=WAL")
    # 明寫（別靠函式庫預設）：現場天天硬斷電，已 commit 的交易不能丟。換 base image
    # 或改編譯選項 SQLITE_DEFAULT_SYNCHRONOUS 就會靜默降級成 NORMAL（WAL＋NORMAL
    # 斷電可丟最後幾筆已 commit 交易）。
    await _db.execute("PRAGMA synchronous=FULL")
    await _db.execute("PRAGMA busy_timeout=5000")
    await _db.execute("PRAGMA foreign_keys=ON")
    if _db_path != ":memory:":
        _checkpoint_task = spawn(_checkpoint_loop(), name="db_checkpoint")


async def _checkpoint_loop() -> None:
    """定期把 WAL 收回主檔並清空——沒有 checkpoint 的話 WAL 會一路長，斷電後要
    重放的量無上限。失敗（例如 SQLITE_BUSY）只記錄，下一輪再試。"""
    while True:
        await asyncio.sleep(CHECKPOINT_INTERVAL_S)
        try:
            await _db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as e:
            logger.warning("wal_checkpoint 失敗：%s", e)


def get_db() -> aiosqlite.Connection:
    if _db is None:
        raise RuntimeError("Database not connected. Call connect() first.")
    return _db


async def disconnect() -> None:
    global _db, _checkpoint_task
    if _checkpoint_task:
        _checkpoint_task.cancel()
        _checkpoint_task = None
    if _db:
        await _db.close()
        _db = None
