#!/usr/bin/env python3
"""後台多站配車路線的機器人端執行器（在機器人 Playground 容器內跑）。

多圈多站，每站等搖晃確認或逾時，進度打回 `/api/routes/offline/report`。本體逐字
沿用 kiosk 專案的執行器，併入本專案獨有的三項：

- **逐站語音**：到站播 `C.play(str(i))`（key＝站索引字串）。Pi 端在派工時已把「這一
  站沒綁語音→用系統 arrival」折疊進 key，執行器不再分辨兩者。
- **收尾重試**：`_run_command()` ＋ `RETURN_RETRIES`——歸架／返航各自重試，任一失敗
  這趟就回 `failed`（帶 error 與層架最後位置），不得謊報完成。
- **歸架前姿態重置**：`RESET_SHELF_BEFORE_MOVE` 開啟時，shelf 路線第一圈前重錨層架
  的姿態估計（失敗只降低 dock 精度，不致命）。kiosk 改成無條件 `C.reset_shelf_home()`，
  這裡維持設定頁的開關。

路線參數走 `route_executor_config.json`（部署時與 .py 一起上傳）；連線、回報、
IMU、語音等共用機制在 `_common.py`。音效由 Pi 端推 WAV 到
/home/kachaka/kiosk_sounds/，executor 以內容雜湊命名冪等 AddSound。
"""

import json
import os
import signal
import threading
import time

import _common as C

CONFIG = C.load_config("route_executor")
RUN_ID = CONFIG["run_id"]
STOPS = CONFIG["stops"]
ROUTE_TYPE = CONFIG["route_type"]          # "shelf" 或 "location"
SHELF_NAME = CONFIG.get("shelf_name", "")
DEFAULT_TIMEOUT = CONFIG["default_timeout"]
TOTAL_LAPS = CONFIG["total_laps"]          # 0 = 無限圈，直到被取消
RETURN_RETRIES = CONFIG.get("return_retries", 2)      # 歸架／返航的額外重試次數
STOP_MOVE_RETRIES = int(CONFIG.get("stop_move_retries", 1))   # 到站移動失敗的額外重試次數
RESET_SHELF_BEFORE_MOVE = CONFIG.get("reset_shelf_before_move", False)
RETRY_DELAY_SEC = 5.0

client = C.init("route_executor", run_id=RUN_ID, report_url=CONFIG["report_url"],
                grpc_candidates=CONFIG.get("grpc_candidates") or [],
                shelf_name=SHELF_NAME, sounds=CONFIG.get("sounds") or {},
                confirm_url=CONFIG.get("confirm_url", ""),
                auto_homing_restore=CONFIG.get("auto_homing_restore", True),
                cleanup_max_s=CONFIG.get("cleanup_max_s"),
                target=CONFIG.get("target", ""), verifies=CONFIG.get("verifies") or [],
                code=CONFIG.get("code") or {})

_TERMINAL = ""           # 送出過的終態事件（退場時據此決定 run pack 的結局）


# ── 回報 ──────────────────────────────────────────────────────────────────────

def try_report(event, stop_index=None, lap=None, retries=0, **kw):
    """POST 事件回 kiosk。失敗靜默；終態事件才 retry。

    事件名限 kiosk 端 /api/routes/offline/report 認得的那幾種。`kw` 只補既有事件的欄位。
    終態（completed／failed）順便帶這一趟的 run pack：kiosk 端收到就存進
    DATA_DIR/runs/<run_id>.json，現場的驗證證據不必再手抄（sigma run pack 契約）。
    """
    global _TERMINAL
    if event in ("completed", "failed"):
        _TERMINAL = event
        kw.setdefault("run_pack", C.finish_run_pack(
            "completed" if event == "completed" else "failed"))
    payload = {"run_id": RUN_ID, "event": event, "stop_index": stop_index,
               "lap": lap, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **kw}
    return C.send(json.dumps(payload).encode(), retries)


# ── 有限重試的指令執行（本專案獨有） ────────────────────────────────────────────

_LAST_ERROR = ""      # 最後一次失敗的細節（error_code／傳輸例外），供回報帶回 Pi


