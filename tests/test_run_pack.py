"""run pack（一趟一包驗證證據）與收尾期限的驗收。

機器人端：執行器在三條結束路徑（跑完／取消／失敗）都要落地
`<RUN_PACK_DIR>/<run_id>/run.json`，終態回報夾帶整包、取消路徑另 POST 一發；指紋一律
自己打 raw stub 並優雅降級（機器人上的 kachaka_api 可能比 3.17.5 舊，digest 那兩支可能
不存在）。收尾對機器人的每個等待都有期限（HIL 2026-09-25／26 的殭屍就是差這一層）。

Pi 端：回報夾帶的 run pack 在帳本守衛**之前**就落地（取消凍結窗會把遲到的事件整包丟
掉，但證據正是取消那一趟最該留下的），並由 `/api/runs` 讀回來。
"""

import json
import os
import sys
import urllib.request

import pytest
from fastapi.testclient import TestClient
from kachaka_api.generated import kachaka_api_pb2 as pb2

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import main  # noqa: E402

from helpers import command_stub, executor_harness  # noqa: E402
from services import deployer, executor_config, run_packs  # noqa: E402

PI_URL = "http://pi:8530"
STOPS = [{"name": "護理站A"}]
POLICY = {"target": "demo-pi", "verifies": ["CASE-071"],
          "code": {"sha": "abc1234", "image": "ups:it20"}}

# 指紋的假答案（欄位名對著本機已裝的 kachaka-api 3.17.5 驗過）
FP = {
    "GetRobotSerialNumber": pb2.GetRobotSerialNumberResponse(serial_number="SN-1"),
    "GetRobotVersion": pb2.GetRobotVersionResponse(version="3.18.1"),
    "GetCurrentMapId": pb2.GetCurrentMapIdResponse(id="map-1"),
    "GetMapList": pb2.GetMapListResponse(
        map_list_entries=[pb2.MapListEntry(id="map-1", name="7F")]),
    "GetLocationsDigest": pb2.GetLocationsDigestResponse(
        locations=[pb2.LocationDigest(id="L2", name="護理站B", type=1),
                   pb2.LocationDigest(id="L1", name="護理站A", type=1)]),
    "GetShelvesDigest": pb2.GetShelvesDigestResponse(
        shelves=[pb2.ShelfDigest(id="S1", name="送貨架")]),
    "GetAutoHomingEnabled": pb2.GetAutoHomingEnabledResponse(enabled=False),
    "GetManualControlEnabled": pb2.GetManualControlEnabledResponse(enabled=False),
    "GetSpeakerVolume": pb2.GetSpeakerVolumeResponse(volume=7),
    "GetLocations": pb2.GetLocationsResponse(locations=[
        pb2.Location(id="L1", name="護理站A", undock_shelf_aligning_to_wall=True,
                     ignore_voice_recognition=True)]),
    "GetShelves": pb2.GetShelvesResponse(shelves=[
        pb2.Shelf(id="S1", name="送貨架",
                  speed_mode=pb2.ShelfSpeedMode.Value("SHELF_SPEED_MODE_LOW"))]),
}


class Stub(command_stub.CommandStub):
    """指令 stub ＋ 指紋那幾支唯讀 RPC（`missing` 裡的當作舊韌體沒有）。"""

    def __init__(self, client, missing=()):
        super().__init__(client)
        self._missing = set(missing)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in FP and name not in self._missing:
            return lambda request, timeout=None: FP[name]
        return super().__getattr__(name)


class FakeClient:
    def __init__(self, addr):
        self.addr = addr
        self.moves = []
        self.auto_homing = True
        self.carrying = ""
        command_stub.attach(self)
        self.stub = Stub(self)

    def get_robot_serial_number(self):
        return "SN-1"

    def get_moving_shelf_id(self):
        return self.carrying

    def update_resolver(self):
        pass

    def set_auto_homing_enabled(self, enable):
        self.auto_homing = enable

    def cancel_command(self):
        self.moves.append(("cancel",))

    class resolver:
        @staticmethod
        def resolve_shelf_id_or_name(name):
            return command_stub.SHELF_ID_PREFIX + name

        @staticmethod
        def resolve_location_id_or_name(name):
            return name


class FakePi:
    def __init__(self):
        self.posts = []

    def urlopen(self, req, timeout=5):
        self.posts.append(json.loads(req.data.decode()))
        return _Response({"ok": True})

    def events(self):
        return [p["event"] for p in self.posts]

    def of(self, event):
        return [p for p in self.posts if p["event"] == event]


