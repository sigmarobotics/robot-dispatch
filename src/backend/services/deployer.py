"""機器人端部署管道。

透過機器人 JupyterLab（:26501，密碼 kachaka）上傳執行器腳本並以 terminal 背景
執行——容器內不需要 ssh 與金鑰。腳本在機器人容器內用 kachaka_api（gRPC
100.94.1.1:26400 候選清單）執行，移動全程不依賴 WiFi；進度用回報 API 打回 Pi。
上傳的是 `src/backend/executors/` 底下原封不動的 .py 檔（執行器本體＋共用層
`_common.py`），加上這一趟的參數檔 `<執行器>_config.json`（由 executor_config
組好後傳進來）——這裡只負責搬運與啟動。

設計原則：**部署前不 pre-kill**。
統一佇列下部署當下不該有任何執行器在跑，若有＝異常；殺掉會弄丟進行中任務的狀態，
所以一律回 busy 讓佇列 requeue。忙碌判定同時涵蓋兩個執行器（kiosk 的
互動任務 `kiosk_task.py` 可能與本專案的路線共用同一台機器人）。

與 kiosk 的差異只有兩處：語音來源目錄由 `configure(sound_dir)` 注入（本專案沒有
`config` 模組，main 從 `SOUNDS_DIR` env 給），以及多一支 `check_playground()`
（設定頁的「Playground 檢查」按鈕）。

全部 sync 函式，呼叫端用 asyncio.to_thread。
"""

import asyncio
import http.cookiejar
import json
import logging
import os
import re
import urllib.parse
import urllib.request

import websockets

logger = logging.getLogger(__name__)

JUPYTER_PASSWORD = "kachaka"  # Kachaka Playground 出廠固定值（LAN 內公開）
SOUND_DIR_REMOTE = "kiosk_sounds"
SOUND_DIR_LOCAL = ""          # 由 configure() 注入（main 從 SOUNDS_DIR env 給）

# 執行器 → pgrep pattern。bracket trick：terminal 會回顯輸入的指令，pattern 拆寫
# 才不會 pgrep 到自己。
EXECUTORS = {"kiosk": "kiosk_task[.]py", "route": "route_executor[.]py"}

# 機器人端執行器的原始碼（repo 內的真 .py，不是算圖產物）。
EXECUTOR_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "executors")
COMMON_MODULE = "_common.py"      # 兩支執行器都 import，每次一起上傳

# 部署失敗的文案沿用兩條舊管道各自的說法（現場看 log 才分得出是哪一條）。
_FAIL_LABEL = {"kiosk": "離線任務派工失敗", "route": "路線部署失敗"}

# pgrep 判讀的兩個結論（與 shell 指令裡拆寫的那組同字）。收到任一個就不必再等，
# 各呼叫點的 settle_s 因此是「最壞情況上限」而不是「一定要等這麼久」。
VERDICT_MARKS = ("KIOSK-BUSY", "KIOSK-FREE")

LOG_KEEP = 10      # /tmp 留幾份執行器 log（一趟一份，新的在前）


def _run_id(config: dict) -> str:
    """這一趟的 run_id（參數檔與 log 檔名都帶它）。

    固定檔名的舊做法兩趟部署互相覆寫，而執行器要先 import kachaka_api 數秒才讀參數檔
    ——HIL 2026-09-25 兩輪裡 A 只比 B 的覆寫早不到 1 秒讀到自己的參數，慢幾百 ms 就會
    以對方的 run_id 與站點跑；log 那邊
    則是 `> /tmp/<stem>.log` 每次部署都 O_TRUNC 清掉上一趟的鑑識證據。
    檔名要進 shell 指令，故只留 [A-Za-z0-9._-]。
    """
    raw = str(config.get("run_id") or (config.get("task") or {}).get("run_id") or "")
    return re.sub(r"[^A-Za-z0-9._-]", "-", raw)[:64]


def configure(sound_dir: str) -> None:
    """設定語音 WAV 的來源目錄（部署時要推到機器人上的那一份）。"""
    global SOUND_DIR_LOCAL
    SOUND_DIR_LOCAL = sound_dir or ""


