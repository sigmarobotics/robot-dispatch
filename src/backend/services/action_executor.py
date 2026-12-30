"""One-shot robot actions for button bindings.

Uses KachakaCommands' fire-and-accept contract: each call returns once the
robot ACCEPTS the command and the robot completes it autonomously — a WiFi
drop after acceptance loses only the confirmation, never the motion. That is
why button one-shots may drive the robot from the Pi while route execution
still goes through Playground scripts.
"""

from __future__ import annotations

import asyncio
import hashlib

from kachaka_core.commands import KachakaCommands
from kachaka_core.connection import KachakaConnection
from kachaka_core.queries import KachakaQueries

from services import sound_library
from utils.logger import get_logger

logger = get_logger("action_executor")


def _default_commands(ip: str) -> KachakaCommands:
    return KachakaCommands(KachakaConnection.get(ip, monitor=False))


class ActionExecutor:
    """Execute a binding action on one robot (looked up in the robots table)."""

    def __init__(self, db, sounds_dir="data/sounds", commands_factory=_default_commands):
        self._db = db
        self._sounds_dir = sounds_dir
        self._commands = commands_factory

    async def execute(self, robot_id: str | None, action: str, params: dict) -> dict:
        if not robot_id:
            return {"ok": False, "error": "robot_id is required"}
        async with self._db.execute(
            "SELECT ip FROM robots WHERE id = ?", (robot_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return {"ok": False, "error": f"Robot '{robot_id}' not found"}
        ip = row[0]
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None, self._execute_sync, ip, action, params or {})
        except Exception as exc:
            logger.error(f"{action} on {robot_id} failed: {exc}")
            return {"ok": False, "error": str(exc)}
        logger.info(f"Executed {action} on {robot_id}: ok={result.get('ok')}")
        return result

    def _execute_sync(self, ip: str, action: str, params: dict) -> dict:
        cmds = self._commands(ip)
        handlers = {
            "move_to_location": lambda: cmds.move_to_location(params["location"]),
            "return_home": lambda: cmds.return_home(),
            "move_shelf": lambda: cmds.move_shelf(params["shelf"], params["location"]),
            "return_shelf": lambda: cmds.return_shelf(params.get("shelf", "")),
            "dock_shelf": lambda: cmds.dock_shelf(),
            "undock_shelf": lambda: cmds.undock_shelf(),
            "reset_shelf": lambda: cmds.reset_shelf_pose(params["shelf"]),
            "start_shortcut": lambda: cmds.start_shortcut(params["shortcut_id"]),
            "play_sound": lambda: self._play_sound(cmds, params.get("sound", "")),
        }
        handler = handlers.get(action)
        if not handler:
            return {"ok": False, "error": f"Unknown action: {action}"}
        try:
            return handler()
        except KeyError as exc:
            return {"ok": False, "error": f"missing param {exc} for {action}"}

    def _play_sound(self, cmds: KachakaCommands, name: str) -> dict:
        """Play a library WAV — same content-hash idempotency as route sounds."""
        path = sound_library.wav_path(self._sounds_dir, name)
        if not path:
            return {"ok": False, "error": f"sound '{name}' not in library"}
        with open(path, "rb") as f:
            data = f.read()
        robot_name = f"{name}-{hashlib.sha1(data).hexdigest()[:8]}"
        listing = KachakaQueries(cmds.conn).list_sounds()
        sid = next(
            (s["id"] for s in listing.get("sounds", []) if s["name"] == robot_name),
            None,
        )
        if not sid:
            added = cmds.add_sound(robot_name, data=data)
            if not added.get("ok"):
                return added
            sid = added.get("sound_id")
        return cmds.play_sound(sid)
