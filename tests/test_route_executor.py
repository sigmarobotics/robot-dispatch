"""機器人端 route_executor.py 的行為驗收。

以假的 kachaka_api 與假的 urlopen 載入**真的**
`src/backend/executors/route_executor.py`（載入形狀見 tests/helpers/executor_harness.py；
檔尾有 `if __name__ == "__main__"` 護欄，所以 main 不會自己跑），直接呼叫執行器自己的
函式——被測的是機器人上真正會跑的那段程式，不是算圖出來的字串（取代
test_route_generator.py）。

重點在本專案獨有的三項（逐站語音、收尾重試、歸架前姿態重置）與 kiosk 帶來的
現場鐵律（SIGTERM 收尾歸位／二次忽略、收尾每一步帶期限、跑完 os._exit、一趟一包
run pack 證據）。

收尾路徑不再走 SDK 的 blocking 包裝（被他方 `cancel_command` 覆蓋時可能永不返回），
改成非阻斷下令＋帶期限輪詢——所以假 client 要掛 `helpers.command_stub`，而「讓歸架
失敗」的注入點從「換掉 `client.return_shelf`」變成 `client.fail_kinds`。
"""

import hashlib
import json
import os
import sys
import time
import types
import urllib.request

import pytest
from kachaka_api.generated import kachaka_api_pb2 as real_pb2

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from helpers import command_stub, executor_harness  # noqa: E402
from services import executor_config  # noqa: E402

PI_URL = "http://pi:8530"
STOPS = [{"name": "站A"}, {"name": "站B"}]


class _Ok:
    """kachaka 的成功回傳（Result.success=True）。"""
    success = True
    error_code = 0


class _Failed:
    """kachaka 的失敗回傳：success=False，不丟例外——不驗就等於沒發生。"""
    success = False
    error_code = 11102


class FakeResolver:
    def __init__(self):
        self.resolved = []

    def resolve_shelf_id_or_name(self, name):
        self.resolved.append(name)
        return "shelf-id-" + name


class FakeClient:
    def __init__(self, addr):
        self.addr = addr
        self.moves = []
        self.auto_homing = True          # 機器人出廠設定：30 秒不動作自動返航
        self.auto_homing_writes = []
        self.resolver = FakeResolver()
        self.resolver_ready = False
        self.carrying = ""               # 現在 dock 在底下的層架 id（""＝空手）

    def get_robot_serial_number(self):
        return "SN"

    def get_moving_shelf_id(self):
        return self.carrying

    def update_resolver(self):
        self.resolver_ready = True

    def get_auto_homing_enabled(self):
        return self.auto_homing

    def set_auto_homing_enabled(self, enable):
        self.auto_homing = enable
        self.auto_homing_writes.append(enable)

    def cancel_command(self):
        self.moves.append(("cancel",))
        return _Ok()

    def move_to_location(self, location):
        self.moves.append(("move_to", location))
        return _Ok()

    def move_shelf(self, shelf, location):
        self.moves.append(("move_shelf", shelf, location))
        return _Ok()

    def return_home(self):
        self.moves.append(("return_home",))
        return _Ok()

    def return_shelf(self, shelf):
        self.moves.append(("return_shelf", shelf))
        self.carrying = ""
        return _Ok()

    def undock_shelf(self):
        self.moves.append(("undock_shelf",))
        self.carrying = ""
        return _Ok()

    def reset_shelf_pose(self, shelf_id):
        self.moves.append(("reset_shelf_pose", shelf_id))
        return _Ok()


class _FakePb2:
    """`kachaka_api.pb2` 只有語音那三個 message 會被執行器用到。"""

    class GetRequest:
        pass

    class AddSoundRequest:
        def __init__(self, name, data):
            self.name = name
            self.data = data


