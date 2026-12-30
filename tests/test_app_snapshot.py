"""app 資料快照驗收（斷電韌性）：app.db 的世代快照與手動／狀態／下載端點。

存代機制本身（原子代、去重、輪替）與 z2m 共用同一個 `SnapshotStore`，已由
tests/test_z2m_snapshot.py 驗過；這裡只驗 app 專屬的部分：熱 DB 的一致副本、
寫入端點觸發面、端點形狀。
"""

import asyncio
import io
import json
import sqlite3
import tarfile
import threading

import pytest
import pytest_asyncio
from fastapi import HTTPException

from routers import snapshot as snapshot_api
from services import app_snapshot as app_snapshot_mod
from services.app_snapshot import AppSnapshotService, app_snapshot


def _db(path, rows=("A",)):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    con.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
    con.commit()
    con.close()


@pytest.fixture
def svc(tmp_path):
    data, snaps = tmp_path / "data", tmp_path / "snaps"
    data.mkdir()
    _db(data / "app.db")
    service = AppSnapshotService()
    service.configure(str(data), str(snaps))
    return service


# ── 存代 ──────────────────────────────────────────────────────────────────

def test_disabled_without_snapshot_dir(tmp_path):
    """本機 dev／測試沒設 APP_SNAPSHOT_DIR：一律 no-op。"""
    service = AppSnapshotService()
    service.configure(str(tmp_path), "")
    assert not service.enabled
    assert service.take("manual") is None
    service.notify_changed()              # 沒有 event loop 也不能爆
    assert service.status()["enabled"] is False


def test_take_captures_a_consistent_db(svc, tmp_path):
    gen = tmp_path / "snaps" / svc.take("manual")["gen"]
    assert sorted(p.name for p in gen.iterdir()) == ["app.db", "meta.json"]

    # VACUUM INTO 產的副本是完整可開的 DB（直接 copy 熱檔會拿到撕裂的檔）
    con = sqlite3.connect(str(gen / "app.db"))
    assert con.execute("SELECT v FROM t").fetchall() == [("A",)]
    con.close()
    assert not list((tmp_path / "snaps").glob("*.vacuum"))   # 中繼檔已清掉


def test_take_skips_when_nothing_changed(svc, tmp_path):
    assert svc.take("manual") is not None
    assert svc.take("periodic") is None

    _db(tmp_path / "data" / "app.db", rows=("B",))
    assert svc.take("periodic") is not None
    assert len(list((tmp_path / "snaps").glob("gen-*"))) == 2


def test_take_records_error_without_raising(tmp_path):
    """data/ 是空的（首次啟動）：記 last_error，不拋。"""
    service = AppSnapshotService()
    service.configure(str(tmp_path / "data"), str(tmp_path / "snaps"))
    assert service.enabled                 # data/ 不存在也會被建起來
    assert service.take("manual") is None
    assert "沒有可快照的檔案" in service.status()["last_error"]


# ── 觸發面 ───────────────────────────────────────────────────────────────

def test_notify_changed_debounces_then_takes(svc, tmp_path, monkeypatch):
    """一次操作可能連打好幾個寫入端點——去抖後只存一代，且是最後的內容。"""
    monkeypatch.setattr(app_snapshot_mod, "DEBOUNCE_S", 0.01)

    async def _flow():
        svc.notify_changed()
        svc.notify_changed()
        _db(tmp_path / "data" / "app.db", rows=("B",))
        await asyncio.sleep(0.15)

    asyncio.run(_flow())

    gens = list((tmp_path / "snaps").glob("gen-*"))
    assert len(gens) == 1
    con = sqlite3.connect(str(gens[0] / "app.db"))
    assert con.execute("SELECT v FROM t").fetchall() == [("A",), ("B",)]
    con.close()


def test_periodic_takes_a_generation(svc, tmp_path, monkeypatch):
    """定期那條抓的是不經寫入端點的變動（run 帳、有人直接改檔）。"""
    monkeypatch.setattr(app_snapshot_mod, "PERIODIC_S", 0.01)

    async def _flow():
        svc.start_periodic()
        await asyncio.sleep(0.1)
        svc._periodic.cancel()

    asyncio.run(_flow())
    gens = list((tmp_path / "snaps").glob("gen-*"))
    assert len(gens) == 1     # 內容沒再變，之後幾輪不會 churn 出新代
    assert json.loads((gens[0] / "meta.json").read_text())["reason"] == "periodic"


# ── 端點 ─────────────────────────────────────────────────────────────────

@pytest.fixture
def snapshot_api_env(tmp_path):
    """把全域 app 快照實例接到 tmp（routers/snapshot.py 讀的是那一個）。"""
    data, snaps = tmp_path / "app-data", tmp_path / "app-snaps"
    data.mkdir()
    _db(data / "app.db")
    app_snapshot.configure(str(data), str(snaps))
    yield
    app_snapshot.configure("", "")


def test_status_covers_both_stores():
    body = asyncio.run(snapshot_api.snapshot_status())
    assert set(body) == {"app", "z2m"}
    assert body["app"]["enabled"] is False       # 測試環境未設 env → 停用
    assert set(body["app"]) == {"enabled", "last_snapshot", "generations",
                                "last_error", "last_restore"}