def script_name(executor: str) -> str:
    """執行器 → 機器人上的腳本檔名（pattern 去掉 bracket trick 即是）。"""
    return EXECUTORS[executor].replace("[.]", ".")


def _source(filename: str) -> str:
    """讀 repo 內的執行器原始碼（原樣上傳，不做任何字串替換）。"""
    with open(os.path.join(EXECUTOR_DIR, filename), encoding="utf-8") as f:
        return f.read()


class _Jupyter:
    """最小 JupyterLab REST/WS client（stdlib + websockets）。"""

    def __init__(self, robot_ip: str):
        host = robot_ip.split(":")[0]
        self.base = f"http://{host}:26501"
        self.ws_base = f"ws://{host}:26501"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def _xsrf(self) -> str:
        for c in self.jar:
            if c.name == "_xsrf":
                return c.value
        return ""

    def _cookies(self) -> str:
        return "; ".join(f"{c.name}={c.value}" for c in self.jar)

    def _req(self, method: str, path: str, data=None, headers=None, timeout=15):
        h = {"X-XSRFToken": self._xsrf()}
        if headers:
            h.update(headers)
        r = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        return self.opener.open(r, timeout=timeout)

    def login(self):
        self.opener.open(self.base + "/login", timeout=10).read()
        body = urllib.parse.urlencode(
            {"_xsrf": self._xsrf(), "password": JUPYTER_PASSWORD}).encode()
        self._req("POST", "/login", body,
                  {"Content-Type": "application/x-www-form-urlencoded"}).read()

    def upload(self, filename: str, content: str):
        body = json.dumps({"type": "file", "format": "text", "content": content}).encode()
        self._req("PUT", f"/api/contents/{filename}", body,
                  {"Content-Type": "application/json"}).read()

    def mkdir(self, path: str):
        """建立目錄（contents API PUT type=directory；已存在會直接成功）。"""
        body = json.dumps({"type": "directory"}).encode()
        self._req("PUT", f"/api/contents/{urllib.parse.quote(path)}", body,
                  {"Content-Type": "application/json"}).read()

    def upload_binary(self, relpath: str, data: bytes):
        """以 base64 上傳 binary 檔（WAV 等）到機器人。"""
        import base64
        body = json.dumps({"type": "file", "format": "base64",
                           "content": base64.b64encode(data).decode()}).encode()
        self._req("PUT", f"/api/contents/{urllib.parse.quote(relpath)}", body,
                  {"Content-Type": "application/json"}).read()

    async def _terminal_exec(self, cmd: str, settle_s: float = 2.0,
                             until=None) -> str:
        term = json.loads(self._req("POST", "/api/terminals", b"").read())
        name = term["name"]
        url = f"{self.ws_base}/terminals/websocket/{name}"
        headers = {"Cookie": self._cookies(), "Origin": self.base}
        out = []
        try:
            async with websockets.connect(url, additional_headers=headers,
                                          open_timeout=30, max_size=None) as ws:
                await asyncio.sleep(1.0)
                await ws.send(json.dumps(["stdin", cmd + "\n"]))
                deadline = asyncio.get_event_loop().time() + settle_s
                while asyncio.get_event_loop().time() < deadline:
                    try:
                        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.5))
                        if m[0] == "stdout":
                            out.append(m[1])
                            # 標記到手就收工：慢連線下固定窗會在標記吐出來之前關掉
                            # terminal，判讀點全數誤判（忙碌探測回「不可達」、部署
                            # 起來確認回「未成功啟動」）。比對累積輸出——標記可能被
                            # 拆在兩個 frame 裡。
                            if until and any(k in "".join(out) for k in until):
                                break
                    except asyncio.TimeoutError:
                        continue
        finally:
            try:
                self._req("DELETE", f"/api/terminals/{name}").read()
            except Exception:
                pass
        return "".join(out)

    def exec(self, cmd: str, settle_s: float = 2.0, until=None) -> str:
        """在機器人上跑一行指令並收輸出。

        `until`＝標記子字串序列：累積輸出裡出現任一個就提前收工，`settle_s` 退化成
        上限（不帶 until 時仍是「收滿這麼久」的固定窗）。

        內含 asyncio.run()＝**只能在 worker thread 呼叫**（event loop 執行緒內
        呼叫會炸 "asyncio.run() cannot be called from a running event loop"）。
        本模組的公開函式都是 sync，呼叫端一律走 asyncio.to_thread。
        """
        return asyncio.run(self._terminal_exec(cmd, settle_s, until))


