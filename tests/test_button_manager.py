import json

import pytest
import pytest_asyncio

from database.connection import connect, disconnect, get_db
from database.migrations import run_migrations
from services.button_manager import ButtonManager


class FakeWS:
    def __init__(self):
        self.events = []

    async def broadcast(self, event, data):
        self.events.append((event, data))


class SpyDispatcher:
    def __init__(self, active=None):
        self.dispatch_calls = []
        self.cancel_calls = []
        self._active = active or {}

    async def dispatch(self, **kwargs):
        self.dispatch_calls.append(kwargs)
        return {"ok": True, "run_id": "run-1", "robot_id": "r1", "status": "offline_running"}

    async def cancel_active(self, robot_id=None):
        """按鈕的取消一律委派到這裡（帳本沒 active 也要送訊號，判斷歸佇列）。"""
        self.cancel_calls.append(robot_id)
        return {"ok": True, "cancelled": list(self._active.values())}

    def get_status(self):
        return {"queue_length": 0, "queue": [], "active": dict(self._active), "last_assigned": None}


@pytest_asyncio.fixture
async def setup(tmp_path):
    await connect(str(tmp_path / "test.db"))
    db = get_db()
    await run_migrations(db)
    await db.execute(
        "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES ('r1', 'K1', '1.2.3.4', 1, datetime('now'))"
    )
    await db.execute(
        "INSERT INTO buttons (ieee_addr, name, paired_at) VALUES ('0xabc', '護理站A鈕', datetime('now'))"
    )
    await db.execute(
        "INSERT INTO route_templates (id, name, shelf_name, created_at) VALUES ('t1', '晨間補貨', 'S01', datetime('now'))"
    )
    await db.commit()
    yield db
    await disconnect()


class SpyExecutor:
    def __init__(self):
        self.calls = []

    async def execute(self, robot_id, action, params):
        self.calls.append((robot_id, action, params))
        return {"ok": True, "action": action}


async def _binding(db, trigger, action, **params):
    await db.execute(
        "INSERT INTO bindings (button_id, trigger, action, params, enabled) "
        "VALUES (1, ?, ?, ?, 1)",
        (trigger, action, json.dumps(params)),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_button_press_dispatches_template(setup):
    db = setup
    await _binding(db, "single", "dispatch_route", template_id="t1")
    ws = FakeWS()
    dispatcher = SpyDispatcher()
    manager = ButtonManager(db, ws, dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "single", "battery": 90})

    assert dispatcher.dispatch_calls == [{"template_id": "t1"}]
    # action_logs row written
    async with db.execute("SELECT action, template_id, result_ok FROM action_logs") as cursor:
        row = await cursor.fetchone()
    assert row == ("dispatch_route", "t1", 1)
    # WS events: button:activity then action_executed
    names = [e for e, _ in ws.events]
    assert "button:activity" in names
    assert "action_executed" in names


@pytest.mark.asyncio
async def test_cancel_active_specific_robot(setup):
    db = setup
    await _binding(db, "double", "cancel_active", robot_id="r1")
    dispatcher = SpyDispatcher(active={"r1": "run-9"})
    manager = ButtonManager(db, FakeWS(), dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "double"})

    assert dispatcher.cancel_calls == ["r1"]


@pytest.mark.asyncio
async def test_cancel_active_all_robots(setup):
    db = setup
    await _binding(db, "double", "cancel_active", robot_id=None)
    dispatcher = SpyDispatcher(active={"r1": "run-1", "r2": "run-2"})
    manager = ButtonManager(db, FakeWS(), dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "double"})

    assert dispatcher.cancel_calls == [None]


@pytest.mark.asyncio
async def test_cancel_active_without_active_run_still_delegates(setup):
    """帳本沒 active 也要委派下去——機器人上的殘留腳本得靠那一發 signal_cancel 停。"""
    db = setup
    await _binding(db, "double", "cancel_active", robot_id="r1")
    dispatcher = SpyDispatcher()                  # 沒有任何 active
    manager = ButtonManager(db, FakeWS(), dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "double"})

    assert dispatcher.cancel_calls == ["r1"]
    async with db.execute("SELECT result_ok FROM action_logs") as cursor:
        assert (await cursor.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_one_shot_action_routes_to_executor(setup):
    db = setup
    await _binding(db, "long", "reset_shelf", robot_id="r1", shelf="S01")
    executor = SpyExecutor()
    manager = ButtonManager(db, FakeWS(), SpyDispatcher(), executor)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "long"})

    assert executor.calls == [("r1", "reset_shelf", {"robot_id": "r1", "shelf": "S01"})]
    async with db.execute("SELECT action, robot_id, result_ok FROM action_logs") as cursor:
        assert (await cursor.fetchone()) == ("reset_shelf", "r1", 1)


