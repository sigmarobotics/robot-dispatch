"""Sound library endpoints — list deployed WAVs and serve them for 試撥."""

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from main import _state
from services import sound_library

router = APIRouter()


def _sounds_dir() -> str:
    return _state.get("sounds_dir", "data/sounds")


@router.get("/sounds")
async def list_sounds():
    return sound_library.list_sounds(_sounds_dir())


@router.get("/sounds/{name}/audio")
async def sound_audio(name: str):
    if not sound_library.SOUND_NAME_RE.match(name):
        raise HTTPException(400, "invalid sound name")
    path = sound_library.wav_path(_sounds_dir(), name)
    if not path:
        raise HTTPException(404, f"sound '{name}' not found")
    return FileResponse(path, media_type="audio/wav")