def _probe(jp: "_Jupyter", patterns, settle_s: float = 8.0) -> bool | None:
    """在機器人上 pgrep 指定 pattern。True=有在跑／False=沒有／None=判讀不出。

    None（terminal 慢、上限內沒輸出）代表「不可達」而非「空閒」，呼叫端不得
    當成可以派工。
    標記在指令中拆寫（KIOSK-"BUSY"）：terminal 的指令回顯裡不會出現完整字串，
    只有真正的執行輸出才會，故不會自我匹配——也因此 `until` 比對完整標記是安全的。
    """
    cond = " || ".join(f'pgrep -f "{p}" >/dev/null' for p in patterns)
    out = jp.exec(f'if {cond}; then echo KIOSK-"BUSY"; else echo KIOSK-"FREE"; fi',
                  settle_s=settle_s, until=VERDICT_MARKS)
    if "KIOSK-BUSY" in out:
        return True
    if "KIOSK-FREE" in out:
        return False
    return None


def _sound_stems(sounds) -> list[str]:
    """把兩條管道的 sounds 形狀正規化成 WAV 檔名 stem 清單（去重、保序）。

    路線給的是 {key: {"base": stem, "seconds": 秒數}}，也吃 [stem, ...] 與
    {key: stem}——取聯集，三種都吃。
    """
    if not sounds:
        return []
    items = sounds.values() if isinstance(sounds, dict) else sounds
    stems: list[str] = []
    for item in items:
        base = item.get("base") if isinstance(item, dict) else item
        if base and base not in stems:
            stems.append(base)
    return stems


def push_sounds(jp: "_Jupyter", sounds) -> None:
    """把路線用到的 WAV 重推到機器人 /home/kachaka/kiosk_sounds/。

    每次部署重推（不信任機器人殘留——韌體更新會清空 /home/kachaka）。executor
    端 AddSound 以內容雜湊命名冪等，這裡只保證檔案在盤上可讀。缺檔略過，不阻斷
    部署（語音缺失＝該 clip 跳過，任務照跑）。
    """
    stems = _sound_stems(sounds)
    if not stems:
        return
    try:
        jp.mkdir(SOUND_DIR_REMOTE)
    except Exception as e:
        logger.warning("mkdir %s failed (may already exist): %s", SOUND_DIR_REMOTE, e)
    for base in stems:
        path = os.path.join(SOUND_DIR_LOCAL, base + ".wav")
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            logger.warning("sound file missing, skip push: %s", path)
            continue
        try:
            jp.upload_binary(f"{SOUND_DIR_REMOTE}/{base}.wav", data)
        except Exception as e:
            logger.warning("push sound %s failed: %s", base, e)


