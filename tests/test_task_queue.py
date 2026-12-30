"""統一任務佇列（taskflow）驗收：入列決策、busy 回列、取消凍結窗、收養、重建、
殭屍對帳，以及多機器人專屬的三條（同時各跑一趟／釘機只等自己那台／離線續留佇列）。

機器人端（services.deployer）以假物件替換（helpers/queue_harness.py），DB 走 tmp 檔
跑真的 migrations。
"""

import asyncio
import json
import logging
import os
import sys
import threading
import time

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402
from helpers.queue_harness import status, until  # noqa: E402
from taskflow import core as tq  # noqa: E402
from taskflow import ledger  # noqa: E402
from taskflow.guard import CANCEL_FREEZE_SEC  # noqa: E402

STOPS = [{"name": "護理站A"}, {"name": "護理站B"}]


@pytest_asyncio.fixture
async def two(monkeypatch, tmp_path):
    """兩台機器人（r1 / r2）。"""
    queue, robot, sink = await queue_harness.setup(monkeypatch, tmp_path)
    yield queue, robot, sink
    await queue.stop_watcher()
    await db_conn.disconnect()


@pytest_asyncio.fixture
async def one(monkeypatch, tmp_path):
    """單台機器人（r1）——佇列凍結／殭屍對帳的案例不希望另一台把 run 撿走。"""
    queue, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),))
    yield queue, robot, sink
    await queue.stop_watcher()
    await db_conn.disconnect()


async def _dispatch(queue, name="A", **kwargs):
    return await queue.dispatch(stops=[{"name": name}], route_type="location",
                               total_laps=1, **kwargs)


async def _make_stale(run_id):
    db = db_conn.get_db()
    await db.execute(
        "UPDATE route_runs SET last_report_at = datetime('now', '-5 minutes') "
        "WHERE id = ?", (run_id,))
    await db.commit()


async def _make_ancient(run_id):
    """出發時間與心跳都推到兩小時前（跑太久＋心跳早斷）。"""
    db = db_conn.get_db()
    await db.execute(
        "UPDATE route_runs SET started_at = datetime('now', '-2 hours'), "
        "last_report_at = datetime('now', '-2 hours') WHERE id = ?", (run_id,))
    await db.commit()


# ── busy 回列 ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_busy_deploy_goes_back_to_queue_head(two):
    """機器人上還有活著的執行器＝塞回佇列**頭**，絕不 pre-kill 對方。

    佇列裡要有兩筆才驗得到「頭」：撞 busy 的那一趟若被丟到隊尾，就會被後面排隊的
    插隊，先進先出的保證失效。
    """
    q, robot, _ = two
    first = await _dispatch(q, "A")               # 佔住 r1
    await _dispatch(q, "B")                       # 佔住 r2
    third = await _dispatch(q, "C")
    fourth = await _dispatch(q, "D")
    assert q.get_status()["queue"] == [third["run_id"], fourth["run_id"]]

    # r1 收工 → 出隊撿 C，但機器人上還有活著的執行器
    robot.deploy_results = [{"ok": False, "busy": True, "error": "機器人正在執行另一個任務"}]
    await q.on_route_report({"run_id": first["run_id"], "event": "completed"})

    assert q.get_status()["queue"] == [third["run_id"], fourth["run_id"]]
    assert "r1" not in q.get_status()["active"]
    assert await status(third["run_id"]) == "queued"

    await q.tick()                                # 下一輪重試，這次機器人空了
    assert q.get_status()["active"]["r1"] == third["run_id"]
    assert await status(third["run_id"]) == "offline_running"


@pytest.mark.asyncio
async def test_deploy_failure_marks_failed_and_releases_waiter(one):
    """部署失敗即刻放行下一個：不必等 watcher tick（最壞 15 秒佇列停擺）。"""
    q, robot, sink = one
    robot.deploy_results = [{"ok": False, "error": "route_executor 未成功啟動"}]
    robot.release = threading.Event()

    deploying = asyncio.create_task(_dispatch(q, "A"))
    await until(lambda: robot.deployed)          # 部署中：r1 已被佔住
    waiting = await _dispatch(q, "B")
    assert waiting["status"] == "queued"

    robot.release.set()
    result = await deploying
    assert result["ok"] is False
    assert await status(result["run_id"]) == "failed"
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert await status(waiting["run_id"]) == "offline_running"
    assert q.get_status()["queue"] == []
    assert any("部署失敗" in n for n in sink.notices)


# ── 回報位址守衛 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_dispatch_without_report_address_creates_no_run(one):
    """回報位址空＝執行器 REPORT_URL 空＝整趟靜默零回報：連 run 都不該建。"""
    q, robot, _ = one
    q.set_pi_url("")

    result = await _dispatch(q)

    assert result["ok"] is False
    assert "未設定回報位址" in result["error"]
    assert "run_id" not in result                  # 沒有 run_id → routers 轉 400
    assert robot.deployed == []
    async with db_conn.get_db().execute("SELECT COUNT(*) FROM route_runs") as cursor:
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_queued_run_fails_when_report_address_is_cleared(one):
    """排隊期間回報位址被清空：出隊時要 _fail，不得派出一個零回報的殭屍。"""
    q, robot, sink = one
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    assert waiting["status"] == "queued"

    q.set_pi_url("")
    await q.on_route_report({"run_id": active["run_id"], "event": "completed"})

    assert await status(waiting["run_id"]) == "failed"
    assert q.get_status()["active"] == {}
    assert len(robot.deployed) == 1                # 第二趟從沒上機器人
    assert any("未設定回報位址" in n for n in sink.notices)
    async with db_conn.get_db().execute(
            "SELECT result_detail FROM action_logs WHERE action = 'deploy_failed'"
    ) as cursor:
        assert "未設定回報位址" in (await cursor.fetchone())[0]


# ── 取消 ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cancel_queued_run_never_deploys(one):
    q, robot, _ = one
    active = await _dispatch(q, "A")
    queued = await _dispatch(q, "B")

    assert (await q.cancel(queued["run_id"]))["was"] == "queued"
    assert await status(queued["run_id"]) == "cancelled"
    assert q.get_status()["queue"] == []
    assert len(robot.deployed) == 1                       # 只有第一趟上過機器人
    assert q.get_status()["active"] == {"r1": active["run_id"]}


