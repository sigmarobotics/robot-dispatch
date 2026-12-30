"""執行器參數檔（executor_config）與 executors/ 原始碼的驗收。

早期這裡驗的是「算圖出來的腳本字串」（test_route_generator.py）；
執行器改成真 .py 之後分兩半：
- 參數面：呼叫端傳入的東西確實進了 config.json，且整包 JSON 序列化得動（deployer
  就是這樣上傳的）——型別必須原樣往返。語音折疊（系統語音＋逐站綁定 → 站索引 key）
  也在這一半。
- 程式碼面：執行器原始碼本身守著幾條現場鐵律（只准 kachaka_api＋Python 3.9
  stdlib、log 帶時戳、終態回報會重試）。行為驗收在 test_route_executor.py。
"""

import ast
import json
import os
import struct
import sys
import wave

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from database.connection import connect, disconnect, get_db  # noqa: E402
from database.migrations import run_migrations  # noqa: E402
from services import executor_config  # noqa: E402

EXEC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "src", "backend", "executors")


def _source(name):
    with open(os.path.join(EXEC_DIR, name), encoding="utf-8") as f:
        return f.read()


COMMON_SRC = _source("_common.py")
ROUTE_SRC = _source("route_executor.py")

SOUNDS = {"0": {"base": "arrive_a", "seconds": 6.6},
          "departure": {"base": "go", "seconds": 5.5}}


def _route(**overrides):
    kwargs = dict(
        run_id="run-abc123",
        stops=[{"name": "會議室A", "timeout_sec": 60}, {"name": "會議室B"}],
        route_type="shelf",
        shelf_name="送貨層架",
        default_timeout=120,
        total_laps=2,
        pi_url="http://192.168.50.10:8530",
        grpc_address="100.94.1.1:26400",
        sounds=SOUNDS,
    )
    kwargs.update(overrides)
    return executor_config.build_route(**kwargs)


def _roundtrip(config):
    """deployer 上傳前會 json.dumps——參數必須原樣往返（型別不得被壓成字串）。"""
    return json.loads(json.dumps(config, ensure_ascii=False))


def _write_wav(path, n_frames=24000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack(f"<{n_frames}h", *([0] * n_frames)))


# ── executors/*.py 本體 ─────────────────────────────────────────────────────

def test_executor_sources_are_valid_python():
    for name in ("_common.py", "route_executor.py"):
        compile(_source(name), name, "exec")


def test_executors_only_import_the_robot_side_world():
    """機器人 Playground 容器裡只有 kachaka_api ＋ stdlib：一旦 import 到 backend
    模組，腳本一上機器人就死在第一行。"""
    for src in (COMMON_SRC, ROUTE_SRC):
        assert "from services" not in src
        assert "import services" not in src
        assert "from utils" not in src


def test_executors_stay_python_39_clean():
    """Playground 容器是 Python 3.9：型別註記（X | Y）與 match 都會在載入期就炸。

    這兩支不是 backend 的一部分，語法只能用到 3.9——不靠人記得，靠這條擋。
    """
    for name in ("_common.py", "route_executor.py"):
        tree = ast.parse(_source(name), name)
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Match), f"{name}: match 需要 3.10"
            assert getattr(node, "annotation", None) is None, f"{name}: 不要型別註記"
            assert getattr(node, "returns", None) is None, f"{name}: 不要回傳註記"


def test_logs_carry_a_timestamp():
    """遠端行程只有這一份輸出：無時戳讓 debug 誤判成流程卡在某個移動。"""
    assert 'print(_ts(), "[" + TAG + "]", *args, flush=True)' in COMMON_SRC
    # 執行器不自己 print——一律走帶時戳的 log()
    assert "print(" not in ROUTE_SRC


def test_no_client_speak():
    """機器人語音一律用預先產生的 WAV：speak() 會用日文腔唸中文。"""
    assert "client.speak" not in ROUTE_SRC and "client.speak" not in COMMON_SRC


def test_auto_homing_is_restored_to_the_config_value_not_the_one_it_saw():
    """還原值來自 config（站點期望值），不是「進場時看到的值」。

    存進場值時第二個執行器會存到第一個已關的 False，一次 SIGKILL（殭屍只能 -9）之後
    每一趟都存 False、還 False，現場永久失去自動回充且無告警（HIL 2026-09-25 round 1
    機器人離座 14 cm、4 分鐘沒充電）。
    這兩支是從 kiosk 逐字沿用的，本測試擋的是在本專案就地改回舊寫法。
    """
    assert "client.set_auto_homing_enabled(False)" in COMMON_SRC
    assert "client.set_auto_homing_enabled(AUTO_HOMING_RESTORE)" in COMMON_SRC
    assert "get_auto_homing_enabled()" not in COMMON_SRC      # 進場值不再是還原目標
    assert "_AUTO_HOMING_SAVED" not in COMMON_SRC
    # 還原失敗要帶進最後那一發回報：現場沒有第二次機會發現
    assert "AUTO_HOMING_RESTORED" in COMMON_SRC


