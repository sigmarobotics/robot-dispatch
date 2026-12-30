"""派工行為的迴歸網。

實作已換成 taskflow 的統一佇列（多機器人、per-robot 凍結窗），但這裡的每一條斷言都
是既有行為：輪派、釘機、模板預設值、全忙入列、取消、重建、真忙碌探測、殭屍對帳、
liveness 保留。佇列自身的新語意（守衛／收養／stuck／上限）在 test_task_queue.py。
"""

import json
import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402
from helpers.queue_harness import status  # noqa: E402


@pytest_asyncio.fixture
async def two(monkeypatch, tmp_path):
    queue, robot, sink = await queue_harness.setup(monkeypatch, tmp_path)
    yield queue, robot, sink
    await queue.stop_watcher()
    await db_conn.disconnect()


@pytest_asyncio.fixture
async def single(monkeypatch, tmp_path):
    queue, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),))
    yield queue, robot, sink
    await queue.stop_watcher()
    await db_conn.disconnect()


@pytest_asyncio.fixture
async def none(monkeypatch, tmp_path):
    queue, robot, sink = await queue_harness.setup(monkeypatch, tmp_path, robots=())
    yield queue, robot, sink
    await queue.stop_watcher()
    await db_conn.disconnect()


@pytest.mark.asyncio
async def test_dispatch_builds_config_and_deploys(two):
    q, robot, sink = two
    result = await q.dispatch(
        stops=[{"name": "A"}, {"name": "B"}], route_type="shelf",
        shelf_name="S01", default_timeout=60, total_laps=1)

    assert result["ok"] is True
    assert result["status"] == "offline_running"
    assert result["robot_id"] == "r1"

    assert len(robot.deployed) == 1
    ip, config = robot.deployed[0]
    assert ip == "1.2.3.4"
    assert config["route_type"] == "shelf"
    assert config["shelf_name"] == "S01"
    assert config["total_laps"] == 1
    assert config["grpc_candidates"][0] == "100.94.1.1:26400"
    assert config["report_url"].startswith("http://localhost:8530")

    assert "route:offline_started" in sink.events()

    async with db_conn.get_db().execute(
        "SELECT status, total_laps FROM route_runs WHERE id = ?", (result["run_id"],)
    ) as c:
        row = await c.fetchone()
    assert row == ("offline_running", 1)


@pytest.mark.asyncio
async def test_dispatch_passes_offline_settings_to_the_executor(two):
    """Operator-tuned retry limit and shelf-reset flag must reach the script."""
    q, robot, _ = two
    q.set_return_retries(4)
    q.set_reset_shelf_before_move(True)

    await q.dispatch(stops=[{"name": "A"}], route_type="shelf", shelf_name="S01",
                     default_timeout=60, total_laps=1)

    config = robot.deployed[0][1]
    assert config["return_retries"] == 4
    assert config["reset_shelf_before_move"] is True


@pytest.mark.asyncio
async def test_dispatch_offline_settings_defaults(two):
    q, robot, _ = two
    await q.dispatch(stops=[{"name": "A"}], route_type="shelf", shelf_name="S01",
                     default_timeout=60, total_laps=1)

    config = robot.deployed[0][1]
    assert config["return_retries"] == 2
    assert config["reset_shelf_before_move"] is False


@pytest.mark.asyncio
async def test_set_return_retries_clamps_negative(two):
    q, robot, _ = two
    q.set_return_retries(-3)
    await q.dispatch(stops=[{"name": "A"}], route_type="shelf", shelf_name="S01",
                     default_timeout=60, total_laps=1)
    assert robot.deployed[0][1]["return_retries"] == 0


@pytest.mark.asyncio
async def test_no_robots_queues(none):
    q, robot, sink = none
    result = await q.dispatch(stops=[{"name": "A"}], route_type="location")
    assert result["status"] == "queued"
    assert result["robot_id"] is None
    assert "route:queued" in sink.events()
    assert robot.deployed == []


@pytest.mark.asyncio
async def test_round_robin(two):
    q, _, _ = two
    r1 = await q.dispatch(stops=[{"name": "A"}], route_type="location")
    assert r1["robot_id"] == "r1"
    await q.on_route_report({"run_id": r1["run_id"], "event": "completed"})
    r2 = await q.dispatch(stops=[{"name": "B"}], route_type="location")
    assert r2["robot_id"] == "r2"


@pytest.mark.asyncio
async def test_pinned_robot(two):
    q, _, _ = two
    r = await q.dispatch(stops=[{"name": "A"}], route_type="location",
                         pinned_robot_id="r2")
    assert r["robot_id"] == "r2"


@pytest.mark.asyncio
async def test_queues_when_busy(two):
    q, _, _ = two
    await q.dispatch(stops=[{"name": "A"}], route_type="location")
    await q.dispatch(stops=[{"name": "B"}], route_type="location")
    r3 = await q.dispatch(stops=[{"name": "C"}], route_type="location")
    assert r3["status"] == "queued"
    assert r3["robot_id"] is None