@pytest.mark.asyncio
async def test_cancel_active_freezes_late_events(one):
    """取消只送訊號（一發 SIGTERM 通知收尾），且之後的遲到事件整包丟棄。"""
    q, robot, _ = one
    run = await _dispatch(q)
    rid = run["run_id"]

    assert (await q.cancel(rid))["was"] == "running"
    assert robot.signalled == [("route", "1.2.3.4")] and robot.stopped == []
    assert await status(rid) == "cancelled"
    assert q.get_status()["active"] == {}

    # pkill 前送出的殘餘事件會遲到：不得復活這一趟，也不得 re-seed 殭屍 active
    assert await q.on_route_report({"run_id": rid, "event": "moving", "stop_index": 1}) \
        == {"ok": False, "error": "stale run"}
    assert await status(rid) == "cancelled"
    assert q.get_status()["active"] == {}


@pytest.mark.asyncio
async def test_new_dispatch_clears_freeze_but_old_run_still_ignored(one):
    q, robot, _ = one
    old = (await _dispatch(q, "A"))["run_id"]
    await q.cancel(old)

    new = (await _dispatch(q, "B"))["run_id"]
    assert q.guard.frozen("r1") is False                  # 新任務上場＝凍結窗解除
    assert (await q.on_route_report({"run_id": new, "event": "moving",
                                     "stop_index": 0}))["ok"] is True
    # 舊 run 的殘餘事件仍被 cancelled 名單擋下
    assert (await q.on_route_report({"run_id": old, "event": "moving",
                                     "stop_index": 0}))["ok"] is False
    assert q.get_status()["active"] == {"r1": new}


@pytest.mark.asyncio
async def test_cancel_during_deploy_does_not_revive_the_run(one):
    """部署數秒期間被取消：返回時不得把 run 復活成 offline_running。

    無守衛時的災情：UPDATE 把 cancelled 蓋回 offline_running、廣播 offline_started、
    再把取消剛立好的凍結窗清掉——「取消沒有取消」，而機器人上那個剛起來的執行器沒人停。
    """
    q, robot, sink = one
    robot.release = threading.Event()
    deploying = asyncio.create_task(_dispatch(q))
    await until(lambda: robot.deployed)          # 已佔住 r1、卡在 to_thread

    rid = q.get_status()["active"]["r1"]
    await q.cancel(rid)                          # 部署還沒返回就取消
    robot.release.set()
    result = await deploying

    assert result["ok"] is False and result["cancelled"] is True
    assert await status(rid) == "cancelled"      # 沒有被復活
    assert q.get_status()["active"] == {}
    # 訊號在部署返回後才送、而且只送這一發：取消當下腳本還沒起來（那時送只會撲空），
    # 而多送的那一發會落在佇列放行的下一趟身上（同名腳本）。
    assert robot.signalled == [("route", "1.2.3.4")]
    assert robot.stopped == []                   # 取消路徑不碰殭屍強停
    assert "route:offline_started" not in sink.events()
    # 取消守衛不得被清掉：殘餘事件照樣丟棄
    assert q.guard.armed_for(rid) is True
    assert (await q.on_route_report({"run_id": rid, "event": "arrived",
                                     "stop_index": 0}))["ok"] is False


@pytest.mark.asyncio
async def test_cancel_during_deploy_aborts_even_when_the_ledger_update_applies(
        one, monkeypatch):
    """兩道守衛（ledger rowcount／`guard.armed_for`）互相遮蔽，得各驗一次。

    這條把 rowcount 那道拿掉（mark_running 無條件成功），只剩取消守衛擋得住。
    """
    q, robot, sink = one

    async def always_applied(run_id):
        return True

    monkeypatch.setattr(ledger, "mark_running", always_applied)
    robot.release = threading.Event()
    deploying = asyncio.create_task(_dispatch(q))
    await until(lambda: robot.deployed)

    rid = q.get_status()["active"]["r1"]
    await q.cancel(rid)
    robot.release.set()
    result = await deploying

    assert result["cancelled"] is True
    assert await status(rid) == "cancelled"
    assert q.get_status()["active"] == {}
    assert robot.signalled == [("route", "1.2.3.4")]
    assert "route:offline_started" not in sink.events()


@pytest.mark.asyncio
async def test_freeze_window_survives_wall_clock_jump(one):
    """凍結窗走 time.monotonic()：NTP 校時把牆鐘往前撥也不會提早失效。"""
    q, _, _ = one
    run = await _dispatch(q)
    await q.cancel(run["run_id"])

    # 刻度就是 monotonic（差 1 秒內）；牆鐘刻度會差上億秒
    assert abs(q.guard.frozen_until["r1"]
               - (time.monotonic() + CANCEL_FREEZE_SEC)) < 1.0

    # 同一台上另一筆真的在跑的 run：沒有凍結窗就會被收養，有才會被丟棄
    await db_conn.get_db().execute(
        "INSERT INTO route_runs (id, robot_id, route_type, stops, status, started_at) "
        "VALUES ('run-other', 'r1', 'location', ?, 'offline_running', datetime('now'))",
        (json.dumps(STOPS),))
    await db_conn.get_db().commit()

    assert (await q.on_route_report({"run_id": "run-other", "event": "arrived",
                                     "stop_index": 0}))["ok"] is False
    assert q.get_status()["active"] == {}


@pytest.mark.asyncio
async def test_cancel_active_stops_the_run_that_is_running(one):
    """實體按鈕最主要的用途：雙擊停掉正在跑的那一趟（帳本要跟著收）。"""
    q, robot, _ = one
    rid = (await _dispatch(q))["run_id"]

    assert await q.cancel_active("r1") == {"ok": True, "cancelled": [rid]}

    assert await status(rid) == "cancelled"
    assert q.get_status()["active"] == {}
    # 有 active 就只送 route 一發（不是「不知道哪種執行器」的兩發盲送）
    assert robot.signalled == [("route", "1.2.3.4")]


@pytest.mark.asyncio
async def test_cancel_active_signals_even_without_an_active_run(two):
    """按鈕的「停下來」必須真的讓機器人停：帳本沒 active 時照樣送一發 signal_cancel
    ——前一次開機殘留的腳本只有這一發停得掉。

    只送 route：同一台機器人上 kiosk 的互動任務不歸這裡管（部署路徑刻意不
    pre-kill 對方，取消也不該無條件殺）。而且不在 MQTT handler 裡同步等所有機器人的
    Jupyter 來回——背景送出，立刻返回。
    """
    q, robot, _ = two

    assert await q.cancel_active("r1") == {"ok": True, "cancelled": [],
                                           "signalled": ["r1"]}
    assert robot.signalled == []                  # 還沒等它跑：是背景送的
    await until(lambda: robot.signalled == [("route", "1.2.3.4")])

    robot.signalled.clear()
    result = await q.cancel_active()              # 沒指定＝所有已啟用的機器人
    assert result == {"ok": True, "cancelled": [], "signalled": ["r1", "r2"]}
    await until(lambda: robot.signalled == [("route", "1.2.3.4"),
                                            ("route", "1.2.3.5")])


