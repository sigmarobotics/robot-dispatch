"""派工當下的語音解析：語音庫查名（不做 TTS）、系統語音來自 settings、缺檔略過。

折疊在 `executor_config.resolve_sounds`（單元驗收在
test_executor_config.py），這裡驗的是**派工這條路**：解析出來的表確實進了送上機器人的
config.json，且同一份 WAV 交給 deployer 推檔。機器人端的 AddSound 名稱由執行器自己算
內容雜湊（`stem-sha1[:8]`），Pi 端不再算。
"""

import json
import os
import struct
import sys
import wave

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

import database.connection as db_conn  # noqa: E402
from helpers import queue_harness  # noqa: E402
from services import deployer  # noqa: E402


def _write_wav(path, n_frames=240):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack(f"<{n_frames}h", *([0] * n_frames)))


@pytest_asyncio.fixture
async def setup(monkeypatch, tmp_path):
    sounds_dir = tmp_path / "sounds"
    sounds_dir.mkdir()
    queue, robot, sink = await queue_harness.setup(
        monkeypatch, tmp_path, robots=(("r1", "1.2.3.4"),), sounds_dir=sounds_dir)
    yield queue, robot, sounds_dir
    await queue.stop_watcher()
    await db_conn.disconnect()


async def _set_system_sounds(**kwargs):
    db = db_conn.get_db()
    await db.execute(
        "INSERT INTO settings (key, value) VALUES ('system_sounds', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(kwargs),))
    await db.commit()


def _sounds(robot):
    return robot.deployed[-1][1]["sounds"]


@pytest.mark.asyncio
async def test_stop_sound_reaches_the_executor_config(setup):
    q, robot, sounds_dir = setup
    _write_wav(sounds_dir / "arrival_a.wav")

    result = await q.dispatch(
        stops=[{"name": "L01", "sound": "arrival_a"}, {"name": "L02"}],
        route_type="location", total_laps=1)

    assert result["ok"] is True
    # 站 0 有綁定、站 1 沒有（也沒有系統 arrival 可折疊）
    assert set(_sounds(robot)) == {"0"}
    assert _sounds(robot)["0"]["base"] == "arrival_a"


@pytest.mark.asyncio
async def test_system_sounds_from_settings(setup):
    q, robot, sounds_dir = setup
    for name in ("go", "late", "done"):
        _write_wav(sounds_dir / f"{name}.wav")
    await _set_system_sounds(departure="go", timeout="late", completed="done")

    result = await q.dispatch(stops=[{"name": "L01"}], route_type="location",
                              total_laps=1)

    assert result["ok"] is True
    assert set(_sounds(robot)) == {"departure", "timeout", "completed"}


@pytest.mark.asyncio
async def test_missing_wav_skipped_dispatch_ok(setup):
    q, robot, _ = setup
    await _set_system_sounds(timeout="ghost")

    result = await q.dispatch(stops=[{"name": "L01", "sound": "also_ghost"}],
                              route_type="location", total_laps=1)

    assert result["ok"] is True
    assert _sounds(robot) == {}


@pytest.mark.asyncio
async def test_traversal_name_skipped(setup):
    q, robot, _ = setup
    # stops JSON is re-read from the DB, bypassing Pydantic — dispatch must
    # reject invalid names itself.
    result = await q.dispatch(stops=[{"name": "L01", "sound": "../../etc/passwd"}],
                              route_type="location", total_laps=1)

    assert result["ok"] is True
    assert _sounds(robot) == {}


@pytest.mark.asyncio
async def test_shared_sound_one_stem_two_keys(setup):
    q, robot, sounds_dir = setup
    _write_wav(sounds_dir / "ding.wav")
    await _set_system_sounds(timeout="ding", completed="ding")

    result = await q.dispatch(stops=[{"name": "L01", "sound": "ding"}],
                              route_type="location", total_laps=1)

    assert result["ok"] is True
    sounds = _sounds(robot)
    assert set(sounds) == {"0", "timeout", "completed"}
    assert len({v["base"] for v in sounds.values()}) == 1   # 同一份 WAV 推一次


@pytest.mark.asyncio
async def test_no_sounds_no_map(setup):
    q, robot, _ = setup
    result = await q.dispatch(stops=[{"name": "L01"}], route_type="location",
                              total_laps=1)
    assert result["ok"] is True
    assert _sounds(robot) == {}


@pytest.mark.asyncio
async def test_system_arrival_fills_unbound_stops(setup):
    """Stops without their own sound fall back to the system arrival default."""
    q, robot, sounds_dir = setup
    _write_wav(sounds_dir / "generic.wav")
    _write_wav(sounds_dir / "special.wav", n_frames=480)
    await _set_system_sounds(arrival="generic")

    result = await q.dispatch(
        stops=[{"name": "L01"}, {"name": "L02", "sound": "special"}],
        route_type="location", total_laps=1)

    assert result["ok"] is True
    sounds = _sounds(robot)
    assert sounds["0"]["base"] == "generic"     # fallback
    assert sounds["1"]["base"] == "special"     # per-stop override wins
    assert "arrival" not in sounds              # not a playable key itself


@pytest.mark.asyncio
async def test_sounds_map_carries_seconds(setup):
    q, robot, sounds_dir = setup
    _write_wav(sounds_dir / "ding.wav", n_frames=24000)   # 1.0 s

    await q.dispatch(stops=[{"name": "L01", "sound": "ding"}],
                     route_type="location", total_laps=1)

    assert _sounds(robot)["0"]["seconds"] == 1.0


@pytest.mark.asyncio
async def test_deployer_gets_the_same_sound_map(setup, monkeypatch):
    """deployer 據此把 WAV 推到機器人——config 與推檔清單必須是同一份。"""
    q, robot, sounds_dir = setup
    _write_wav(sounds_dir / "ding.wav")
    pushed = {}

    def _spy(ref, executor, config, sounds=None):
        pushed["sounds"] = sounds
        return robot.deploy(ref, executor, config, sounds)

    monkeypatch.setattr(deployer, "deploy", _spy)

    await q.dispatch(stops=[{"name": "L01", "sound": "ding"}],
                     route_type="location", total_laps=1)

    assert pushed["sounds"] == _sounds(robot)
