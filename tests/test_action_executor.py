import struct
import wave

import pytest
import pytest_asyncio

from database.connection import connect, disconnect, get_db
from database.migrations import run_migrations
from services.action_executor import ActionExecutor


class FakeCommands:
    """Records calls; mimics KachakaCommands' fire-and-accept dict results."""

    def __init__(self):
        self.calls = []
        self.conn = self  # KachakaQueries(cmds.conn) in _play_sound
        self.robot_sounds = []  # [{"id", "name"}]
        self.client = self

    def _ok(self, action, **extra):
        return {"ok": True, "action": action, **extra}

    def move_to_location(self, location):
        self.calls.append(("move_to_location", location))
        return self._ok("move_to_location")

    def return_home(self):
        self.calls.append(("return_home",))
        return self._ok("return_home")

    def move_shelf(self, shelf, location):
        self.calls.append(("move_shelf", shelf, location))
        return self._ok("move_shelf")

    def return_shelf(self, shelf=""):
        self.calls.append(("return_shelf", shelf))
        return self._ok("return_shelf")

    def dock_shelf(self):
        self.calls.append(("dock_shelf",))
        return self._ok("dock_shelf")

    def undock_shelf(self):
        self.calls.append(("undock_shelf",))
        return self._ok("undock_shelf")

    def reset_shelf_pose(self, shelf):
        self.calls.append(("reset_shelf_pose", shelf))
        return self._ok("reset_shelf_pose")

    def start_shortcut(self, shortcut_id):
        self.calls.append(("start_shortcut", shortcut_id))
        return self._ok("start_shortcut")

    def add_sound(self, name, *, path="", data=b""):
        self.calls.append(("add_sound", name))
        sid = f"sid-{len(self.robot_sounds) + 1}"
        self.robot_sounds.append({"id": sid, "name": name})
        return self._ok("add_sound", sound_id=sid)

    def play_sound(self, sound_id, *, loop=False):
        self.calls.append(("play_sound", sound_id))
        return self._ok("play_sound")


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    await connect(str(tmp_path / "test.db"))
    db = get_db()
    await run_migrations(db)
    await db.execute(
        "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES ('r1', 'K1', '1.2.3.4', 1, datetime('now'))"
    )
    await db.commit()
    fake = FakeCommands()

    # KachakaQueries(cmds.conn).list_sounds() → read the fake's robot store
    class FakeQueries:
        def __init__(self, conn):
            self._conn = conn

        def list_sounds(self):
            return {"ok": True, "sounds": list(self._conn.robot_sounds)}

    import services.action_executor as AE
    monkeypatch.setattr(AE, "KachakaQueries", FakeQueries)

    sounds_dir = tmp_path / "sounds"
    sounds_dir.mkdir()
    executor = ActionExecutor(db, sounds_dir=str(sounds_dir),
                              commands_factory=lambda ip: fake)
    yield executor, fake, sounds_dir
    await disconnect()


def _write_wav(path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack("<240h", *([0] * 240)))


@pytest.mark.asyncio
@pytest.mark.parametrize("action,params,expected_call", [
    ("return_home", {}, ("return_home",)),
    ("move_to_location", {"location": "藥局"}, ("move_to_location", "藥局")),
    ("move_shelf", {"shelf": "S01", "location": "藥局"}, ("move_shelf", "S01", "藥局")),
    ("return_shelf", {"shelf": "S01"}, ("return_shelf", "S01")),
    ("return_shelf", {}, ("return_shelf", "")),
    ("dock_shelf", {}, ("dock_shelf",)),
    ("undock_shelf", {}, ("undock_shelf",)),
    ("reset_shelf", {"shelf": "S01"}, ("reset_shelf_pose", "S01")),
    ("start_shortcut", {"shortcut_id": "sc-1"}, ("start_shortcut", "sc-1")),
])
async def test_actions_route_to_commands(setup, action, params, expected_call):
    executor, fake, _ = setup
    result = await executor.execute("r1", action, params)
    assert result["ok"] is True
    assert fake.calls == [expected_call]


@pytest.mark.asyncio
async def test_unknown_robot(setup):
    executor, fake, _ = setup
    result = await executor.execute("ghost", "return_home", {})
    assert result["ok"] is False and "not found" in result["error"]
    assert fake.calls == []


@pytest.mark.asyncio
async def test_missing_robot_id(setup):
    executor, _, _ = setup
    result = await executor.execute(None, "return_home", {})
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_unknown_action(setup):
    executor, _, _ = setup
    result = await executor.execute("r1", "self_destruct", {})
    assert result["ok"] is False and "Unknown action" in result["error"]


@pytest.mark.asyncio
async def test_missing_param_reported(setup):
    executor, _, _ = setup
    result = await executor.execute("r1", "move_to_location", {})
    assert result["ok"] is False and "missing param" in result["error"]


@pytest.mark.asyncio
async def test_play_sound_uploads_once_then_reuses(setup):
    executor, fake, sounds_dir = setup
    _write_wav(sounds_dir / "ding.wav")

    r1 = await executor.execute("r1", "play_sound", {"sound": "ding"})
    assert r1["ok"] is True
    # first play: add_sound then play_sound
    assert [c[0] for c in fake.calls] == ["add_sound", "play_sound"]
    assert fake.calls[0][1].startswith("ding-")  # content-hash robot name

    fake.calls.clear()
    r2 = await executor.execute("r1", "play_sound", {"sound": "ding"})
    assert r2["ok"] is True
    # second play: found on robot, no re-upload
    assert [c[0] for c in fake.calls] == ["play_sound"]


@pytest.mark.asyncio
async def test_play_sound_missing_library_file(setup):
    executor, fake, _ = setup
    result = await executor.execute("r1", "play_sound", {"sound": "ghost"})
    assert result["ok"] is False and "not in library" in result["error"]
    assert fake.calls == []