# ── 入列決策 ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_admit_never_jumps_a_waiting_queue(two):
    """`_close` 與 `_dequeue_next` 之間的空窗：機器人已放掉但佇列還沒排空，這時進來的
    新任務必須入列，不得插到等更久的人前面。"""
    q, robot, _ = two
    await _dispatch(q, "A")
    await _dispatch(q, "B")
    waiting = await _dispatch(q, "C")
    assert waiting["status"] == "queued"
    q._active = {}                                # 模擬空窗（兩台都已釋放）

    newcomer = await _dispatch(q, "D")

    assert newcomer["status"] == "queued"
    assert q.get_status()["active"] == {}         # 沒有繞過佇列直接部署
    assert len(robot.deployed) == 2
    assert q.get_status()["queue"] == [waiting["run_id"], newcomer["run_id"]]
    await q.tick()                                # 由出隊統一放行
    assert q.get_status()["active"] == {"r1": waiting["run_id"],
                                        "r2": newcomer["run_id"]}


@pytest.mark.asyncio
async def test_concurrent_dequeue_deploys_only_one_run(one, monkeypatch):
    """兩個 _dequeue_next 交錯（終態回報撞 watcher tick）只能有一趟上機。"""
    q, robot, _ = one
    await _dispatch(q, "A")                       # 佔住 r1
    second = await _dispatch(q, "B")              # 排隊
    third = await _dispatch(q, "C")

    original = ledger.is_queued

    async def slow_is_queued(run_id):
        await asyncio.sleep(0.01)                 # 出隊決策中間的 await 空窗
        return await original(run_id)

    monkeypatch.setattr(ledger, "is_queued", slow_is_queued)
    q._active = {}                                # 機器人空出來的那一刻
    await asyncio.gather(q._dequeue_next("r1"), q._dequeue_next("r1"))

    assert q.get_status()["active"] == {"r1": second["run_id"]}
    assert q.get_status()["queue"] == [third["run_id"]]
    assert len(robot.deployed) == 2               # 第一趟＋second，沒有第三次部署


@pytest.mark.asyncio
async def test_dequeue_skips_runs_that_are_no_longer_queued(one):
    """佇列裡的殘留項目（DB 已終態）跳過，直接換下一筆——不然那台會空等一輪。"""
    q, robot, _ = one
    await _dispatch(q, "A")                       # 佔住 r1
    stale = await _dispatch(q, "B")
    fresh = await _dispatch(q, "C")
    db = db_conn.get_db()
    await db.execute("UPDATE route_runs SET status = 'cancelled' WHERE id = ?",
                     (stale["run_id"],))
    await db.commit()
    q._active.clear()                             # 機器人空出來的那一刻

    await q._dequeue_next("r1")

    assert q.get_status()["active"] == {"r1": fresh["run_id"]}
    assert q.get_status()["queue"] == []
    assert robot.deployed[-1][1]["stops"] == [{"name": "C"}]
    # 殘留那筆連部署都不該試（試了會撞 ledger 的 rowcount 守衛再回頭，白燒一趟
    # Jupyter 來回，還會對機器人多送一發 signal_cancel）
    assert len(robot.deployed) == 2 and robot.signalled == []


# ── 事件 / 終態 ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_terminal_report_closes_run_and_dequeues_next(one):
    q, robot, sink = one
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")

    assert await q.on_route_report({"run_id": active["run_id"],
                                    "event": "completed"}) == {"ok": True}

    assert await status(active["run_id"]) == "completed"
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert len(robot.deployed) == 2
    assert any("已完成" in n for n in sink.notices)


@pytest.mark.asyncio
async def test_failed_report_carries_error_and_shelf(one):
    """失敗原因與貨架最後位置只在這一則回報裡——不帶出去維運就得到現場找。"""
    q, _, sink = one
    run = await _dispatch(q)

    await q.on_route_report({"run_id": run["run_id"], "event": "failed",
                             "error": "return_shelf failed", "shelf_at": "東側走廊"})

    assert await status(run["run_id"]) == "failed"
    assert "return_shelf failed" in sink.notices[-1]
    assert "貨架留在「東側走廊」" in sink.notices[-1]


@pytest.mark.asyncio
async def test_shelf_left_behind_passes_the_freeze_window_as_notification_only(one):
    """取消收尾歸位失敗那一則要穿過凍結窗——但只當通知，不當心跳。"""
    q, _, sink = one
    rid = (await _dispatch(q))["run_id"]
    await q.cancel(rid)

    result = await q.on_route_report({"run_id": rid, "event": "shelf_left_behind",
                                      "zone": "東廊"})

    assert result == {"ok": True, "notified": True}
    assert q.get_status()["active"] == {}         # 沒有 re-seed 殭屍 active
    assert await status(rid) == "cancelled"       # 狀態沒被復活
    assert "「東廊」" in sink.notices[-1]
    # 同一個凍結窗裡的其他殘餘事件照樣被丟棄（白名單是逐事件的，不是整趟開閘）
    assert (await q.on_route_report({"run_id": rid, "event": "moving",
                                     "stop_index": 0}))["ok"] is False


@pytest.mark.asyncio
async def test_orphan_offline_running_run_is_adopted(one):
    """帳本弄丟任務（reload race）→ 回報收養，終態照常收束＋放行佇列。"""
    q, _, _ = one
    rid = (await _dispatch(q))["run_id"]
    q._active = {}                                # 模擬 reload 後帳本遺失

    assert (await q.on_route_report({"run_id": rid, "event": "moving",
                                     "stop_index": 0}))["ok"] is True
    assert q.get_status()["active"] == {"r1": rid}

    await q.on_route_report({"run_id": rid, "event": "completed"})
    assert await status(rid) == "completed"
    assert q.get_status()["active"] == {}
    # 真殘餘：DB 已終態 → 照舊丟棄
    assert (await q.on_route_report({"run_id": rid, "event": "arrived",
                                     "stop_index": 0}))["ok"] is False