@pytest.mark.asyncio
async def test_terminal_report_dequeues_and_deploys(two):
    q, robot, _ = two
    await q.dispatch(stops=[{"name": "A"}], route_type="location")
    await q.dispatch(stops=[{"name": "B"}], route_type="location")
    r3 = await q.dispatch(stops=[{"name": "C"}], route_type="location")
    assert r3["status"] == "queued"
    deploys_before = len(robot.deployed)

    await q.on_route_report({"run_id": q.get_status()["active"]["r1"],
                             "event": "completed"})

    assert len(robot.deployed) == deploys_before + 1
    async with db_conn.get_db().execute(
        "SELECT status, robot_id FROM route_runs WHERE id = ?", (r3["run_id"],)
    ) as c:
        assert await c.fetchone() == ("offline_running", "r1")


@pytest.mark.asyncio
async def test_cancel_offline_running_stops_robot(two):
    q, robot, _ = two
    r = await q.dispatch(stops=[{"name": "A"}], route_type="location")
    result = await q.cancel(r["run_id"])

    assert result["ok"] is True
    assert robot.signalled == [("route", "1.2.3.4")]
    async with db_conn.get_db().execute(
        "SELECT status, completed_at FROM route_runs WHERE id = ?", (r["run_id"],)
    ) as c:
        row = await c.fetchone()
    assert row[0] == "cancelled"
    assert row[1] is not None
    assert "r1" not in q.get_status()["active"]


@pytest.mark.asyncio
async def test_cancel_queued(two):
    q, _, _ = two
    await q.dispatch(stops=[{"name": "A"}], route_type="location")
    await q.dispatch(stops=[{"name": "B"}], route_type="location")
    r3 = await q.dispatch(stops=[{"name": "C"}], route_type="location")
    result = await q.cancel(r3["run_id"])
    assert result["ok"] is True
    assert await status(r3["run_id"]) == "cancelled"


@pytest.mark.asyncio
async def test_cancel_unknown_run(two):
    q, _, _ = two
    assert await q.cancel("nope") == {"ok": False, "error": "Run not found"}


@pytest.mark.asyncio
async def test_deploy_failure_marks_failed(two):
    q, robot, _ = two
    robot.default_deploy = {"ok": False, "error": "boom"}
    result = await q.dispatch(stops=[{"name": "A"}], route_type="location")

    assert result["ok"] is False
    assert "run_id" in result
    assert await status(result["run_id"]) == "failed"
    assert "r1" not in q.get_status()["active"]


@pytest.mark.asyncio
async def test_dispatch_from_template(two):
    q, robot, _ = two
    await db_conn.get_db().execute(
        "INSERT INTO route_templates (id, name, route_type, shelf_name, stops, "
        "default_timeout, loop_laps, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
        ("tpl-1", "Route", "shelf", "S09", json.dumps([{"name": "A"}, {"name": "B"}]), 90, 3))
    await db_conn.get_db().commit()

    r = await q.dispatch(template_id="tpl-1")

    assert r["ok"] is True
    config = robot.deployed[0][1]
    assert config["route_type"] == "shelf"
    assert config["shelf_name"] == "S09"
    assert config["total_laps"] == 3
    assert config["default_timeout"] == 90


@pytest.mark.asyncio
async def test_dispatch_unknown_template(two):
    q, _, _ = two
    result = await q.dispatch(template_id="nope")
    assert result == {"ok": False, "error": "Template 'nope' not found"}


@pytest.mark.asyncio
async def test_dispatch_without_stops(two):
    q, _, _ = two
    assert (await q.dispatch())["error"] == "No stops provided"


@pytest.mark.asyncio
async def test_template_dispatch_override_laps(two):
    q, robot, _ = two
    await db_conn.get_db().execute(
        "INSERT INTO route_templates (id, name, route_type, shelf_name, stops, "
        "default_timeout, loop_laps, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
        ("tpl-1", "Route", "location", None, json.dumps([{"name": "A"}]), 120, 1))
    await db_conn.get_db().commit()

    r = await q.dispatch(template_id="tpl-1", total_laps=0)

    assert r["ok"] is True
    assert robot.deployed[0][1]["total_laps"] == 0


@pytest.mark.asyncio
async def test_rebuild_preserves_offline_running(two):
    q, _, _ = two
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO route_runs (id, robot_id, route_type, stops, default_timeout, "
        "total_laps, status, current_stop) VALUES (?, ?, 'shelf', ?, 120, 1, 'offline_running', 0)",
        ("run-live", "r1", json.dumps([{"name": "A"}])))
    await db.execute(
        "INSERT INTO route_runs (id, route_type, stops, default_timeout, total_laps, "
        "status, current_stop) VALUES (?, 'location', ?, 120, 1, 'queued', -1)",
        ("run-q", json.dumps([{"name": "B"}])))
    await db.commit()

    await q.rebuild_from_db()

    state = q.get_status()
    assert state["active"].get("r1") == "run-live"
    assert "run-q" in state["queue"]
    assert await status("run-live") == "offline_running"   # NOT force-completed