def test_take_then_status_and_download(snapshot_api_env):
    body = asyncio.run(snapshot_api.snapshot_take())
    assert set(body) == {"app", "z2m"}
    assert body["app"]["reason"] == "manual"
    assert body["z2m"] is None                   # 未啟用

    status = asyncio.run(snapshot_api.snapshot_status())["app"]
    assert status["enabled"] is True and status["generations"] == 1

    resp = asyncio.run(snapshot_api.snapshot_download())
    assert resp.media_type == "application/gzip"
    assert body["app"]["gen"] in resp.headers["content-disposition"]
    names = tarfile.open(fileobj=io.BytesIO(resp.body)).getnames()
    assert f"{body['app']['gen']}/app.db" in names


def test_take_rejects_unknown_target():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(snapshot_api.snapshot_take(target="nope"))
    assert exc.value.status_code == 400


def test_download_without_generation_is_404():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(snapshot_api.snapshot_download())
    assert exc.value.status_code == 404


# ── 觸發面：寫入端點（PLAN §3.2） ─────────────────────────────────────────

@pytest_asyncio.fixture
async def write_endpoints(db, monkeypatch):
    """把 5 個 router 的寫入端點接上 tmp DB，並記錄 notify_changed 的呼叫。

    router 都 `from services.app_snapshot import app_snapshot` 綁到同一個實例，
    所以換掉實例上的方法就攔得到全部呼叫點。
    """
    import main
    from routers import bindings, buttons, robots, routes, settings

    main._state.clear()
    main._state.update({"db": db})
    await db.execute("INSERT INTO buttons (id, ieee_addr, paired_at) "
                     "VALUES (1, '0xabc', datetime('now'))")
    await db.commit()
    calls = []
    monkeypatch.setattr(app_snapshot, "notify_changed", lambda: calls.append(1))
    yield calls, (bindings, buttons, robots, routes, settings)
    main._state.clear()


@pytest.mark.asyncio
async def test_every_write_endpoint_takes_a_snapshot(write_endpoints):
    """改機器人／模板／按鈕／綁定／設定都要存代——少一處，現場就會在下一次斷電
    後掉回 24 小時前的那一代，而且完全沒有症狀。"""
    calls, (bindings, buttons, robots, routes, settings) = write_endpoints
    stops = [routes.StopItem(name="護理站A")]

    await robots.create_robot(robots.RobotCreate(name="K1", ip="1.2.3.4"))
    await robots.update_robot("K1", robots.RobotUpdate(name="K1", ip="1.2.3.5"))
    template = await routes.create_template(routes.TemplateCreate(
        name="補貨", route_type="location", stops=stops))
    await routes.update_template(template["id"], routes.TemplateUpdate(
        name="補貨（改）", route_type="location", stops=stops))
    await routes.delete_template(template["id"])
    await buttons.update_button(1, buttons.ButtonUpdate(name="床頭"))
    await bindings.update_bindings(1, bindings.BindingsUpdate(
        single=bindings.BindingAction(action="cancel_active")))
    await settings.update_pi_url(settings.PiUrlConfig(url="http://pi:8530"))
    await buttons.delete_button(1)
    await robots.delete_robot("K1")

    assert len(calls) == 10


@pytest.mark.asyncio
async def test_reads_and_rejected_writes_take_no_snapshot(write_endpoints):
    calls, (bindings, buttons, robots, routes, settings) = write_endpoints

    await robots.list_robots()
    await routes.list_templates()
    with pytest.raises(HTTPException):
        await routes.delete_template("no-such-template")
    with pytest.raises(HTTPException):
        await robots.create_robot(robots.RobotCreate(name="  ", ip="1.2.3.4"))

    assert calls == []


# ── 檔名與併發 ────────────────────────────────────────────────────────────

def test_snapshot_follows_the_configured_db_name(tmp_path):
    """DB_PATH 不是 data/app.db 時（現場改過路徑）快照不得寫死檔名——存不到就
    每次都 `沒有可快照的檔案`，UI 一路紅著卻沒有任何一代。"""
    data, snaps = tmp_path / "data", tmp_path / "snaps"
    data.mkdir()
    _db(data / "sigma.db")
    service = AppSnapshotService()
    service.configure(str(data), str(snaps), "sigma.db")

    gen = tmp_path / "snaps" / service.take("manual")["gen"]

    assert sorted(p.name for p in gen.iterdir()) == ["meta.json", "sigma.db"]
    con = sqlite3.connect(str(gen / "sigma.db"))
    assert con.execute("SELECT v FROM t").fetchall() == [("A",)]
    con.close()


def test_concurrent_takes_never_store_a_broken_db(svc, tmp_path):
    """去抖那條與手動 take 會同時進 to_thread：共用的 `.vacuum` 暫存檔路徑讓兩邊
    互刪 inode，存進代裡的就是截斷的 DB（或整批失敗）。"""
    _db(tmp_path / "data" / "app.db", rows=[f"row-{i}" for i in range(500)])
    workers = 6
    barrier = threading.Barrier(workers)

    def take(i):
        barrier.wait()
        svc.take(f"manual-{i}")

    threads = [threading.Thread(target=take, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    gens = list((tmp_path / "snaps").glob("gen-*"))
    assert gens, "一代都沒存成"
    for gen in gens:
        con = sqlite3.connect(str(gen / "app.db"))
        try:
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert len(con.execute("SELECT v FROM t").fetchall()) == 501
        finally:
            con.close()
    assert svc.status()["last_error"] is None
    assert list((tmp_path / "snaps").glob("*.vacuum*")) == []   # 暫存檔沒留下