@pytest.mark.asyncio
async def test_adopt_repairs_queued_run_that_robot_is_running(one):
    """部署 commit 前撞 reload：DB 停在 queued 但機器人在跑 → 收養＋補正狀態。"""
    q, _, _ = one
    rid = (await _dispatch(q))["run_id"]
    q._active = {}
    await db_conn.get_db().execute(
        "UPDATE route_runs SET status = 'queued' WHERE id = ?", (rid,))
    await db_conn.get_db().commit()

    assert await q.guard.adopt_if_orphan(rid) == "r1"
    assert q.get_status()["active"] == {"r1": rid}
    assert await status(rid) == "offline_running"          # 狀態已補正
    assert rid not in q.get_status()["queue"]

    await q._cancel_active(rid, "r1")
    assert await q.guard.adopt_if_orphan(rid) is None      # 已取消的不收養


@pytest.mark.asyncio
async def test_unknown_run_is_ignored(one):
    q, _, _ = one
    assert (await q.on_route_report({"run_id": "nope", "event": "moving"}))["ok"] is False


# ── 重建 ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rebuild_from_db(two):
    q, _, _ = two
    db = db_conn.get_db()
    rows = [("run-live-1", "r1", "offline_running", "2026-07-28T09:00:00"),
            ("run-live-2", "r2", "offline_running", "2026-07-28T09:01:00"),
            ("run-wait", None, "queued", "2026-07-28T09:02:00"),
            ("run-old", "r1", "completed", "2026-07-28T08:00:00")]
    for run_id, robot_id, state, started in rows:
        await db.execute(
            "INSERT INTO route_runs (id, robot_id, route_type, stops, status, started_at) "
            "VALUES (?, ?, 'location', ?, ?, ?)",
            (run_id, robot_id, json.dumps(STOPS), state, started))
    await db.commit()

    await q.rebuild_from_db()

    assert q.get_status()["active"] == {"r1": "run-live-1", "r2": "run-live-2"}
    assert q.get_status()["queue"] == ["run-wait"]
    assert await status("run-old") == "completed"          # 完成態不撿
    assert await status("run-live-1") == "offline_running"  # 接手的不預判生死


@pytest.mark.asyncio
async def test_rebuild_marks_extra_offline_running_as_interrupted(one):
    """同一台上多筆 offline_running：只有最新一筆接得下去，其餘標 interrupted。"""
    q, _, _ = one
    db = db_conn.get_db()
    for run_id, started in (("run-stale", "2026-07-28T08:00:00"),
                            ("run-live", "2026-07-28T09:00:00")):
        await db.execute(
            "INSERT INTO route_runs (id, robot_id, route_type, stops, status, started_at) "
            "VALUES (?, 'r1', 'location', ?, 'offline_running', ?)",
            (run_id, json.dumps(STOPS), started))
    await db.commit()

    await q.rebuild_from_db()

    assert q.get_status()["active"] == {"r1": "run-live"}
    assert await status("run-stale") == "interrupted"
    assert await status("run-live") == "offline_running"


@pytest.mark.asyncio
async def test_rebuild_marks_legacy_intermediate_states_interrupted(one):
    """舊中間態（assigned／running）重啟後沒人接得下去：一律標 interrupted。"""
    q, _, _ = one
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO route_runs (id, robot_id, route_type, stops, status, started_at) "
        "VALUES ('run-legacy', 'r1', 'location', ?, 'running', '2026-07-28T09:00:00')",
        (json.dumps(STOPS),))
    await db.commit()

    await q.rebuild_from_db()

    assert await status("run-legacy") == "interrupted"
    assert q.get_status()["active"] == {}


@pytest.mark.asyncio
async def test_rebuild_restores_the_pin_from_the_template(two):
    """釘機資訊重啟後只剩模板講得出來——沒撿回來的話那一趟會被派給任何一台。"""
    q, robot, _ = two
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO route_templates (id, name, route_type, stops, pinned_robot_id, "
        "created_at) VALUES ('t1', '晨間補貨', 'location', ?, 'r2', datetime('now'))",
        (json.dumps(STOPS),))
    await db.execute(
        "INSERT INTO route_runs (id, template_id, route_type, stops, status, started_at) "
        "VALUES ('run-pinned', 't1', 'location', ?, 'queued', '2026-07-28T09:00:00')",
        (json.dumps(STOPS),))
    await db.commit()

    await q.rebuild_from_db()
    await q._dequeue_next("r1")                   # r1 不是它等的那一台

    assert q.get_status()["queue"] == ["run-pinned"]
    assert robot.deployed == []
    await q._dequeue_next("r2")
    assert q.get_status()["active"] == {"r2": "run-pinned"}


# ── Watcher 殭屍對帳 ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_watcher_marks_interrupted_and_starts_next(one):
    q, robot, sink = one
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    await _make_stale(active["run_id"])
    robot.executor_running = False                # 機器人上明確沒有行程

    await q.tick()

    assert await status(active["run_id"]) == "interrupted"
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert "route:cancelled" in sink.events()
    assert any("中斷" in n for n in sink.notices)


@pytest.mark.asyncio
async def test_watcher_does_not_release_a_robot_mid_deploy(one):
    """部署窗（佔位已寫、`mark_running` 還沒）撞上 watcher tick。

    一趟部署十幾秒、watcher 每 15 秒一輪，必然撞上。這時若把佔位放掉，同一個 tick
    的出隊迴圈會立刻把下一筆派上**同一台**機器人——兩支執行器同時下移動指令。
    """
    q, robot, _ = one
    robot.release = threading.Event()
    deploying = asyncio.create_task(_dispatch(q, "A"))
    await until(lambda: robot.deployed)           # 卡在 to_thread：DB 還是 queued
    queued = await _dispatch(q, "B")
    rid = q.get_status()["active"]["r1"]
    assert await status(rid) == "queued"

    await q.tick()

    assert q.get_status()["active"] == {"r1": rid}
    assert q.get_status()["queue"] == [queued["run_id"]]
    assert len(robot.deployed) == 1
    robot.release.set()
    await deploying


@pytest.mark.asyncio
async def test_watcher_ignores_unreachable_robot(one):
    q, robot, sink = one
    active = await _dispatch(q)
    await _make_stale(active["run_id"])
    robot.executor_running = None                 # 死區：查不出來就不動作

    await q.tick()

    assert await status(active["run_id"]) == "offline_running"
    assert q.get_status()["active"] == {"r1": active["run_id"]}
    assert sink.notices == []


