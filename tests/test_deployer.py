"""deployer 驗收。

- 雙執行器 pgrep 回報矩陣與「不可達≠空閒」三態：BUSY→拒派帶 busy／
  FREE→續派／判讀不出→回錯誤且不帶 busy（佇列標 failed，不無限重排）。
- 忙碌時絕不 pre-kill、pattern 必須用 bracket trick。
- 上傳內容：執行器 .py ＋ 共用層 _common.py 原封不動，加上這一趟的 config.json。
- setsid 啟動後的「起來確認」兩路徑：起得來回 ok／起不來回錯誤。
- push_sounds 吃 resolve_sounds 的 spec 形狀（也吃 stem 清單），缺檔略過。
- check_playground 三態：可達且有 kachaka_api／可達但 import 失敗／不可達。

`deploy()` 只以 "route" 呼叫（互動任務 kiosk_task 是 kiosk 的執行器，本專案
沒有那份原始碼）；`EXECUTORS` 仍保留兩個 pattern，因為同一台機器人可能同時被
kiosk 使用，忙碌判定要涵蓋兩者。

_Jupyter 以假物件替換：exec 依「機器人上正在跑哪些 pattern」模擬 shell 判斷，
並把指令本身回顯進輸出（重現 terminado 的回顯行為，用來驗證標記不會自我匹配）。
"""

import asyncio
import io
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from services import deployer  # noqa: E402
from services.robot_ref import RobotRef  # noqa: E402

REAL_JUPYTER = deployer._Jupyter        # autouse fixture 會換掉模組上的名字

REF = RobotRef(id="K1", ip="10.0.0.9", grpc_address="100.94.1.1:26400")
CONFIG = {"run_id": "r-1", "report_url": "http://pi:8530/api/routes/offline/report",
          "stops": [{"name": "會議室"}]}


class FakeJupyter:
    """依 running（正在跑的 pattern 集合）回應 pgrep；記錄所有下過的指令。"""

    instances = []
    running = ()
    raise_on = None       # "login" / "exec" / None
    mute_probe = False    # True＝pgrep 判讀不出（terminal 慢／settle 內沒輸出）
    never_up = False      # True＝setsid 後行程沒起來
    stubborn = False      # True＝pkill 殺不死（殭屍執行器）
    kachaka_api = "3.17.5"   # None＝Playground 內沒有 kachaka_api

    def __init__(self, robot_ip):
        self.robot_ip = robot_ip
        self.cmds = []
        self.calls = []       # (cmd, settle_s, until)
        self.uploaded = {}
        self.binaries = {}
        self.dirs = []
        self.alive = set(FakeJupyter.running)
        FakeJupyter.instances.append(self)

    def login(self):
        if FakeJupyter.raise_on == "login":
            raise OSError("robot unreachable")

    def mkdir(self, path):
        self.dirs.append(path)

    def upload(self, filename, content):
        self.uploaded[filename] = content

    def upload_binary(self, relpath, data):
        self.binaries[relpath] = data

    def exec(self, cmd, settle_s=2.5, until=None):
        if FakeJupyter.raise_on == "exec":
            raise OSError("terminal websocket failed")
        self.cmds.append(cmd)
        self.calls.append((cmd, settle_s, until))
        # 慢連線：標記在固定 settle 窗之後才吐出來，只有等標記的呼叫收得到。
        blind = FakeJupyter.slow and not until
        if "import kachaka_api" in cmd:        # Playground 檢查
            if FakeJupyter.kachaka_api is None:
                return cmd + "\nModuleNotFoundError: No module named 'kachaka_api'"
            return cmd if blind else cmd + "\nKAPI-OK " + FakeJupyter.kachaka_api
        if "pkill" in cmd and not FakeJupyter.stubborn:
            for pattern in deployer.EXECUTORS.values():   # 殺掉＝pgrep 就查不到了
                if pattern in cmd:
                    self.alive.discard(pattern)
        if "setsid" in cmd:          # 背景啟動：行程就此出現在 pgrep 裡
            if not FakeJupyter.never_up:
                # 起來的是這次部署的那一個（指令裡帶著它的檔名）
                for pattern in deployer.EXECUTORS.values():
                    if pattern.replace("[.]", ".") in cmd:
                        self.alive.add(pattern)
            return cmd
        if FakeJupyter.mute_probe or blind:   # 只有回顯、沒有輸出＝判讀不出
            return cmd
        # terminal 會回顯輸入指令；真正的輸出接在後面。
        hit = any(p in cmd for p in self.alive)
        return cmd + "\n" + ("KIOSK-BUSY" if hit else "KIOSK-FREE")