def test_cleanup_waits_are_bounded_instead_of_blocking():
    """收尾裡對機器人的每個等待都要有期限。

    HIL 2026-09-25／26：收尾的 blocking `client.return_home()` 沒有期限，被他方
    cancel_command 覆蓋時 kachaka_api 3.17.5 的 blocking 包裝（base.py:213-249，無
    timeout）會等一個韌體 3.18.1 可能永遠不發佈的結果——兩輪各卡 4.5／6 分鐘，只能
    pkill -9。收尾一律走帶期限的狀態輪詢（bounded_command），整段再罩一個總上限。
    正常收工那一段照舊走本專案的 `_run_command`（有限重試）。
    """
    cleanup = ROUTE_SRC.split("def _cancel_cleanup():", 1)[1].split("def _leave", 1)[0]
    assert "client.return_home()" not in cleanup
    assert "client.return_shelf(" not in cleanup
    assert 'C.bounded_command("return_home"' in ROUTE_SRC
    assert 'C.bounded_command("return_shelf"' in ROUTE_SRC
    # 起步窗：cancel_command 之後那一發要 0.9–3.5 s（實測最壞 7 s）才起步，這段期間的
    # 閒置不算「這一步結束了」——否則收尾第一步就地放架
    assert "CLEANUP_SETTLE_SEC = 8.0" in COMMON_SRC
    # 上限來自 config，SIGALRM 保底（卡住的收尾不能靠 Python 自己收）
    assert "CLEANUP_MAX_SEC = float(cleanup_max_s or CLEANUP_MAX_SEC)" in COMMON_SRC
    assert "def arm_cleanup_deadline(" in COMMON_SRC and "signal.alarm(" in COMMON_SRC


# ── build_route ─────────────────────────────────────────────────────────────

def test_route_config_carries_the_dispatch_parameters():
    config = _route()
    assert config["run_id"] == "run-abc123"
    assert [s["name"] for s in config["stops"]] == ["會議室A", "會議室B"]
    assert config["report_url"].startswith("http://192.168.50.10:8530")
    assert config["route_type"] == "shelf"
    assert config["shelf_name"] == "送貨層架"
    assert config["default_timeout"] == 120
    assert config["total_laps"] == 2
    assert _roundtrip(config)["stops"][0]["timeout_sec"] == 60


def test_grpc_candidates_settings_first_then_playground_then_localhost():
    assert _route(grpc_address="10.0.0.5:26400")["grpc_candidates"] == [
        "10.0.0.5:26400", "100.94.1.1:26400", "localhost:26400"]


def test_grpc_candidates_dedup_when_same():
    # settings 值與保底重複時去重；Playground 保底恆在（settings 清空也不失聯）
    assert _route(grpc_address="localhost:26400")["grpc_candidates"] == [
        "localhost:26400", "100.94.1.1:26400"]
    assert _route(grpc_address="")["grpc_candidates"] == [
        "100.94.1.1:26400", "localhost:26400"]


def test_location_route_needs_no_shelf():
    assert _route(route_type="location", shelf_name=None)["shelf_name"] == ""


def test_report_url_default_has_no_token():
    config = _route()
    assert config["report_url"] == "http://192.168.50.10:8530/api/routes/offline/report"


def test_report_url_carries_the_ingest_token():
    config = _route(ingest_token="deadbeef")
    assert config["report_url"].endswith("/api/routes/offline/report?t=deadbeef")


def test_sounds_pass_through_and_default_to_empty():
    assert _roundtrip(_route())["sounds"]["0"] == {"base": "arrive_a", "seconds": 6.6}
    assert _route(sounds=None)["sounds"] == {}


def test_offline_flags_default_to_the_settings_defaults():
    config = _route()
    assert config["return_retries"] == 2
    assert config["reset_shelf_before_move"] is False


def test_offline_flags_round_trip_with_their_types():
    """布林貼成 Python 字面值曾是舊模板的坑（true 不是 Python 的名字）——config.json
    走 JSON，型別必須原樣往返。"""
    config = _roundtrip(_route(return_retries=5, reset_shelf_before_move=True))
    assert config["return_retries"] == 5
    assert config["reset_shelf_before_move"] is True


