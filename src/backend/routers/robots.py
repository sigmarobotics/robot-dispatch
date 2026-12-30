import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from main import _state
from services import deployer, robot_ref
from services.app_snapshot import app_snapshot
from utils.logger import get_logger

logger = get_logger("routers.robots")
router = APIRouter()


class RobotCreate(BaseModel):
    name: str
    ip: str


class RobotUpdate(BaseModel):
    name: str
    ip: str


def _active_map() -> dict:
    dispatcher = _state.get("route_dispatcher")
    if not dispatcher:
        return {}
    return dispatcher.get_status().get("active", {})


async def _robot_ip(robot_id: str) -> str:
    db = _state["db"]
    async with db.execute("SELECT ip FROM robots WHERE id = ?", (robot_id,)) as cursor:
        row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, f"Robot '{robot_id}' not found")
    return row[0]


@router.get("/robots")
async def list_robots():
    db = _state["db"]
    async with db.execute(
        "SELECT id, name, ip, enabled, created_at FROM robots ORDER BY created_at"
    ) as cursor:
        rows = await cursor.fetchall()
    active = _active_map()
    liveness = _state.get("liveness")
    return [
        {
            "id": r[0], "name": r[1], "ip": r[2],
            "enabled": bool(r[3]), "created_at": r[4],
            "active_run_id": active.get(r[0]),
            # True/False once probed; None = not probed yet (UI assumes online)
            "online": liveness.is_online(r[0]) if liveness else None,
        }
        for r in rows
    ]


@router.post("/robots", status_code=201)
async def create_robot(body: RobotCreate):
    if not body.name or not body.name.strip():
        raise HTTPException(400, "Robot name is required")
    robot_id = body.name.strip()
    db = _state["db"]
    now = datetime.now(timezone.utc).isoformat()
    try:
        await db.execute(
            "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
            (robot_id, robot_id, body.ip.strip(), now),
        )
        await db.commit()
    except Exception as e:
        raise HTTPException(400, f"Failed to create robot: {e}")
    app_snapshot.notify_changed()
    return {"ok": True, "id": robot_id}


@router.put("/robots/{robot_id}")
async def update_robot(robot_id: str, body: RobotUpdate):
    db = _state["db"]
    async with db.execute("SELECT ip FROM robots WHERE id = ?", (robot_id,)) as cursor:
        row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, f"Robot '{robot_id}' not found")
    old_ip = row[0]
    new_ip = body.ip.strip()
    await db.execute(
        "UPDATE robots SET name = ?, ip = ? WHERE id = ?",
        (body.name.strip(), new_ip, robot_id),
    )
    await db.commit()
    if old_ip != new_ip:
        registry = _state.get("robot_registry")
        if registry:
            await registry.forget(old_ip)
    app_snapshot.notify_changed()
    return {"ok": True}


@router.delete("/robots/{robot_id}")
async def delete_robot(robot_id: str):
    if robot_id in _active_map():
        raise HTTPException(409, "Robot has an active run and cannot be deleted")
    # 釘機只活在記憶體：機器人刪掉之後，佇列裡那筆的 `_pinned` 指向一個不存在的 id，
    # 永遠等不到自己那台，也不會被輪派撿走。
    dispatcher = _state.get("route_dispatcher")
    if dispatcher and dispatcher.has_pinned_queued(robot_id):
        raise HTTPException(409, "有排隊中的路線釘在此機器人，請先取消或改派")
    db = _state["db"]
    async with db.execute("SELECT ip FROM robots WHERE id = ?", (robot_id,)) as cursor:
        row = await cursor.fetchone()
    await db.execute("DELETE FROM robots WHERE id = ?", (robot_id,))
    await db.commit()
    if row:
        registry = _state.get("robot_registry")
        if registry:
            await registry.forget(row[0])
    app_snapshot.notify_changed()
    return {"ok": True}


@router.post("/robots/{robot_id}/ping")
async def ping_robot(robot_id: str):
    registry = _state.get("robot_registry")
    if not registry:
        raise HTTPException(503, "Robot registry not available")
    ip = await _robot_ip(robot_id)
    return await registry.ping(ip)


@router.get("/robots/{robot_id}/locations")
async def get_locations(robot_id: str):
    registry = _state.get("robot_registry")
    if not registry:
        raise HTTPException(503, "Robot registry not available")
    ip = await _robot_ip(robot_id)
    return await registry.list_locations(ip)


@router.get("/robots/{robot_id}/shelves")
async def get_shelves(robot_id: str):
    registry = _state.get("robot_registry")
    if not registry:
        raise HTTPException(503, "Robot registry not available")
    ip = await _robot_ip(robot_id)
    return await registry.list_shelves(ip)


@router.get("/robots/{robot_id}/shortcuts")
async def get_shortcuts(robot_id: str):
    registry = _state.get("robot_registry")
    if not registry:
        raise HTTPException(503, "Robot registry not available")
    ip = await _robot_ip(robot_id)
    return await registry.list_shortcuts(ip)


@router.post("/robots/{robot_id}/test-playground")
async def test_playground(robot_id: str):
    """機器人 Playground 檢查：JupyterLab :26501 通不通、容器內有沒有 kachaka_api。

    離線部署改走 Jupyter 之後現場不再需要佈金鑰，前置需求只剩這兩項；兩者分開回
    答，chip 才講得出到底卡在哪一段。deployer 全是 sync（內含 asyncio.run），
    一律丟 worker thread。
    """
    ref = await robot_ref.resolve(_state["db"], robot_id)
    if not ref:
        raise HTTPException(404, f"Robot '{robot_id}' not found")
    return await asyncio.to_thread(deployer.check_playground, ref)