class _Response:
    def __init__(self, body):
        self._body = body

    def read(self):
        return json.dumps(self._body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_LOADED = []


@pytest.fixture(autouse=True)
def _reap_executor_threads():
    yield
    while _LOADED:
        namespace = _LOADED.pop()
        for name in ("_watch_stop", "_imu_stop"):
            namespace[name].set()


def _load(monkeypatch, policy=None, missing=(), route_type="location"):
    pi = FakePi()
    monkeypatch.setattr(urllib.request, "urlopen", pi.urlopen)
    cfg = executor_config.build_route(
        run_id="route-1", stops=STOPS, route_type=route_type, shelf_name="S1",
        default_timeout=1, total_laps=1, pi_url=PI_URL,
        grpc_address="100.94.1.1:26400")
    cfg.update(POLICY)
    cfg.update(policy or {})
    namespace = executor_harness.load(
        monkeypatch, "route_executor", cfg,
        lambda addr: _client(addr, missing), pb2=pb2)
    _LOADED.append(namespace)
    namespace["CLEANUP_POLL_SEC"] = 0.001
    return namespace, namespace["client"], pi


def _client(addr, missing):
    client = FakeClient(addr)
    client.stub = Stub(client, missing)
    return client


def _exit_raises(monkeypatch):
    def _fake_exit(code):
        raise SystemExit(code)
    monkeypatch.setattr(os, "_exit", _fake_exit)


def _written(namespace):
    path = os.path.join(os.environ["KIOSK_RUN_PACK_DIR"],
                        namespace["RUN_ID"], "run.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ── 機器人端：三條路徑都落地 ─────────────────────────────────────────────────

def test_completed_run_pack_lands_on_the_robot_and_rides_the_report(monkeypatch):
    """跑完：run.json 落在機器人上，整包同時夾在必達的終態回報裡。"""
    ns, _client_, pi = _load(monkeypatch)

    ns["try_report"]("completed", retries=0)

    pack = pi.of("completed")[0]["run_pack"]
    assert pack == _written(ns)                       # 送出的與落地的是同一包
    assert pack["run_id"] == "route-1" and pack["class"] == "field"
    assert pack["actor"] == "route_executor"
    assert pack["target"] == "demo-pi"
    assert pack["verifies"] == ["CASE-071"]
    assert pack["code"] == {"sha": "abc1234", "image": "ups:it20"}
    assert pack["outcome"] == {"CASE-071": "pass"}
    assert pack["manual"] == {"safety_mode": None, "speed_profile": None}
    assert pack["evidence"] == [] and "completed" in pack["note"]


def test_failed_run_pack_marks_every_verified_finding_fail(monkeypatch):
    ns, _client_, pi = _load(monkeypatch)

    ns["try_report"]("failed", retries=0, error="return_shelf failed")

    assert pi.of("failed")[0]["run_pack"]["outcome"] == {"CASE-071": "fail"}


def test_cancelled_run_pack_is_posted_on_its_own(monkeypatch):
    """取消路徑：Pi 端自標 cancelled、執行器不回終態，證據只剩這一發 run_pack。

    結局不明＝inconclusive：ingest 不得把一趟被人按停的任務算成 finding 的驗證。
    """
    ns, _client_, pi = _load(monkeypatch)
    _exit_raises(monkeypatch)

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert pi.events() == ["run_pack"]                # 終態事件一則都不回
    pack = pi.of("run_pack")[0]["run_pack"]
    assert pack == _written(ns)
    assert pack["outcome"] == {"CASE-071": "inconclusive"}
    assert "cancelled" in pack["note"]


def test_a_failed_auto_homing_restore_rides_the_last_post(monkeypatch):
    """還原失敗：最後那一發帶 auto_homing_restored=false（現場沒有別的跡象）。"""
    ns, client, pi = _load(monkeypatch)
    _exit_raises(monkeypatch)
    ns["_auto_homing_disable"]()

    def _boom(enable):
        raise OSError("grpc unavailable")

    client.set_auto_homing_enabled = _boom
    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    last = pi.of("run_pack")[-1]
    assert last["auto_homing_restored"] is False
    assert "auto-homing 未還原" in last["run_pack"]["note"]
    assert last["run_pack"]["robot"]["auto_homing"] is False    # 沒還原就不改讀到的值


def test_completed_pack_records_the_restored_auto_homing(monkeypatch):
    """kiosk HIL 2026-09-30：完成路徑的包在還原之前就隨終態回報送出（記到
    false）。退場還原成功後把 robot.auto_homing 對齊還原值，重寫落地檔並補送一發。"""
    ns, _client_, pi = _load(monkeypatch)
    _exit_raises(monkeypatch)
    calls = []
    real = ns["fingerprint"]
    ns["fingerprint"] = lambda: calls.append(1) or real()
    ns["_auto_homing_disable"]()

    ns["try_report"]("completed", retries=0)
    assert pi.of("completed")[0]["run_pack"]["robot"]["auto_homing"] is False
    with pytest.raises(SystemExit):
        ns["_leave"]("completed")

    assert len(calls) == 1                                  # 沒有重打 11 支 RPC
    assert _written(ns)["robot"]["auto_homing"] is True
    last = pi.of("run_pack")[-1]["run_pack"]
    assert last["robot"]["auto_homing"] is True and last == _written(ns)


def test_cancelled_pack_ignores_the_stale_read_after_restore(monkeypatch):
    """kiosk HIL 2026-09-30：「設完立刻讀」會讀到舊值——還原成功就以還原值為準。"""
    ns, _client_, pi = _load(monkeypatch)
    _exit_raises(monkeypatch)
    ns["_auto_homing_disable"]()

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert len(pi.of("run_pack")) == 1
    assert pi.of("run_pack")[0]["run_pack"]["robot"]["auto_homing"] is True
    assert _written(ns)["robot"]["auto_homing"] is True


# ── 機器人端：指紋 ──────────────────────────────────────────────────────────

def test_fingerprint_reads_every_behaviour_affecting_setting(monkeypatch):
    ns, _client_, _pi_ = _load(monkeypatch)

    fp = ns["fingerprint"]()

    assert fp["partial"] == []
    assert fp["serial"] == "SN-1" and fp["fw"] == "3.18.1"
    assert fp["map_id"] == "map-1" and fp["map_name"] == "7F"
    assert fp["auto_homing"] is False and fp["manual_control"] is False
    assert fp["speaker_volume"] == 7
    # digest 兩支回的是清單不是雜湊：這裡按 id 排序後才 sha1（伺服器端重排不算變更）
    assert len(fp["locations_digest"]) == 40 and len(fp["shelves_digest"]) == 40
    # digest 的盲區：點位旗標與層架速度模式改了，id／name 都不動
    assert fp["location_flags"]["護理站A"] == {
        "undock_shelf_aligning_to_wall": True,
        "undock_shelf_avoiding_obstacles": False,
        "ignore_voice_recognition": True}
    assert fp["shelf_flags"]["送貨架"]["speed_mode"] == "SHELF_SPEED_MODE_LOW"


def test_fingerprint_is_stable_when_the_server_reorders_the_digest(monkeypatch):
    ns, _client_, _pi_ = _load(monkeypatch)
    first = ns["fingerprint"]()["locations_digest"]

    monkeypatch.setitem(FP, "GetLocationsDigest", pb2.GetLocationsDigestResponse(
        locations=list(reversed(list(FP["GetLocationsDigest"].locations)))))

    assert ns["fingerprint"]()["locations_digest"] == first


def test_fingerprint_degrades_when_an_rpc_is_missing(monkeypatch):
    """機器人上的 kachaka_api 可能比 3.17.5 舊：缺的那一欄回 None 並進 partial，
    不讓整包指紋沉掉（ingest 端把 partial 當「raw 有洞」，不是反證）。"""
    ns, _client_, _pi_ = _load(monkeypatch,
                               missing=("GetShelvesDigest", "GetSpeakerVolume"))

    fp = ns["fingerprint"]()

    assert fp["shelves_digest"] is None and fp["speaker_volume"] is None
    assert sorted(fp["partial"]) == ["shelves_digest", "speaker_volume"]
    assert fp["serial"] == "SN-1"                     # 其餘照樣讀得到


# ── 機器人端：收尾期限 ──────────────────────────────────────────────────────

def test_a_cleanup_step_that_never_finishes_is_cancelled_and_the_process_exits(
        monkeypatch):
    """收尾的每一步都有期限。逾時＝log、cancel_command、然後無條件退場——HIL 那兩個
    殭屍（4.5／6 分鐘，只能 pkill -9）就是因為 blocking return_home 沒有期限。"""
    ns, client, _pi_ = _load(monkeypatch)
    _exit_raises(monkeypatch)
    ns["arm_cleanup_deadline"](0.0)                   # 預算用盡
    ns["set_cleanup_bail"](lambda step: os._exit(0))

    def _never_finish(request, timeout=None):
        response = command_stub.CommandStub.StartCommand(client.stub, request, timeout)
        client.stub._pending.clear()                  # 指令不回結果
        return response

    monkeypatch.setattr(client.stub, "StartCommand", _never_finish)
    monkeypatch.setattr(client.stub, "GetCommandState",
                        lambda request, timeout=None: pb2.GetCommandStateResponse(
                            metadata=pb2.Metadata(cursor=1),
                            state=command_stub.RUNNING,
                            command=pb2.Command()))   # 機器人一直在動

    with pytest.raises(SystemExit):
        ns["bounded_command"]("return_home", label="return_home")

    assert client.moves == [("return_home",), ("cancel",)]


def _no_result_and_idle(monkeypatch, client):
    """指令受理了但結果永遠不發佈，而狀態一路回「閒置」（PENDING＋空 command）。

    這同時模擬兩件實測：3.18.1 對被他方覆蓋的指令不一定發佈結果（10001 只有時出現），
    以及下令到韌體真的起步之間（空車 0.9–1.3 s、載架 1.2–2.1 s、偶有 3.5 s，
    `cancel_command` 之後 7 s）狀態還是舊的那個閒置。
    """
    def _start(request, timeout=None):
        response = command_stub.CommandStub.StartCommand(client.stub, request, timeout)
        client.stub._pending.clear()
        return response

    monkeypatch.setattr(client.stub, "StartCommand", _start)
    monkeypatch.setattr(client.stub, "GetCommandState",
                        lambda request, timeout=None: pb2.GetCommandStateResponse(
                            metadata=pb2.Metadata(cursor=1),
                            state=command_stub.PENDING, command=pb2.Command()))


def test_a_cleanup_step_is_not_abandoned_during_the_start_up_pause(monkeypatch):
    """起步前的閒置不算「這一步結束了」。

    照 3 × CLEANUP_POLL_SEC（1.5 秒）就判閒置的話，收尾第一步會在機器人起步前被判
    success=False——取消路徑於是就地 undock、把層架擱在走廊，正是這層防護要消滅的結局。
    """
    ns, client, _pi_ = _load(monkeypatch)
    _exit_raises(monkeypatch)
    _no_result_and_idle(monkeypatch, client)
    ns["CLEANUP_SETTLE_SEC"] = 60.0                   # 起步窗還沒過
    ns["arm_cleanup_deadline"](0.05)                  # 只剩總上限能結束這一步
    ns["set_cleanup_bail"](lambda step: os._exit(0))

    with pytest.raises(SystemExit):
        ns["bounded_command"]("return_shelf", shelf_id="S1", label="return_shelf")

    assert client.moves == [("return_shelf", "S1"), ("cancel",)]


def test_a_cleanup_step_counts_as_ended_once_it_is_idle_past_the_pause(monkeypatch):
    """起步窗過了、還是閒置、結果也沒發佈＝這一步結束了：不能再等下去（HIL 的殭屍）。"""
    ns, client, _pi_ = _load(monkeypatch)
    _no_result_and_idle(monkeypatch, client)
    ns["CLEANUP_SETTLE_SEC"] = 0.0
    ns["arm_cleanup_deadline"](30.0)

    result = ns["bounded_command"]("return_home", label="return_home")

    assert result.success is False
    assert client.moves == [("return_home",)]         # 沒有 cancel：不是逾時退場


# ── 機器人端：一趟一包（退場不得重組） ────────────────────────────────────────

def test_the_exit_sequence_reuses_the_pack_the_terminal_report_carried(monkeypatch):
    """指紋是 11 支 RPC（各 3 秒上限＝最壞 33 秒），而退場預算只有幾十秒；重組還會讓
    Pi 收下的那一包與機器人上的那一包不一致（同一個 run_id 兩份不同的證據）。"""
    ns, _client_, pi = _load(monkeypatch)
    _exit_raises(monkeypatch)
    calls = []
    real = ns["fingerprint"]
    ns["fingerprint"] = lambda: calls.append(1) or real()

    ns["try_report"]("completed", retries=0)
    with pytest.raises(SystemExit):
        ns["_leave"]("completed")

    assert len(calls) == 1
    assert pi.of("completed")[0]["run_pack"] == _written(ns)


def test_a_cleanup_timeout_note_is_appended_to_the_pack_on_the_robot(monkeypatch):
    """沿用整包不等於丟掉退場才知道的事：收尾是哪一步逾時要接在 note 後面並重寫落地檔。"""
    ns, _client_, _pi_ = _load(monkeypatch)
    _exit_raises(monkeypatch)
    ns["try_report"]("failed", retries=0, error="boom")

    with pytest.raises(SystemExit):
        ns["_leave"]("failed", "收尾逾時：return_home")

    assert "收尾逾時：return_home" in _written(ns)["note"]


# ── Pi 端：落地與讀回 ───────────────────────────────────────────────────────

PACK = {"run_id": "route-9", "class": "field", "actor": "route_executor",
        "target": "demo-pi", "verifies": ["CASE-071"],
        "code": {"sha": "abc1234", "image": "ups:it20"},
        "robot": {"fw": "3.18.1", "partial": []},
        "manual": {"safety_mode": None, "speed_profile": None},
        "outcome": {"CASE-071": "pass"}, "evidence": [], "note": ""}

# lifespan 的 `_install_fake_robot_calls()` 是裸模組屬性指派、永不還原（見
# test_ingest_token）：monkeypatch 先記下原值，teardown 才換得回真函式。
MOCKED_DEPLOYER_FUNCS = ("deploy", "any_executor_running", "signal_cancel", "stop",
                         "kill_orphans", "kill_run", "check_playground")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SOUNDS_DIR", str(tmp_path / "sounds"))
    monkeypatch.setenv("OFFLINE_MOCK_DEPLOYER", "1")
    monkeypatch.delenv("MQTT_HOST", raising=False)
    for name in MOCKED_DEPLOYER_FUNCS:
        monkeypatch.setattr(deployer, name, getattr(deployer, name))
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def runs_dir(client, tmp_path):
    """證據落腳處：lifespan 依 DB_PATH 的目錄設定（快照與備份一起帶走）。"""
    return os.path.join(str(tmp_path), "runs")


def _post(client, **body):
    return client.post("/api/routes/offline/report", json=body)


def test_route_report_stores_the_run_pack_it_carries(client, runs_dir):
    resp = _post(client, run_id="route-9", event="run_pack", run_pack=PACK)

    assert resp.status_code == 200
    with open(os.path.join(runs_dir, "route-9.json"), encoding="utf-8") as f:
        assert json.load(f) == PACK


def test_a_run_pack_event_survives_the_cancel_freeze(client, runs_dir):
    """證據不過帳本守衛：取消凍結窗會把遲到的事件整包丟掉，而取消那一趟正是最該留下
    證據的（run_id 根本不在帳本上也照樣存）。"""
    resp = _post(client, run_id="route-9", event="run_pack", run_pack=PACK)

    assert resp.json() == {"ok": True}                # 不是被守衛擋掉的那種回覆
    assert os.path.exists(os.path.join(runs_dir, "route-9.json"))


def test_a_terminal_report_stores_the_pack_it_carries(client, runs_dir):
    """終態回報夾帶的那一份也要存（帳本上沒有這個 run 不影響證據落地）。"""
    _post(client, run_id="route-9", event="completed", run_pack=PACK)

    assert os.path.exists(os.path.join(runs_dir, "route-9.json"))


@pytest.mark.parametrize("run_id", ["../../etc/passwd", ".hidden", "", "a/b"])
def test_a_dodgy_run_id_is_refused(client, runs_dir, run_id):
    """run_id 由機器人端帶回來，而它決定檔名：這是唯一的新攻擊面。"""
    _post(client, run_id=run_id, event="run_pack", run_pack=PACK)

    assert not os.path.isdir(runs_dir) or os.listdir(runs_dir) == []


def test_runs_api_lists_and_serves_the_stored_packs(client, runs_dir):
    _post(client, run_id="route-9", event="run_pack", run_pack=PACK)

    listing = client.get("/api/runs").json()
    assert [row["run_id"] for row in listing["runs"]] == ["route-9"]
    assert listing["runs"][0]["mtime"] > 0
    assert client.get("/api/runs/route-9").json() == PACK
    assert client.get("/api/runs/nope").status_code == 404


def test_store_keeps_the_latest_pack_for_a_run(tmp_path, monkeypatch):
    """同一趟後送的覆寫前送的：退場那一發知道 auto-homing 還原的結果，比終態回報夾帶
    的那一份完整。"""
    monkeypatch.setattr(run_packs, "_DATA_DIR", str(tmp_path))

    run_packs.store("route-9", PACK)
    run_packs.store("route-9", {**PACK, "note": "auto-homing 未還原"})

    assert run_packs.read("route-9")["note"] == "auto-homing 未還原"