@pytest.fixture(autouse=True)
def fake_jupyter(monkeypatch):
    FakeJupyter.instances = []
    FakeJupyter.running = ()
    FakeJupyter.raise_on = None
    FakeJupyter.mute_probe = False
    FakeJupyter.never_up = False
    FakeJupyter.stubborn = False
    FakeJupyter.slow = False
    FakeJupyter.kachaka_api = "3.17.5"
    monkeypatch.setattr(deployer, "_Jupyter", FakeJupyter)
    monkeypatch.setattr(deployer, "SOUND_DIR_LOCAL", "")
    return FakeJupyter


TASK = deployer.EXECUTORS["kiosk"]
ROUTE = deployer.EXECUTORS["route"]


# ── 忙碌探測（雙執行器矩陣＋三態） ──────────────────────────────────────────

@pytest.mark.parametrize("running,expected", [
    ((), False),                 # 無執行器
    ((TASK,), True),             # 僅 kiosk_task（kiosk 的互動任務占用同一台）
    ((ROUTE,), True),            # 僅 route_executor
    ((TASK, ROUTE), True),       # 兩者都在
])
def test_any_executor_running_matrix(fake_jupyter, running, expected):
    fake_jupyter.running = running
    assert deployer.any_executor_running(REF) is expected


def test_any_executor_running_unreachable_is_none(fake_jupyter):
    fake_jupyter.raise_on = "login"
    assert deployer.any_executor_running(REF) is None


def test_any_executor_running_exec_error_is_none(fake_jupyter):
    fake_jupyter.raise_on = "exec"
    assert deployer.any_executor_running(REF) is None


def test_probe_covers_both_patterns_with_bracket_trick(fake_jupyter):
    deployer.any_executor_running(REF)
    cmd = fake_jupyter.instances[0].cmds[0]
    assert 'kiosk_task[.]py' in cmd
    assert 'route_executor[.]py' in cmd
    # 標記拆寫：指令本身不含完整的 KIOSK-BUSY／KIOSK-FREE 字串
    assert "KIOSK-BUSY" not in cmd and "KIOSK-FREE" not in cmd


@pytest.mark.parametrize("running", [(TASK,), (ROUTE,), (TASK, ROUTE)])
def test_deploy_busy_returns_busy_without_prekill(fake_jupyter, running):
    fake_jupyter.running = running
    result = deployer.deploy(REF, "route", CONFIG, [])
    assert result == {"ok": False, "busy": True,
                      "error": "機器人正在執行另一個任務，請等它完成或先取消"}
    jp = fake_jupyter.instances[0]
    assert not any("pkill" in c for c in jp.cmds)   # 絕不 pre-kill
    assert jp.uploaded == {}                        # 也不覆寫對方的腳本


def test_deploy_unknown_probe_is_error_not_free(fake_jupyter):
    """判讀不出＝不可達，不是空閒：不派工、不帶 busy（佇列標 failed 不重排）。"""
    fake_jupyter.mute_probe = True
    result = deployer.deploy(REF, "route", CONFIG, [])
    assert result == {"ok": False, "error": "無法確認機器人目前的執行狀態"}
    assert "busy" not in result
    assert fake_jupyter.instances[0].uploaded == {}