def test_config_carries_the_cleanup_policy_and_run_pack_fields(monkeypatch):
    """容器裡讀不到 settings：收尾政策與 run pack 的派工端欄位只能隨 config 下發。

    verifies 尤其只有派工端知道——執行器不知道自己驗了哪些 finding，也不猜（ingest
    從不做模糊比對）。
    """
    monkeypatch.setenv(executor_config.CODE_SHA_ENV, "abc1234")
    monkeypatch.setenv(executor_config.IMAGE_TAG_ENV, "ups:it20")

    config = _roundtrip(_route(auto_homing_restore=False, cleanup_max_s=300,
                               target="demo-pi", verifies=["CASE-071"],
                               stop_move_retries=3))
    assert config["auto_homing_restore"] is False
    assert config["cleanup_max_s"] == 300.0
    assert config["stop_move_retries"] == 3
    assert config["target"] == "demo-pi"
    assert config["verifies"] == ["CASE-071"]
    assert config["code"] == {"sha": "abc1234", "image": "ups:it20"}


def test_the_policy_defaults_are_the_safe_ones(monkeypatch):
    """沒設過的機器：還原成開啟自動回充、收尾上限 120 秒、不當任何 finding 的證據。"""
    monkeypatch.delenv(executor_config.CODE_SHA_ENV, raising=False)
    monkeypatch.delenv(executor_config.IMAGE_TAG_ENV, raising=False)

    config = _route()
    assert config["auto_homing_restore"] is True
    assert config["cleanup_max_s"] == 120.0
    assert config["stop_move_retries"] == 1                # 共兩次嘗試
    assert config["verifies"] == [] and config["target"] == ""
    assert config["code"] == {"sha": "", "image": ""}


# ── resolve_sounds（系統語音＋逐站綁定折疊） ──────────────────────────────────

@pytest_asyncio.fixture
async def db(tmp_path):
    await connect(str(tmp_path / "test.db"))
    conn = get_db()
    await run_migrations(conn)
    yield conn
    await disconnect()


async def _set_system_sounds(db, data):
    await db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('system_sounds', ?)",
        (json.dumps(data),))
    await db.commit()


@pytest.mark.asyncio
async def test_resolve_sounds_folds_the_system_arrival_into_every_stop(db, tmp_path):
    """機器人端只認站索引：每站有沒有自己的語音是 Pi 端折疊完的結果。"""
    _write_wav(tmp_path / "arrive.wav")
    _write_wav(tmp_path / "done.wav")
    await _set_system_sounds(db, {"arrival": "arrive", "completed": "done"})

    sounds = await executor_config.resolve_sounds(
        db, [{"name": "A"}, {"name": "B"}], str(tmp_path))

    assert sounds == {
        "0": {"base": "arrive", "seconds": 1.0},
        "1": {"base": "arrive", "seconds": 1.0},
        "completed": {"base": "done", "seconds": 1.0},
    }


@pytest.mark.asyncio
async def test_stop_binding_overrides_the_system_arrival(db, tmp_path):
    _write_wav(tmp_path / "arrive.wav")
    _write_wav(tmp_path / "vip.wav")
    await _set_system_sounds(db, {"arrival": "arrive"})

    sounds = await executor_config.resolve_sounds(
        db, [{"name": "A", "sound": "vip"}, {"name": "B"}], str(tmp_path))

    assert sounds["0"]["base"] == "vip"
    assert sounds["1"]["base"] == "arrive"


@pytest.mark.asyncio
async def test_system_keys_keep_their_own_names(db, tmp_path):
    for stem in ("go", "late", "done"):
        _write_wav(tmp_path / f"{stem}.wav")
    await _set_system_sounds(
        db, {"departure": "go", "timeout": "late", "completed": "done"})

    sounds = await executor_config.resolve_sounds(db, [{"name": "A"}], str(tmp_path))

    # arrival 沒設＝這一站沒有語音；三個系統 key 原樣保留
    assert set(sounds) == {"departure", "timeout", "completed"}


@pytest.mark.asyncio
async def test_missing_or_invalid_library_names_are_skipped(db, tmp_path):
    """缺檔／非法名只跳過那一個 key，不讓整趟派工失敗。"""
    _write_wav(tmp_path / "arrive.wav")
    await _set_system_sounds(db, {"arrival": "arrive", "completed": "gone"})

    sounds = await executor_config.resolve_sounds(
        db, [{"name": "A", "sound": "../etc/passwd"}, {"name": "B"}], str(tmp_path))

    # completed 缺檔、第一站綁的名字非法——各自跳過那一個 key（綁定不會退回系統
    # 預設：站上綁了什麼就是什麼，靜默改播別的語音更難查）
    assert set(sounds) == {"1"}
    assert sounds["1"]["base"] == "arrive"


@pytest.mark.asyncio
async def test_no_system_sounds_means_no_sounds_at_all(db, tmp_path):
    assert await executor_config.resolve_sounds(
        db, [{"name": "A"}], str(tmp_path)) == {}
