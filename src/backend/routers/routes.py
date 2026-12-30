import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from main import _state
from services import run_packs
from services.app_snapshot import app_snapshot
from utils.logger import get_logger

logger = get_logger("routers.routes")
router = APIRouter()


# ── Pydantic models ──────────────────────────────────────────────────

class StopItem(BaseModel):
    name: str
    timeout_sec: int | None = None
    sound: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$",
    )  # arrival sound: library name under data/sounds/; resolved at dispatch


class TemplateCreate(BaseModel):
    name: str
    route_type: str = "shelf"
    shelf_name: str | None = None
    stops: list[StopItem]
    default_timeout: int = 120
    loop_laps: int = 1
    pinned_robot_id: str | None = None


TemplateUpdate = TemplateCreate


class DispatchRequest(BaseModel):
    template_id: str | None = None
    stops: list[StopItem] | None = None
    route_type: str | None = None
    shelf_name: str | None = None
    default_timeout: int | None = None
    loop_laps: int | None = None
    pinned_robot_id: str | None = None


class OfflineReport(BaseModel):
    run_id: str
    event: str  # lap_started, moving, arrived, shake_confirmed, timeout, lap_completed, completed, failed
    stop_index: int | None = None
    lap: int | None = None
    timestamp: str | None = None
    # failed 專用：中止原因與貨架最後已知位置。沒宣告的話 pydantic 會靜默丟掉，收尾
    # 失敗時「貨架卡在哪」就只剩機器人上的 log 講得出來。
    error: str | None = None
    shelf_at: str | None = None
    # shelf_left_behind 專用：取消收尾歸位失敗時貨架被就地放在哪一區。
    zone: str | None = None
    # shake_confirmed 專用：哪一路訊號先到（"shake"／"button"）。沒宣告的話 pydantic
    # 會靜默丟掉，事後查不出是誰簽收的。
    by: str | None = None
    # 終態與 event="run_pack" 專用：這一趟的驗證證據（sigma run pack 契約）。
    run_pack: dict | None = None
    # run pack 那一發順便帶的收尾旗標：auto-homing 沒還原成功時現場沒別的跡象。
    auto_homing_restored: bool | None = None


def _validate_template(body: TemplateCreate) -> None:
    if body.route_type not in ("shelf", "location"):
        raise HTTPException(400, "route_type must be 'shelf' or 'location'")
    if body.route_type == "shelf" and not (body.shelf_name and body.shelf_name.strip()):
        raise HTTPException(400, "shelf_name is required for shelf routes")
    if body.loop_laps < 0:
        raise HTTPException(400, "loop_laps must be >= 0")
    if not body.stops:
        raise HTTPException(400, "stops must not be empty")


# ── Template CRUD ────────────────────────────────────────────────────

@router.get("/routes/templates")
async def list_templates():
    db = _state["db"]
    async with db.execute(
        "SELECT id, name, route_type, shelf_name, stops, default_timeout, loop_laps, "
        "pinned_robot_id, created_at FROM route_templates ORDER BY created_at DESC"
    ) as cursor:
        rows = await cursor.fetchall()
    return [
        {
            "id": r[0], "name": r[1], "route_type": r[2], "shelf_name": r[3],
            "stops": json.loads(r[4]), "default_timeout": r[5], "loop_laps": r[6],
            "pinned_robot_id": r[7], "created_at": r[8],
        }
        for r in rows
    ]


@router.post("/routes/templates", status_code=201)
async def create_template(body: TemplateCreate):
    _validate_template(body)
    db = _state["db"]
    tid = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    stops_json = json.dumps([s.model_dump(exclude_none=True) for s in body.stops])
    await db.execute(
        "INSERT INTO route_templates (id, name, route_type, shelf_name, stops, "
        "default_timeout, loop_laps, pinned_robot_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tid, body.name, body.route_type, body.shelf_name, stops_json,
         body.default_timeout, body.loop_laps, body.pinned_robot_id, now),
    )
    await db.commit()
    app_snapshot.notify_changed()
    return {"ok": True, "id": tid}


@router.put("/routes/templates/{template_id}")
async def update_template(template_id: str, body: TemplateUpdate):
    _validate_template(body)
    db = _state["db"]
    stops_json = json.dumps([s.model_dump(exclude_none=True) for s in body.stops])
    cursor = await db.execute(
        "UPDATE route_templates SET name = ?, route_type = ?, shelf_name = ?, stops = ?, "
        "default_timeout = ?, loop_laps = ?, pinned_robot_id = ? WHERE id = ?",
        (body.name, body.route_type, body.shelf_name, stops_json,
         body.default_timeout, body.loop_laps, body.pinned_robot_id, template_id),
    )
    if cursor.rowcount == 0:
        raise HTTPException(404, f"Template '{template_id}' not found")
    await db.commit()
    app_snapshot.notify_changed()
    return {"ok": True}


