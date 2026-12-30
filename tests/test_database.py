import os

import aiosqlite
import pytest

import database.connection as db_conn
import database.migrations as migrations_module
from database.migrations import MIGRATIONS, run_migrations

EXPECTED_TABLES = [
    "action_logs",
    "bindings",
    "buttons",
    "robots",
    "route_runs",
    "route_stop_logs",
    "route_templates",
    "settings",
]


@pytest.mark.asyncio
async def test_migrations_create_tables(db):
    async with db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name != '_migrations' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
    ) as cursor:
        tables = [row[0] for row in await cursor.fetchall()]
    assert tables == EXPECTED_TABLES


@pytest.mark.asyncio
async def test_migrations_idempotent(db):
    """Running migrations twice should not fail."""
    await run_migrations(db)
    async with db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ) as cursor:
        tables = [row[0] for row in await cursor.fetchall()]
    assert "route_runs" in tables


@pytest.mark.asyncio
async def test_route_template_type_check(db):
    with pytest.raises(aiosqlite.IntegrityError):
        await db.execute(
            "INSERT INTO route_templates (id, name, route_type, created_at) "
            "VALUES ('t1', 'bad', 'teleport', datetime('now'))"
        )


@pytest.mark.asyncio
async def test_binding_v2_params_schema(db):
    """V2: action is API-validated (no DB CHECK); params JSON holds arguments."""
    await db.execute(
        "INSERT INTO buttons (ieee_addr, paired_at) VALUES ('0xabc', datetime('now'))"
    )
    await db.execute(
        "INSERT INTO bindings (button_id, trigger, action, params) "
        "VALUES (1, 'single', 'return_home', '{\"robot_id\": \"r1\"}')"
    )
    async with db.execute(
        "SELECT action, params, enabled FROM bindings WHERE button_id = 1"
    ) as cursor:
        assert (await cursor.fetchone()) == ("return_home", '{"robot_id": "r1"}', 1)


@pytest.mark.asyncio
async def test_binding_v1_rows_migrated_to_params(tmp_path):
    """Typed V1 rows are folded into params JSON by the V2 migration."""
    import json

    from database.connection import connect, disconnect, get_db
    from database.migrations import MIGRATIONS

    await connect(str(tmp_path / "v1.db"))
    fresh = get_db()
    try:
        # apply ONLY V1, then seed old-style typed rows
        await fresh.execute("CREATE TABLE _migrations (version INTEGER PRIMARY KEY)")
        for statement in MIGRATIONS[0].strip().split(";"):
            if statement.strip():
                await fresh.execute(statement)
        await fresh.execute("INSERT INTO _migrations (version) VALUES (1)")
        await fresh.execute(
            "INSERT INTO buttons (ieee_addr, paired_at) VALUES ('0xabc', datetime('now'))"
        )
        await fresh.execute(
            "INSERT INTO route_templates (id, name, shelf_name, created_at) "
            "VALUES ('t1', '補貨', 'S01', datetime('now'))"
        )
        await fresh.execute(
            "INSERT INTO robots (id, name, ip, created_at) VALUES ('r1', 'K1', '1.2.3.4', datetime('now'))"
        )
        await fresh.execute(
            "INSERT INTO bindings (button_id, trigger, action, template_id) "
            "VALUES (1, 'single', 'dispatch_route', 't1')"
        )
        await fresh.execute(
            "INSERT INTO bindings (button_id, trigger, action, robot_id) "
            "VALUES (1, 'double', 'cancel_active', 'r1')"
        )
        await fresh.execute(
            "INSERT INTO bindings (button_id, trigger, action) "
            "VALUES (1, 'long', 'cancel_active')"
        )
        await fresh.commit()

        await run_migrations(fresh)  # applies V2

        async with fresh.execute(
            "SELECT trigger, action, params FROM bindings ORDER BY id"
        ) as cursor:
            rows = await cursor.fetchall()
        parsed = {t: (a, json.loads(p)) for t, a, p in rows}
        assert parsed["single"] == ("dispatch_route", {"template_id": "t1"})
        assert parsed["double"] == ("cancel_active", {"robot_id": "r1"})
        assert parsed["long"] == ("cancel_active", {})
    finally:
        await disconnect()


@pytest.mark.asyncio
async def test_binding_unique_per_trigger(db):
    await db.execute(
        "INSERT INTO buttons (ieee_addr, paired_at) VALUES ('0xabc', datetime('now'))"
    )
    await db.execute(
        "INSERT INTO bindings (button_id, trigger, action, params) "
        "VALUES (1, 'single', 'dispatch_route', '{}')"
    )
    with pytest.raises(aiosqlite.IntegrityError):
        await db.execute(
            "INSERT INTO bindings (button_id, trigger, action, params) "
            "VALUES (1, 'single', 'dispatch_route', '{}')"
        )


