#!/usr/bin/env python3
"""機器人端執行器的共用層（kiosk_task.py／route_executor.py 各 import 一次）。

⚠️ 這個檔案跟兩支執行器一起被上傳到機器人 Playground 容器內執行：只准
`kachaka_api` raw SDK ＋ Python 3.9 stdlib，不得 import 任何 kiosk backend 模組。
檔內的 print 是遠端行程的輸出（不共用 kiosk 這個 process 的 logging handler）——
不要改成 logger。

兩支執行器共用的一切都住在這裡：參數載入、gRPC 連線、帶時戳的 log、回報（心跳
／必達）、auto-homing 防護、帶期限的收尾指令、IMU 搖晃偵測、語音 clip 冪等上傳。
執行器只留自己的任務流程。
"""

import hashlib
import json
import os
import signal
import sys
import threading
import time
import urllib.request

import kachaka_api

SOUND_DIR = "/home/kachaka/kiosk_sounds"
# 一趟一包證據（sigma run pack 契約）。env 覆寫是給測試用的——機器人上就是這個路徑。
RUN_PACK_DIR = os.environ.get("KIOSK_RUN_PACK_DIR") or "/home/kachaka/_runs"

TAG = "executor"         # log 前綴（init 指定）
client = None            # gRPC client（init 建立）
RUN_ID = ""
REPORT_URL = ""
CONFIRM_URL = ""         # 到站確認輪詢端點（空＝這趟只認搖晃）
SHELF_NAME = ""          # 這趟搬的層架（空＝空手任務）
SOUNDS = {}              # key → {"base": WAV 檔名 stem, "seconds": clip 長度}
AUTO_HOMING_RESTORE = True   # 收尾把 auto-homing 還原成的值（派工端給，見 _auto_homing_restore）
TARGET = ""              # run pack 的 target＝這台 Pi 的 Targets 鍵
VERIFIES = []            # run pack 的 verifies（派工端指定；執行器不猜）
CODE = {}                # run pack 的 code（派工端的 git sha／image tag）

# 必達回報的兩個窗（見 send_durable）。
REPORT_WINDOW_SEC = 600.0    # 收帳窗：腳本退場前的最後一則，丟了就沒有第二次機會
PICKUP_WINDOW_SEC = 60.0     # 途中的關鍵事件：機器人還站在現場，不能為回報久留

_SHELF_AT = ""           # 層架最後已知位置（空＝還在原位／家）
FINAL_LEG_TIMEOUT = 600.0   # 沒有收尾總上限時，一步移動最多等這麼久：
                            # 只防「指令永遠不回結果」


def load_config(name):
    """讀執行器的參數檔（部署時與 .py 檔一起上傳到同一個目錄）。

    檔名帶 run_id（`<name>_config-<run_id>.json`）：固定檔名時兩趟部署共寫同一個檔，
    而執行器要先 import kachaka_api 數秒才讀它——HIL 兩輪裡 A 只比 B 的覆寫早不到
    1 秒讀到自己的參數，慢幾百 ms 就會以對方的 run_id 與站點跑。run_id 由 argv[1]（deployer 啟動時
    帶）或 KIOSK_RUN_ID 提供；兩者皆無＝舊的固定檔名（相容在途的舊部署）。
    KIOSK_EXECUTOR_CONFIG 可覆寫整個路徑：測試直接 import 這些模組，參數檔不在原始碼
    旁邊。
    """
    path = os.environ.get("KIOSK_EXECUTOR_CONFIG")
    if not path:
        run_id = (sys.argv[1] if len(sys.argv) > 1
                  else os.environ.get("KIOSK_RUN_ID", ""))
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            name + "_config" + ("-" + run_id if run_id else "") + ".json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def init(tag, run_id, report_url, grpc_candidates,
         shelf_name="", sounds=None, confirm_url="", auto_homing_restore=True,
         cleanup_max_s=None, target="", verifies=None, code=None):
    """接上這一支執行器的身分與參數，並連上機器人（回傳 gRPC client）。

    auto_homing_restore／cleanup_max_s＝收尾政策（容器裡讀不到 settings，只能下發）；
    target／verifies／code＝run pack 的派工端欄位。
    """
    global TAG, client, RUN_ID, REPORT_URL, CONFIRM_URL, SHELF_NAME, SOUNDS
    global AUTO_HOMING_RESTORE, CLEANUP_MAX_SEC, TARGET, VERIFIES, CODE
    TAG = tag
    AUTO_HOMING_RESTORE = bool(auto_homing_restore)
    CLEANUP_MAX_SEC = float(cleanup_max_s or CLEANUP_MAX_SEC)
    TARGET = target or ""
    VERIFIES = list(verifies or [])
    CODE = dict(code or {})
    RUN_ID = run_id
    REPORT_URL = report_url
    CONFIRM_URL = confirm_url
    SHELF_NAME = shelf_name
    SOUNDS = sounds or {}
    client = _connect(grpc_candidates)
    return client


def _ts():
    """log 時戳。無時戳的 log 會讓除錯時把「回報在暫斷窗重試」誤判
    成「腳本卡在某個移動」——判讀遠端行程只有這一份輸出，時間是必要欄位。"""
    return time.strftime("%H:%M:%S")


