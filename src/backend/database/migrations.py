import os
import shutil

import aiosqlite

MIGRATIONS = [
    # V1: Initial schema — offline-first route dispatcher
    """
    CREATE TABLE IF NOT EXISTS robots (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        ip TEXT NOT NULL,
        enabled BOOLEAN DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS buttons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ieee_addr TEXT UNIQUE NOT NULL,
        name TEXT,
        paired_at TEXT NOT NULL,
        battery INTEGER,
        last_seen TEXT
    );
    CREATE TABLE IF NOT EXISTS route_templates (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        route_type TEXT NOT NULL DEFAULT 'shelf'
            CHECK(route_type IN ('shelf', 'location')),
        shelf_name TEXT,
        stops TEXT NOT NULL DEFAULT '[]',
        default_timeout INTEGER NOT NULL DEFAULT 120,
        loop_laps INTEGER NOT NULL DEFAULT 1,
        pinned_robot_id TEXT REFERENCES robots(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bindings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        button_id INTEGER NOT NULL REFERENCES buttons(id) ON DELETE CASCADE,
        trigger TEXT NOT NULL CHECK(trigger IN ('single', 'double', 'long')),
        action TEXT NOT NULL CHECK(action IN ('dispatch_route', 'cancel_active')),
        template_id TEXT REFERENCES route_templates(id) ON DELETE CASCADE,
        robot_id TEXT REFERENCES robots(id) ON DELETE CASCADE,
        enabled BOOLEAN NOT NULL DEFAULT 1,
        created_at TEXT,
        UNIQUE(button_id, trigger)
    );
    CREATE TABLE IF NOT EXISTS route_runs (
        id TEXT PRIMARY KEY,
        template_id TEXT REFERENCES route_templates(id) ON DELETE SET NULL,
        robot_id TEXT REFERENCES robots(id) ON DELETE SET NULL,
        route_type TEXT NOT NULL DEFAULT 'shelf',
        shelf_name TEXT,
        stops TEXT NOT NULL DEFAULT '[]',
        default_timeout INTEGER NOT NULL DEFAULT 120,
        total_laps INTEGER NOT NULL DEFAULT 1,
        current_lap INTEGER NOT NULL DEFAULT 0,
        current_stop INTEGER NOT NULL DEFAULT -1,
        status TEXT NOT NULL DEFAULT 'queued',
        last_report_at TEXT,
        started_at TEXT,
        completed_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_route_runs_status ON route_runs(status);
    CREATE INDEX IF NOT EXISTS idx_route_runs_robot ON route_runs(robot_id);
    CREATE TABLE IF NOT EXISTS route_stop_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES route_runs(id) ON DELETE CASCADE,
        lap INTEGER NOT NULL DEFAULT 1,
        stop_index INTEGER NOT NULL,
        location_name TEXT NOT NULL,
        arrived_at TEXT NOT NULL,
        confirmed_at TEXT,
        confirmed_by TEXT,
        timed_out BOOLEAN NOT NULL DEFAULT 0,
        departed_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_stop_logs_run ON route_stop_logs(run_id);
    CREATE TABLE IF NOT EXISTS action_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        button_id INTEGER,
        trigger TEXT,
        action TEXT,
        template_id TEXT,
        robot_id TEXT,
        result_ok BOOLEAN,
        result_detail TEXT,
        executed_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # V2: bindings action+params JSON — full action set ported from the parent
    # project. The action CHECK moves to the API layer; params holds
    # per-action arguments (template_id/robot_id/shelf/location/shortcut_id/sound).
    """
    CREATE TABLE bindings_v2 (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        button_id INTEGER NOT NULL REFERENCES buttons(id) ON DELETE CASCADE,
        trigger TEXT NOT NULL CHECK(trigger IN ('single', 'double', 'long')),
        action TEXT NOT NULL,
        params TEXT NOT NULL DEFAULT '{}',
        enabled BOOLEAN NOT NULL DEFAULT 1,
        created_at TEXT,
        UNIQUE(button_id, trigger)
    );
    INSERT INTO bindings_v2 (id, button_id, trigger, action, params, enabled, created_at)
        SELECT id, button_id, trigger, action,
            CASE
                WHEN action = 'dispatch_route' AND template_id IS NOT NULL
                    THEN json_object('template_id', template_id)
                WHEN action = 'cancel_active' AND robot_id IS NOT NULL
                    THEN json_object('robot_id', robot_id)
                ELSE '{}'
            END,
            enabled, created_at
        FROM bindings;
    DROP TABLE bindings;
    ALTER TABLE bindings_v2 RENAME TO bindings
    """,
]


async def run_migrations(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS _migrations (version INTEGER PRIMARY KEY)"
    )
    async with db.execute("SELECT COALESCE(MAX(version), 0) FROM _migrations") as cursor:
        current = (await cursor.fetchone())[0]

    pending = MIGRATIONS[current:]
    if not pending:
        return

    # 升版前備份：實體檔且已存在才備份（:memory: 的 PRAGMA database_list.file 是
    # 空字串，天然跳過）。備份失敗就讓例外往上拋，中止整個遷移——不會進到下面套用
    # 版本的迴圈。
    async with db.execute("PRAGMA database_list") as cursor:
        db_file = ""
        async for row in cursor:
            if row[1] == "main":
                db_file = row[2]
                break
    if db_file and os.path.exists(db_file):
        # 先把 WAL 收回主檔：production 連線是 WAL 模式，已 commit 的交易可能整批還
        # 躺在 <db>-wal（開檔只做 recovery、不寫回主檔），只複製主檔的備份會缺掉最後
        # 一次 checkpoint 之後的所有資料——最極端時連 schema 都不完整。
        # cursor 要收掉：PRAGMA 會回一列，讀完關掉之前連線上留著一個開啟的
        # statement，接下來那句 executescript 的 DDL 會撞 SQLITE_LOCKED。
        async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cursor:
            await cursor.fetchall()
        shutil.copy2(db_file, f"{db_file}.bak-v{len(MIGRATIONS)}")

    for i, sql in enumerate(pending, start=current + 1):
        # aiosqlite/sqlite3 的 executescript 對交易「零隱式控制」：腳本裡沒寫 BEGIN
        # 的話，每句 DDL 各自 autocommit——版本中途失敗會留下半套（前面已執行的
        # 敘述照樣進 DB）。改成把 BEGIN 寫進腳本文字本身，讓整版包在同一交易裡；
        # COMMIT 留到下面跟 _migrations 版本號寫入合併執行，兩者要嘛一起進，
        # 失敗就一起靠 rollback 丟掉。
        try:
            await db.executescript("BEGIN;\n" + sql)
            await db.execute("INSERT INTO _migrations (version) VALUES (?)", (i,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