@pytest.mark.asyncio
async def test_route_run_defaults(db):
    await db.execute(
        "INSERT INTO route_runs (id, stops) VALUES ('r1', '[]')"
    )
    async with db.execute(
        "SELECT route_type, total_laps, current_lap, current_stop, status, last_report_at "
        "FROM route_runs WHERE id='r1'"
    ) as cursor:
        row = await cursor.fetchone()
    assert row == ("shelf", 1, 0, -1, "queued", None)


@pytest.mark.asyncio
async def test_stop_log_lap_default(db):
    await db.execute("INSERT INTO route_runs (id, stops) VALUES ('r1', '[]')")
    await db.execute(
        "INSERT INTO route_stop_logs (run_id, stop_index, location_name, arrived_at) "
        "VALUES ('r1', 0, '護理站A', datetime('now'))"
    )
    async with db.execute(
        "SELECT lap FROM route_stop_logs WHERE run_id='r1'"
    ) as cursor:
        row = await cursor.fetchone()
    assert row == (1,)


# ── runner 治理（原子性與升版前備份） ─────────────────────────────────

@pytest.mark.asyncio
async def test_migration_mid_script_failure_is_atomic(tmp_path, monkeypatch):
    """附加一版「中途壞掉」的 SQL：第一句先建表成功，第二句重複建表觸發
    OperationalError。驗證失敗時整版（含已成功執行的第一句）都被 rollback
    丟掉，不留半套殘留，_migrations 也不會記到這版。"""
    db = await aiosqlite.connect(str(tmp_path / "atomic.db"))
    try:
        await run_migrations(db)          # baseline：先跑到現有最後一版
        bad_sql = """
        CREATE TABLE atomic_probe (id INTEGER PRIMARY KEY);
        CREATE TABLE atomic_probe (id INTEGER PRIMARY KEY);
        """
        monkeypatch.setattr(migrations_module, "MIGRATIONS", MIGRATIONS + [bad_sql])

        with pytest.raises(aiosqlite.Error):
            await run_migrations(db)

        async with db.execute("SELECT MAX(version) FROM _migrations") as cursor:
            assert (await cursor.fetchone())[0] == len(MIGRATIONS)   # 沒前進到壞版本
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='atomic_probe'"
        ) as cursor:
            # 第一句雖成功過，rollback 後不留痕跡
            assert await cursor.fetchone() is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_backup_created_before_upgrade(tmp_path, monkeypatch):
    """實體 DB 檔升版前要先備份成 <db>.bak-v<目標版本>，且備份內容是「升版前」
    的狀態（不含新版本才會建的表）。

    走 production 的 connect()（WAL＋synchronous=FULL）而不是裸 aiosqlite：WAL 模式
    下已 commit 的交易可能整批還躺在 <db>-wal，備份前不 checkpoint 的話複製出來的主
    檔會缺掉那些資料。
    """
    db_path = str(tmp_path / "backup.db")
    await db_conn.connect(db_path)
    db = db_conn.get_db()
    try:
        await run_migrations(db)          # baseline：套用到目前最後一版
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('pi_url', 'http://pi:8530')")
        await db.commit()

        target_version = len(MIGRATIONS) + 1
        monkeypatch.setattr(
            migrations_module, "MIGRATIONS",
            MIGRATIONS + ["CREATE TABLE backup_probe (id INTEGER PRIMARY KEY);"])
        await run_migrations(db)          # 真的升版，應觸發升版前備份

        backup_path = f"{db_path}.bak-v{target_version}"
        assert os.path.exists(backup_path) and os.path.getsize(backup_path) > 0
        backup_db = await aiosqlite.connect(backup_path)
        try:
            async with backup_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='backup_probe'"
            ) as cursor:
                # 備份是「升版前」狀態，不該看到新版本才建出來的表
                assert await cursor.fetchone() is None
            async with backup_db.execute(
                "SELECT value FROM settings WHERE key = 'pi_url'"
            ) as cursor:
                # 升版前已 commit 的資料（可能還在 WAL 裡）也要在備份中
                assert await cursor.fetchone() == ("http://pi:8530",)
        finally:
            await backup_db.close()
    finally:
        await db_conn.disconnect()


@pytest.mark.asyncio
async def test_backup_skipped_for_memory_db():
    """:memory: DB 沒有實體檔可備份（PRAGMA database_list 的 file 是空字串），
    升版流程要能正常跳過備份、不報錯。"""
    db = await aiosqlite.connect(":memory:")
    try:
        await run_migrations(db)
        async with db.execute("SELECT MAX(version) FROM _migrations") as cursor:
            assert (await cursor.fetchone())[0] == len(MIGRATIONS)
    finally:
        await db.close()