class FakeSoundStub:
    """機器人上的音庫：GetSoundList 回現有 clip，AddSound 記下每一次上傳。"""

    def __init__(self):
        self.sounds = []
        self.added = []

    def GetSoundList(self, req):
        return types.SimpleNamespace(sounds=list(self.sounds))

    def AddSound(self, req):
        self.added.append(req.name)
        sid = "sid-%d" % len(self.added)
        self.sounds.append(types.SimpleNamespace(name=req.name, id=sid))
        return types.SimpleNamespace(sound_id=sid)


class FakeResponse:
    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakePi:
    """假 Pi：記下腳本打回來的每一則回報。"""

    def __init__(self):
        self.reports = []

    def urlopen(self, req, timeout=5):
        self.reports.append(json.loads(req.data.decode()))
        return FakeResponse()

    def events(self):
        return [r["event"] for r in self.reports]

    def of(self, event):
        return [r for r in self.reports if r["event"] == event]


class _Shaken:
    """假搖晃事件：到站確認立刻成立。"""

    def __init__(self, shook=True):
        self.shook = shook

    def wait(self, timeout=None):
        return self.shook

    def clear(self):
        pass


def _load(monkeypatch, route_type="location", stops=None, total_laps=1,
          shook=True, **config_kw):
    """組 config → 載入執行器 → 回 (命名空間, client, 假 Pi)。"""
    pi = FakePi()
    monkeypatch.setattr(urllib.request, "urlopen", pi.urlopen)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    config = executor_config.build_route(
        run_id="route-1", stops=stops if stops is not None else STOPS,
        route_type=route_type, shelf_name="S1", default_timeout=1,
        total_laps=total_laps, pi_url=PI_URL, grpc_address="100.94.1.1:26400",
        **config_kw)
    ns = executor_harness.load(monkeypatch, "route_executor", config, FakeClient,
                               pb2=real_pb2)
    ns["RETRY_DELAY_SEC"] = 0            # 重試間隔不入睡（time.sleep 已停用，保險）
    ns["CLEANUP_SETTLE_SEC"] = 0         # 起步窗：獨立一條測試在驗，其餘不必等
    ns["_arm_imu"] = lambda settle_delay=2.0: None
    ns["_disarm_imu"] = lambda: None
    ns["_shake_event"] = _Shaken(shook)
    ns["_imu_worker"] = lambda: None
    command_stub.attach(ns["client"])     # 收尾的非阻斷下令（StartCommand + 結果串流）
    return ns, ns["client"], pi


def _record_plays(ns):
    """把語音播放換成記錄器（本體驗收在 _common；這裡看的是 key 與時序）。"""
    plays = []
    ns["play"] = lambda key, wait=False: plays.append((key, wait))
    return plays


def _run_main(monkeypatch, ns):
    """跑完整趟。腳本尾端會 os._exit(0)（gRPC 背景執行緒讓 process 不退＝pgrep
    恆真），測試裡換成 SystemExit 才接得住。回傳退場碼清單。"""
    exits = []

    def _fake_exit(code):
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)
    with pytest.raises(SystemExit):
        ns["main"]()
    return exits


# ── 逐站語音（本專案獨有：key＝站索引字串） ──────────────────────────────────

def test_each_stop_plays_its_own_key(monkeypatch):
    """到站語音 key 是站索引：Pi 端已把「沒綁→系統 arrival」折疊進 key。"""
    ns, _, _ = _load(monkeypatch, total_laps=2)
    plays = _record_plays(ns)

    _run_main(monkeypatch, ns)

    assert plays == [("departure", True),
                     ("0", False), ("1", False),      # 第一圈
                     ("0", False), ("1", False),      # 第二圈：每圈都重播
                     ("completed", True)]


def test_arrival_clip_comes_after_the_robot_chime_and_before_the_wait(monkeypatch):
    """到站語音在機器人自己的提示音之後、等搖晃之前——順序錯了兩個聲音會疊住。"""
    ns, _, pi = _load(monkeypatch, stops=[{"name": "站A"}])
    order = []
    ns["play"] = lambda key, wait=False: order.append("play:" + key)
    ns["_arm_imu"] = lambda settle_delay=2.0: order.append("arm")

    _run_main(monkeypatch, ns)

    assert order[:3] == ["play:departure", "play:0", "arm"]
    assert pi.events()[:4] == ["lap_started", "moving", "arrived", "shake_confirmed"]