def deploy(ref, executor: str, config: dict, sounds=None) -> dict:
    """上傳並啟動指定執行器：執行器 .py ＋ 共用層 ＋ 這一趟的參數檔。

    忙碌檢查：機器人上有活的執行器（兩個都算）就拒派，不誤殺進行中任務。
    回傳 {"ok": True} 或 {"ok": False, "error": ...}；忙碌時額外帶
    {"busy": True}（佇列據此把任務塞回佇列頭重試，不得殺掉對方）。
    """
    name = script_name(executor)
    stem = name[:-3]                       # kiosk_task / route_executor
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        # 兩個執行器共用同一台機器人，兩個都要查：kiosk 的互動任務
        # kiosk_task 在跑時派 route_executor 一樣會撞車。
        state = _probe(jp, tuple(EXECUTORS.values()))
        if state is None:
            # 判讀不出＝不可達，不是空閒；不帶 busy，佇列標 failed 而非無限重排。
            return {"ok": False, "error": "無法確認機器人目前的執行狀態"}
        if state:
            return {"ok": False, "busy": True,
                    "error": "機器人正在執行另一個任務，請等它完成或先取消"}
        push_sounds(jp, sounds)            # 每次部署重推語音檔（韌體清盤保底）
        # 每次都重推原始碼：機器人上的殘留版本可能是上一版留下的（韌體更新也會
        # 清空 /home/kachaka）。參數檔最後上傳——執行器開頭就讀它。
        run_id = _run_id(config)
        suffix = f"-{run_id}" if run_id else ""
        jp.upload(COMMON_MODULE, _source(COMMON_MODULE))
        jp.upload(name, _source(name))
        jp.upload(f"{stem}_config{suffix}.json",
                  json.dumps(config, ensure_ascii=False, indent=2))
        # setsid：脫離 terminal session —— terminado 關閉 terminal 時會殺整個
        # process group（nohup 擋不住），kachaka_api import 要數秒，沒 setsid
        # 腳本會在啟動期就被帶走（2026-07-13 帶位失敗真因之一）。
        # run_id 走 argv：執行器據此找自己那一份參數檔（見 _common.load_config）。
        # log 一趟一檔（`>>` append，帶 run_id）：並發時兩個執行器不再共寫一個檔、
        # 行序交錯，事故後上一趟的證據也不會被下一次部署清掉。啟動後順手只留最近
        # LOG_KEEP 份（新的那一份已經在了，ls -1t 會把它算進來）。
        jp.exec(f"setsid nohup python3 -u /home/kachaka/{name} {run_id} "
                f">> /tmp/{stem}{suffix}.log 2>&1 < /dev/null & "
                f"ls -1t /tmp/{stem}-*.log 2>/dev/null | tail -n +{LOG_KEEP + 1} "
                f"| xargs -r rm -f")
        # 起來確認：輪詢放在機器人端 shell 內做（≤10 次 × 0.2 秒），每次 jp.exec
        # 都要開關一個 terminal WS，逐次來回太慢。不能等 90s 殭屍 watcher 才發現
        # 腳本根本沒起來。
        pattern = EXECUTORS[executor]
        up = jp.exec(
            f'for i in $(seq 1 10); do pgrep -f "{pattern}" >/dev/null && break; '
            f'sleep 0.2; done; '
            f'if pgrep -f "{pattern}" >/dev/null; then echo KIOSK-"BUSY"; '
            f'else echo KIOSK-"FREE"; fi', settle_s=10.0, until=VERDICT_MARKS)
        if "KIOSK-BUSY" not in up:
            return {"ok": False, "error": f"{stem} 未成功啟動"}
        logger.info("%s deployed to %s", name, ref.ip)
        return {"ok": True}
    except Exception as e:
        logger.error("deploy %s failed: %s", executor, e)
        return {"ok": False, "error": f"{_FAIL_LABEL[executor]}: {e}"}


def any_executor_running(ref) -> bool | None:
    """雙執行器忙碌檢查（佇列與殭屍 watcher 共用）。

    True=kiosk_task 或 route_executor 任一在跑／False=都沒有／
    None=機器人不可達（死區，呼叫端不得當成「空閒」）。
    """
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        return _probe(jp, tuple(EXECUTORS.values()))
    except Exception:
        return None


