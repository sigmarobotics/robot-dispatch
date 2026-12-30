"""Settings API for the offline finishing retries + shelf pose reset."""
import os
import sys

import pytest
import pytest_asyncio
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

# Import main first so its _state exists before routers bind to it.
import main  # noqa: E402

from database.connection import connect, disconnect, get_db  # noqa: E402
from database.migrations import run_migrations  # noqa: E402
from routers import settings as SET  # noqa: E402


class FakeDispatcher:
    def __init__(self):
        self.return_retries = None
        self.reset_shelf_before_move = None

    def set_return_retries(self, retries):
        self.return_retries = retries

    def set_reset_shelf_before_move(self, enabled):
        self.reset_shelf_before_move = enabled


@pytest_asyncio.fixture
async def state(tmp_path):
    await connect(str(tmp_path / "test.db"))
    db = get_db()
    await run_migrations(db)
    dispatcher = FakeDispatcher()
    main._state.clear()
    main._state.update({"db": db, "route_dispatcher": dispatcher})
    yield dispatcher
    main._state.clear()
    await disconnect()


@pytest.mark.asyncio
async def test_defaults_when_unset(state):
    assert await SET.get_offline_route_settings() == {
        "return_retries": 2,
        "reset_shelf_before_move": False,
    }


@pytest.mark.asyncio
async def test_update_persists_and_syncs_dispatcher(state):
    body = SET.OfflineRouteConfig(return_retries=4, reset_shelf_before_move=True)
    result = await SET.update_offline_route_settings(body)
    assert result["ok"] is True

    # persisted for the next restart
    assert await SET.get_offline_route_settings() == {
        "return_retries": 4,
        "reset_shelf_before_move": True,
    }
    # and applied to the live dispatcher without one
    assert state.return_retries == 4
    assert state.reset_shelf_before_move is True


@pytest.mark.asyncio
async def test_zero_retries_allowed(state):
    body = SET.OfflineRouteConfig(return_retries=0, reset_shelf_before_move=False)
    await SET.update_offline_route_settings(body)
    assert (await SET.get_offline_route_settings())["return_retries"] == 0
    assert state.return_retries == 0


@pytest.mark.asyncio
async def test_rejects_out_of_range(state):
    for bad in (11, -1):
        with pytest.raises(HTTPException) as exc:
            await SET.update_offline_route_settings(
                SET.OfflineRouteConfig(return_retries=bad, reset_shelf_before_move=False)
            )
        assert exc.value.status_code == 400
    # nothing leaked to the dispatcher
    assert state.return_retries is None


@pytest.mark.asyncio
async def test_corrupt_stored_value_falls_back_to_default(state):
    db = main._state["db"]
    await db.execute(
        "INSERT INTO settings (key, value) VALUES ('offline_return_retries', 'abc')"
    )
    await db.commit()
    assert (await SET.get_offline_route_settings())["return_retries"] == 2