def test_timeout_clip_plays_to_the_end_before_the_next_move(monkeypatch):
    """逾時語音要播畢才下一個移動指令（機器人下指令時會講自己的內建 TTS）。"""
    ns, _, pi = _load(monkeypatch, stops=[{"name": "站A"}], shook=False)
    plays = _record_plays(ns)

    _run_main(monkeypatch, ns)

    assert ("timeout", True) in plays
    # stops_done＝「站都跑完了」的分水嶺（送兩次：完成語音前一發、播完再補一發）
    assert [e for e in pi.events() if e != "run_pack"][-4:] == ["lap_completed", "stops_done", "stops_done", "completed"]
    assert pi.of("timeout")[0]["stop_index"] == 0


# ── 語音上傳（AddSound 按名冪等，名字要帶內容雜湊） ──────────────────────────

def test_sounds_upload_under_a_content_hash_name_only_once(monkeypatch, tmp_path):
    """AddSound 名稱＝`<stem>-<sha1(內容)[:8]>`，同內容不重複上傳。

    AddSound 是「按名冪等」：同名再上傳機器人吃的還是舊檔，換過內容的 WAV 現場永遠
    播到上一版。名字帶內容雜湊才換得掉；同一份內容則兩個 key 共用、重跑也不重傳。
    """
    ns, client, _ = _load(monkeypatch, sounds={
        "0": {"base": "arrival", "seconds": 1.0},
        "departure": {"base": "arrival", "seconds": 1.0},   # 同一檔，兩個 key
        "completed": {"base": "missing", "seconds": 1.0},   # 檔案不在＝跳過不致命
    })
    data = b"RIFF\x00\x00arrival"
    (tmp_path / "arrival.wav").write_bytes(data)
    ns["SOUND_DIR"] = str(tmp_path)
    monkeypatch.setattr(sys.modules["kachaka_api"], "pb2", _FakePb2, raising=False)
    client.stub = FakeSoundStub()

    ns["_ensure_sounds"]()

    name = "arrival-" + hashlib.sha1(data).hexdigest()[:8]
    assert client.stub.added == [name]
    assert ns["_sound_ids"] == {"0": "sid-1", "departure": "sid-1"}

    ns["_ensure_sounds"]()                    # 第二趟（或重試）：機器人上已經有了
    assert client.stub.added == [name]


# ── _run_command（收尾重試的核心；原 test_route_generator 五條） ──────────────

def test_run_command_retries_until_success(monkeypatch):
    ns, _, _ = _load(monkeypatch)
    calls = []

    def flaky():
        calls.append(1)
        return _Ok() if len(calls) >= 3 else _Failed()

    assert ns["_run_command"]("flaky", flaky, retries=3) is True
    assert len(calls) == 3


def test_run_command_gives_up_after_limit(monkeypatch):
    ns, _, _ = _load(monkeypatch)
    calls = []

    def always_fail():
        calls.append(1)
        return _Failed()

    assert ns["_run_command"]("bad", always_fail, retries=2) is False
    assert len(calls) == 3          # 1 次初始嘗試 + 2 次重試


def test_run_command_retries_transport_exceptions(monkeypatch):
    """傳輸層錯誤會丟例外，指令被拒不會——兩種都要重試。"""
    ns, _, _ = _load(monkeypatch)
    calls = []

    def raiser():
        calls.append(1)
        if len(calls) < 2:
            raise RuntimeError("grpc unavailable")
        return _Ok()

    assert ns["_run_command"]("t", raiser, retries=2) is True
    assert len(calls) == 2


def test_run_command_zero_retries_attempts_once(monkeypatch):
    ns, _, _ = _load(monkeypatch)
    calls = []

    def fail():
        calls.append(1)
        return _Failed()

    assert ns["_run_command"]("z", fail, retries=0) is False
    assert len(calls) == 1


