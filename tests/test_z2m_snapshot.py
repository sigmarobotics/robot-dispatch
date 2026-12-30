"""z2m 設定快照驗收（斷電韌性）：原子代、內容去重、輪替、停用模式，
以及 bridge/devices → ButtonManager → 快照這條觸發鏈與狀態端點。

還原端（deploy/z2m-restore.sh）跑在 z2m 容器裡，由 test_z2m_restore_sh.py 直接跑腳本。
"""

import asyncio
import json
import time

from routers import snapshot as snapshot_api
from services import button_manager as bm
from services import z2m_snapshot as snap
from services.button_manager import ButtonManager
from services.mqtt_service import parse_zigbee_message
from services.z2m_snapshot import SnapshotService, snapshot_service


def _config(extra: str = "") -> str:
    """最小的「看起來完整」configuration.yaml：快照守門要求 serial: 與 mqtt: 都在。"""
    return ("serial:\n  port: /dev/serial/by-id/dongle\n"
            "mqtt:\n  server: mqtt://mqtt:1883\n" + extra)


def _service(tmp_path, config=None) -> SnapshotService:
    z2m, snaps = tmp_path / "z2m", tmp_path / "snaps"
    z2m.mkdir(exist_ok=True)
    (z2m / "configuration.yaml").write_text(config or _config())
    (z2m / "database.db").write_text('{"id":1}\n')
    svc = SnapshotService()
    svc.configure(str(z2m), str(snaps))
    return svc


# ── 存代 ──────────────────────────────────────────────────────────────────

def test_disabled_when_data_dir_absent(tmp_path):
    """本機 dev 沒掛 z2m 資料夾：一律 no-op，不炸。"""
    svc = SnapshotService()
    svc.configure("", "")
    assert not svc.enabled
    assert svc.take("startup") is None
    svc.notify_bridge_devices()          # 沒有 event loop 也不能爆
    assert svc.status() == {"enabled": False, "last_snapshot": None,
                            "generations": 0, "last_error": None,
                            "last_restore": None}

    svc.configure(str(tmp_path / "nope"), str(tmp_path / "snaps"))
    assert not svc.enabled


def test_take_writes_complete_generation(tmp_path):
    svc = _service(tmp_path)
    result = svc.take("startup")

    gens = list((tmp_path / "snaps").glob("gen-*"))
    assert len(gens) == 1 and gens[0].name == result["gen"]
    assert not list((tmp_path / "snaps").glob("*.tmp"))   # tmp 已 rename 掉
    assert sorted(p.name for p in gens[0].iterdir()) == [
        "configuration.yaml", "database.db", "meta.json"]
    assert gens[0].joinpath("configuration.yaml").read_text() == _config()

    meta = json.loads((gens[0] / "meta.json").read_text())
    assert meta["reason"] == "startup"
    assert abs(meta["ts"] - int(time.time())) < 5
    assert set(meta["hashes"]) == {"configuration.yaml", "database.db"}


def test_take_skips_when_content_unchanged(tmp_path):
    """z2m 常重發 bridge/devices——內容沒變就不該 churn 出新代。"""
    svc = _service(tmp_path)
    assert svc.take("startup") is not None
    assert svc.take("devices_changed") is None

    (tmp_path / "z2m" / "configuration.yaml").write_text(_config("devices: {}\n"))
    assert svc.take("devices_changed") is not None
    assert len(list((tmp_path / "snaps").glob("gen-*"))) == 2


def test_take_records_error_without_raising(tmp_path):
    """z2m 資料夾空了（三個檔都不在）：記 last_error，不拋。"""
    svc = _service(tmp_path)
    for name in ("configuration.yaml", "database.db"):
        (tmp_path / "z2m" / name).unlink()
    assert svc.take("devices_changed") is None
    assert "沒有可快照的檔案" in svc.status()["last_error"]


def test_rotation_keeps_latest_five(tmp_path):
    svc = _service(tmp_path)
    for i in range(7):          # 連續存代（同毫秒也不能撞名）
        (tmp_path / "z2m" / "configuration.yaml").write_text(_config(f"seq: {i}\n"))
        svc.take("devices_changed")

    gens = sorted(p.name for p in (tmp_path / "snaps").glob("gen-*"))
    assert len(gens) == 5
    assert ((tmp_path / "snaps" / gens[-1] / "configuration.yaml").read_text()
            == _config("seq: 6\n"))


def test_rotation_clears_leftover_tmp(tmp_path):
    """上次斷電留下的 *.tmp：下次存代時清掉，也不會被當成一代。

    連 meta.json 都寫完、只差 rename 的 .tmp 一樣不算——完成與否只認 rename
    （deploy/z2m-restore.sh 的挑代條件與此一致）。
    """
    svc = _service(tmp_path)
    orphan = tmp_path / "snaps" / "gen-9999999999999.tmp"
    orphan.mkdir(parents=True)
    (orphan / "configuration.yaml").write_text("half written")
    (orphan / "meta.json").write_text('{"ts": 9999999999, "reason": "startup"}')

    assert svc.status()["generations"] == 0
    svc.take("startup")
    assert not orphan.exists()
    assert svc.status()["generations"] == 1


def test_incomplete_generation_is_ignored(tmp_path):
    """沒有 meta.json 的目錄不算一代（去重比對與狀態都不看它）。"""
    svc = _service(tmp_path)
    broken = tmp_path / "snaps" / "gen-9999999999999"
    broken.mkdir(parents=True)
    (broken / "configuration.yaml").write_text("half written")
    assert svc.status()["generations"] == 0
    assert svc.take("startup") is not None