def _run_command(label, fn, retries=0):
    """執行一個 blocking 機器人指令，失敗就重試。

    kachaka_api 對「機器人拒絕的指令」回 Result(success=False, error_code=N)，
    只有傳輸層錯誤才丟例外——兩種形狀都要接，不看 `.success` 的重試迴圈永遠不會
    觸發。成功回 True，用完次數仍失敗回 False；失敗細節留在 `_LAST_ERROR`，讓收尾
    失敗的回報講得出是 dock 失敗（error_code=11102、貨架要去翻正）還是死區傳輸錯誤
    ——只寫進機器人本機 log 的話維運得 SSH 進機器人才知道。

    只用在**正常收工**那一段（歸架／返航）：取消與失敗路徑走 `C.bounded_command()`，
    那裡的 blocking 包裝可能被他方 `cancel_command` 覆蓋而永不返回（HIL 2026-09-25
    的殭屍），重試也救不了——期限才救得了。
    """
    global _LAST_ERROR
    attempts = 1 + retries
    for attempt in range(1, attempts + 1):
        try:
            result = fn()
            if getattr(result, "success", False):
                return True
            detail = "error_code=%s" % getattr(result, "error_code", "?")
        except Exception as exc:
            detail = "raised: %s" % exc
        _LAST_ERROR = detail
        C.log("%s failed (attempt %s/%s): %s" % (label, attempt, attempts, detail))
        if attempt < attempts:
            time.sleep(RETRY_DELAY_SEC)
    return False


def _goto_stop(stop_name):
    """移動到站（blocking）。沒到站就不改層架的最後已知位置。"""
    if ROUTE_TYPE == "shelf":
        result = client.move_shelf(SHELF_NAME, stop_name)
        if getattr(result, "success", True) is not False:
            C._SHELF_AT = stop_name
        return result
    return client.move_to_location(stop_name)


class StopMoveFailed(Exception):
    """到站移動重試用完仍失敗。

    配送型路線一站失敗＝整趟失敗（巡檢型才是註記後往下一站）：
    不回報到站、不等確認，走 main 的失敗路徑（回報 failed → 載架路線歸架 → 帶期限返航）。
    """


def _move_to_stop(i, stop_name):
    """移動到站；指令回 success=False 就重試 STOP_MOVE_RETRIES 次，用完仍失敗丟 StopMoveFailed。

    kachaka_api 對機器人拒絕的指令回 Result(success=False, error_code=N)、不丟例外——
    不驗就等於謊報到站（HIL 2026-09-30：站名不在地圖上回 10253，舊版只 log 就回報
    到站、等逾時、最後回報 completed）。傳輸層例外直接往上丟、不重試。
    """
    attempts = 1 + STOP_MOVE_RETRIES
    for attempt in range(1, attempts + 1):
        result = _goto_stop(stop_name)
        C.log("move returned: %s" % (result,))
        if getattr(result, "success", True) is not False:
            return
        code = getattr(result, "error_code", "?")
        C.log("stop move failed (attempt %s/%s): error_code=%s" % (attempt, attempts, code))
        if code == 10001:        # 被人取消／被別的指令接手（App、機身按鈕）：不重試——人喊停之後不自己再動
            break
        if attempt < attempts:
            time.sleep(RETRY_DELAY_SEC)
    raise StopMoveFailed("stop_move_failed: stop_index=%s stop=%s error_code=%s attempts=%s"
                         % (i, stop_name, code, attempt))


# ── 訊號處理：取消先把層架歸位，再空手返航 ────────────────────────────────────
_CANCEL_STARTED = False       # 收尾序列已開始（之後的 SIGTERM 一律忽略）


def _drop_shelf():
    """就地放下層架並留下紀錄（歸位失敗的 fallback）。

    層架被留在半路，只有這一則講得出來。
    """
    try:
        C.bounded_command("undock_shelf", label="undock")   # 未 dock 時回錯誤，忽略
    except Exception:
        pass
    try_report("shelf_left_behind", retries=1)


