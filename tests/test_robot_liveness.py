import asyncio
import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from database.connection import connect, disconnect, get_db
from database.migrations import run_migrations
from services.robot_liveness import LivenessProbe


@pytest_asyncio.fixture
async def db(tmp_path):
    await connect(str(tmp_path / "test.db"))
    conn = get_db()
    await run_migrations(conn)
    yield conn
    await disconnect()


async def _add_robot(db, robot_id, ip):
    await db.execute(
        "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES (?, ?, ?, 1, datetime('now'))",
        (robot_id, robot_id, ip),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_unknown_before_first_probe(db):
    await _add_robot(db, "r1", "127.0.0.1")
    probe = LivenessProbe(db, port=1)
    assert probe.is_online("r1") is None


@pytest.mark.asyncio
async def test_probe_reachable_port(db):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    await _add_robot(db, "r1", "127.0.0.1")
    probe = LivenessProbe(db, port=port)

    await probe.probe_all()
    assert probe.is_online("r1") is True

    server.close()
    await server.wait_closed()
    await probe.probe_all()
    assert probe.is_online("r1") is False


@pytest.mark.asyncio
async def test_deleted_robot_dropped_from_cache(db):
    await _add_robot(db, "r1", "127.0.0.1")
    probe = LivenessProbe(db, port=1)  # port 1 → refused → offline
    await probe.probe_all()
    assert probe.is_online("r1") is False

    await db.execute("DELETE FROM robots WHERE id = 'r1'")
    await db.commit()
    await probe.probe_all()
    assert probe.is_online("r1") is None