def test_run_command_treats_missing_success_attr_as_failure(monkeypatch):
    ns, _, _ = _load(monkeypatch)
    assert ns["_run_command"]("none", lambda: None, retries=0) is False


# ── 歸架前姿態重置（整趟一次，且只在 shelf 路線） ─────────────────────────────

def test_reset_shelf_pose_runs_once_before_the_first_move(monkeypatch):
    """姿態重置是整趟一次的修正，不是每圈——且 reset_shelf_pose 吃層架 ID，
    不像 move_shelf 收名字，所以要先過 resolver。"""
    ns, client, _ = _load(monkeypatch, route_type="shelf", total_laps=2,
                          stops=[{"name": "站A"}], reset_shelf_before_move=True)

    _run_main(monkeypatch, ns)

    assert client.resolver.resolved == ["S1"]
    assert client.moves[0] == ("reset_shelf_pose", "shelf-id-S1")
    assert [m for m in client.moves if m[0] == "reset_shelf_pose"] == [
        ("reset_shelf_pose", "shelf-id-S1")]


def test_reset_is_skipped_on_location_routes(monkeypatch):
    """空手路線的 shelf_name 照樣有值（模板欄位），但沒有層架要重錨。"""
    ns, client, _ = _load(monkeypatch, route_type="location",
                          stops=[{"name": "站A"}], reset_shelf_before_move=True)

    _run_main(monkeypatch, ns)

    assert client.resolver.resolved == []
    assert not [m for m in client.moves if m[0] == "reset_shelf_pose"]


def test_reset_is_off_by_default(monkeypatch):
    ns, client, _ = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}])

    _run_main(monkeypatch, ns)

    assert client.resolver.resolved == []


def test_reset_failure_only_logs(monkeypatch):
    """重錨失敗只降低 dock 精度，不致命：整趟照跑、照樣回報 completed。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}],
                           reset_shelf_before_move=True)
    client.reset_shelf_pose = lambda shelf_id: _Failed()

    _run_main(monkeypatch, ns)

    assert [e for e in pi.events() if e != "run_pack"][-1] == "completed"


# ── 收尾重試（歸架／返航任一失敗＝這趟 failed） ───────────────────────────────

def test_finishing_steps_retry_and_the_run_still_completes(monkeypatch):
    ns, client, pi = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}],
                           return_retries=2)
    attempts = []
    real_return_shelf = client.return_shelf

    def flaky(shelf):
        attempts.append(shelf)
        return real_return_shelf(shelf) if len(attempts) >= 2 else _Failed()

    client.return_shelf = flaky

    _run_main(monkeypatch, ns)

    assert len(attempts) == 2
    assert [e for e in pi.events() if e != "run_pack"][-1] == "completed"


def test_shelf_left_behind_is_reported_as_failed_not_completed(monkeypatch):
    """歸架回 success=False 不丟例外，不驗就等於謊報完成。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}],
                           return_retries=1)
    client.return_shelf = lambda shelf: _Failed()

    _run_main(monkeypatch, ns)

    assert [e for e in pi.events() if e != "run_pack"][-1] == "failed"
    failed = pi.of("failed")[0]
    assert "return_shelf failed" in failed["error"]
    # 指令回傳值要一起帶回 Pi：維運得分得出 dock 失敗（貨架要去翻正）與死區傳輸錯誤
    assert "error_code=11102" in failed["error"]
    assert failed["shelf_at"] == "站A"          # 層架最後已知位置＝最後一站
    assert ("return_home",) in client.moves     # 這趟算失敗，機器人照樣回家


def test_a_robot_that_never_gets_home_is_also_a_failure(monkeypatch):
    ns, client, pi = _load(monkeypatch, stops=[{"name": "站A"}], return_retries=0)
    client.return_home = lambda: _Failed()

    _run_main(monkeypatch, ns)

    assert pi.of("failed")[0]["error"] == "return_home failed: error_code=11102"