def _return_shelf_home():
    """把層架歸位。回 False＝歸位動作失敗。"""
    result = C.bounded_command("return_shelf", shelf_id=SHELF_NAME,
                               label="return_shelf")
    if getattr(result, "success", True) is False:
        # return_shelf 回 success=False 不丟例外——不驗就等於以為歸好了
        C.log("cancel return_shelf failed:", result)
        return False
    C._SHELF_AT = ""
    return True


def _handle_sigterm(signum, frame):
    """kiosk 取消 → SIGTERM。收尾後直接退出；kiosk 端已自行標記 cancelled，不回終態。

    收尾語意與 kiosk_task 逐字相同：層架在外面就先載回家歸位，
    任一步失敗才退回舊行為（就地放下＋回報＋空手回家）；**收尾開始後再收到的
    SIGTERM 一律忽略**——中斷收尾＝架子又被丟在半路。忽略得起的前提是收尾一定會
    結束：總上限由 arm_cleanup_deadline 立下，每一步的等待由 bounded_command 帶期限，
    逾時就 _leave 退場（HIL 2026-09-25 那兩個 4.5／6 分鐘的殭屍正是少了這兩層）。
    """
    global _CANCEL_STARTED
    if C.exit_armed():
        # 任務已走完自己的收尾、正在退場（硬上限內必退）：不再開一段取消收尾
        # （它的 gRPC 可能正卡在剛才那條連線上，一卡就成了孤兒）
        C.log("SIGTERM during exit, already leaving")
        return
    if _CANCEL_STARTED:
        C.log("cancel cleanup in progress, ignoring repeat SIGTERM")
        return
    _CANCEL_STARTED = True
    C.arm_cleanup_deadline()               # 收尾總上限（逾時由核心結束行程）
    C.set_cleanup_bail(lambda step: _leave("cancelled", "收尾逾時：%s" % step))
    try:
        _cancel_cleanup()
    except C.CleanupTimeout as exc:        # 沒註冊 bail 才會走到這裡（保底）
        C.log("cancel cleanup gave up:", exc)
    _leave("cancelled")


def _cancel_cleanup():
    """取消收尾本體：層架歸位 → 空手返航（每一步都帶期限，見 bounded_command）。"""
    C.abort_command()                          # 第一步：取消現行指令
    # 空手路線的 shelf_name 可能照樣有值（模板欄位），故先看這趟到底載不載層架
    state = C.shelf_away() if ROUTE_TYPE == "shelf" else False
    if state is None:
        _drop_shelf()                          # 問不出層架在哪：保守辦
    elif state:
        try:
            returned = _return_shelf_home()
        except Exception as exc:
            C.log("cancel shelf return failed:", exc)
            returned = False
        if not returned:
            _drop_shelf()
    try:
        C.bounded_command("return_home", label="return_home")
    except Exception as exc:
        C.log("cancel return failed:", exc)


def _leave(status, note=""):
    """唯一的退場序列（跑完／失敗／取消三條路共用）：硬上限 → auto-homing 還原 →
    run pack 落地並送出 → 直接結束行程。

    順序＝輕重：機器人有沒有電回得了家（還原）＞ 證據（run pack 在機器人
    上另有一份）。收尾預算用盡時退場只保證 EXIT_FLOOR_SEC，排在後面的就可能被硬上限砍掉。

    auto-homing 一定排在終態回報之後（失敗路徑的 retries=60 在死區可以擋十分鐘，
    那段期間開著 30 秒自動返航會讓機器人自己先離開），所以
    「還原成功了沒」靠最後這一發 run_pack 帶回 kiosk（post_run_pack）。
    主流程結束≠行程結束：gRPC channel 的背景執行緒會讓 process 繼續活著——pgrep
    恆為真，deployer 的互斥就擋掉後續每一次派工，watcher 也永遠判 alive、不收帳
    （實測掛了 20 分鐘直到人工 kill）。
    """
    C.arm_exit_deadline()
    C._auto_homing_restore()
    pack = C.finish_run_pack(status, note)
    if status == "cancelled" or C.AUTO_HOMING_RESTORED is False:
        # 取消路徑 kiosk 端自標 cancelled、執行器不回終態，證據只剩這一發；還原失敗
        # 同樣只有這一發講得出來。跑完／失敗那兩條路的 run pack 早就夾在終態回報裡
        # （那一則是必達的，比這一發單發可靠）。
        C.post_run_pack(pack)
    os._exit(0)