@pytest.mark.asyncio
async def test_watcher_leaves_live_run_alone(one):
    q, robot, sink = one
    active = await _dispatch(q)
    await _make_stale(active["run_id"])
    robot.executor_running = True                 # 心跳斷但腳本還活著（死區跑很久）

    await q.tick()

    assert await status(active["run_id"]) == "offline_running"
    assert sink.notices == []


@pytest.mark.asyncio
async def test_watcher_holds_during_cancel_freeze(one):
    q, robot, _ = one
    active = await _dispatch(q)
    await _make_stale(active["run_id"])
    q.guard.arm("someone-else", "r1")             # 凍結窗內不判生死
    robot.executor_running = False

    await q.tick()

    assert await status(active["run_id"]) == "offline_running"


@pytest.mark.asyncio
async def test_run_over_max_duration_is_failed_and_executor_stopped(one):
    """行程活著但心跳早斷、跑掉整個上限 → 停掉、標 failed、放行。"""
    q, robot, sink = one
    q.set_run_max_duration(1800)
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    await _make_ancient(active["run_id"])
    robot.executor_running = True                 # 行程還在（但什麼都沒做）

    await q.tick()

    assert await status(active["run_id"]) == "failed"
    assert robot.stopped == [("route", "1.2.3.4")]
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert any("超過 30 分鐘未結束" in n for n in sink.notices)
    # 前端只認這幾個事件——強停不廣播的話「執行中」卡片會一直掛著
    assert "route:cancelled" in sink.events()


@pytest.mark.asyncio
async def test_max_duration_disabled_by_default(one):
    q, robot, sink = one
    active = await _dispatch(q)
    await _make_ancient(active["run_id"])
    robot.executor_running = True

    await q.tick()

    assert await status(active["run_id"]) == "offline_running"
    assert robot.stopped == [] and sink.notices == []


@pytest.mark.asyncio
async def test_endless_loop_run_is_never_force_stopped(one):
    """無限圈（total_laps=0）路線本來就會跑一整天，時間到就強停等於誤殺。"""
    q, robot, sink = one
    q.set_run_max_duration(1800)
    active = await q.dispatch(stops=[{"name": "A"}], route_type="location", total_laps=0)
    await _make_ancient(active["run_id"])
    robot.executor_running = True

    await q.tick()

    assert await status(active["run_id"]) == "offline_running"
    assert robot.stopped == [] and sink.notices == []


@pytest.mark.asyncio
async def test_stuck_executor_freezes_dispatch_until_it_is_gone(one):
    """殭屍強停也殺不死：那台暫停派工（派下去只會撞 busy），走了才恢復。"""
    q, robot, sink = one
    q.set_run_max_duration(1800)
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    await _make_ancient(active["run_id"])
    robot.executor_running = True
    robot.stop_result = {"ok": False, "alive": True,
                         "error": "route_executor.py 停不掉（pkill 後仍在跑）"}

    await q.tick()
    assert q.get_status()["stuck"] == {"r1": "route"}
    assert q.get_status()["queue"] == [waiting["run_id"]]
    assert q.get_status()["active"] == {}
    assert len(robot.deployed) == 1               # 沒有把下一趟派下去
    assert any("停不掉" in n for n in sink.notices)
    # SIGTERM 收不掉就升級 SIGKILL：帳上這趟早就收束了，沒有收尾可保護
    assert robot.orphan_kills == ["1.2.3.4"]

    await q.tick()                                # 殭屍還在
    assert q.get_status()["stuck"] == {"r1": "route"}

    robot.executor_running = False                # 殭屍終於消失
    await q.tick()
    assert q.get_status()["stuck"] == {}
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}


@pytest.mark.asyncio
async def test_cancel_never_marks_the_executor_stuck(one):
    """取消後執行器還活著＝正在收尾（貨架歸位），不是殭屍：不凍住、不告警、下一趟重試。"""
    q, robot, sink = one
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    # 收尾期間機器人上還有行程 → 部署撞 busy
    robot.default_deploy = {"ok": False, "busy": True, "error": "機器人正在執行另一個任務"}

    await q.cancel(active["run_id"])

    assert q.get_status()["stuck"] == {}
    assert [n for n in sink.notices if "停不掉" in n] == []
    assert robot.stopped == []
    assert q.get_status()["queue"] == [waiting["run_id"]]

    await q.tick()                                # 還在收尾：照樣撞 busy
    assert q.get_status()["queue"] == [waiting["run_id"]]

    robot.default_deploy = {"ok": True}           # 收尾跑完、機器人空出來
    await q.tick()
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert await status(waiting["run_id"]) == "offline_running"


async def _quick_cleanup_cap(monkeypatch, seconds="0.01"):
    """收尾上限＋寬限縮到幾乎為零（取消後的強停不必等 130 秒）。"""
    db = db_conn.get_db()
    await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES "
                     "('cleanup_max_s', ?)", (seconds,))
    await db.commit()
    monkeypatch.setattr(tq, "CANCEL_KILL_GRACE_SEC", 0.0)


@pytest.mark.asyncio
async def test_cancel_escalates_to_sigkill_when_the_cleanup_overruns(one, monkeypatch):
    """收尾上限＋寬限過了還活著＝連執行器自己的 SIGALRM 都殺不掉的殭屍：SIGKILL。

    HIL 2026-09-25 兩輪各出現一次（收尾的 blocking return_home 卡死，只有 pkill -9
    收得掉），而 `signal_cancel` 只送一發 SIGTERM、`_stop_executor` 只看帳上還在跑的
    run（取消已經收帳了，永遠輪不到它）——機器人與那台的佇列就一起掛著。
    """
    q, robot, _ = one
    await _quick_cleanup_cap(monkeypatch)
    active = await _dispatch(q, "A")
    robot.executor_running = True                 # 收尾上限過了行程還在
    robot.alive_runs = {active["run_id"]}

    await q.cancel(active["run_id"])
    await until(lambda: robot.run_kills == [("1.2.3.4", active["run_id"], True)])
    assert robot.orphan_kills == []               # 只殺這一趟，不全殺


