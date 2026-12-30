"""離線回報的套用。

回報鏈已收進 taskflow（守衛 → 帳本 → 投影 → 廣播），但這裡的斷言是既有行為：整趟
事件序列的欄位變化、逐圈站點紀錄、終態放行機器人、每則回報都廣播一次。
"""

import json
import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import main  # noqa: E402,F401  （先載 main，routers 才綁得到它的 _state）

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402
from routers.routes import OfflineReport  # noqa: E402


@pytest_asyncio.fixture
async def setup(monkeypatch, tmp_path):
    queue, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),))
    yield queue, sink, db_conn.get_db()
    await queue.stop_watcher()
    await db_conn.disconnect()


async def _report(queue, run_id, event, stop_index=None, lap=None):
    return await queue.on_route_report({
        "run_id": run_id, "event": event, "stop_index": stop_index, "lap": lap})


@pytest.mark.asyncio
async def test_full_event_sequence(setup):
    q, sink, db = setup
    r = await q.dispatch(
        stops=[{"name": "護理站A"}, {"name": "護理站B"}], route_type="shelf",
        shelf_name="S01", default_timeout=60, total_laps=1)
    run_id = r["run_id"]
    assert r["status"] == "offline_running"
    assert q.get_status()["active"].get("r1") == run_id

    seq = [
        ("lap_started", None, 1),
        ("moving", 0, 1),
        ("arrived", 0, 1),
        ("shake_confirmed", 0, 1),
        ("moving", 1, 1),
        ("arrived", 1, 1),
        ("timeout", 1, 1),
        ("lap_completed", None, 1),
        ("completed", None, 1),
    ]
    for event, stop_index, lap in seq:
        assert await _report(q, run_id, event, stop_index, lap) == {"ok": True}

    # current_lap tracked, run completed, last_report_at set
    async with db.execute(
        "SELECT current_lap, status, completed_at, last_report_at "
        "FROM route_runs WHERE id = ?", (run_id,)
    ) as c:
        row = await c.fetchone()
    assert row[0] == 1
    assert row[1] == "completed"
    assert row[2] is not None
    assert row[3] is not None

    # per-lap stop logs: stop 0 confirmed by shake, stop 1 timed out
    async with db.execute(
        "SELECT stop_index, lap, location_name, confirmed_by, timed_out "
        "FROM route_stop_logs WHERE run_id = ? ORDER BY lap, stop_index", (run_id,)
    ) as c:
        logs = await c.fetchall()
    assert len(logs) == 2
    assert logs[0] == (0, 1, "護理站A", "imu_shake", 0)
    assert logs[1][0] == 1 and logs[1][3] is None and logs[1][4] == 1

    # robot released after completion
    assert "r1" not in q.get_status()["active"]

    # every event broadcast a WS route:offline_report
    reports = [e for e in sink.events() if e == "route:offline_report"]
    assert len(reports) == len(seq)


@pytest.mark.asyncio
async def test_multi_lap_stop_logs_are_per_lap(setup):
    q, _, db = setup
    r = await q.dispatch(stops=[{"name": "A"}], route_type="shelf",
                         shelf_name="S01", default_timeout=60, total_laps=2)
    run_id = r["run_id"]

    for lap in (1, 2):
        await _report(q, run_id, "lap_started", None, lap)
        await _report(q, run_id, "arrived", 0, lap)
        await _report(q, run_id, "shake_confirmed", 0, lap)
        await _report(q, run_id, "lap_completed", None, lap)

    async with db.execute(
        "SELECT lap FROM route_stop_logs WHERE run_id = ? ORDER BY lap", (run_id,)
    ) as c:
        assert [row[0] for row in await c.fetchall()] == [1, 2]

    async with db.execute("SELECT current_lap FROM route_runs WHERE id = ?", (run_id,)) as c:
        assert (await c.fetchone())[0] == 2


@pytest.mark.asyncio
async def test_repeated_arrival_does_not_duplicate_the_stop_log(setup):
    """執行器在死區重送 arrived 時不得灌水站點列（confirm 會兩筆一起翻）。"""
    q, _, db = setup
    run_id = (await q.dispatch(stops=[{"name": "A"}], route_type="location"))["run_id"]

    await _report(q, run_id, "arrived", 0, 1)
    await _report(q, run_id, "arrived", 0, 1)

    async with db.execute(
        "SELECT COUNT(*) FROM route_stop_logs WHERE run_id = ?", (run_id,)) as c:
        assert (await c.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_report_run_not_found(setup):
    """查無此 run 的回報安全忽略（前置守衛先擋下，不丟例外）。"""
    q, _, _ = setup
    res = await _report(q, "nope", "moving", 0, 1)
    assert res["ok"] is False


@pytest.mark.asyncio
async def test_report_fields_survive_the_model(setup):
    """error／shelf_at／zone 沒宣告在 model 裡就會被 pydantic 靜默丟掉。"""
    report = OfflineReport(run_id="r", event="failed", error="boom",
                           shelf_at="東廊", zone="西廊").model_dump()
    assert (report["error"], report["shelf_at"], report["zone"]) == \
        ("boom", "東廊", "西廊")
    assert json.dumps(report)          # 端點回傳前要序列化得動