# ── 狀態 ──────────────────────────────────────────────────────────────────

def test_status_reads_last_restore_from_log(tmp_path):
    svc = _service(tmp_path)
    (tmp_path / "z2m" / "restore-log.jsonl").write_text(
        '{"ts":1000,"gen":"gen-1","files":["configuration.yaml"]}\n'
        '{"ts":2000,"gen":"gen-2","files":["configuration.yaml","database.db"]}\n')
    assert svc.status()["last_restore"] == {
        "ts": 2000, "gen": "gen-2", "files": ["configuration.yaml", "database.db"]}


def test_status_recovers_last_snapshot_after_restart(tmp_path):
    """app 重啟後 status 仍要說得出最近一代（從磁碟讀 meta，不靠記憶體）。"""
    _service(tmp_path).take("startup")

    fresh = SnapshotService()
    fresh.configure(str(tmp_path / "z2m"), str(tmp_path / "snaps"))
    status = fresh.status()
    assert status["enabled"] and status["generations"] == 1
    assert status["last_snapshot"]["reason"] == "startup"
    assert status["last_restore"] is None
    assert set(status["last_snapshot"]) == {"ts", "reason", "gen"}


def test_snapshot_status_endpoint(tmp_path):
    snapshot_service.configure(str(tmp_path / "nope"), str(tmp_path / "snaps"))
    try:
        body = asyncio.run(snapshot_api.snapshot_status())
        assert set(body) == {"app", "z2m"}
        assert body["z2m"]["enabled"] is False
    finally:
        snapshot_service.configure("", "")


# ── 觸發鏈 ────────────────────────────────────────────────────────────────

def test_notify_debounces_then_takes(tmp_path, monkeypatch):
    monkeypatch.setattr(snap, "DEBOUNCE_S", 0.01)
    svc = _service(tmp_path)

    async def _test():
        svc.notify_bridge_devices()
        svc.notify_bridge_devices()     # 連著來只存一次
        await asyncio.sleep(0.1)
        assert len(list((tmp_path / "snaps").glob("gen-*"))) == 1

        (tmp_path / "z2m" / "configuration.yaml").write_text(_config("changed: 1\n"))
        svc.notify_bridge_devices()
        await asyncio.sleep(0.1)

    asyncio.run(_test())
    gens = sorted((tmp_path / "snaps").glob("gen-*"))
    reasons = [json.loads((g / "meta.json").read_text())["reason"] for g in gens]
    assert reasons == ["startup", "devices_changed"]


def test_bridge_devices_topic_becomes_an_event():
    """裝置清單（配對／改名／移除）是快照的觸發點——其餘 bridge 主題照舊丟掉。"""
    payload = json.dumps([{"friendly_name": "櫃檯按鈕",
                           "ieee_address": "0x00124b00aaaa0001"}])
    assert parse_zigbee_message("zigbee2mqtt/bridge/devices", payload) == {
        "type": "bridge_devices"}
    assert parse_zigbee_message("zigbee2mqtt/bridge/state", '{"state":"online"}') is None


def test_button_manager_triggers_snapshot(monkeypatch):
    calls = []
    monkeypatch.setattr(bm.snapshot_service, "notify_bridge_devices",
                        lambda: calls.append(1))
    manager = ButtonManager(None, None, None)
    asyncio.run(manager.handle_message({"type": "bridge_devices"}))
    assert calls == [1]


# ── 壞檔守門 ──────────────────────────────────────────────────────────────

def test_zeroed_configuration_is_not_stored(tmp_path):
    """斷電把 configuration.yaml 清零：那一代若存下去，之後每次開機都被它蓋回，
    等於把故障變成永久狀態。"""
    svc = _service(tmp_path)
    (tmp_path / "z2m" / "configuration.yaml").write_text("")

    assert svc.take("devices_changed") is None
    assert list((tmp_path / "snaps").glob("gen-*")) == []
    assert "損毀" in svc.status()["last_error"]


def test_configuration_without_the_core_keys_is_not_stored(tmp_path):
    """retained bridge/devices 比 z2m 容器的開機還原早到：這時盤上是還沒還原的殘檔。"""
    svc = _service(tmp_path)
    (tmp_path / "z2m" / "configuration.yaml").write_text("version: 4\n")

    assert svc.take("devices_changed") is None
    assert list((tmp_path / "snaps").glob("gen-*")) == []
    assert "損毀" in svc.status()["last_error"]


def test_zero_byte_database_is_not_stored(tmp_path):
    """database.db 在盤上但 0 bytes＝裝置清單沒了，讀取端是靜默忽略的。"""
    svc = _service(tmp_path)
    (tmp_path / "z2m" / "database.db").write_text("")

    assert svc.take("devices_changed") is None
    assert list((tmp_path / "snaps").glob("gen-*")) == []
    assert "損毀" in svc.status()["last_error"]


def test_healthy_files_are_stored_as_usual(tmp_path):
    """守門只擋壞檔：正常內容照存。"""
    svc = _service(tmp_path)
    assert svc.take("startup") is not None
    assert svc.status()["last_error"] is None


def test_bridge_info_topic_also_triggers_a_snapshot():
    """z2m 網頁改設定（log_level／availability）裝置清單沒變，只重發 bridge/info
    ——漏掉的話那次改動不會入代，下次開機被舊代蓋回。"""
    payload = json.dumps({"version": "2.14.1", "config": {"advanced": {}}})
    assert parse_zigbee_message("zigbee2mqtt/bridge/info", payload) == {
        "type": "bridge_devices"}