@router.delete("/routes/templates/{template_id}")
async def delete_template(template_id: str):
    db = _state["db"]
    cursor = await db.execute("DELETE FROM route_templates WHERE id = ?", (template_id,))
    if cursor.rowcount == 0:
        raise HTTPException(404, f"Template '{template_id}' not found")
    await db.commit()
    app_snapshot.notify_changed()
    return {"ok": True}


# ── Dispatch / Cancel ────────────────────────────────────────────────

@router.post("/routes/dispatch")
async def dispatch_route(body: DispatchRequest):
    dispatcher = _state.get("route_dispatcher")
    if not dispatcher:
        raise HTTPException(503, "Route dispatcher not available")

    kwargs: dict = {}
    if body.template_id:
        kwargs["template_id"] = body.template_id
    if body.stops is not None:
        kwargs["stops"] = [s.model_dump(exclude_none=True) for s in body.stops]
    if body.route_type is not None:
        kwargs["route_type"] = body.route_type
    if body.shelf_name is not None:
        kwargs["shelf_name"] = body.shelf_name
    if body.default_timeout is not None:
        kwargs["default_timeout"] = body.default_timeout
    if body.loop_laps is not None:
        kwargs["total_laps"] = body.loop_laps
    if body.pinned_robot_id is not None:
        kwargs["pinned_robot_id"] = body.pinned_robot_id

    result = await dispatcher.dispatch(**kwargs)
    # Input errors (missing template / no stops) → 400. Deploy failures carry a
    # run_id and are returned as-is so the UI can show which run failed.
    if not result.get("ok") and "run_id" not in result:
        raise HTTPException(400, result.get("error", "Dispatch failed"))
    return result