def test_terminal_reports_retry_sixty_times(monkeypatch):
    """終態那一則丟了 Pi 就再也收不到帳：死區保底最多重試 60 次。"""
    ns, _, pi = _load(monkeypatch, stops=[{"name": "站A"}])
    sent = []
    ns["send"] = lambda data, retries=0: sent.append((json.loads(data)["event"], retries))

    _run_main(monkeypatch, ns)

    assert ("completed", 60) in sent
    assert ("arrived", 0) in sent


# ── 取消收尾（SIGTERM） ───────────────────────────────────────────────────────

def _exit_raises(monkeypatch):
    def _fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)


def test_sigterm_returns_the_shelf_before_going_home(monkeypatch):
    """取消＝通知收尾：層架先歸位再空手返航，Pi 端已自行標 cancelled 故不回終態。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf")
    client.carrying = "S1"
    _exit_raises(monkeypatch)
    ns["_auto_homing_disable"]()

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert client.moves == [("cancel",), ("return_shelf", "S1"), ("return_home",)]
    # 取消路徑不回終態（Pi 端已自標 cancelled），證據只剩退場那一發 run pack
    assert pi.events() == ["run_pack"]
    assert client.auto_homing is True            # 還原成派工端給的期望值


def test_sigterm_on_a_location_route_never_touches_a_shelf(monkeypatch):
    ns, client, _ = _load(monkeypatch, route_type="location")
    _exit_raises(monkeypatch)

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert client.moves == [("cancel",), ("return_home",)]


def test_sigterm_drops_the_shelf_when_returning_it_fails(monkeypatch):
    """歸架失敗：退回舊行為（就地放下＋回報 shelf_left_behind），照樣返航。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf")
    client.carrying = "S1"
    client.fail_kinds["return_shelf"] = 11102   # 收尾走非阻斷下令，失敗由 stub 注入
    _exit_raises(monkeypatch)

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert client.moves[-2:] == [("undock_shelf",), ("return_home",)]
    assert pi.events() == ["shelf_left_behind", "run_pack"]