def test_deploy_probe_covers_both_patterns_with_bracket_trick(fake_jupyter):
    deployer.deploy(REF, "route", CONFIG, [])
    probe = fake_jupyter.instances[0].cmds[0]
    assert 'kiosk_task[.]py' in probe
    assert 'route_executor[.]py' in probe
    assert "KIOSK-BUSY" not in probe and "KIOSK-FREE" not in probe


# ── 上傳／啟動／起來確認 ─────────────────────────────────────────────────────

def test_deploy_free_uploads_and_starts(fake_jupyter):
    """上傳的是 repo 內那份真 .py（原封不動）＋共用層＋這一趟的 config.json。"""
    result = deployer.deploy(REF, "route", CONFIG, [])
    assert result == {"ok": True}
    jp = fake_jupyter.instances[0]
    assert jp.uploaded["route_executor.py"] == deployer._source("route_executor.py")
    assert jp.uploaded["_common.py"] == deployer._source("_common.py")
    assert json.loads(jp.uploaded["route_executor_config-r-1.json"]) == CONFIG
    # 站名不得變成 \uXXXX：參數檔落在機器人上要能直接讀
    assert "會議室" in jp.uploaded["route_executor_config-r-1.json"]
    start = next(c for c in jp.cmds if "setsid" in c)
    # run_id 走 argv：執行器據此找自己那一份參數檔（見 _common.load_config）
    assert "setsid nohup python3 -u /home/kachaka/route_executor.py r-1" in start
    assert ">> /tmp/route_executor-r-1.log" in start
    assert not any("pkill" in c for c in jp.cmds)


def test_deploy_gives_each_run_its_own_config_and_log(fake_jupyter):
    """參數檔與 log 都帶 run_id，log 用 append，並只留最近 10 份。

    固定檔名時兩趟部署互相覆寫：執行器要先 import kachaka_api 數秒才讀參數檔，HIL
    2026-09-25 兩輪裡 A 只比 B 的覆寫早不到 1 秒讀到自己的參數（慢幾百 ms 就會以對方
    的 run_id 與站點跑）；log 那邊 `> /tmp/<stem>.log` 每次部署 O_TRUNC，事故後上一趟
    的證據就沒了。
    """
    deployer.deploy(REF, "route", CONFIG, [])
    jp = fake_jupyter.instances[0]
    assert "route_executor_config.json" not in jp.uploaded    # 固定檔名不得再出現
    start = next(c for c in jp.cmds if "setsid" in c)
    assert "> /tmp/route_executor.log" not in start           # O_TRUNC 不得再出現
    assert "ls -1t /tmp/route_executor-*.log" in start
    assert f"tail -n +{deployer.LOG_KEEP + 1}" in start


@pytest.mark.parametrize("run_id,clean", [
    ("a b;rm -rf /", "a-b-rm--rf--"),      # 檔名要進 shell 指令
    ("", ""),                              # 沒有 run_id＝退回舊的固定檔名
])
def test_deploy_sanitizes_the_run_id_in_file_names(fake_jupyter, run_id, clean):
    deployer.deploy(REF, "route", {**CONFIG, "run_id": run_id}, [])
    jp = fake_jupyter.instances[0]
    suffix = f"-{clean}" if clean else ""
    assert f"route_executor_config{suffix}.json" in jp.uploaded
    start = next(c for c in jp.cmds if "setsid" in c)
    assert "rm -rf /home" not in start and ";rm -rf" not in start


def test_deploy_confirms_process_came_up(fake_jupyter):
    deployer.deploy(REF, "route", CONFIG, [])
    up = fake_jupyter.instances[0].cmds[-1]
    assert f'pgrep -f "{ROUTE}"' in up               # bracket trick
    assert "seq 1 10" in up and "sleep 0.2" in up
    assert "KIOSK-BUSY" not in up and "KIOSK-FREE" not in up