def check_playground(ref) -> dict:
    """設定頁的「Playground 檢查」：Jupyter 通不通、Playground 有沒有 kachaka_api。

    佈署前置需求從「把 Pi 公鑰貼進機器人 authorized_keys」變成「機器人 App 開啟
    カチャカ API 有効化」之後，現場只剩兩件事會擋住派工：Jupyter :26501 連不上、
    或容器內沒有 kachaka_api。這支把兩者分開回答。

    回 {ok, jupyter, kachaka_api: "<ver>"|None, error?}；不可達回
    {"ok": False, "jupyter": False, "error": ...}。標記拆寫（'KAPI-'+'OK'）防
    terminal 回顯自我匹配，與 _probe 同一招。
    """
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        # kachaka_api 沒有 __version__（實機 3.17.5 顯示 "?"），版本從套件中繼資料撈；
        # 掃 distributions() 而非 m.version()——後者查無會丟例外，一行指令包不住 try。
        out = jp.exec(
            "python3 -c \"import kachaka_api, importlib.metadata as m;"
            "v=getattr(kachaka_api,'__version__',None) or next((d.version for d in m.distributions()"
            " if (d.metadata['Name'] or '').lower().replace('_','-')=='kachaka-api'), '?');"
            "print('KAPI-'+'OK', v)\"",
            settle_s=20.0, until=("KAPI-OK",))
    except Exception as e:
        logger.warning("check_playground failed on %s: %s", ref.ip, e)
        return {"ok": False, "jupyter": False, "error": str(e)}
    for line in out.splitlines():
        if "KAPI-OK" in line:
            parts = line.split("KAPI-OK", 1)[1].split()
            return {"ok": True, "jupyter": True,
                    "kachaka_api": parts[0] if parts else "?"}
    return {"ok": False, "jupyter": True, "kachaka_api": None,
            "error": "Playground 內找不到 kachaka_api（未安裝或 import 失敗）"}


def signal_cancel(ref, executor: str) -> dict:
    """取消用的輕量停止：送**一次** SIGTERM 就回來，不驗證、不重試。

    取消不是「把行程弄死」而是「通知它收尾」：執行器收到 SIGTERM 後會先把層架載
    回家區歸位再退出，帶著層架跨區的話要好幾分鐘。此時它還活著是預期中的正常狀
    態，驗證「死透了沒」在這條路徑上沒有任何可用的答案——回 alive 只會讓呼叫端誤
    判成殭屍、凍住佇列並告警（真正的殭屍強停走 `stop()`）。

    收尾期間再送第二發 SIGTERM 也沒有意義：執行器一律忽略（中斷收尾＝架子又被丟
    在半路），所以這裡連重試都不做。回 {"ok": True}／{"ok": False, "error": ...}。
    """
    pattern = EXECUTORS[executor]
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        jp.exec(f'pkill -f "{pattern}" 2>/dev/null || true', settle_s=2.0)
        return {"ok": True}
    except Exception as e:
        logger.warning("signal_cancel %s failed: %s", executor, e)
        return {"ok": False, "error": str(e)}