@pytest.mark.asyncio
async def test_cancel_does_not_kill_an_executor_that_left_in_time(one, monkeypatch):
    """收尾期限內乾淨退場（常態）：不得補一發 SIGKILL——那會打到下一趟。"""
    q, robot, _ = one
    await _quick_cleanup_cap(monkeypatch)
    active = await _dispatch(q, "A")
    robot.executor_running = False                # 已經自己退了

    await q.cancel(active["run_id"])
    await asyncio.sleep(0.05)

    assert robot.orphan_kills == []
    assert all(not killed for _, _, killed in robot.run_kills)


@pytest.mark.asyncio
async def test_cancel_does_not_kill_the_run_that_took_the_robot_next(one, monkeypatch):
    """強停前要先確認機器人上那個行程不是新任務的——不然取消 A 會殺掉正在跑的 B。"""
    q, robot, _ = one
    await _quick_cleanup_cap(monkeypatch)
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    robot.executor_running = True

    robot.alive_runs = {waiting["run_id"]}

    await q.cancel(active["run_id"])               # B 隨即被放行上機
    await until(lambda: q.get_status()["active"] == {"r1": waiting["run_id"]})
    await asyncio.sleep(0.05)

    assert robot.orphan_kills == []
    assert robot.alive_runs == {waiting["run_id"]}


@pytest.mark.asyncio
async def test_stale_cancel_timer_spares_the_next_run_in_its_own_cleanup(one, monkeypatch):
    """kiosk HIL 2026-09-30：A 取消後乾淨退場，B 上機後也被取消、還在
    收尾（帳上 active 已清）——A 的計時器此時醒來，不得殺 B。舊版只看 active／
    any_executor_running，就把 B 全殺了：無 run pack、auto-homing 留 false。"""
    q, robot, _ = one
    await _quick_cleanup_cap(monkeypatch, "600")   # 真的計時器不會在測試裡醒
    first = (await _dispatch(q, "A"))["run_id"]
    await q.cancel(first)
    second = (await _dispatch(q, "B"))["run_id"]
    await q.cancel(second)                         # B 在自己的收尾裡
    robot.executor_running = True
    robot.alive_runs = {second}

    await q._kill_after_cleanup("r1", first, 0.0)  # A 的計時器醒來

    assert robot.run_kills == [("1.2.3.4", first, False)]
    assert robot.alive_runs == {second}
    assert robot.orphan_kills == []


@pytest.mark.asyncio
async def test_stale_cancel_timer_kills_only_its_own_run(one, monkeypatch):
    """A 自己過了收尾上限還活著：計時器只殺 A，不連帶別的 run 的執行器。"""
    q, robot, _ = one
    await _quick_cleanup_cap(monkeypatch)
    first = (await _dispatch(q, "A"))["run_id"]
    robot.executor_running = True
    robot.alive_runs = {first, "some-other-run"}

    await q.cancel(first)
    await until(lambda: robot.run_kills)

    assert robot.run_kills == [("1.2.3.4", first, True)]
    assert robot.alive_runs == {"some-other-run"}
    assert robot.orphan_kills == []


# ── 狀態查詢 ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_status_shape(two):
    q, _, _ = two
    first = await _dispatch(q, "A")
    second = await _dispatch(q, "B")
    third = await _dispatch(q, "C")

    assert q.get_status() == {
        "last_assigned": "r2",
        "queue_length": 1,
        "queue": [third["run_id"]],
        "active": {"r1": first["run_id"], "r2": second["run_id"]},
        "stuck": {},
    }


# ── 多機器人 ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_two_robots_run_at_the_same_time(two):
    q, robot, _ = two
    first = await _dispatch(q, "A")
    second = await _dispatch(q, "B")

    assert (first["robot_id"], second["robot_id"]) == ("r1", "r2")
    assert q.get_status()["active"] == {"r1": first["run_id"], "r2": second["run_id"]}
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.4", "1.2.3.5"]


@pytest.mark.asyncio
async def test_pinned_run_waits_for_its_own_robot(two):
    """釘機的 run 只等自己那台——另一台空著也不搶。"""
    q, robot, _ = two
    busy = await _dispatch(q, "A", pinned_robot_id="r1")
    pinned = await _dispatch(q, "B", pinned_robot_id="r1")
    assert pinned["status"] == "queued"

    await q.tick()                                # r2 空著，但它不是這趟等的那台
    assert q.get_status()["active"] == {"r1": busy["run_id"]}
    assert q.get_status()["queue"] == [pinned["run_id"]]

    await q.on_route_report({"run_id": busy["run_id"], "event": "completed"})
    assert q.get_status()["active"] == {"r1": pinned["run_id"]}


@pytest.mark.asyncio
async def test_pinned_run_does_not_block_the_other_robot(two):
    """釘 r1 的 run 在等，不表示 r2 也要跟著閒著。"""
    q, _, _ = two
    await _dispatch(q, "A", pinned_robot_id="r1")
    pinned = await _dispatch(q, "B", pinned_robot_id="r1")
    free = await _dispatch(q, "C")

    assert pinned["status"] == "queued"
    assert free["robot_id"] == "r2"


@pytest.mark.asyncio
async def test_known_offline_robot_holds_run_in_queue(one):
    """liveness 說離線 → 續留佇列，不燒一次部署逾時變成 failed run。"""
    q, robot, _ = one
    liveness = queue_harness.FakeLiveness()
    liveness.state["r1"] = False
    q.set_liveness(liveness)

    result = await _dispatch(q)

    assert result["status"] == "queued"
    assert robot.deployed == []
    assert await status(result["run_id"]) == "queued"

    liveness.state["r1"] = True                   # 機器人回來 → watcher 派出去
    await q.tick()
    assert len(robot.deployed) == 1
    assert q.get_status()["active"] == {"r1": result["run_id"]}


@pytest.mark.asyncio
async def test_offline_robot_is_skipped_and_the_other_takes_the_run(two):
    """`_admit` 挑機時就排除 liveness 明確離線的那台：不然這一趟會被派給離線機器人、
    在 `_deploy` 被塞回佇列，空著的另一台整輪閒置。"""
    q, robot, _ = two
    liveness = queue_harness.FakeLiveness()
    liveness.state["r1"] = False
    q.set_liveness(liveness)

    result = await _dispatch(q)

    assert result["robot_id"] == "r2"
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.5"]


@pytest.mark.asyncio
async def test_stuck_robot_is_skipped_and_the_other_takes_the_run(two):
    """停不掉的殭屍執行器凍住 r1：新派工直接落在 r2，不必先撞一次 busy。"""
    q, robot, _ = two
    q.stuck["r1"] = "route"

    result = await _dispatch(q)

    assert result["robot_id"] == "r2"
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.5"]