@pytest.mark.asyncio
async def test_one_shot_action_without_executor_is_noop(setup):
    db = setup
    await _binding(db, "long", "return_home", robot_id="r1")
    manager = ButtonManager(db, FakeWS(), SpyDispatcher())  # no executor wired

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "long"})

    async with db.execute("SELECT COUNT(*) FROM action_logs") as cursor:
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_unbound_trigger_is_noop(setup):
    db = setup
    dispatcher = SpyDispatcher()
    manager = ButtonManager(db, FakeWS(), dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "long"})

    assert dispatcher.dispatch_calls == []
    async with db.execute("SELECT COUNT(*) FROM action_logs") as cursor:
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_device_joined_pairs_once(setup):
    db = setup
    ws = FakeWS()
    manager = ButtonManager(db, ws, SpyDispatcher())

    await manager.handle_message({"type": "device_joined", "ieee_addr": "0xnew"})
    await manager.handle_message({"type": "device_joined", "ieee_addr": "0xnew"})

    async with db.execute("SELECT COUNT(*) FROM buttons WHERE ieee_addr = '0xnew'") as cursor:
        assert (await cursor.fetchone())[0] == 1
    assert [e for e, _ in ws.events].count("device_paired") == 1


@pytest.mark.asyncio
async def test_battery_and_last_seen_updated(setup):
    db = setup
    manager = ButtonManager(db, FakeWS(), SpyDispatcher())

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "single", "battery": 42})

    async with db.execute("SELECT battery, last_seen FROM buttons WHERE ieee_addr = '0xabc'") as cursor:
        battery, last_seen = await cursor.fetchone()
    assert battery == 42
    assert last_seen is not None


@pytest.mark.asyncio
async def test_rapid_repress_debounced(setup):
    """A duplicate press within the cooldown must not double-dispatch."""
    db = setup
    await _binding(db, "single", "dispatch_route", template_id="t1")
    dispatcher = SpyDispatcher()
    manager = ButtonManager(db, FakeWS(), dispatcher)

    msg = {"type": "button_action", "ieee_addr": "0xabc", "action": "single"}
    await manager.handle_message(msg)
    await manager.handle_message(msg)  # duplicate ~0s later

    assert len(dispatcher.dispatch_calls) == 1
    async with db.execute("SELECT COUNT(*) FROM action_logs") as cursor:
        assert (await cursor.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_press_after_cooldown_dispatches_again(setup):
    db = setup
    await _binding(db, "single", "dispatch_route", template_id="t1")
    dispatcher = SpyDispatcher()
    manager = ButtonManager(db, FakeWS(), dispatcher)

    msg = {"type": "button_action", "ieee_addr": "0xabc", "action": "single"}
    await manager.handle_message(msg)
    # age the recorded press past the cooldown window
    manager._recent_presses[("0xabc", "single")] -= manager.PRESS_COOLDOWN_SEC + 1
    await manager.handle_message(msg)

    assert len(dispatcher.dispatch_calls) == 2


@pytest.mark.asyncio
async def test_different_triggers_not_debounced(setup):
    db = setup
    await _binding(db, "single", "dispatch_route", template_id="t1")
    await _binding(db, "double", "cancel_active", robot_id="r1")
    dispatcher = SpyDispatcher(active={"r1": "run-9"})
    manager = ButtonManager(db, FakeWS(), dispatcher)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "single"})
    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "double"})

    assert len(dispatcher.dispatch_calls) == 1
    assert dispatcher.cancel_calls == ["r1"]


@pytest.mark.asyncio
async def test_movement_one_shot_rejected_while_robot_busy(setup):
    """A movement one-shot mid-route would cancel the route's command — refuse it."""
    db = setup
    await _binding(db, "long", "return_home", robot_id="r1")
    executor = SpyExecutor()
    manager = ButtonManager(db, FakeWS(), SpyDispatcher(active={"r1": "run-9"}), executor)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "long"})

    assert executor.calls == []
    async with db.execute("SELECT result_ok, result_detail FROM action_logs") as cursor:
        ok, detail = await cursor.fetchone()
    assert ok == 0 and "busy" in detail


@pytest.mark.asyncio
async def test_play_sound_allowed_while_robot_busy(setup):
    """PlaySound is a plain RPC — it coexists with an active route."""
    db = setup
    await _binding(db, "long", "play_sound", robot_id="r1", sound="ding")
    executor = SpyExecutor()
    manager = ButtonManager(db, FakeWS(), SpyDispatcher(active={"r1": "run-9"}), executor)

    await manager.handle_message({"type": "button_action", "ieee_addr": "0xabc", "action": "long"})

    assert executor.calls == [("r1", "play_sound", {"robot_id": "r1", "sound": "ding"})]