def test_deploy_fails_when_process_does_not_come_up(fake_jupyter):
    """起來確認查不到行程 → 不回 ok，也不回 busy（不能等 90s watcher 才發現）。"""
    fake_jupyter.never_up = True
    result = deployer.deploy(REF, "route", CONFIG, [])
    assert result == {"ok": False, "error": "route_executor 未成功啟動"}
    assert "busy" not in result


def test_deploy_unreachable_returns_error_not_busy(fake_jupyter):
    fake_jupyter.raise_on = "login"
    result = deployer.deploy(REF, "route", CONFIG, [])
    assert result["ok"] is False and not result.get("busy")
    assert "路線部署失敗" in result["error"]


# ── 語音推送 ────────────────────────────────────────────────────────────────

def test_push_sounds_uses_the_injected_dir_and_tolerates_missing_files(
        fake_jupyter, tmp_path, monkeypatch):
    sound_dir = tmp_path / "sounds"
    sound_dir.mkdir()
    (sound_dir / "arrive.wav").write_bytes(b"RIFFfake")
    deployer.configure(str(sound_dir))

    sounds = {"0": {"base": "arrive", "seconds": 2.0},
              "departure": {"base": "does_not_exist", "seconds": 1.0}}
    assert deployer.deploy(REF, "route", CONFIG, sounds) == {"ok": True}
    jp = fake_jupyter.instances[0]
    assert jp.binaries == {"kiosk_sounds/arrive.wav": b"RIFFfake"}
    assert jp.dirs == ["kiosk_sounds"]


def test_configure_sets_the_local_sound_dir():
    deployer.configure("data/sounds")
    assert deployer.SOUND_DIR_LOCAL == "data/sounds"


@pytest.mark.parametrize("sounds,expected", [
    (None, []),
    ({}, []),
    ([], []),
    (["a", "b", "a"], ["a", "b"]),                                  # stem 清單
    ({"arrival": "a", "timeout": "a", "departure": "b"}, ["a", "b"]),  # key→stem
    ({"0": {"base": "a", "seconds": 2}, "departure": {"base": "b"}}, ["a", "b"]),
])
def test_sound_stems_accepts_both_shapes(sounds, expected):
    assert deployer._sound_stems(sounds) == expected


# ── Playground 檢查（三態） ──────────────────────────────────────────────────

def test_check_playground_reports_the_kachaka_api_version(fake_jupyter):
    assert deployer.check_playground(REF) == {
        "ok": True, "jupyter": True, "kachaka_api": "3.17.5"}


def test_check_playground_marker_is_split_to_survive_the_echo(fake_jupyter):
    """terminal 會回顯指令：指令字面上不得出現完整的 KAPI-OK（否則恆為真）。"""
    deployer.check_playground(REF)
    cmd = fake_jupyter.instances[0].cmds[0]
    assert "import kachaka_api" in cmd
    assert "KAPI-OK" not in cmd


def test_check_playground_without_kachaka_api_is_not_ok(fake_jupyter):
    """Jupyter 通、但 Playground 沒裝 kachaka_api：分開回答才知道卡在哪一段。"""
    fake_jupyter.kachaka_api = None
    result = deployer.check_playground(REF)
    assert result["ok"] is False and result["jupyter"] is True
    assert result["kachaka_api"] is None and result["error"]


def test_check_playground_unreachable_reports_jupyter_false(fake_jupyter):
    fake_jupyter.raise_on = "login"
    result = deployer.check_playground(REF)
    assert result["ok"] is False and result["jupyter"] is False
    assert "robot unreachable" in result["error"]


# ── 停止 ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("executor,pattern,other", [
    ("route", ROUTE, "kiosk_task"), ("kiosk", TASK, "route_executor")])
