from __future__ import annotations

import asyncio

from kachaka_core.connection import KachakaConnection
from kachaka_core.queries import KachakaQueries

from utils.logger import get_logger

logger = get_logger("robot_registry")


class RobotRegistry:
    """On-demand toolkit queries for robots by IP.

    No background threads: connections are created lazily with ``monitor=False``
    and every synchronous gRPC call runs in a thread executor so it never blocks
    the event loop. All methods return ``{ok: False, error: str}`` on failure
    instead of raising, so routers can pass results straight through.
    """

    async def _run(self, fn, *args):
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, fn, *args)

    def _ping(self, ip: str) -> dict:
        conn = KachakaConnection.get(ip, monitor=False)
        return conn.ping()

    def _locations(self, ip: str) -> dict:
        conn = KachakaConnection.get(ip, monitor=False)
        return KachakaQueries(conn).list_locations()

    def _shelves(self, ip: str) -> dict:
        conn = KachakaConnection.get(ip, monitor=False)
        return KachakaQueries(conn).list_shelves()

    def _shortcuts(self, ip: str) -> dict:
        conn = KachakaConnection.get(ip, monitor=False)
        return KachakaQueries(conn).list_shortcuts()

    async def ping(self, ip: str) -> dict:
        """Return {ok, serial, pose} or {ok: False, error}."""
        try:
            return await self._run(self._ping, ip)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def list_locations(self, ip: str) -> dict:
        """Return {ok, locations:[{id, name, type}]} or {ok: False, error}."""
        try:
            result = await self._run(self._locations, ip)
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error", "query failed")}
            locations = [
                {"id": loc["id"], "name": loc["name"], "type": loc["type"]}
                for loc in result.get("locations", [])
            ]
            return {"ok": True, "locations": locations}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def list_shelves(self, ip: str) -> dict:
        """Return {ok, shelves:[{id, name}]} or {ok: False, error}."""
        try:
            result = await self._run(self._shelves, ip)
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error", "query failed")}
            shelves = [
                {"id": s["id"], "name": s["name"]}
                for s in result.get("shelves", [])
            ]
            return {"ok": True, "shelves": shelves}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def list_shortcuts(self, ip: str) -> dict:
        """Return {ok, shortcuts:[{id, name}]} or {ok: False, error}."""
        try:
            result = await self._run(self._shortcuts, ip)
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error", "query failed")}
            shortcuts = result.get("shortcuts", {})
            if isinstance(shortcuts, dict):  # toolkit returns id -> name
                shortcuts = [{"id": k, "name": v} for k, v in shortcuts.items()]
            return {"ok": True, "shortcuts": shortcuts}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def forget(self, ip: str) -> None:
        """Drop the pooled connection for ip (on robot delete or IP change)."""
        try:
            await self._run(KachakaConnection.remove, ip)
        except Exception as exc:
            logger.warning(f"forget({ip}) failed: {exc}")