def stop(ref, executor: str) -> dict:
    """SIGTERM 指定執行器並確認它真的死了（殭屍強停用；取消請走 `signal_cancel`）。

    只殺指定的那一個：兩個執行器互不相干，誤殺對方會弄丟進行中任務的狀態。

    殺完照 `deploy` 的做法輪詢 pgrep 確認消失，還在就再殺一次。舊版送出 pkill 就
    回 ok，pkill 送不到（WiFi 死區／Jupyter 打嗝）時佇列照樣放行下一趟，然後每 15
    秒撞一次 busy、永遠派不出去，現場毫無跡象。三種回覆：
    ok＝確認死了／`alive`＝兩次都還活著（呼叫端凍住佇列）／其餘＝判讀不出或不可達。

    這裡的 `alive` 之所以能當「真的卡住了」用，前提是呼叫端只剩 `_enforce_max_duration`
    ——那一型是心跳早就斷了、行程卻還在的死當。取消路徑用這支的話，正在歸位的執行
    器會被誤判成殭屍。
    """
    pattern = EXECUTORS[executor]
    kill = (f'pkill -f "{pattern}" 2>/dev/null || true; '
            f'for i in $(seq 1 10); do pgrep -f "{pattern}" >/dev/null || break; '
            f'sleep 0.2; done; '
            f'if pgrep -f "{pattern}" >/dev/null; then echo KIOSK-"BUSY"; '
            f'else echo KIOSK-"FREE"; fi')
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        confirmed = None
        for _ in range(2):                 # 沒死重試一次
            out = jp.exec(kill, settle_s=10.0, until=VERDICT_MARKS)
            if "KIOSK-FREE" in out:
                return {"ok": True}
            confirmed = "KIOSK-BUSY" in out or confirmed
        if not confirmed:
            return {"ok": False, "error": "無法確認執行器是否已停止"}
        logger.error("%s still alive after pkill retry on %s", pattern, ref.ip)
        return {"ok": False, "alive": True,
                "error": f"{script_name(executor)} 停不掉（pkill 後仍在跑）"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def kill_orphans(ref) -> dict:
    """孤兒強停：兩種執行器一次 SIGKILL，再確認都不在。

    孤兒＝帳上早已收束、行程卻沒退的執行器：沒有收尾可做，而它要嘛卡在 gRPC／鎖上
    （Python 的 SIGTERM handler 輪不到執行），要嘛在取消收尾中（`_CANCEL_STARTED`
    之後的 SIGTERM 一律忽略）——`stop()` 的 SIGTERM 對它無效。HIL 2026-09-25 兩輪各留
    一個這種殭屍（4.5／6 分鐘，只能手動 `pkill -9`），而產品端當時**完全沒有 SIGKILL
    路徑**。

    執行器自己已有 SIGALRM 硬上限（收尾總上限、退場上限），所以正常情況走不到這裡；
    這一支是那層保底失效時的最後手段。兩個 pattern 放同一發指令，中間不給新的部署插隊
    的空檔。回 {"ok": True}／{"ok": False, "alive": True}／{"ok": False, "error"}。
    """
    patterns = tuple(EXECUTORS.values())
    kill = "; ".join(f'pkill -KILL -f "{p}" 2>/dev/null' for p in patterns)
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        jp.exec(kill + "; true", settle_s=2.0)
        state = _probe(jp, patterns)
        if state is False:
            return {"ok": True}
        if state:
            return {"ok": False, "alive": True, "error": "SIGKILL 後執行器仍在"}
        return {"ok": False, "error": "無法確認執行器是否已停止"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def kill_run(ref, executor: str, run_id: str) -> dict:
    """精準強停（取消收尾逾時專用）：只 SIGKILL 以這個 run_id 啟動的那一支執行器。

    執行器以 argv 帶 run_id 啟動（`<script> <run_id>`，見 `deploy`），所以 pattern
    綁得到「那一趟」。`kill_orphans` 的全殺語意在這裡是錯的：收尾計時器醒來時機器人
    上跑的可能已是下一趟（kiosk HIL 2026-09-30：第一趟的計時器把第二趟
    的收尾殺掉，無 run pack、auto-homing 留 false）。回 {"ok": True, "killed": bool}
    （killed＝那一趟原本還活著、已殺掉）／{"ok": False, "alive": True}／{"ok": False, "error"}。
    """
    rid = re.sub(r"[^A-Za-z0-9._-]", "-", str(run_id))[:64]
    if not rid:
        return {"ok": False, "error": "run_id 為空"}
    pattern = f'{EXECUTORS[executor]} {rid.replace(".", "[.]")}( |$)'
    cmd = (f'if pkill -KILL -f "{pattern}" 2>/dev/null; then echo KIOSK-"KILLED"; '
           f'else echo KIOSK-"NONE"; fi')
    try:
        jp = _Jupyter(ref.ip)
        jp.login()
        out = jp.exec(cmd, settle_s=10.0, until=("KIOSK-KILLED", "KIOSK-NONE"))
        if "KIOSK-KILLED" not in out and "KIOSK-NONE" not in out:
            return {"ok": False, "error": "無法判讀強停結果"}
        killed = "KIOSK-KILLED" in out
        state = _probe(jp, (pattern,))
        if state is False:
            return {"ok": True, "killed": killed}
        if state:
            return {"ok": False, "alive": True, "error": "SIGKILL 後執行器仍在"}
        return {"ok": False, "error": "無法確認執行器是否已停止"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