def test_second_sigterm_is_ignored_and_the_return_finishes(monkeypatch):
    """歸位途中人又催一次：忽略，收尾照樣跑完——中斷收尾＝架子又被丟在半路。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf")
    client.carrying = "S1"
    _exit_raises(monkeypatch)

    def cancelled_again():
        # 每一發下令都再催一次（歸架那一發之後就是返航那一發）——都必須被忽略
        ns["_handle_sigterm"](15, None)

    client.on_command = cancelled_again

    with pytest.raises(SystemExit):
        ns["_handle_sigterm"](15, None)

    assert client.moves == [("cancel",), ("return_shelf", "S1"), ("return_home",)]
    assert ("undock_shelf",) not in client.moves
    assert pi.events() == ["run_pack"]


# ── 跑完就退場 ──────────────────────────────────────────────────────────────

def test_main_exits_the_process_after_the_finally_block(monkeypatch):
    """主流程結束≠行程結束：gRPC 背景執行緒會讓 process 掛著，pgrep 恆為真
    → deployer 互斥擋掉後續派工、watcher 永遠判 alive 不收帳。"""
    ns, client, pi = _load(monkeypatch, stops=[{"name": "站A"}])

    exits = _run_main(monkeypatch, ns)

    assert exits == [0]
    assert client.resolver_ready is True         # update_resolver 漏了＝error 10250
    # auto-homing 還原（finally）與終態回報都在退場之前
    assert client.auto_homing_writes == [False, True]
    assert [e for e in pi.events() if e != "run_pack"][-1] == "completed"


def test_finishing_failure_still_exits_the_process(monkeypatch):
    ns, client, pi = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}],
                           return_retries=0)
    client.return_shelf = lambda shelf: _Failed()

    assert _run_main(monkeypatch, ns) == [0]
    assert [e for e in pi.events() if e != "run_pack"][-1] == "failed"


# ── 到站移動失敗（配送型：一站失敗即整趟失敗） ────────────

class _Rejected:
    """站名不在地圖上（HIL 2026-09-30）：move 回 success=False、error_code=10253。"""
    success = False
    error_code = 10253


def _answer_moves(client, method, answers):
    """把 client 的移動方法換成依序回 answers（None＝照原本成功），用完一律成功。"""
    real = getattr(client, method)
    queue = list(answers)

    def move(*args):
        result = real(*args)
        return (queue.pop(0) or result) if queue else result

    setattr(client, method, move)


def test_a_stop_move_that_fails_once_is_retried_and_the_run_goes_on(monkeypatch):
    ns, client, pi = _load(monkeypatch, stops=[{"name": "站A"}])
    _answer_moves(client, "move_to_location", [_Rejected()])

    _run_main(monkeypatch, ns)

    assert client.moves == [("move_to", "站A"), ("move_to", "站A"), ("return_home",)]
    events = [e for e in pi.events() if e != "run_pack"]
    assert events.count("arrived") == 1 and events[-1] == "completed"


def test_an_interrupted_stop_move_is_not_retried(monkeypatch):
    """10001＝被人取消或被別的指令接手：重試等於人喊停 5 秒後機器人又自己動。"""
    class _Interrupted:
        success = False
        error_code = 10001
    ns, client, pi = _load(monkeypatch, stops=[{"name": "站A"}])
    _answer_moves(client, "move_to_location", [_Interrupted()])

    _run_main(monkeypatch, ns)

    assert client.moves == [("move_to", "站A"), ("return_home",)]
    failed = pi.of("failed")[0]
    assert "error_code=10001" in failed["error"] and "attempts=1" in failed["error"]


def test_a_stop_that_never_takes_fails_the_run_without_arriving(monkeypatch):
    """重試用完仍被拒：不回報到站、不播逐站語音、不等確認，回報 failed（帶站與錯誤碼）、
    run pack 判 fail、帶期限返航——舊版照樣回報到站、等逾時、最後 completed。"""
    ns, client, pi = _load(monkeypatch, verifies=["CORNER-X"])
    plays = _record_plays(ns)
    _answer_moves(client, "move_to_location", [_Rejected(), _Rejected()])

    assert _run_main(monkeypatch, ns) == [0]

    events = [e for e in pi.events() if e != "run_pack"]
    assert not {"arrived", "shake_confirmed", "timeout", "completed"} & set(events)
    assert events[-1] == "failed"
    assert [k for k, _ in plays if k == "0"] == []          # 沒到站＝不播到站語音
    failed = pi.of("failed")[0]
    assert "stop_index=0" in failed["error"] and "站A" in failed["error"]
    assert "error_code=10253" in failed["error"]
    assert failed["run_pack"]["outcome"] == {"CORNER-X": "fail"}
    assert "站A" in failed["run_pack"]["note"] and "10253" in failed["run_pack"]["note"]
    # 第一站兩次後就停，第二站一次都沒去；返航走 bounded_command
    assert client.moves == [("move_to", "站A"), ("move_to", "站A"), ("return_home",)]


def test_a_shelf_stop_that_never_takes_returns_the_shelf_home(monkeypatch):
    """搬架路線到站失敗：照既有失敗收尾把架子歸位再返航；層架位置不記成沒到的那一站。"""
    ns, client, pi = _load(monkeypatch, route_type="shelf", stops=[{"name": "站A"}])
    _answer_moves(client, "move_shelf", [_Rejected(), _Rejected()])

    _run_main(monkeypatch, ns)

    assert client.moves == [("move_shelf", "S1", "站A"), ("move_shelf", "S1", "站A"),
                            ("return_shelf", "S1"), ("return_home",)]
    failed = pi.of("failed")[0]
    assert failed["shelf_at"] != "站A"
    assert "arrived" not in pi.events()