# ── 真忙碌探測 ＋ watcher ＋ 殭屍對帳 ──────────────────────────────────────

@pytest.mark.asyncio
async def test_live_executor_holds_run_in_queue(single):
    """A live executor on the robot must never be pkilled by a new deploy."""
    q, robot, _ = single
    robot.default_deploy = {"ok": False, "busy": True, "error": "另一個任務執行中"}

    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)

    assert result["status"] == "queued"
    assert q.get_status()["queue"] == [result["run_id"]]
    assert q.get_status()["active"] == {}

    robot.default_deploy = {"ok": True}          # robot frees up → watcher deploys
    await q.tick()
    assert len(robot.deployed) == 2              # 第一次撞 busy、第二次成功
    assert q.get_status()["active"] == {"r1": result["run_id"]}


@pytest.mark.asyncio
async def test_unreachable_robot_fails_loudly(single):
    """死區（Jupyter 不可達）＝判讀不出，不是空閒：部署當場失敗，不無限重排。"""
    q, robot, _ = single
    robot.default_deploy = {"ok": False, "error": "無法確認機器人目前的執行狀態"}

    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)

    assert len(robot.deployed) == 1
    assert result["ok"] is False
    assert await status(result["run_id"]) == "failed"


@pytest.mark.asyncio
async def test_tick_reconciles_zombie_run(single):
    """Executor gone + no terminal report + stale → interrupted, robot freed."""
    q, robot, _ = single
    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)
    run_id = result["run_id"]
    assert q.get_status()["active"] == {"r1": run_id}

    # age the run past the grace window; executor is gone (default not running)
    await db_conn.get_db().execute(
        "UPDATE route_runs SET started_at = '2026-01-01T00:00:00+00:00', "
        "last_report_at = '2026-01-01T00:00:30+00:00' WHERE id = ?", (run_id,))
    await db_conn.get_db().commit()

    await q.tick()

    assert q.get_status()["active"] == {}
    assert await status(run_id) == "interrupted"
    # the interruption is queryable in the system log, not just Telegram
    async with db_conn.get_db().execute(
        "SELECT action, trigger, robot_id FROM action_logs"
    ) as cursor:
        assert await cursor.fetchone() == ("route_interrupted", "system", "r1")


@pytest.mark.asyncio
async def test_tick_spares_alive_and_fresh_runs(single):
    q, robot, _ = single
    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)
    run_id = result["run_id"]

    # executor alive → left alone even if stale
    robot.executor_running = True
    await db_conn.get_db().execute(
        "UPDATE route_runs SET last_report_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
        (run_id,))
    await db_conn.get_db().commit()
    await q.tick()
    assert q.get_status()["active"] == {"r1": run_id}

    # executor gone but run fresh (just started/reported) → grace period holds
    robot.executor_running = False
    await db_conn.get_db().execute(
        "UPDATE route_runs SET last_report_at = datetime('now') WHERE id = ?", (run_id,))
    await db_conn.get_db().commit()
    await q.tick()
    assert q.get_status()["active"] == {"r1": run_id}


@pytest.mark.asyncio
async def test_zombie_reconciliation_frees_robot_for_queue(single):
    q, robot, _ = single
    first = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)
    second = await q.dispatch(stops=[{"name": "B"}], route_type="location", total_laps=1)
    assert second["status"] == "queued"

    await db_conn.get_db().execute(
        "UPDATE route_runs SET started_at = '2026-01-01T00:00:00+00:00', "
        "last_report_at = '2026-01-01T00:00:30+00:00' WHERE id = ?", (first["run_id"],))
    await db_conn.get_db().commit()

    await q.tick()          # zombie cleared AND queued run deployed

    assert q.get_status()["active"] == {"r1": second["run_id"]}
    assert q.get_status()["queue"] == []


@pytest.mark.asyncio
async def test_known_offline_robot_holds_run(single):
    """Liveness cache says offline → queue instead of burning a deploy timeout."""
    q, robot, _ = single
    liveness = queue_harness.FakeLiveness()
    liveness.state["r1"] = False
    q.set_liveness(liveness)

    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)

    assert result["status"] == "queued"
    assert robot.deployed == []

    liveness.state["r1"] = True      # robot comes back → watcher tick deploys
    await q.tick()
    assert len(robot.deployed) == 1


@pytest.mark.asyncio
async def test_unknown_liveness_does_not_block(single):
    q, _, _ = single
    q.set_liveness(queue_harness.FakeLiveness())   # is_online → None

    result = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=1)
    assert result["status"] == "offline_running"
