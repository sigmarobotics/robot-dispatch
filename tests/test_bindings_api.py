import pytest
import pytest_asyncio
from fastapi import HTTPException

import main

from database.connection import connect, disconnect, get_db
from database.migrations import run_migrations
from routers import bindings as B


@pytest_asyncio.fixture
async def state(tmp_path):
    await connect(str(tmp_path / "test.db"))
    db = get_db()
    await run_migrations(db)
    await db.execute(
        "INSERT INTO buttons (ieee_addr, name, paired_at) VALUES ('0xabc', '鈕', datetime('now'))"
    )
    await db.execute(
        "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES ('r1', 'K1', '1.2.3.4', 1, datetime('now'))"
    )
    await db.execute(
        "INSERT INTO route_templates (id, name, shelf_name, created_at) VALUES ('t1', '補貨', 'S01', datetime('now'))"
    )
    await db.commit()
    main._state.clear()
    main._state.update({"db": db})
    yield db
    main._state.clear()
    await disconnect()


@pytest.mark.asyncio
async def test_put_and_get_roundtrip(state):
    body = B.BindingsUpdate(
        single=B.BindingAction(action="dispatch_route", params={"template_id": "t1"}),
        double=B.BindingAction(action="return_home", params={"robot_id": "r1"}),
        long=B.BindingAction(action="reset_shelf", params={"robot_id": "r1", "shelf": "S01"}),
    )
    assert (await B.update_bindings(1, body)) == {"ok": True}

    result = await B.get_bindings(1)
    assert result["bindings"]["single"] == {
        "action": "dispatch_route", "params": {"template_id": "t1"}, "enabled": True,
    }
    assert result["bindings"]["double"]["action"] == "return_home"
    assert result["bindings"]["double"]["params"] == {"robot_id": "r1"}
    assert result["bindings"]["long"]["params"]["shelf"] == "S01"


@pytest.mark.asyncio
async def test_put_replaces_existing(state):
    await B.update_bindings(1, B.BindingsUpdate(
        single=B.BindingAction(action="dispatch_route", params={"template_id": "t1"})))
    await B.update_bindings(1, B.BindingsUpdate(
        double=B.BindingAction(action="cancel_active", params={"robot_id": "r1"})))

    result = await B.get_bindings(1)
    assert result["bindings"]["single"] is None
    assert result["bindings"]["double"]["params"] == {"robot_id": "r1"}


@pytest.mark.asyncio
async def test_cancel_active_all_robots_allowed(state):
    await B.update_bindings(1, B.BindingsUpdate(
        double=B.BindingAction(action="cancel_active")))
    result = await B.get_bindings(1)
    assert result["bindings"]["double"]["params"] == {}


@pytest.mark.asyncio
async def test_dispatch_route_requires_template(state):
    with pytest.raises(HTTPException) as exc:
        await B.update_bindings(1, B.BindingsUpdate(
            single=B.BindingAction(action="dispatch_route")))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("action,params", [
    ("return_home", {}),                       # robot_id missing
    ("move_to_location", {"robot_id": "r1"}),  # location missing
    ("move_shelf", {"robot_id": "r1", "shelf": "S01"}),  # location missing
    ("reset_shelf", {"robot_id": "r1"}),       # shelf missing
    ("start_shortcut", {"robot_id": "r1"}),    # shortcut_id missing
    ("play_sound", {"robot_id": "r1"}),        # sound missing
    ("play_sound", {"robot_id": "r1", "sound": "../evil"}),  # bad sound name
])
async def test_param_validation(state, action, params):
    with pytest.raises(HTTPException) as exc:
        await B.update_bindings(1, B.BindingsUpdate(
            single=B.BindingAction(action=action, params=params)))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_unknown_action_rejected(state):
    with pytest.raises(HTTPException) as exc:
        await B.update_bindings(1, B.BindingsUpdate(
            single=B.BindingAction(action="speak")))
    assert exc.value.status_code == 400
