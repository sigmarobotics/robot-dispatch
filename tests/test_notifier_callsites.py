"""哪些事件會推播（Telegram）、推幾次、文案長怎樣，以及每則推播都要落 action_logs。

實作已收進 taskflow.narrator（唯一出口 push()＝推播＋系統紀錄），斷言是既有行為。
"""

import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402


@pytest_asyncio.fixture
async def setup(monkeypatch, tmp_path):
    queue, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),))
    yield queue, robot, sink, db_conn.get_db()
    await queue.stop_watcher()
    await db_conn.disconnect()


async def _dispatch(queue, stops=None):
    return await queue.dispatch(stops=stops or [{"name": "護理站A"}],
                                route_type="location", total_laps=1)


async def _report(queue, run_id, event, stop_index=None, lap=None):
    return await queue.on_route_report({
        "run_id": run_id, "event": event, "stop_index": stop_index, "lap": lap})


@pytest.mark.asyncio
async def test_moving_arrived_do_not_notify(setup):
    q, _, sink, _ = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "lap_started", None, 1)
    await _report(q, run_id, "moving", 0, 1)
    await _report(q, run_id, "arrived", 0, 1)
    await _report(q, run_id, "shake_confirmed", 0, 1)

    assert sink.notices == []


@pytest.mark.asyncio
async def test_timeout_notifies_exactly_once(setup):
    q, _, sink, _ = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "lap_started", None, 1)
    await _report(q, run_id, "arrived", 0, 1)
    await _report(q, run_id, "timeout", 0, 1)

    assert len(sink.notices) == 1
    assert "護理站A" in sink.notices[0]


@pytest.mark.asyncio
async def test_completed_notifies_exactly_once(setup):
    q, _, sink, _ = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "completed", None, 1)

    assert len(sink.notices) == 1


@pytest.mark.asyncio
async def test_failed_notifies_exactly_once(setup):
    q, _, sink, _ = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "failed", None, 1)

    assert len(sink.notices) == 1


@pytest.mark.asyncio
async def test_deploy_failure_notifies(setup):
    q, robot, sink, _ = setup
    robot.default_deploy = {"ok": False, "error": "jupyter unreachable"}

    result = await _dispatch(q)

    assert result["ok"] is False
    assert len(sink.notices) == 1
    assert "部署失敗" in sink.notices[0]


@pytest.mark.asyncio
async def test_notification_labels_adhoc_run_without_uuid(setup):
    """Ad-hoc runs are labelled by their stops, never the run UUID."""
    q, _, sink, _ = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "completed", None, 1)

    msg = sink.notices[0]
    assert run_id not in msg
    assert "自選點位（護理站A）" in msg


@pytest.mark.asyncio
async def test_notification_labels_template_run_by_name(setup):
    q, _, sink, db = setup
    await db.execute(
        "INSERT INTO route_templates (id, name, route_type, stops, created_at) "
        "VALUES ('t1', '晨間補貨', 'location', '[{\"name\": \"L01\"}]', datetime('now'))")
    await db.commit()
    result = await q.dispatch(template_id="t1")

    await _report(q, result["run_id"], "failed", None, 1)

    msg = sink.notices[0]
    assert result["run_id"] not in msg
    assert "路線「晨間補貨」" in msg


@pytest.mark.asyncio
async def test_system_events_persisted_to_action_logs(setup):
    """Anything sent to Telegram must also land in action_logs (trigger='system')."""
    q, _, sink, db = setup
    run_id = (await _dispatch(q))["run_id"]

    await _report(q, run_id, "arrived", 0, 1)
    await _report(q, run_id, "timeout", 0, 1)
    await _report(q, run_id, "completed", None, 1)

    async with db.execute(
        "SELECT action, result_ok, button_id, trigger FROM action_logs ORDER BY id"
    ) as cursor:
        rows = await cursor.fetchall()
    assert [(r[0], r[1]) for r in rows] == [("route_timeout", 1), ("route_completed", 1)]
    assert all(r[2] is None and r[3] == "system" for r in rows)
    # 每筆 TG 訊息都有對應紀錄
    assert len(sink.notices) == len(rows)


@pytest.mark.asyncio
async def test_deploy_failure_persisted(setup):
    q, robot, _, db = setup
    robot.default_deploy = {"ok": False, "error": "jupyter unreachable"}

    await _dispatch(q)

    async with db.execute("SELECT action, result_ok, robot_id FROM action_logs") as cursor:
        assert await cursor.fetchone() == ("deploy_failed", 0, "r1")
