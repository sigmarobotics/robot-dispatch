"""機器回報 ingest token。

鎖住三件事：
1. token 首次啟動自動生成（uuid4 hex）並落地，重啟沿用（換 token 會讓在途腳本失效）。
2. 派工時 token 隨 report_url 下發（`/api/routes/offline/report?t=`，寫進執行器的
   config.json）。
3. 回報端點驗 query `t`；灰度開關 `ingest_token_required` 預設 false——不符只記
   warning 照收（升級瞬間在途的舊腳本還沒帶 token，一律 401 會讓進行中任務的事件全
   丟），切 true 才真的擋 401。

端點那半跑真的 lifespan（TestClient）＋mock deployer，DB 走 tmp DB_PATH。
"""

import logging
import os
import sys

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import main  # noqa: E402

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402
from services import deployer, executor_config  # noqa: E402

STOPS = [{"name": "護理站A"}, {"name": "護理站B"}]

# lifespan 在 OFFLINE_MOCK_DEPLOYER=1 下呼叫的 `_install_fake_robot_calls()` 是裸模組
# 屬性指派、永不還原——不接回去的話整個 pytest session 之後的 services.deployer 都是
# 假的（test_deployer.py 目前只靠檔名排序在前面才沒被波及）。
MOCKED_DEPLOYER_FUNCS = ("deploy", "any_executor_running", "signal_cancel", "stop",
                         "kill_orphans", "kill_run", "check_playground")


def _prepare_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SOUNDS_DIR", str(tmp_path / "sounds"))
    monkeypatch.setenv("OFFLINE_MOCK_DEPLOYER", "1")
    monkeypatch.delenv("MQTT_HOST", raising=False)
    # monkeypatch 記下原值，teardown 時換回真函式。
    for name in MOCKED_DEPLOYER_FUNCS:
        monkeypatch.setattr(deployer, name, getattr(deployer, name))


# ─── 端點驗證：TestClient（跑真 lifespan，token 由啟動流程生成）────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    _prepare_env(tmp_path, monkeypatch)
    with TestClient(main.app) as c:
        yield c


def _token(client) -> str:
    """DB 裡真正的 token（settings API 只給尾四碼）。"""
    import sqlite3
    path = os.environ["DB_PATH"]
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'ingest_token'").fetchone()
    return row[0] if row else ""


def _report(client, token=None):
    url = "/api/routes/offline/report" + (f"?t={token}" if token is not None else "")
    return client.post(url, json={"run_id": "no-such-run", "event": "moving"})


def test_startup_generates_token(client):
    token = _token(client)
    assert len(token) == 32 and int(token, 16) >= 0        # uuid4().hex


def test_existing_token_is_not_regenerated(tmp_path, monkeypatch):
    """重啟沿用：換 token 會讓在途腳本的回報全被擋。

    兩段各自完整 startup／shutdown（不巢狀）：巢狀啟第二個 lifespan 會覆寫
    database.connection 的全域連線與 checkpoint task，內層 shutdown 關掉 DB 之後，
    外層那個 client 就打在已關閉的連線上。
    """
    _prepare_env(tmp_path, monkeypatch)
    with TestClient(main.app) as first:
        token = _token(first)
    with TestClient(main.app) as second:
        assert _token(second) == token


def test_token_is_masked_in_settings_api(client):
    real = _token(client)
    body = client.get("/api/settings/ingest").json()
    assert body == {"required": False, "token_tail": f"…{real[-4:]}"}


@pytest.mark.parametrize("required", [False, True])
def test_correct_token_accepted(client, required):
    client.put("/api/settings/ingest", json={"required": required})
    assert _report(client, _token(client)).status_code == 200


@pytest.mark.parametrize("token", ["wrong-token", ""])
def test_bad_token_blocked_when_required(client, token):
    client.put("/api/settings/ingest", json={"required": True})
    resp = _report(client, token)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "invalid ingest token"


def test_missing_query_blocked_when_required(client):
    """在途舊腳本完全不帶 ?t=——切 true 之後就該被擋。"""
    client.put("/api/settings/ingest", json={"required": True})
    assert _report(client).status_code == 401


def test_bad_token_passes_with_warning_when_not_required(client, caplog):
    """灰度預設：不符只記 warning 照收，回報照樣進佇列。"""
    assert client.get("/api/settings/ingest").json()["required"] is False
    with caplog.at_level(logging.WARNING, logger="routers.routes"):
        assert _report(client, "wrong-token").status_code == 200
        assert _report(client).status_code == 200           # 完全不帶也放行
    warnings = [r.message for r in caplog.records if "[Ingest]" in r.message]
    assert len(warnings) == 2
    assert "/api/routes/offline/report" in warnings[0]


def test_no_token_configured_accepts_everything(client):
    """settings 沒 token＝無從驗證，一律放行，required 也不例外。"""
    import sqlite3
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        conn.execute("UPDATE settings SET value = '' WHERE key = 'ingest_token'")
    client.put("/api/settings/ingest", json={"required": True})
    assert _report(client, "anything").status_code == 200


# ─── URL 組裝：派工時把 token 下發給執行器 ───────────────────────────────────

@pytest_asyncio.fixture
async def queue(monkeypatch, tmp_path):
    q, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),))
    yield q, robot
    await q.stop_watcher()
    await db_conn.disconnect()


async def _set_token(value):
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO settings (key, value) VALUES ('ingest_token', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))
    await db.commit()


@pytest.mark.asyncio
async def test_route_report_url_carries_token(queue):
    q, robot = queue
    await _set_token("tok123")

    await q.dispatch(stops=STOPS, route_type="location", total_laps=1)

    assert robot.deployed[0][1]["report_url"] == \
        "http://localhost:8530/api/routes/offline/report?t=tok123"


@pytest.mark.asyncio
async def test_route_report_url_without_token_is_unchanged(queue):
    """token 未生成時維持舊 URL（不留一個空的 ?t=）。"""
    q, robot = queue

    await q.dispatch(stops=STOPS, route_type="location", total_laps=1)

    assert robot.deployed[0][1]["report_url"] == \
        "http://localhost:8530/api/routes/offline/report"


def test_builder_embeds_token_verbatim():
    config = executor_config.build_route(
        run_id="r1", stops=STOPS, route_type="location", shelf_name="",
        default_timeout=60, total_laps=1, pi_url="http://localhost:8530",
        grpc_address="100.94.1.1:26400", ingest_token="abc99")
    assert config["report_url"].endswith("/api/routes/offline/report?t=abc99")