@router.post("/routes/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    dispatcher = _state.get("route_dispatcher")
    if not dispatcher:
        raise HTTPException(503, "Route dispatcher not available")
    result = await dispatcher.cancel(run_id)
    if not result.get("ok"):
        raise HTTPException(404, result.get("error", "Run not found"))
    return result


# ── Runs ─────────────────────────────────────────────────────────────

@router.get("/routes/runs")
async def list_active_runs():
    db = _state["db"]
    async with db.execute(
        "SELECT id, template_id, robot_id, route_type, shelf_name, stops, default_timeout, "
        "total_laps, current_lap, current_stop, status, started_at, last_report_at "
        "FROM route_runs WHERE status IN ('queued', 'offline_running') ORDER BY started_at"
    ) as cursor:
        rows = await cursor.fetchall()
    return [
        {
            "id": r[0], "template_id": r[1], "robot_id": r[2], "route_type": r[3],
            "shelf_name": r[4], "stops": json.loads(r[5]), "default_timeout": r[6],
            "total_laps": r[7], "current_lap": r[8], "current_stop": r[9],
            "status": r[10], "started_at": r[11], "last_report_at": r[12],
        }
        for r in rows
    ]


@router.get("/routes/runs/{run_id}")
async def get_run(run_id: str):
    db = _state["db"]
    async with db.execute(
        "SELECT id, template_id, robot_id, route_type, shelf_name, stops, default_timeout, "
        "total_laps, current_lap, current_stop, status, started_at, completed_at, last_report_at "
        "FROM route_runs WHERE id = ?",
        (run_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, f"Run '{run_id}' not found")

    async with db.execute(
        "SELECT lap, stop_index, location_name, arrived_at, confirmed_at, confirmed_by, "
        "timed_out, departed_at FROM route_stop_logs WHERE run_id = ? ORDER BY lap, stop_index",
        (run_id,),
    ) as cursor:
        log_rows = await cursor.fetchall()

    stop_logs = [
        {
            "lap": lr[0], "stop_index": lr[1], "location_name": lr[2],
            "arrived_at": lr[3], "confirmed_at": lr[4], "confirmed_by": lr[5],
            "timed_out": bool(lr[6]), "departed_at": lr[7],
        }
        for lr in log_rows
    ]

    return {
        "id": row[0], "template_id": row[1], "robot_id": row[2], "route_type": row[3],
        "shelf_name": row[4], "stops": json.loads(row[5]), "default_timeout": row[6],
        "total_laps": row[7], "current_lap": row[8], "current_stop": row[9],
        "status": row[10], "started_at": row[11], "completed_at": row[12],
        "last_report_at": row[13], "stop_logs": stop_logs,
    }


# ── History ──────────────────────────────────────────────────────────

@router.get("/routes/history")
async def history(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
):
    db = _state["db"]
    offset = (page - 1) * per_page
    history_filter = "status IN ('completed', 'cancelled', 'failed', 'interrupted')"

    async with db.execute(
        f"SELECT COUNT(*) FROM route_runs WHERE {history_filter}"
    ) as cursor:
        total = (await cursor.fetchone())[0]

    async with db.execute(
        "SELECT id, template_id, robot_id, route_type, shelf_name, stops, default_timeout, "
        "total_laps, current_lap, current_stop, status, started_at, completed_at, last_report_at "
        f"FROM route_runs WHERE {history_filter} "
        "ORDER BY completed_at DESC LIMIT ? OFFSET ?",
        (per_page, offset),
    ) as cursor:
        rows = await cursor.fetchall()

    runs = [
        {
            "id": r[0], "template_id": r[1], "robot_id": r[2], "route_type": r[3],
            "shelf_name": r[4], "stops": json.loads(r[5]), "default_timeout": r[6],
            "total_laps": r[7], "current_lap": r[8], "current_stop": r[9],
            "status": r[10], "started_at": r[11], "completed_at": r[12],
            "last_report_at": r[13],
        }
        for r in rows
    ]

    return {"runs": runs, "total": total, "page": page, "per_page": per_page}


# ── Dispatcher status ────────────────────────────────────────────────

@router.get("/routes/dispatcher/status")
async def dispatcher_status():
    dispatcher = _state.get("route_dispatcher")
    if not dispatcher:
        raise HTTPException(503, "Route dispatcher not available")
    return dispatcher.get_status()


# ── Offline report ───────────────────────────────────────────────────

async def _ingest_config() -> tuple[str, bool]:
    """(token, required)：機器回報驗證用的兩個 settings。"""
    db = _state["db"]
    async with db.execute(
        "SELECT key, value FROM settings "
        "WHERE key IN ('ingest_token', 'ingest_token_required')"
    ) as cursor:
        values = {k: v for k, v in await cursor.fetchall()}
    return values.get("ingest_token", "") or "", values.get(
        "ingest_token_required", "false") == "true"


async def _ingest_token_ok(request: Request) -> bool:
    """回報端點的 token 驗證（query `t`）。回 False＝該擋（401）。

    灰度相容：`ingest_token_required` 為 false 時 token 不符只記 warning 照收——升級
    瞬間在途的舊腳本還沒帶 token，一律 401 會讓進行中任務的事件全丟（心跳斷 90 秒後
    還會被誤判成 interrupted）。現場確認機器人端都帶了 token 之後才把開關切 true。
    settings 沒 token（尚未生成）時無從驗證，一律放行。
    """
    expected, required = await _ingest_config()
    if not expected or request.query_params.get("t", "") == expected:
        return True
    if required:
        return False
    logger.warning(f"[Ingest] token 不符（灰度放行）：{request.url.path}")
    return True


def _take_run_pack(event: dict) -> bool:
    """收下這筆回報夾帶的 run pack（有的話），回 True＝這筆只是 run pack、不是事件。

    證據層先落地、**不過帳本守衛**：取消凍結窗會把遲到的事件整包丟掉，但取消那一趟正
    是最該留下證據的——執行器在收尾末尾另 POST 一發 `event="run_pack"` 就是為此。終態
    回報夾帶的那一份同樣在這裡存（同 run_id 後送的覆寫前送的）。
    """
    pack = event.get("run_pack")
    if isinstance(pack, dict):
        run_packs.store(event.get("run_id"), pack)
    if event.get("auto_homing_restored") is False:
        # 機器人被留在「不會自動回充」的狀態：現場沒有別的跡象，log 是唯一的告警
        logger.error(f"[RunPack] {event.get('run_id')} 收尾沒還原 auto-homing"
                     f"（機器人不會自動回充）")
    return event.get("event") == "run_pack"


@router.post("/routes/offline/report")
async def offline_report(body: OfflineReport, request: Request):
    """多站路線 executor 的離線回報入口（每筆同時是心跳）。"""
    if not await _ingest_token_ok(request):
        raise HTTPException(401, "invalid ingest token")
    payload = body.model_dump()
    if _take_run_pack(payload):
        return {"ok": True}
    task_queue = _state.get("route_dispatcher")
    if not task_queue:
        raise HTTPException(503, "Task queue not available")
    return await task_queue.on_route_report(payload)