@pytest.mark.asyncio
async def test_template_pin_is_honoured_at_dispatch_time(two):
    """模板釘 r2：按鈕按下去不得被輪派到 r1（釘機資訊只有模板講得出來）。"""
    q, robot, _ = two
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO route_templates (id, name, route_type, stops, pinned_robot_id, "
        "created_at) VALUES ('t1', '晨間補貨', 'location', ?, 'r2', datetime('now'))",
        (json.dumps(STOPS),))
    await db.commit()

    result = await q.dispatch(template_id="t1")

    assert result["robot_id"] == "r2"
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.5"]


@pytest.mark.asyncio
async def test_dispatch_time_pin_overrides_the_template(two):
    """派工當下顯式指定的釘機蓋過模板的。"""
    q, robot, _ = two
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO route_templates (id, name, route_type, stops, pinned_robot_id, "
        "created_at) VALUES ('t1', '晨間補貨', 'location', ?, 'r2', datetime('now'))",
        (json.dumps(STOPS),))
    await db.commit()

    result = await q.dispatch(template_id="t1", pinned_robot_id="r1")

    assert result["robot_id"] == "r1"
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.4"]


@pytest.mark.asyncio
async def test_cancel_on_one_robot_does_not_freeze_the_other(two):
    """凍結窗是 per-robot（與 kiosk 的刻意差異）：取消 K1 不得凍住 K2 的回報。"""
    q, _, _ = two
    first = await _dispatch(q, "A")
    second = await _dispatch(q, "B")

    await q.cancel(first["run_id"])

    assert q.guard.frozen("r1") is True and q.guard.frozen("r2") is False
    assert (await q.on_route_report({"run_id": second["run_id"], "event": "moving",
                                     "stop_index": 0})) == {"ok": True}
    assert (await q.on_route_report({"run_id": first["run_id"], "event": "moving",
                                     "stop_index": 0})) == {"ok": False,
                                                            "error": "stale run"}


@pytest.mark.asyncio
async def test_stuck_robot_does_not_block_the_other(two):
    """stuck 也是 per-robot：r1 被殭屍凍住時，佇列照樣從 r2 放行。"""
    q, robot, _ = two
    q.stuck["r1"] = "route"
    active = await _dispatch(q, "A")               # 只剩 r2 可派
    waiting = await _dispatch(q, "B")
    assert (active["robot_id"], waiting["status"]) == ("r2", "queued")

    await q.on_route_report({"run_id": active["run_id"], "event": "completed"})

    assert q.get_status()["active"] == {"r2": waiting["run_id"]}
    assert q.get_status()["stuck"] == {"r1": "route"}
    assert [ip for ip, _ in robot.deployed] == ["1.2.3.5", "1.2.3.5"]


@pytest.mark.asyncio
async def test_watcher_reconciles_each_robot_independently(two):
    """watcher 對帳 per-robot：r1 的殭屍不得連累 r2 那趟正常進行中的 run。"""
    q, robot, _ = two
    first = await _dispatch(q, "A")
    second = await _dispatch(q, "B")
    await _make_stale(first["run_id"])             # 只有 r1 那趟心跳斷了
    robot.executor_running = False

    await q.tick()

    assert await status(first["run_id"]) == "interrupted"
    assert await status(second["run_id"]) == "offline_running"
    assert q.get_status()["active"] == {"r2": second["run_id"]}


@pytest.mark.asyncio
async def test_reconcile_does_not_drop_a_slot_taken_over_mid_tick(two):
    """對帳一台要等 Jupyter 回話（數秒），期間另一台可能已完成並換人接手：
    tick 拿的舊配對不得把新那趟的佔位刪掉。"""
    q, robot, _ = two
    first = await _dispatch(q, "A")                # r1
    second = await _dispatch(q, "B")               # r2
    third = await _dispatch(q, "C")                # 排隊
    await _make_stale(first["run_id"])             # 只有 r1 那趟要被探測
    robot.probe_release = threading.Event()

    ticking = asyncio.create_task(q.tick())
    await until(lambda: robot.probes)              # 卡在 r1 的探測
    # 探測期間 r2 那趟完成 → C 接手 r2
    await q.on_route_report({"run_id": second["run_id"], "event": "completed"})
    assert q.get_status()["active"]["r2"] == third["run_id"]

    robot.probe_release.set()
    await ticking

    assert q.get_status()["active"] == {"r2": third["run_id"]}
    assert await status(third["run_id"]) == "offline_running"
    assert await status(first["run_id"]) == "interrupted"


# ── 部署窗內取消 / 孤兒 claim / 出隊遞迴 / 並行對帳 ────────────────────────

@pytest.mark.asyncio
async def test_cancel_during_deploy_does_not_kill_the_next_run(one):
    """部署窗內取消：下一趟不得在這一趟的部署返回前被派出去。

    舊行為：取消立刻放掉佔位、送一發撲空的 pkill、再出隊把 B 派上同一台；A 的部署
    返回後 `_abort_cancelled` 補送的第二發 pkill 打在剛起來的 B 身上（同名腳本），
    B 掛在 offline_running 直到 90 秒 watcher 標 interrupted，兩趟的 config.json
    還在機器人上互相覆寫。
    """
    q, robot, _ = one
    robot.release = threading.Event()
    deploying = asyncio.create_task(_dispatch(q, "A"))
    await until(lambda: robot.deployed)            # A 卡在 to_thread
    waiting = await _dispatch(q, "B")
    assert waiting["status"] == "queued"

    rid = q.get_status()["active"]["r1"]
    assert (await q.cancel(rid))["was"] == "deploying"
    assert await status(rid) == "cancelled"
    assert len(robot.deployed) == 1                # B 還沒上機器人
    assert robot.signalled == []                   # 腳本都還沒起來，pkill 只會撲空

    robot.release.set()
    await deploying

    # 收尾交給 `_abort_cancelled`：一發 pkill（在 B 之前）＋ 佇列接下去
    assert robot.signalled == [("route", "1.2.3.4")]
    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert await status(waiting["run_id"]) == "offline_running"
    assert len(robot.deployed) == 2
    assert q.get_status()["queue"] == []


