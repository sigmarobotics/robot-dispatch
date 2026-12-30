import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import pytest_asyncio  # noqa: E402

from database.connection import connect, disconnect, get_db  # noqa: E402
from database.migrations import run_migrations  # noqa: E402


@pytest_asyncio.fixture
async def db(tmp_path):
    db_path = str(tmp_path / "test.db")
    await connect(db_path)
    db = get_db()
    await run_migrations(db)
    yield db
    await disconnect()
