import os
import sys

import pytest
import pytest_asyncio
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

# Import main first so its _state exists before routers.robots binds to it.
import main  # noqa: E402

from database.connection import connect, disconnect, get_db  # noqa: E402
from database.migrations import run_migrations  # noqa: E402
from routers import robots as R  # noqa: E402


class FakeRegistry:
    def __init__(self):
        self.forgotten = []

    async def ping(self, ip):
        return {"ok": True, "serial": "SN-123", "pose": {"x": 1.0, "y": 2.0, "theta": 0.0}}

    async def list_locations(self, ip):
        return {"ok": True, "locations": [{"id": "l1", "name": "護理站A", "type": "LocationType.CHARGER"}]}

    async def list_shelves(self, ip):
        return {"ok": True, "shelves": [{"id": "s1", "name": "S01"}]}

    async def forget(self, ip):
        self.forgotten.append(ip)


class FakeDispatcher:
    def __init__(self, active=None):
        self._active = active or {}
        self._pinned_queued = set()

    def get_status(self):
        return {"active": dict(self._active), "queue": [], "queue_length": 0, "last_assigned": None}

    def has_pinned_queued(self, robot_id):
        return robot_id in self._pinned_queued


@pytest_asyncio.fixture
async def state(tmp_path):
    db_path = str(tmp_path / "test.db")
    await connect(db_path)
    db = get_db()
    await run_migrations(db)
    registry = FakeRegistry()
    dispatcher = FakeDispatcher()
    main._state.clear()
    main._state.update({
        "db": db,
        "robot_registry": registry,
        "route_dispatcher": dispatcher,  # 相容鍵名（值是 taskflow 佇列）
    })
    yield {"db": db, "registry": registry, "dispatcher": dispatcher}
    main._state.clear()
    await disconnect()


@pytest.mark.asyncio
async def test_create_and_list(state):
    res = await R.create_robot(R.RobotCreate(name="Robot A", ip="192.168.50.133"))
    assert res == {"ok": True, "id": "Robot A"}

    robots = await R.list_robots()
    assert len(robots) == 1
    assert robots[0]["id"] == "Robot A"
    assert robots[0]["ip"] == "192.168.50.133"
    assert robots[0]["active_run_id"] is None


@pytest.mark.asyncio
async def test_list_shows_active_run(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    state["dispatcher"]._active = {"Robot A": "run-9"}
    robots = await R.list_robots()
    assert robots[0]["active_run_id"] == "run-9"


@pytest.mark.asyncio
async def test_ping(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    res = await R.ping_robot("Robot A")
    assert res["ok"] is True
    assert res["serial"] == "SN-123"
    assert res["pose"]["x"] == 1.0


@pytest.mark.asyncio
async def test_locations_and_shelves(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    locs = await R.get_locations("Robot A")
    assert locs == {"ok": True, "locations": [{"id": "l1", "name": "護理站A", "type": "LocationType.CHARGER"}]}
    shelves = await R.get_shelves("Robot A")
    assert shelves == {"ok": True, "shelves": [{"id": "s1", "name": "S01"}]}


@pytest.mark.asyncio
async def test_update_ip_forgets_old(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.1.1.1"))
    await R.update_robot("Robot A", R.RobotUpdate(name="Robot A", ip="2.2.2.2"))
    assert state["registry"].forgotten == ["1.1.1.1"]
    async with state["db"].execute("SELECT ip FROM robots WHERE id = 'Robot A'") as c:
        row = await c.fetchone()
    assert row[0] == "2.2.2.2"


@pytest.mark.asyncio
async def test_update_same_ip_no_forget(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.1.1.1"))
    await R.update_robot("Robot A", R.RobotUpdate(name="Robot B", ip="1.1.1.1"))
    assert state["registry"].forgotten == []


@pytest.mark.asyncio
async def test_delete(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    res = await R.delete_robot("Robot A")
    assert res == {"ok": True}
    assert await R.list_robots() == []
    assert state["registry"].forgotten == ["1.2.3.4"]


@pytest.mark.asyncio
async def test_delete_active_run_409(state):
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    state["dispatcher"]._active = {"Robot A": "run-9"}
    with pytest.raises(HTTPException) as exc:
        await R.delete_robot("Robot A")
    assert exc.value.status_code == 409
    # still present
    assert len(await R.list_robots()) == 1


@pytest.mark.asyncio
async def test_delete_pinned_queued_run_409(state):
    """佇列裡釘住這台的 run：機器人刪掉後那筆永遠出不了隊（`_pinned` 只在記憶體，
    留著一個不存在的 robot_id）。"""
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    state["dispatcher"]._pinned_queued = {"Robot A"}

    with pytest.raises(HTTPException) as exc:
        await R.delete_robot("Robot A")

    assert exc.value.status_code == 409
    assert "排隊" in exc.value.detail
    assert len(await R.list_robots()) == 1


@pytest.mark.asyncio
async def test_test_playground(state, monkeypatch):
    """Playground 檢查：由 robots 表解析 ref，deployer 在 worker thread 上跑。"""
    await R.create_robot(R.RobotCreate(name="Robot A", ip="1.2.3.4"))
    seen = {}

    def fake_check(ref):
        seen["ref"] = ref
        return {"ok": True, "jupyter": True, "kachaka_api": "3.17.5"}

    monkeypatch.setattr(R.deployer, "check_playground", fake_check)

    res = await R.test_playground("Robot A")
    assert res == {"ok": True, "jupyter": True, "kachaka_api": "3.17.5"}
    assert seen["ref"].id == "Robot A" and seen["ref"].ip == "1.2.3.4"


@pytest.mark.asyncio
async def test_test_playground_unknown_robot_404(state):
    with pytest.raises(HTTPException) as exc:
        await R.test_playground("ghost")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_ping_unknown_robot_404(state):
    with pytest.raises(HTTPException) as exc:
        await R.ping_robot("ghost")
    assert exc.value.status_code == 404