@pytest.mark.asyncio
async def test_orphaned_deploy_claim_is_released_after_the_deploy_window(one, caplog):
    """`_deploy` 的協程在 to_thread 期間被砍：佔位留著、DB 停在 queued。

    舊行為每輪都在 queued 分支 return（部署窗守衛），那台機器人永遠不再派工，
    而且一句 log 都沒有。
    """
    q, robot, _ = one
    orphan = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    db = db_conn.get_db()
    await db.execute("UPDATE route_runs SET status = 'queued' WHERE id = ?",
                     (orphan["run_id"],))
    await db.commit()
    q._claimed_at["r1"] = time.monotonic() - 200   # 部署窗（180 秒）早就過了

    with caplog.at_level(logging.WARNING):
        await q.tick()

    assert q.get_status()["active"] == {"r1": waiting["run_id"]}
    assert await status(waiting["run_id"]) == "offline_running"
    assert any("stale deploy claim" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_dequeue_does_not_recurse_when_every_deploy_fails(one, monkeypatch):
    """連續失敗不得層層巢狀：`_dequeue_next` 的迴圈本來就會撈下一筆，`_fail` 再撈
    一次的話 N 筆連續失敗就疊 N 層、佇列被走兩遍。"""
    q, robot, _ = one
    active = await _dispatch(q, "A")
    for name in ("B", "C", "D"):
        assert (await _dispatch(q, name))["status"] == "queued"
    robot.default_deploy = {"ok": False, "error": "route_executor 未成功啟動"}

    depth = {"now": 0, "max": 0}
    original = q._dequeue_next

    async def counting(robot_id):
        depth["now"] += 1
        depth["max"] = max(depth["max"], depth["now"])
        try:
            await original(robot_id)
        finally:
            depth["now"] -= 1

    monkeypatch.setattr(q, "_dequeue_next", counting)
    await q.on_route_report({"run_id": active["run_id"], "event": "completed"})

    assert depth["max"] == 1                       # 修法前＝每失敗一筆多一層
    assert len(robot.deployed) == 4                # A ＋ B/C/D 各一次
    assert q.get_status()["queue"] == []


@pytest.mark.asyncio
async def test_watcher_reconciles_robots_in_parallel(two):
    """對帳含 Jupyter 來回（1–3 秒），N 台序列相加會把整輪 tick 拖長。"""
    q, robot, _ = two
    first = await _dispatch(q, "A")                # r1
    second = await _dispatch(q, "B")               # r2
    await _make_stale(first["run_id"])
    await _make_stale(second["run_id"])
    robot.executor_running = True                  # 兩台都還在跑，狀態不變
    robot.probe_release = threading.Event()

    ticking = asyncio.create_task(q.tick())
    try:
        await until(lambda: len(robot.probes) == 2)   # 序列探測時只會有一發
    finally:
        robot.probe_release.set()
        await ticking

    assert sorted(robot.probes) == ["1.2.3.4", "1.2.3.5"]
    assert q.get_status()["active"] == {"r1": first["run_id"], "r2": second["run_id"]}


# ── started_at 語意 / notify-only 守衛 / 釘機刪除守衛 ──────────────────────

@pytest.mark.asyncio
async def test_started_at_is_stamped_at_deploy_not_at_enqueue(one):
    """`started_at` 是出發時刻。建立時先寫一個值只為 queued 排序，部署時必須蓋掉——
    不然 `run_max_duration_s` 量到的是「排隊＋執行」，排久一點的就被上限誤殺。"""
    q, robot, sink = one
    q.set_run_max_duration(1800)
    active = await _dispatch(q, "A")
    waiting = await _dispatch(q, "B")
    db = db_conn.get_db()
    await db.execute(                              # B 在佇列裡等了 40 分鐘
        "UPDATE route_runs SET started_at = datetime('now', '-40 minutes') WHERE id = ?",
        (waiting["run_id"],))
    await db.commit()

    await q.on_route_report({"run_id": active["run_id"], "event": "completed"})
    assert await status(waiting["run_id"]) == "offline_running"

    await _make_stale(waiting["run_id"])           # 心跳斷 → watcher 去問機器人
    robot.executor_running = True                  # 行程還在＝正常跑著

    await q.tick()

    assert await status(waiting["run_id"]) == "offline_running"   # 沒被上限誤殺
    assert robot.stopped == []
    assert [n for n in sink.notices if "未結束" in n] == []


@pytest.mark.asyncio
async def test_notify_only_event_for_unknown_run_is_dropped(one):
    """白名單事件繞過守衛（它要穿過凍結窗），查無此 run 這道得自己擋——不然任何
    LAN 端都能用假 run_id 洗 Telegram 推播與系統紀錄。"""
    q, _, sink = one

    result = await q.on_route_report({"run_id": "nope", "event": "shelf_left_behind",
                                      "zone": "東廊"})

    assert result == {"ok": False, "error": "Run not found"}
    assert sink.notices == [] and sink.broadcasts == []
    async with db_conn.get_db().execute("SELECT COUNT(*) FROM action_logs") as cursor:
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_shelf_left_behind_still_notifies_for_a_real_run(one):
    """真 run（含已收束的）照舊放行——守衛擋的只有查無此 run。"""
    q, _, sink = one
    rid = (await _dispatch(q))["run_id"]
    await q.cancel(rid)

    assert (await q.on_route_report({"run_id": rid, "event": "shelf_left_behind",
                                     "zone": "東廊"})) == {"ok": True, "notified": True}
    assert "「東廊」" in sink.notices[-1]


@pytest.mark.asyncio
async def test_has_pinned_queued_reports_runs_waiting_for_one_robot(two):
    """刪機器人前要問得到：佇列裡釘住它的 run 在刪掉後永遠出不了隊。"""
    q, _, _ = two
    await _dispatch(q, "A", pinned_robot_id="r1")   # 佔住 r1
    await _dispatch(q, "B", pinned_robot_id="r1")   # 排隊，釘 r1

    assert q.has_pinned_queued("r1") is True
    assert q.has_pinned_queued("r2") is False       # 沒釘、也沒人在等它


@pytest.mark.asyncio
async def test_stop_move_retries_rides_the_deployed_config(one):
    """settings 表的 stop_move_retries 隨 config 下發；沒設＝1、超界夾到 5。"""
    q, robot, _ = one
    await _dispatch(q, "A")
    await until(lambda: robot.deployed)
    assert robot.deployed[-1][1]["stop_move_retries"] == 1

    db = db_conn.get_db()
    await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES "
                     "('stop_move_retries', '9')")
    await db.commit()
    assert (await q._run_policy())["stop_move_retries"] == 5