# ── 主流程 ────────────────────────────────────────────────────────────────────
# 注意：kachaka-api 的 move_shelf/move_to_location/return_shelf/return_home 都是
# BLOCKING（等指令完成才返回），不需要額外輪詢——但**收尾例外**：被他方覆蓋時
# blocking 包裝可能永不返回，取消路徑一律走 C.bounded_command。

def main():
    C.log("Starting route %s (%s, laps=%s)" % (RUN_ID, ROUTE_TYPE, TOTAL_LAPS))

    signal.signal(signal.SIGTERM, _handle_sigterm)

    C.log("Initializing resolver...")
    client.update_resolver()   # 漏了就是 error_code 10250
    C.log("Resolver ready")

    C._auto_homing_disable()   # 整趟停用 30 秒自動返航（到站等確認時是靜止的）
    C._ensure_sounds()
    # 出發語音要在第一個移動指令「之前」播完——機器人下指令時會用日文 TTS 報目的地
    C.play("departure", wait=True)

    imu_thread = threading.Thread(target=C._imu_worker, daemon=True)
    imu_thread.start()

    try:
        if ROUTE_TYPE == "shelf":
            if RESET_SHELF_BEFORE_MOVE:
                # 整趟一次（不是每圈）：搬之前重錨層架的姿態估計。kiosk 改成無條件呼叫
                # `C.reset_shelf_home()`，本專案維持設定頁的開關（現場有人手推架子才開）。
                # reset_shelf_pose 吃的是層架 **ID** 且不走 resolver（不像 move_shelf
                # 收名字），所以要先解析。失敗不致命——只是 dock 精度變差。
                C.log("Resetting shelf pose before first move...")
                try:
                    shelf_id = client.resolver.resolve_shelf_id_or_name(SHELF_NAME)
                    _run_command("reset_shelf_pose",
                                 lambda: client.reset_shelf_pose(shelf_id))
                except Exception as exc:
                    C.log("reset_shelf_pose skipped:", exc)
        lap = 0
        while TOTAL_LAPS == 0 or lap < TOTAL_LAPS:
            lap += 1
            C.log("Lap %s started" % lap)
            try_report("lap_started", lap=lap)

            for i, stop in enumerate(STOPS):
                stop_name = stop["name"]
                timeout_sec = stop.get("timeout_sec") or DEFAULT_TIMEOUT
                C.log("Lap %s stop %s/%s: %s" % (lap, i + 1, len(STOPS), stop_name))

                # 移動到站（blocking——返回時已抵達）。
                # 失敗（重試用完）丟 StopMoveFailed：不回報到站，整趟走失敗路徑
                try_report("moving", i, lap=lap)
                _move_to_stop(i, stop_name)
                try_report("arrived", i, lap=lap)
                time.sleep(1.0)      # 先讓機器人自己的到站提示音結束
                C.play(str(i))       # 逐站語音（key＝站索引）；與 settle 同時進行

                # settle 2 秒（在 _arm_imu 內）後開始等確認（搖晃或車上按鈕）
                C.log("Waiting for shake/button or timeout (%ss)" % timeout_sec)
                C._arm_imu(settle_delay=2.0)
                confirmed, by = C.wait_for_confirm(timeout_sec, lap=lap, stop_index=i)
                C._disarm_imu()

                if confirmed:
                    C.log("Confirmed at %s by %s" % (stop_name, by))
                    # 事件名沿用 shake_confirmed（kiosk 端認得的就這幾種），來源另立
                    # 欄位：現場要分辨「有人到車邊簽收」與「有人按了按鈕」。
                    try_report("shake_confirmed", i, lap=lap, by=by)
                else:
                    C.log("Timeout at %s" % stop_name)
                    # 播畢才下一個移動指令（避讓內建 TTS）
                    C.play("timeout", wait=True)
                    try_report("timeout", i, lap=lap)
                    time.sleep(1.0)

            C.log("Lap %s completed" % lap)
            try_report("lap_completed", lap=lap)

        # 站都跑完了：先立下「收尾已開始」這條分水嶺再播語音。收尾（完成語音→
        # 歸架→返航）還要走好幾分鐘，現場看後台仍顯示執行中就按取消，整趟會被
        # 寫成 cancelled——貨其實都送到了（現場實案）。kiosk 據此把
        # 收尾期間的取消收成完成；本專案的 Pi 端尚未移植那一段，這一則
        # 目前只當心跳，事件照送才不會在移植時又要改機器人端。
        try_report("stops_done")

        # 全部圈數跑完——completed 語音要在最後一站播完，才輪到返航指令的內建
        # TTS；失敗路徑（except）刻意不播任何語音。
        C.play("completed", wait=True)
        # 分水嶺補一發：上面那則單發不重試，掉了後台會照舊顯示執行中。寫入端是
        # COALESCE，重送不會把時間往後推。
        try_report("stops_done")
        # shelf 路線先歸還層架，再返航（兩者皆 blocking），各自重試 RETURN_RETRIES 次
        # （本專案獨有）。層架擱在半路、或機器人沒回到充電座，都不得被回報成乾淨完成
        # ——return_shelf 回 success=False 不丟例外，不驗就等於謊報。
        errors = []
        if ROUTE_TYPE == "shelf":
            C.log("Returning shelf...")
            if _run_command("return_shelf",
                            lambda: client.return_shelf(SHELF_NAME), RETURN_RETRIES):
                C._SHELF_AT = ""
            else:
                errors.append("return_shelf failed: %s" % _LAST_ERROR)
        C.log("Going home...")
        if not _run_command("return_home",
                            lambda: client.return_home(), RETURN_RETRIES):
            errors.append("return_home failed: %s" % _LAST_ERROR)
        if errors:
            try_report("failed", retries=60, error="; ".join(errors)[:200],
                       shelf_at=C._SHELF_AT)
        else:
            C.log("Route %s completed, reporting..." % RUN_ID)
            try_report("completed", retries=60)   # 死區保底：最多重試 60 次（間隔 10 秒）
        C.log("Done")

    except Exception as exc:
        C.log("ERROR: %s" % exc)
        # 到站失敗在 run pack 的 note 寫明哪一站、哪個錯誤碼（驗證證據不必回頭翻 log）
        note = str(exc) if isinstance(exc, StopMoveFailed) else ""
        try_report("failed", retries=60, error=str(exc)[:200], shelf_at=C._SHELF_AT,
                   run_pack=C.finish_run_pack("failed", note))
        # 這兩發也要帶期限（bounded_command 預設 FINAL_LEG_TIMEOUT）。原本的 blocking
        # 包裝被他方 cancel_command（語音 FC、App、機身按鈕）覆蓋時，3.18.1 不一定發佈
        # 結果，包裝就永不返回——HIL 2026-09-25 那兩個只能 pkill -9 的殭屍。而這裡終態
        # 已經回報過、kiosk 帳上這趟收束了：`_enforce_max_duration` 不再看它，只剩
        # `_reap_orphan` 十分鐘後才收，那期間每一次派工都撞 busy。逾時丟 CleanupTimeout
        # （沒註冊 bail），被這裡吃掉，finally 照樣走到 _leave。
        if ROUTE_TYPE == "shelf":
            try:
                C.bounded_command("return_shelf", shelf_id=SHELF_NAME,
                                  label="return_shelf")
            except Exception:
                pass
        try:
            C.bounded_command("return_home", label="return_home")
        except Exception:
            pass
    finally:
        C.arm_exit_deadline()                  # 以下收尾卡住也不得留下活行程
        C._imu_stop.set()
        imu_thread.join(timeout=2.0)
    # 走到這一行時最後一則回報已送出（終態那一則帶著 run pack）：與 _handle_sigterm
    # 共用同一條退場序列。
    _leave("completed" if _TERMINAL == "completed" else "failed")


if __name__ == "__main__":
    main()
