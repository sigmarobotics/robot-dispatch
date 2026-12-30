"""route_runs／route_stop_logs 的唯一 DB 入口。

早期佇列與離線回報各自寫各自的 SQL，同一張表的狀態機規則散在兩個檔案；收進來
之後所有欄位變更都只從這裡發出。兩條鐵律因此集中在此：

- **mark_running 的 rowcount 守衛**：部署要數秒，期間取消可能已把這趟標 cancelled
  （並立好凍結窗）。無守衛的 UPDATE 會把它復活成 offline_running，變成「取消沒有
  取消」——rowcount 0 就代表已被收束，呼叫端走中止路徑。
- **終態不可復活**：收束（close）與進度投影一律帶
  `status IN ('queued', 'offline_running')`，已終態的列只更新進度、不改狀態
  （沒有這個條件，取消後遲到的 moving 會把 run 寫回 offline_running，重啟後被佇列
  當成活著的任務接手＝殭屍 active）。

schema 對齊本專案（多機器人）：route_runs 有 `robot_id`，沒有 kiosk 的
`kind`／`source`／`epaper_message`。時間戳一律寫 UTC ISO-8601（前端直接 new Date()）。
"""

import json
from datetime import datetime, timezone

from database.connection import get_db
from taskflow import narrator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── 建立 ──────────────────────────────────────────────────────────────────

async def create_route_run(run_id: str, template_id, robot_id, route_type: str,
                           shelf_name, stops: list, default_timeout, total_laps) -> None:
    """多站路線入帳（status=queued，等佇列決定何時部署）。

    `robot_id` 是入列當下挑到的機器人（排隊中先寫 NULL，出隊時由 assign_robot 補）。
    """
    await get_db().execute(
        "INSERT INTO route_runs (id, template_id, robot_id, route_type, shelf_name, "
        "stops, default_timeout, total_laps, current_lap, current_stop, status, started_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, -1, 'queued', ?)",
        (run_id, template_id, robot_id, route_type, shelf_name,
         json.dumps(stops, ensure_ascii=False), default_timeout, total_laps, _now()),
    )
    await get_db().commit()


# ── 狀態遷移 ──────────────────────────────────────────────────────────────

async def assign_robot(run_id: str, robot_id: str) -> None:
    """出隊時記下這一趟實際派給誰（重啟重建與歷史頁都讀這一欄）。"""
    db = get_db()
    await db.execute("UPDATE route_runs SET robot_id = ? WHERE id = ?", (robot_id, run_id))
    await db.commit()


async def mark_running(run_id: str) -> bool:
    """部署成功 → offline_running。回 False＝這趟已被收束（取消／終態），呼叫端中止。

    `started_at` 在這裡**無條件**蓋成部署時刻：建立時寫的那個值只是 queued 的排序鍵，
    留著的話 `run_max_duration_s` 量到的是「排隊＋執行」，在佇列裡等久一點的一上路
    就被上限強停。
    """
    db = get_db()
    async with db.execute(
        "UPDATE route_runs SET status = 'offline_running', "
        "started_at = ?, last_report_at = ? "
        "WHERE id = ? AND status IN ('queued', 'offline_running')",
        (_now(), _now(), run_id),
    ) as cursor:
        applied = cursor.rowcount
    await db.commit()
    return bool(applied)


async def promote_queued(run_id: str) -> None:
    """收養補正：DB 停在 queued 但機器人確實在跑（部署 commit 前撞 reload）。"""
    db = get_db()
    # 狀態守衛：收養確認 queued 與這裡的 UPDATE 之間有 await 空窗，該窗內完成的
    # 取消不得被復活。
    await db.execute(
        "UPDATE route_runs SET status = 'offline_running', "
        "started_at = COALESCE(started_at, ?) WHERE id = ? AND status = 'queued'",
        (_now(), run_id))
    await db.commit()


async def touch(run_id: str) -> None:
    """心跳。每一則回報都寫這一欄，殭屍對帳靠它判斷任務是否還活著。"""
    db = get_db()
    await db.execute(
        "UPDATE route_runs SET last_report_at = ? WHERE id = ?", (_now(), run_id))
    await db.commit()


async def close(run_id: str, status: str, completed_at: str | None = None) -> None:
    """收束一個 run：只動非終態的列，避免覆寫已經寫好的終態。"""
    db = get_db()
    await db.execute(
        "UPDATE route_runs SET status = ?, completed_at = ? "
        "WHERE id = ? AND status IN ('queued', 'offline_running')",
        (status, completed_at or _now(), run_id))
    await db.commit()


async def mark_interrupted(run_id: str) -> None:
    """殭屍對帳／重啟接手：只動仍掛 offline_running 的列。"""
    db = get_db()
    await db.execute(
        "UPDATE route_runs SET status = 'interrupted', completed_at = ? "
        "WHERE id = ? AND status = 'offline_running'", (_now(), run_id))
    await db.commit()


async def mark_legacy_interrupted() -> int:
    """重啟時掃掉舊版的中間態（assigned／running）——它們無法接手，一律 interrupted。"""
    db = get_db()
    cursor = await db.execute(
        "UPDATE route_runs SET status = 'interrupted', completed_at = ? "
        "WHERE status IN ('assigned', 'running')", (_now(),))
    await db.commit()
    return cursor.rowcount


# ── 離線回報的欄位投影 ────────────────────────────────────────────────────

async def set_lap(run_id: str, lap: int) -> None:
    db = get_db()
    await db.execute("UPDATE route_runs SET current_lap = ? WHERE id = ?", (lap, run_id))
    await db.commit()