def test_stop_kills_only_the_named_executor(fake_jupyter, executor, pattern, other):
    assert deployer.stop(REF, executor) == {"ok": True}
    cmd = fake_jupyter.instances[0].cmds[0]
    assert f'pkill -f "{pattern}"' in cmd
    assert other not in cmd


def test_stop_confirms_the_process_is_really_gone(fake_jupyter):
    """殺完要照 deploy 的做法輪詢 pgrep 確認——只送 pkill 就回 ok 是舊行為。"""
    fake_jupyter.running = (ROUTE,)
    assert deployer.stop(REF, "route") == {"ok": True}
    cmd = fake_jupyter.instances[0].cmds[0]
    assert f'pgrep -f "{ROUTE}"' in cmd and "seq 1 10" in cmd
    assert "KIOSK-BUSY" not in cmd and "KIOSK-FREE" not in cmd   # 標記拆寫


def test_stop_retries_once_then_reports_the_executor_still_alive(fake_jupyter):
    """殭屍執行器：兩次 pkill 都殺不死 → 回 alive，佇列據此凍住而不是靜默放行。"""
    fake_jupyter.running = (ROUTE,)
    fake_jupyter.stubborn = True

    result = deployer.stop(REF, "route")
    assert result["ok"] is False and result["alive"] is True
    assert "route_executor.py" in result["error"]
    assert len([c for c in fake_jupyter.instances[0].cmds if "pkill" in c]) == 2


def test_stop_unreadable_output_is_not_reported_as_alive(fake_jupyter):
    """判讀不出（terminal 慢）≠ 執行器還活著：不凍佇列，照舊只回錯誤。"""
    fake_jupyter.mute_probe = True
    result = deployer.stop(REF, "route")
    assert result == {"ok": False, "error": "無法確認執行器是否已停止"}


def test_stop_unreachable_returns_error(fake_jupyter):
    fake_jupyter.raise_on = "login"
    result = deployer.stop(REF, "route")
    assert result["ok"] is False and "alive" not in result


# ── 孤兒強停（SIGKILL） ──────────────────────────────────────────────────────

def test_kill_orphans_sigkills_both_executors_in_one_command(fake_jupyter):
    """孤兒卡在 gRPC／鎖上（SIGTERM handler 輪不到執行）或在取消收尾中（之後的 SIGTERM
    一律忽略）：只有 SIGKILL 殺得掉。兩個 pattern 同一發，中間不留新部署插隊的空檔。"""
    fake_jupyter.running = (ROUTE,)

    assert deployer.kill_orphans(REF) == {"ok": True}
    kill = fake_jupyter.instances[0].cmds[0]
    assert f'pkill -KILL -f "{ROUTE}"' in kill and f'pkill -KILL -f "{TASK}"' in kill


def test_kill_orphans_reports_a_survivor(fake_jupyter):
    """SIGKILL 之後還在＝連核心都收不掉（或 pkill 根本沒送到）：不得回報成已清掉。"""
    fake_jupyter.running = (ROUTE,)
    fake_jupyter.stubborn = True

    result = deployer.kill_orphans(REF)
    assert result["ok"] is False and result["alive"] is True


def test_kill_orphans_unreadable_output_is_not_success(fake_jupyter):
    fake_jupyter.mute_probe = True
    assert deployer.kill_orphans(REF) == {
        "ok": False, "error": "無法確認執行器是否已停止"}


# ── 取消用的輕量停止 ────────────────────────────────────────────────────────

def test_signal_cancel_sends_one_sigterm_and_verifies_nothing(fake_jupyter):
    """取消＝通知收尾：一發 pkill 就回，不 pgrep、不重試、不回 alive。

    執行器收到 SIGTERM 會先把層架載回家區歸位再退出（跨區要好幾分鐘），這段期間它
    還活著是正常的。驗證死透只會把它誤判成殭屍（→ 凍佇列＋「停不掉」告警）。
    """
    fake_jupyter.running = (ROUTE,)

    assert deployer.signal_cancel(REF, "route") == {"ok": True}

    cmds = fake_jupyter.instances[0].cmds
    assert len(cmds) == 1 and f'pkill -f "{ROUTE}"' in cmds[0]
    assert "pgrep" not in cmds[0] and "kiosk_task" not in cmds[0]


