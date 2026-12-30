import os
import struct
import sys
import wave

import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.responses import FileResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

# Import main first so its _state exists before routers bind to it.
import main  # noqa: E402

from database.connection import connect, disconnect, get_db  # noqa: E402
from database.migrations import run_migrations  # noqa: E402
from routers import sounds as S  # noqa: E402
from routers import settings as SET  # noqa: E402


def _write_wav(path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack("<240h", *([0] * 240)))


@pytest_asyncio.fixture
async def state(tmp_path):
    await connect(str(tmp_path / "test.db"))
    db = get_db()
    await run_migrations(db)
    sounds_dir = tmp_path / "sounds"
    sounds_dir.mkdir()
    main._state.clear()
    main._state.update({"db": db, "sounds_dir": str(sounds_dir)})
    yield {"db": db, "sounds_dir": sounds_dir}
    main._state.clear()
    await disconnect()


@pytest.mark.asyncio
async def test_list_sounds(state):
    _write_wav(state["sounds_dir"] / "arrival_a.wav")
    result = await S.list_sounds()
    assert [e["name"] for e in result] == ["arrival_a"]


@pytest.mark.asyncio
async def test_audio_serves_wav(state):
    _write_wav(state["sounds_dir"] / "arrival_a.wav")
    resp = await S.sound_audio("arrival_a")
    assert isinstance(resp, FileResponse)
    assert resp.media_type == "audio/wav"


@pytest.mark.asyncio
async def test_audio_unknown_404(state):
    with pytest.raises(HTTPException) as exc:
        await S.sound_audio("ghost")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_audio_bad_name_400(state):
    with pytest.raises(HTTPException) as exc:
        await S.sound_audio("..%2Fetc")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_system_sounds_default_null(state):
    assert await SET.get_system_sounds() == {
        "arrival": None, "departure": None, "timeout": None, "completed": None,
    }


@pytest.mark.asyncio
async def test_system_sounds_roundtrip(state):
    res = await SET.update_system_sounds(SET.SystemSoundsConfig(
        departure="go", timeout=None, completed="  done "))
    assert res["ok"] is True
    assert await SET.get_system_sounds() == {
        "arrival": None, "departure": "go", "timeout": None, "completed": "done",
    }


@pytest.mark.asyncio
async def test_system_sounds_rejects_invalid_name(state):
    with pytest.raises(HTTPException) as exc:
        await SET.update_system_sounds(SET.SystemSoundsConfig(timeout="../x"))
    assert exc.value.status_code == 400