async def set_current_stop(run_id: str, stop_index: int) -> None:
    """進度推進。終態的列只更新不到——狀態守衛擋住殘餘 moving 復活已收束的 run。"""
    db = get_db()
    await db.execute(
        "UPDATE route_runs SET current_stop = ?, status = 'offline_running' "
        "WHERE id = ? AND status IN ('queued', 'offline_running')",
        (stop_index, run_id))
    await db.commit()


async def log_arrival(run_id: str, lap: int, stop_index: int,
                      location_name: str, now: str) -> None:
    """記到站。同 (run_id, lap, stop_index) 冪等——重複的 arrived 回報（執行器死區
    重試）不得灌水站點列，否則 confirm/timeout 的 UPDATE 會兩筆一起翻。"""
    db = get_db()
    await db.execute(
        "INSERT INTO route_stop_logs (run_id, lap, stop_index, location_name, "
        "arrived_at, timed_out, departed_at) "
        "SELECT ?, ?, ?, ?, ?, 0, ? WHERE NOT EXISTS "
        "(SELECT 1 FROM route_stop_logs WHERE run_id = ? AND lap = ? AND stop_index = ?)",
        (run_id, lap, stop_index, location_name, now, now, run_id, lap, stop_index))
    await db.commit()


async def confirm_stop(run_id: str, lap: int, stop_index: int, now: str) -> None:
    db = get_db()
    await db.execute(
        "UPDATE route_stop_logs SET confirmed_at = ?, confirmed_by = 'imu_shake' "
        "WHERE run_id = ? AND lap = ? AND stop_index = ?",
        (now, run_id, lap, stop_index))
    await db.commit()


async def timeout_stop(run_id: str, lap: int, stop_index: int, now: str) -> None:
    db = get_db()
    await db.execute(
        "UPDATE route_stop_logs SET timed_out = 1, departed_at = ? "
        "WHERE run_id = ? AND lap = ? AND stop_index = ?",
        (now, run_id, lap, stop_index))
    await db.commit()


# ── 查詢 ──────────────────────────────────────────────────────────────────

async def get_template_defaults(template_id: str):
    """模板的派工預設值：
    (stops_json, route_type, shelf_name, default_timeout, loop_laps, pinned_robot_id)。"""
    async with get_db().execute(
        "SELECT stops, route_type, shelf_name, default_timeout, loop_laps, "
        "pinned_robot_id FROM route_templates WHERE id = ?", (template_id,),
    ) as cursor:
        return await cursor.fetchone()


async def get_dispatch_row(run_id: str):
    """部署所需欄位：(route_type, shelf_name, stops_json, default_timeout, total_laps)。"""
    async with get_db().execute(
        "SELECT route_type, shelf_name, stops, default_timeout, total_laps "
        "FROM route_runs WHERE id = ?", (run_id,),
    ) as cursor:
        return await cursor.fetchone()


async def is_queued(run_id: str) -> bool:
    """出隊前確認這筆還在等（已終態的殘留項目要跳過）。"""
    async with get_db().execute(
        "SELECT id FROM route_runs WHERE id = ? AND status = 'queued'", (run_id,),
    ) as cursor:
        return await cursor.fetchone() is not None


async def get_robot_status(run_id: str):
    """(robot_id, status)；查無回 None。收養守衛據此判斷是真殘餘還是帳本弄丟。"""
    async with get_db().execute(
        "SELECT robot_id, status FROM route_runs WHERE id = ?", (run_id,),
    ) as cursor:
        return await cursor.fetchone()


async def get_heartbeat(run_id: str):
    """(status, 最後一次心跳時間, 出發時間, 總圈數)；last_report_at 沒有就退回 started_at。

    started_at 是絕對上限（run_max_duration_s）用的——心跳只說「多久沒消息」，說不出
    「這一趟已經跑了多久」；total_laps 用來跳過無限圈路線。
    """
    async with get_db().execute(
        "SELECT status, COALESCE(last_report_at, started_at), started_at, total_laps "
        "FROM route_runs WHERE id = ?", (run_id,),
    ) as cursor:
        return await cursor.fetchone()


async def list_runs_by_status(status: str) -> list:
    """[(id, robot_id), ...]，依 started_at 排序（重啟重建用）。"""
    async with get_db().execute(
        "SELECT id, robot_id FROM route_runs WHERE status = ? ORDER BY started_at",
        (status,),
    ) as cursor:
        return list(await cursor.fetchall())


async def list_queued_with_pins() -> list:
    """排隊中的 run 與它的釘機（模板的 pinned_robot_id）：[(id, pinned_robot_id), ...]。

    釘機資訊平常記在佇列的記憶體帳本裡；重啟後只剩模板講得出來（臨時派工帶的釘機
    不落 DB，重建後退回輪派）。
    """
    async with get_db().execute(
        "SELECT r.id, t.pinned_robot_id FROM route_runs r "
        "LEFT JOIN route_templates t ON r.template_id = t.id "
        "WHERE r.status = 'queued' ORDER BY r.started_at",
    ) as cursor:
        return list(await cursor.fetchall())


async def route_context(run_id: str):
    """離線回報的上下文：(stops, robot_id, label)。查無此 run 回 None。"""
    async with get_db().execute(
        "SELECT r.stops, r.robot_id, t.name FROM route_runs r "
        "LEFT JOIN route_templates t ON r.template_id = t.id WHERE r.id = ?",
        (run_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if not row:
        return None
    stops = json.loads(row[0] or "[]")
    return stops, row[1], narrator.run_label(stops, row[2])