def test_signal_cancel_unreachable_returns_error_without_alive(fake_jupyter):
    """機器人不可達：回錯誤讓呼叫端記一句 log，但絕不帶 alive（那會凍住佇列）。"""
    fake_jupyter.raise_on = "login"
    result = deployer.signal_cancel(REF, "route")
    assert result["ok"] is False and "alive" not in result


# ── 標記提前結束（settle 窗變上限） ──────────────────────────────────────────

class FakeWS:
    """假 terminal websocket：frames 是 (指令送出後幾秒, 輸出) 清單。"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.t0 = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, payload):
        self.t0 = time.monotonic()

    async def recv(self):
        while True:                              # 沒到時間就不吐（wait_for 會逾時重來）
            if (self.frames and self.t0 is not None
                    and time.monotonic() - self.t0 >= self.frames[0][0]):
                return json.dumps(["stdout", self.frames.pop(0)[1]])
            await asyncio.sleep(0.01)


def _jupyter_with_ws(monkeypatch, frames):
    """真的 _Jupyter（autouse fixture 換掉的是模組上的名字），只換掉 HTTP 與 WS。"""
    jp = REAL_JUPYTER("10.0.0.9")
    monkeypatch.setattr(jp, "_req", lambda *a, **kw: io.BytesIO(b'{"name": "t1"}'))
    monkeypatch.setattr(deployer.websockets, "connect",
                        lambda *a, **kw: FakeWS(frames))
    return jp


def test_terminal_exec_returns_as_soon_as_the_marker_arrives(monkeypatch):
    """標記晚到（慢連線）也收得到，而且命中就回——settle_s 只是上限。"""
    jp = _jupyter_with_ws(monkeypatch, [(0.05, "echo\n"), (0.4, "KIOSK-FREE\n")])

    started = time.monotonic()
    out = jp.exec("probe", settle_s=8.0, until=("KIOSK-BUSY", "KIOSK-FREE"))
    elapsed = time.monotonic() - started

    assert "KIOSK-FREE" in out
    assert elapsed < 4.0                         # 沒有等滿 8 秒上限


def test_terminal_exec_waits_the_whole_limit_when_the_marker_never_arrives(monkeypatch):
    """標記沒出現＝等滿上限才回，輸出裡沒有標記（呼叫端據此判讀不出／回 None）。"""
    jp = _jupyter_with_ws(monkeypatch, [(0.05, "no verdict here\n")])

    started = time.monotonic()
    out = jp.exec("probe", settle_s=0.6, until=("KIOSK-BUSY", "KIOSK-FREE"))
    elapsed = time.monotonic() - started

    assert "KIOSK-" not in out
    assert elapsed >= 0.6
    assert deployer._probe.__doc__          # （None 的判讀由 _probe 做，見下一條）


def test_slow_markers_are_still_read_as_a_verdict(fake_jupyter):
    """慢連線的回歸：標記在固定 settle 窗之後才吐出來。

    舊行為＝四個判讀點都收不到標記：忙碌探測回 None（「無法確認執行狀態」）、部署
    的起來確認回「未成功啟動」（run 標 failed，執行器其實在跑）、stop 回「無法確認」、
    Playground 檢查說沒有 kachaka_api。
    """
    fake_jupyter.slow = True

    assert deployer.any_executor_running(REF) is False
    assert deployer.deploy(REF, "route", CONFIG, []) == {"ok": True}
    assert deployer.stop(REF, "route") == {"ok": True}
    assert deployer.check_playground(REF)["kachaka_api"] == "3.17.5"


def test_verdict_calls_carry_the_marker_and_a_generous_limit(fake_jupyter):
    """四個判讀點都要帶 until；沒帶 until 的（setsid 啟動、pkill）行為不變。"""
    deployer.deploy(REF, "route", CONFIG, [])
    probe, start, up = fake_jupyter.instances[0].calls
    assert probe[2] == ("KIOSK-BUSY", "KIOSK-FREE") and probe[1] >= 8.0
    assert "setsid" in start[0] and start[2] is None      # 啟動不等標記
    assert up[2] == ("KIOSK-BUSY", "KIOSK-FREE") and up[1] >= 10.0

    deployer.check_playground(REF)
    kapi = fake_jupyter.instances[-1].calls[0]
    assert kapi[2] == ("KAPI-OK",) and kapi[1] >= 20.0    # 冷 Playground import 慢

    deployer.signal_cancel(REF, "route")
    assert fake_jupyter.instances[-1].calls[0][2] is None  # 取消只送一發，不等標記


# ── 精準強停（取消收尾逾時：只殺那一趟） ──────────────────────────────────────

class _KillRunJupyter:
    """kill_run 專用：記下指令，回腳本化的輸出（pkill 結果 → pgrep 結果）。"""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.cmds = []

    def __call__(self, robot_ip):
        return self

    def login(self):
        pass

    def exec(self, cmd, settle_s=2.0, until=None):
        self.cmds.append(cmd)
        return cmd + "\n" + self.outputs.pop(0)


def _kill_pattern(cmd):
    import re as _re
    return _re.search(r'pkill -KILL -f "([^"]+)"', cmd).group(1)


def test_kill_run_pattern_matches_only_that_run(monkeypatch):
    """HIL 2026-09-30：計時器綁 run_id，pattern 只配得到以那個 run_id 啟動的執行器
    ——下一趟（不同 run_id）、另一種執行器、run_id 前綴相同的別趟都不碰。"""
    import re as _re
    fake = _KillRunJupyter(["KIOSK-KILLED", "KIOSK-FREE"])
    monkeypatch.setattr(deployer, "_Jupyter", fake)

    assert deployer.kill_run(REF, "route", "run-1.a") == {"ok": True, "killed": True}
    pattern = _kill_pattern(fake.cmds[0])
    assert _re.search(pattern, "python3 -u /home/kachaka/route_executor.py run-1.a")
    assert not _re.search(pattern, "python3 -u /home/kachaka/route_executor.py run-2")
    assert not _re.search(pattern, "python3 -u /home/kachaka/route_executor.py run-1.ab")
    assert not _re.search(pattern, "python3 -u /home/kachaka/route_executor.py run-1Xa")
    assert not _re.search(pattern, "python3 -u /home/kachaka/kiosk_task.py run-1.a")
    assert "kiosk_task" not in fake.cmds[0]
    assert pattern in fake.cmds[1]                     # 事後只探這一趟


def test_kill_run_already_gone_is_not_a_kill(monkeypatch):
    """那一趟已乾淨退場（常態）：撲空回 killed=False，呼叫端不得當成強停過。"""
    monkeypatch.setattr(deployer, "_Jupyter", _KillRunJupyter(["KIOSK-NONE", "KIOSK-FREE"]))
    assert deployer.kill_run(REF, "kiosk", "r-9") == {"ok": True, "killed": False}


def test_kill_run_survivor_and_unreadable(monkeypatch):
    monkeypatch.setattr(deployer, "_Jupyter", _KillRunJupyter(["KIOSK-KILLED", "KIOSK-BUSY"]))
    result = deployer.kill_run(REF, "route", "r-9")
    assert result["ok"] is False and result["alive"] is True
    monkeypatch.setattr(deployer, "_Jupyter", _KillRunJupyter([""]))
    assert deployer.kill_run(REF, "route", "r-9")["ok"] is False