def log(*args):
    """遠端行程的唯一輸出管道（帶時戳與執行器名）。"""
    print(_ts(), "[" + TAG + "]", *args, flush=True)


def _connect(candidates):
    """依序試候選位址，第一個回應的就用。"""
    last_err = None
    for addr in candidates:
        try:
            c = kachaka_api.KachakaApiClient(addr)
            c.get_robot_serial_number()      # 探測——不可達會丟例外
            log("Connected via", addr)
            return c
        except Exception as exc:
            last_err = exc
            log("Connect failed via", addr, ":", exc)
    raise RuntimeError("No reachable gRPC endpoint: %s" % last_err)


# ── 回報 ──────────────────────────────────────────────────────────────────────

def _post(data):
    try:
        req = urllib.request.Request(
            REPORT_URL, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            return True
    except Exception:
        return False


def send(data, retries=0):
    """進度回報（心跳性質）：丟了無妨，不值得為它把機器人晾在原地。

    終態一律走 send_durable——那一則丟了 kiosk 就再也收不到帳。
    """
    for i in range(1 + retries):
        if _post(data):
            return True
        if i < retries:
            time.sleep(10)
    return False


def send_durable(data, window=REPORT_WINDOW_SEC, label=""):
    """必達回報：指數退避（2 秒起、60 秒封頂）重試到 window 用盡才放棄。

    kiosk 端只有這一條收帳管道。終態這一則丟了，run 就永遠懸在 offline_running、
    層架電子紙鎖死在送貨訊息、佇列也不放行下一趟（實測：delivered 之後
    撞上暫斷窗，單發的 wait_timeout 直接被吞，紙面鎖死 20 分鐘）。退避的兩端都要
    顧：前幾次密集重試搶回短暫斷線，之後拉長間隔撐住整個暫斷窗而不洗爆 kiosk。
    """
    deadline = time.monotonic() + window
    delay = 2.0
    while True:
        if _post(data):
            return True
        if time.monotonic() >= deadline:
            log("final report dropped:", label)
            return False
        time.sleep(delay)
        delay = min(delay * 2, 60.0)


# ── auto-home 防護 ────────────────────────────────────────
# 機器人設定「30 秒不動作自動返航」：到站等人確認時完全靜止，auto-home 會半路把
# 機器人開回充電座，整條路線就亂掉。
# 整趟任務停用，結束時（含取消路徑）還原成**站點的期望值**（派工端隨 config 下發）。
_AUTO_HOMING_DISABLED = False    # 這一趟真的把它關掉了（沒關過就不還原）
AUTO_HOMING_RESTORED = None      # None＝沒動過／True＝已還原／False＝還原失敗


def _auto_homing_disable():
    global _AUTO_HOMING_DISABLED
    try:
        client.set_auto_homing_enabled(False)
        _AUTO_HOMING_DISABLED = True
        log("auto-homing disabled (restore target:", AUTO_HOMING_RESTORE, ")")
    except Exception as exc:
        log("auto-homing disable failed:", exc)


def _auto_homing_restore():
    """還原成 config 指定的值——不是「進場時看到的值」。

    存進場值的舊做法會把錯值一路傳染下去：第二個執行器看到第一個已關的 False，
    結束時「restored to False」；一次 SIGKILL（殭屍只能 -9）之後每一趟都存 False、
    還 False，現場永久失去自動回充且無告警（HIL round 1：機器人以 11802 停在離座
    14 cm、4 分鐘沒充電）。站點的期望值
    由派工端（settings `auto_homing_restore`）給，每趟都還原成它。
    回 True＝已還原／False＝還原失敗（最終回報帶 auto_homing_restored=false）／
    None＝這趟沒關過它。還原成功後就是 no-op，失敗則留給退場那一步再試一次。
    """
    global _AUTO_HOMING_DISABLED, AUTO_HOMING_RESTORED
    if not _AUTO_HOMING_DISABLED:
        return AUTO_HOMING_RESTORED
    try:
        client.set_auto_homing_enabled(AUTO_HOMING_RESTORE)
        _AUTO_HOMING_DISABLED = False
        AUTO_HOMING_RESTORED = True
        log("auto-homing restored to", AUTO_HOMING_RESTORE)
    except Exception as exc:
        AUTO_HOMING_RESTORED = False
        log("auto-homing restore failed:", exc)
    return AUTO_HOMING_RESTORED


def report_flags():
    """最終回報要補的收尾旗標：auto-homing 沒還原成功時現場沒有第二次機會發現。"""
    return {} if AUTO_HOMING_RESTORED is not False else {"auto_homing_restored": False}


# ── 非阻斷下令：_issue／_poll＋結果 watcher ───────────────────────────────────
# 主執行緒是唯一下令者（StartCommand／cancel）；結果 watcher 以 cursor 長輪詢結果
# 串流，用 command_id 對號記帳。

EXIT_DEADLINE_SEC = 60      # 退場收尾（還原 auto-homing＋送出 run pack）的硬上限
EXIT_FLOOR_SEC = 5          # 取消收尾的預算用盡時，退場那幾步仍保證有這麼久（見 exit_budget）
CANCELLED_CODE = 10001      # 指令被取消（外部 cancel_command／App／機身按鈕）

# RLock：SIGTERM handler 跑在主執行緒上、插在任兩行 bytecode 之間；主執行緒握著鎖時
# 被打斷，handler 裡的 abort_command 要能重入（每段臨界區都只是單一讀寫，重入無害）
_cmd_lock = threading.RLock()
_cmd_results = {}           # command_id → (success, error_code)
_cmd_current = None         # 我們最後一發的 command_id（之前的都被它蓋掉了）
_watch_stop = threading.Event()
_watch_thread = None


def _watch_results(cursor):
    """背景執行緒：帶 cursor 長輪詢結果串流。只記帳，不下令。

    CANCELLED＝這 2 秒沒有新結果（常態），照常重試；其他錯誤 back-off 免得吃滿 CPU。
    """
    pb2 = kachaka_api.pb2
    while not _watch_stop.is_set():
        try:
            resp = client.stub.GetLastCommandResult(
                pb2.GetRequest(metadata=pb2.Metadata(cursor=cursor)), timeout=2.0)
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not (callable(code) and str(code()).endswith("CANCELLED")):
                time.sleep(0.1)
            continue
        if resp.metadata.cursor == cursor:
            time.sleep(0.05)
            continue
        cursor = resp.metadata.cursor
        with _cmd_lock:
            _cmd_results[resp.command_id] = (bool(resp.result.success),
                                             int(resp.result.error_code))


def _ensure_watcher():
    """第一發之前先取 cursor 種子再起 watcher——種子取在下令之後，結果可能已經發佈、
    永遠對不到號。"""
    global _watch_thread
    if _watch_thread is not None and _watch_thread.is_alive():
        return
    pb2 = kachaka_api.pb2
    seed = client.stub.GetCommandState(
        pb2.GetRequest(metadata=pb2.Metadata(cursor=0)), timeout=5).metadata.cursor
    _watch_stop.clear()
    _watch_thread = threading.Thread(target=_watch_results, args=(seed,),
                                     name="cmd-watch", daemon=True)
    _watch_thread.start()


def _command(kind, target, shelf_id):
    """依 SDK base.py 各 helper 的組法建 pb2.Command（名字照 SDK 一樣經 resolver 轉 id）。

    return_home／return_shelf／undock_shelf 沒有目的地（收尾的帶期限版用）。
    """
    pb2 = kachaka_api.pb2
    if kind == "return_home":
        return pb2.Command(return_home_command=pb2.ReturnHomeCommand())
    if kind == "return_shelf":
        return pb2.Command(return_shelf_command=pb2.ReturnShelfCommand(
            target_shelf_id=(client.resolver.resolve_shelf_id_or_name(shelf_id)
                             if shelf_id else "")))
    if kind == "undock_shelf":
        return pb2.Command(undock_shelf_command=pb2.UndockShelfCommand())
    location_id = client.resolver.resolve_location_id_or_name(target)
    if kind == "move_to_location":
        return pb2.Command(move_to_location_command=pb2.MoveToLocationCommand(
            target_location_id=location_id))
    if kind == "move_shelf":
        return pb2.Command(move_shelf_command=pb2.MoveShelfCommand(
            target_shelf_id=client.resolver.resolve_shelf_id_or_name(shelf_id),
            destination_location_id=location_id))
    raise ValueError("unsupported command kind: %s" % kind)


def _issue(kind, target_id, shelf_id="", title=""):
    """非阻斷下一發（cancel_all=True 覆蓋現行指令），回 handle（command_id）。

    不用 SDK 的 wait_for_completion=False：它只回 Result、把 command_id 丟了，對不了號。
    受理失敗（result.success=False）丟例外。
    """
    global _cmd_current
    _ensure_watcher()
    request = kachaka_api.pb2.StartCommandRequest(
        command=_command(kind, target_id, shelf_id), cancel_all=True, title=title)
    response = client.stub.StartCommand(request, timeout=5)
    if not response.result.success:
        raise RuntimeError("StartCommand rejected (%s, error_code=%d)"
                           % (kind, response.result.error_code))
    with _cmd_lock:
        _cmd_current = response.command_id
    log("issue", kind, target_id, "->", response.command_id)
    return response.command_id


def _poll(handle):
    """"pending"／"ok"／"failed"／"preempted"。

    被我們自己後來那一發蓋掉的 handle 一律 preempted——它的 10001 只有時會發佈，
    收到了也不能當失敗；history 與 CommandState 都不可信，只認結果串流。
    """
    with _cmd_lock:
        got = _cmd_results.get(handle)
        current = _cmd_current
    if got is not None and got[0]:
        return "ok"
    if handle != current:
        return "preempted"
    return "failed" if got is not None else "pending"


def _result_of(handle):
    with _cmd_lock:
        return _cmd_results.get(handle)


# ── 收尾期限（HIL 2026-09-25／26，韌體 3.18.1） ────────────────────────────────
# blocking 包裝（kachaka_api 3.17.5 base.py:213-249）用 cursor 輪詢
# GetLastCommandResult 直到 command_id 相符，**沒有 timeout**；而 3.18.1 對被他方
# cancel_command 覆蓋的指令不一定發佈結果（10001 只有時出現，3/11）——收尾裡那一發
# blocking return_home 就這樣卡成殭屍（兩輪各 4.5／6 分鐘，只能 pkill -9；產品的
# deployer 當時只送 SIGTERM）。所以收尾對機器人的每個等待都走 bounded_command：
# 非阻斷下令＋帶期限的狀態輪詢（結果串流對號，或「閒置＝PENDING＋空 command」），
# 逾時取消並無條件退場。
CLEANUP_MAX_SEC = 120.0      # 收尾總上限（config "cleanup_max_s"）
CLEANUP_POLL_SEC = 0.5
CLEANUP_IDLE_SAMPLES = 3     # 連續這麼多次閒置＝這一步結束了（結果沒發佈也不再等）
# 下令之後這麼久才准用「閒置」推斷這一步結束了。實測：
# `StartCommand(cancel_all=True)` 8–20 ms 受理，但韌體要煞停、重規劃、
# 再起步——空車 0.9–1.3 s、載架 1.2–2.1 s、偶有 3.5 s，而收尾的第一步緊接在
# abort_command 的 cancel_command 之後，那時再下一發 move_shelf 要 7 s 才起步。
# 沒有這個窗，3 × CLEANUP_POLL_SEC＝1.5 秒的閒置判定會落在起步前：收尾第一步立刻被
# 判成「沒有結果就結束了」回 success=False，取消路徑於是就地 undock 把層架擱在走廊
# ——正是這層防護要消滅的結局。只延後閒置推斷，結果串流那一路（_poll）不受影響，
# 所以健康的一步照舊在結果到手時就返回。
CLEANUP_SETTLE_SEC = 8.0
COMMAND_RUNNING = 2          # pb2.CommandState 的 RUNNING
_CLEANUP_DEADLINE = None     # 收尾的絕對期限（None＝不在收尾）
_CLEANUP_BAIL = None         # 逾時要走的退場（執行器註冊；沒註冊就丟 CleanupTimeout）


class CleanupTimeout(Exception):
    """收尾某一步等到期限還沒結束（沒註冊 bail 時才會被丟出來）。"""


def set_cleanup_bail(fn):
    """註冊「收尾逾時就照這條退場」——執行器的退場序列（最後一行是 os._exit）。"""
    global _CLEANUP_BAIL
    _CLEANUP_BAIL = fn


def arm_cleanup_deadline(seconds=None):
    """收尾開始：立下總上限。

    SIGALRM 不裝 handler＝逾時由核心直接結束行程（不經 GIL、不看哪條執行緒握著鎖），
    這是「不會留下殭屍」的最後保證；派工端在 cleanup_max_s＋10 秒後仍看到行程才
    SIGKILL。只在主執行緒（SIGTERM handler 內）呼叫。
    """
    global _CLEANUP_DEADLINE
    limit = float(CLEANUP_MAX_SEC if seconds is None else seconds)
    _CLEANUP_DEADLINE = time.monotonic() + limit
    signal.alarm(max(int(limit), 1))


def in_cleanup():
    return _CLEANUP_DEADLINE is not None


def cleanup_remaining():
    """收尾還剩幾秒（沒在收尾＝無上限，正常流程逐字不受影響）。"""
    if _CLEANUP_DEADLINE is None:
        return float("inf")
    return max(_CLEANUP_DEADLINE - time.monotonic(), 0.0)


def exit_budget():
    """退場那幾步（run pack）能用的秒數。

    收尾剩下的預算，但至少 EXIT_FLOOR_SEC：預算正好用盡時觸發的退場也要來得及把證據
    送出去，否則最該留下紀錄的那一趟反而什麼都沒留下。派工端的
    SIGKILL 寬限（cleanup_max_s＋10 秒）蓋得住這個 floor。
    """
    if _CLEANUP_DEADLINE is None:
        return float("inf")
    return max(cleanup_remaining(), EXIT_FLOOR_SEC)


def _idle():
    """機器人明確沒在執行任何指令。

    閒置＝GetCommandState 回 PENDING 且 command 是空的（`state != 0`
    會把閒置當忙碌、`is_command_running()` 會放過排隊中的
    PENDING）。問不出來回 False——當作還在忙，不搶著往下走。
    """
    try:
        state, command = client.get_command_state()
    except Exception as exc:
        log("get_command_state failed:", exc)
        return False
    if int(state) == COMMAND_RUNNING:
        return False
    return command.WhichOneof("command") is None


def bounded_command(kind, target="", shelf_id="", label="", limit=None):
    """收尾專用的一步移動：非阻斷下令 → 輪詢結果／閒置 → 逾時取消並退場。

    回 pb2.Result（呼叫端沿用現行對 success=False 的處理）。逾時：log、
    cancel_command，然後照註冊的 bail 無條件退場——少走一段收尾遠比留下一個
    誰都殺不掉的殭屍好。
    """
    global _cmd_current
    label = label or kind
    if limit is None:
        # 沒在收尾（呼叫端漏了 arm_cleanup_deadline）也不能無限等：退回最後一段的上限
        limit = cleanup_remaining() if in_cleanup() else FINAL_LEG_TIMEOUT
    budget = min(limit, cleanup_remaining())
    try:
        handle = _issue(kind, target, shelf_id, "cleanup:" + label)
    except Exception as exc:
        log("cleanup command rejected:", label, exc)
        return kachaka_api.pb2.Result(success=False, error_code=0)
    deadline = time.monotonic() + budget
    settle = time.monotonic() + CLEANUP_SETTLE_SEC   # 起步前的閒置不算結束
    idle = 0
    while True:
        polled = _poll(handle)
        if polled == "ok":
            return kachaka_api.pb2.Result(success=True, error_code=0)
        if polled in ("failed", "preempted"):
            got = _result_of(handle) or (False, CANCELLED_CODE)
            log("cleanup command ended:", label, got)
            return kachaka_api.pb2.Result(success=False, error_code=got[1])
        idle = idle + 1 if (time.monotonic() >= settle and _idle()) else 0
        if idle >= CLEANUP_IDLE_SAMPLES:
            # 結果沒發佈、機器人也閒著：3.18.1 對被覆蓋的指令不一定發結果，再等下去
            # 就是 HIL 那個殭屍。當這一步結束（成敗未知，照 success=False 回）
            log("cleanup command ended without a result:", label)
            return kachaka_api.pb2.Result(success=False, error_code=0)
        if time.monotonic() >= deadline:
            break
        time.sleep(CLEANUP_POLL_SEC)
    log("cleanup step timed out:", label)
    try:
        client.cancel_command()
    except Exception as exc:
        log("cancel_command failed:", exc)
    with _cmd_lock:
        _cmd_current = None
    if _CLEANUP_BAIL is not None:
        _CLEANUP_BAIL(label)                   # 無條件退場（os._exit）
    raise CleanupTimeout(label)


_EXIT_ARMED = False         # 已進退場收尾（跑完的 finally 或取消收尾的最後幾步）


def exit_armed():
    return _EXIT_ARMED


def arm_exit_deadline(seconds=None):
    """退場收尾的硬上限：EXIT_DEADLINE_SEC 內沒走到 os._exit 就由核心直接結束行程。

    收尾那幾步（例如 auto-homing 還原的 gRPC）一旦卡住，行程就帶著
    18 條 gRPC 執行緒活下去——pgrep 恆真，後續每一次派工都被判 busy（2026-09-29 現場
    實測：印完 Done 後掛了 1.5 小時，SIGTERM 也收不掉）。SIGALRM 不裝 handler＝預設
    動作由核心終止行程，不經 GIL、不看哪條執行緒握著鎖。只在主執行緒呼叫。

    取消收尾（arm_cleanup_deadline 已立下總上限）時不重新給滿 EXIT_DEADLINE_SEC：
    退場那幾步分收尾剩下的預算，整趟 SIGTERM→退場才守得住 cleanup_max_s，派工端也
    才能拿「cleanup_max_s＋10 秒還活著＝殭屍」當判準。
    """
    global _EXIT_ARMED
    _EXIT_ARMED = True
    limit = min(EXIT_DEADLINE_SEC if seconds is None else float(seconds),
                exit_budget())
    signal.alarm(max(int(limit), 1))


def abort_command():
    """SIGTERM handler 的第一步：取消現行指令。不丟例外。"""
    global _cmd_current
    try:
        client.cancel_command()
    except Exception as exc:
        log("cancel_command failed:", exc)
    with _cmd_lock:
        _cmd_current = None


def shelf_away():
    """這趟的層架是不是離開了原位——在機器人身上，或被停在半路的某個點位上。

    回 True／False／None（問不出來）。取消收尾的層架處置看這個，不看「這趟是不是
    搬架任務」：SIGTERM 落在「空手走去接層架」那一段時靜態旗標照樣為真，照它歸位
    就會叫機器人特地跑一趟去接層架。

    - `_SHELF_AT` 有值＝帳本記著層架被停在哪個登記點位，到站放下時
      機器人就在旁邊，重新 dock 起來是安全的。
    - 否則問機器人自己：`get_moving_shelf_id()` 回非空＝正 dock 在層架底下。
    - RPC 問不出來回 None，呼叫端走保守路徑（就地放下＋回報），與改版前逐字相同。
    """
    if not SHELF_NAME:
        return False
    if _SHELF_AT:
        return True
    try:
        return bool(client.get_moving_shelf_id())
    except Exception as exc:
        log("get_moving_shelf_id failed:", exc)
        return None


def reset_shelf_home():
    """出發前把層架的記錄位置重設回它的家（ResetShelfPose）。

    現場有人手推過架子、或地圖記錄漂移時，第一次 move_shelf 會照舊記錄去錯的地方
    找架、dock 失敗。重設的前提是架子確實在家：正 dock 在架子底下（或問不出來）
    就不動它——那時架子在機器人身上，不在家。失敗不致命，只留 log。
    """
    if not SHELF_NAME or shelf_away() is not False:
        return
    try:
        shelf_id = client.resolver.resolve_shelf_id_or_name(SHELF_NAME)
        log("reset_shelf_pose:", SHELF_NAME, client.reset_shelf_pose(shelf_id))
    except Exception as exc:
        log("reset_shelf_pose failed:", exc)


# ── IMU 搖晃偵測：yaw-rate 來回次數（滑動窗），cursor 輪詢＋back-off ──────────
# 分辨「搖晃」（操作者手腕來回 → gz 反覆變號）與「推動」（單方向位移 → gz 單邊
# 偏移、不來回）。
GZ_MIN_PEAK = 0.2        # rad/s——只有 |gz| 超過此值的樣本才算進來回
WINDOW_SAMPLES = 15      # 約 1.5 秒（IMU 約 10 Hz）
ZC_THRESHOLD = 2         # 窗內來回次數達標即觸發（2026-10-05 起數來回、不數零交叉：
                         # 靜止的 0.00 被當正側，單向手轉一下就算到 2 → 誤判搖晃）

_imu_armed = False
_imu_lock = threading.Lock()
_shake_event = threading.Event()
_gz_buffer = []
_imu_stop = threading.Event()


def _shake_count(gz, peak=GZ_MIN_PEAK):
    """窗內「真的來回」的次數：只看 |gz| 超過 peak 的樣本，數它們正負號翻轉了幾次。
    （舊寫法「相鄰兩筆變號、任一側超過門檻」會把靜止的 0.00 當正側，順時針單向轉一下就算到 2。）"""
    signs = [1 if x > peak else -1 for x in gz if abs(x) > peak]
    return sum(1 for i in range(1, len(signs)) if signs[i] != signs[i - 1])


def _imu_worker():
    """背景執行緒：cursor 輪詢 IMU，armed 期間偵測到震盪就設 _shake_event。"""
    cursor = 0
    while not _imu_stop.is_set():
        try:
            req = kachaka_api.pb2.GetRequest(
                metadata=kachaka_api.pb2.Metadata(cursor=cursor))
            resp = client.stub.GetRosImu(req, timeout=2.0)
            cursor = resp.metadata.cursor
            gz = resp.imu.angular_velocity.z
            with _imu_lock:
                _gz_buffer.append(gz)
                if len(_gz_buffer) > WINDOW_SAMPLES:
                    _gz_buffer.pop(0)
                if _imu_armed and len(_gz_buffer) == WINDOW_SAMPLES:
                    if _shake_count(_gz_buffer) >= ZC_THRESHOLD:
                        _shake_event.set()
        except Exception:
            # 暫時性 gRPC 錯誤（UNAVAILABLE、channel reset）要 back-off，
            # 否則例外立即返回會讓迴圈吃滿 CPU。
            time.sleep(0.1)


def _arm_imu(settle_delay=2.0):
    global _imu_armed
    _shake_event.clear()
    with _imu_lock:
        _gz_buffer.clear()
    time.sleep(settle_delay)
    with _imu_lock:
        _imu_armed = True


def _disarm_imu():
    global _imu_armed
    with _imu_lock:
        _imu_armed = False
    _shake_event.clear()


# ── 到站確認：搖晃 或 車上的 Zigbee 按鈕，先到者勝 ─────────────────
# 按鈕沒有機器人端的 API（SDK 無 button/touch、容器內無 /dev/input），訊號只能繞
# 一圈：車上按鈕 → z2m → kiosk 後端記 pending → 這裡輪詢取用。所以搖晃永遠是離線
# 保底的那一路——WiFi 死角時輪詢全軍覆沒，機器人照樣走得完。
CONFIRM_POLL_SEC = 1.0


def _confirm_post(lap, stop_index):
    """問 kiosk：這一站的按鈕確認到了沒。連不上一律回 False（死角是預期，不是錯誤）。"""
    payload = json.dumps({"run_id": RUN_ID, "lap": lap,
                          "stop_index": stop_index}).encode()
    try:
        req = urllib.request.Request(
            CONFIRM_URL, data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return bool(json.loads(resp.read().decode() or "{}").get("confirmed"))
    except Exception:
        return False


def wait_for_confirm(timeout, lap=None, stop_index=None):
    """等到站確認，回 (confirmed, by)；by＝"shake"／"button"／""（逾時）。

    每圈一秒：先等搖晃（IMU 已 armed），沒有才問一次 kiosk——兩路先到者勝。
    CONFIRM_URL 空＝只等搖晃，與加按鈕之前逐字相同（舊場域不必改設定）。
    lap／stop_index 是 pending 的綁定鍵；互動任務只有一站，兩者留 None。
    """
    if not CONFIRM_URL:
        return (True, "shake") if _shake_event.wait(timeout=timeout) else (False, "")
    deadline = time.monotonic() + timeout
    while True:
        remain = deadline - time.monotonic()
        if remain <= 0:
            # 走人之前補認一次搖晃：上一圈的 POST 在死角會吃滿 socket timeout，人
            # 正好在那幾秒到車邊搖的話，事件已經 set 但迴圈還沒回到 wait。只看
            # deadline 就會把它當逾時丟掉——保底那一路反而比加按鈕之前弱。
            return (True, "shake") if _shake_event.is_set() else (False, "")
        if _shake_event.wait(timeout=min(CONFIRM_POLL_SEC, remain)):
            return True, "shake"
        if _confirm_post(lap, stop_index):
            return True, "button"


# ── Sounds：名稱帶內容雜湊冪等上傳；檔案缺失＝跳過，不失敗整趟 ──────────────
# WAV 由 kiosk 於部署時推到 SOUND_DIR；PlaySound 是普通 RPC（非 StartCommand），
# 不會打斷移動。
_sound_ids = {}


def _ensure_sounds():
    if not SOUNDS:
        return
    try:
        existing = {s.name: s.id for s in
                    client.stub.GetSoundList(kachaka_api.pb2.GetRequest()).sounds}
    except Exception as exc:
        log("GetSoundList failed:", exc)
        existing = {}
    for key, spec in SOUNDS.items():
        path = SOUND_DIR + "/" + spec["base"] + ".wav"
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            log("sound file missing:", path)
            continue
        name = spec["base"] + "-" + hashlib.sha1(data).hexdigest()[:8]
        sid = existing.get(name)
        if not sid:
            try:
                resp = client.stub.AddSound(
                    kachaka_api.pb2.AddSoundRequest(name=name, data=data))
                sid = resp.sound_id
                existing[name] = sid       # 多個 key 可能共用同一檔
                log("Uploaded sound", name, "->", sid)
            except Exception as exc:
                log("AddSound failed for", name, ":", exc)
                continue
        _sound_ids[key] = sid


def play(key, wait=False):
    """播放語音 clip。

    wait=True 會等 clip 播畢：機器人自己在執行移動指令前會講一段內建 TTS，
    我們的 clip 必須先播完，否則兩者疊在一起。
    """
    sid = _sound_ids.get(key)
    if not sid:
        return
    try:
        client.stub.PlaySound(
            kachaka_api.pb2.PlaySoundRequest(sound_id=sid, loop=False))
    except Exception as exc:
        log("PlaySound failed:", exc)
        return
    if wait:
        time.sleep(float(SOUNDS.get(key, {}).get("seconds") or 3.0) + 0.3)


# ── run pack：一趟一包證據（sigma skill Findings Rules · Evidence 的契約） ──────
# 「這一趟在什麼設定下跑出什麼結果」寫成 /home/kachaka/_runs/<run_id>/run.json，並隨
# 最終回報送回 kiosk（DATA_DIR/runs/<run_id>.json）。指紋一律自己打 stub：Playground
# 容器裡只有 raw kachaka_api（沒有 kachaka_core）。參考實作＝kachaka-sdk-toolkit 的
# kachaka_core/queries.py fingerprint()（欄位名對著本機已裝的 kachaka-api 3.17.5 驗過）。


def _digest(entries):
    """按 id 排序後的 sha1（伺服器端重排不該看起來像設定變更）。"""
    return hashlib.sha1(json.dumps(sorted(entries), ensure_ascii=False)
                        .encode()).hexdigest()


def fingerprint():
    """會影響一趟結果的機器人端設定快照（run pack 的 robot 欄）。

    任一 RPC 失敗（機器人上的 kachaka_api 可能比 3.17.5 舊，digest 兩支可能不存在）
    → 該欄 None 並記進 `partial`，不讓整包指紋沉掉；空值（serial／map_id 讀成 ""）
    也算讀不到。ingest 端把 partial 裡的欄位當「raw 有洞」而不是反證。
    """
    pb2 = kachaka_api.pb2
    fp = {}
    partial = []

    def get(rpc):
        # timeout 短：這是退場路徑，指紋讀不到就記進 partial，不值得讓它吃掉退場預算
        return getattr(client.stub, rpc)(pb2.GetRequest(), timeout=3)

    def field(name, fetch):
        try:
            value = fetch()
            if value is None or value == "":
                raise RuntimeError("empty")
            fp[name] = value
        except Exception:
            fp[name] = None
            partial.append(name)          # 逐欄不 log：整包讀完才報一次哪幾欄有洞

    field("serial", lambda: get("GetRobotSerialNumber").serial_number)
    field("fw", lambda: get("GetRobotVersion").version)
    field("map_id", lambda: get("GetCurrentMapId").id)
    field("map_name", lambda: next(
        (m.name for m in get("GetMapList").map_list_entries
         if m.id == fp.get("map_id")), None))
    # digest 兩支回的是清單不是雜湊（LocationDigest(id, name, type)／
    # ShelfDigest(id, name)）——雜湊在這裡算
    field("locations_digest", lambda: _digest(
        [[loc.id, loc.name, str(loc.type)]
         for loc in get("GetLocationsDigest").locations]))
    field("shelves_digest", lambda: _digest(
        [[s.id, s.name] for s in get("GetShelvesDigest").shelves]))
    field("auto_homing", lambda: bool(get("GetAutoHomingEnabled").enabled))
    field("manual_control", lambda: bool(get("GetManualControlEnabled").enabled))
    field("speaker_volume", lambda: int(get("GetSpeakerVolume").volume))
    # 三個旗標是 digest 的盲區：點位的 undock 兩旗標與 ignore_voice_recognition 改了
    # id／name 都不動，digest 照樣相同，但每一趟的行為不同
    field("location_flags", lambda: {
        (loc.name or loc.id): {
            "undock_shelf_aligning_to_wall": loc.undock_shelf_aligning_to_wall,
            "undock_shelf_avoiding_obstacles": loc.undock_shelf_avoiding_obstacles,
            "ignore_voice_recognition": loc.ignore_voice_recognition}
        for loc in get("GetLocations").locations})
    # 層架切到低速也是保持 id／name：shelves_digest 看不出來，整趟卻變慢
    field("shelf_flags", lambda: {
        (s.name or s.id): {
            "speed_mode": pb2.ShelfSpeedMode.Name(s.speed_mode),
            "ignore_voice_recognition": s.ignore_voice_recognition}
        for s in get("GetShelves").shelves})
    fp["partial"] = partial
    if partial:
        log("fingerprint partial:", ",".join(partial))
    return fp


def run_pack(status, note=""):
    """組這一趟的 run pack。

    `status`＝completed／cancelled／failed；verifies 的每一個 ID 照結局給 verdict
    （completed→pass、failed→fail、其餘→inconclusive）。verifies 是派工端給的——
    執行器不知道自己驗了哪些 finding，也不猜（ingest 從不做模糊比對）。
    """
    verdict = {"completed": "pass", "failed": "fail"}.get(status, "inconclusive")
    notes = ["%s 結局：%s" % (TAG, status)]
    if AUTO_HOMING_RESTORED is False:
        notes.append("auto-homing 未還原")
    if note:
        notes.append(note)
    pack = {
        "run_id": RUN_ID,
        "class": "field",
        "actor": TAG,
        "target": TARGET,
        "verifies": list(VERIFIES),
        "code": {"sha": str(CODE.get("sha", "")), "image": str(CODE.get("image", ""))},
        "robot": fingerprint(),
        "manual": {"safety_mode": None, "speed_profile": None},
        "outcome": {str(fid): verdict for fid in VERIFIES},
        "evidence": [],
        "note": "；".join(notes),
    }
    _sync_auto_homing(pack)
    return pack


def _sync_auto_homing(pack):
    """已還原成功就把 pack 的 `robot.auto_homing` 對齊還原設定的值；回 True＝有改。

    指紋讀到的值不可信的兩種時機（HIL 2026-09-30）：完成路徑的 pack 夾在終態回報裡，
    組的時候還沒還原（還原排在終態回報之後）→ 記到 false；取消路徑是
    還原完才組，但機器人上「設完立刻讀」會讀到舊值（延遲 <1 s，T3-3）。還原呼叫本身
    成功就是權威，不重打 11 支 RPC 重組指紋。還原失敗／這趟沒關過＝保留讀到的值
    （失敗另有 auto_homing_restored=false 告警）。
    """
    if AUTO_HOMING_RESTORED is not True:
        return False
    robot = pack.get("robot")
    if not isinstance(robot, dict) or robot.get("auto_homing") is AUTO_HOMING_RESTORE:
        return False
    robot["auto_homing"] = AUTO_HOMING_RESTORE
    partial = robot.get("partial")
    if isinstance(partial, list) and "auto_homing" in partial:
        partial.remove("auto_homing")
    return True


_PACK = None                 # 這一趟已經組好的那一包（見 finish_run_pack）


def finish_run_pack(status, note=""):
    """組 run pack 並落地到機器人上（`<RUN_PACK_DIR>/<run_id>/run.json`）。

    回整包給呼叫端塞進最終回報；組不出來／寫不進去只 log 並回 None——證據落不了地
    不能把終態回報一起拖下水（退場路徑上的任何例外都不得阻止 os._exit，故寫檔這一段
    吃所有例外，不只 OSError）。

    一趟只組一次：終態回報夾帶過之後，退場序列（`_leave`）再要就沿用同一包。重組的
    代價與風險都不小——指紋是 11 支 RPC（各 3 秒上限＝最壞 33 秒）而退場預算只有幾十
    秒，而且第二包的內容跟 kiosk 已經收下的那一包不會一致（同一個 run_id 兩份不同的
    證據）。`note` 有新的就接在後面（收尾逾時是哪一步，退場時才知道）。

    唯一會改寫已組好那一包的欄位是 `robot.auto_homing`（見 `_sync_auto_homing`）：
    完成路徑的包在還原之前就隨終態回報送出去了，退場時還原成功才對齊——重寫落地檔，
    並補送一發 run_pack（kiosk 端以同一 run_id 覆寫），否則兩邊都留著還原前的 false。
    """
    global _PACK
    revised = _PACK is not None and _sync_auto_homing(_PACK)
    if _PACK is not None and not note and not revised:
        return _PACK                       # 已組好、也沒有新資訊：原樣沿用
    if _PACK is None:
        try:
            _PACK = run_pack(status, note)
        except Exception as exc:
            log("run pack build failed:", exc)
            return None
    elif note:
        _PACK["note"] = "；".join([_PACK["note"], note])
    try:
        path = os.path.join(RUN_PACK_DIR, RUN_ID)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "run.json"), "w", encoding="utf-8") as f:
            json.dump(_PACK, f, ensure_ascii=False, indent=2)
        log("run pack written:", path)
    except Exception as exc:
        log("run pack not written:", exc)
    if revised:
        try:
            post_run_pack(_PACK)
        except Exception as exc:
            log("run pack re-post failed:", exc)
    return _PACK


def post_run_pack(pack):
    """把 run pack 另外送一發（event="run_pack"）。

    取消路徑的 kiosk 端自標 cancelled、執行器不回終態，證據只剩這一條路；而任何
    路徑的 auto-homing 還原都排在終態回報之後（失敗路徑的 retries=60 在死區可以擋
    十分鐘，那段期間開著 30 秒自動返航會讓機器人自己先離開），
    所以「還原結果」也靠這一發帶出去。kiosk 收到就存進 DATA_DIR/runs/，不過帳本守衛
    ——取消凍結窗會把遲到的事件整包丟掉，證據不該跟著被丟。
    """
    if not pack:
        return False
    body = {"run_id": RUN_ID, "event": "run_pack", "run_pack": pack}
    body.update(report_flags())
    return send(json.dumps(body, ensure_ascii=False).encode())
