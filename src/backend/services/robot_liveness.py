"""Robot reachability probe for the status strip and dispatch pre-check.

Pure TCP connect to the robot's gRPC port every INTERVAL_SEC — no SDK, no
gRPC keepalive noise, no monitor threads. "online"
answers exactly one question: could the Pi reach this robot just now? A robot
running a route in a WiFi dead zone is expected to be unreachable — the UI
shows 執行中 regardless (active run outranks liveness).
"""

from __future__ import annotations

import asyncio

from utils.logger import get_logger

logger = get_logger("robot_liveness")


class LivenessProbe:
    INTERVAL_SEC = 30.0
    TIMEOUT_SEC = 2.0
    PORT = 26400

    def __init__(self, db, port: int | None = None):
        self._db = db
        self._port = port or self.PORT
        self._online: dict[str, bool] = {}
        self._task: asyncio.Task | None = None

    def is_online(self, robot_id: str) -> bool | None:
        """True/False once probed; None before the first probe finishes."""
        return self._online.get(robot_id)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info(f"Liveness probe started (every {self.INTERVAL_SEC}s, tcp:{self._port})")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.probe_all()
            except Exception as exc:
                logger.warning(f"liveness probe failed: {exc}")
            await asyncio.sleep(self.INTERVAL_SEC)

    async def probe_all(self) -> None:
        async with self._db.execute("SELECT id, ip FROM robots") as cursor:
            rows = await cursor.fetchall()
        results = await asyncio.gather(
            *(self._probe(ip) for _, ip in rows), return_exceptions=False)
        for (robot_id, _), online in zip(rows, results):
            if self._online.get(robot_id) is not online:
                logger.info(f"Robot {robot_id} liveness -> {'online' if online else 'offline'}")
            self._online[robot_id] = online
        # drop deleted robots from the cache
        current = {r[0] for r in rows}
        for rid in list(self._online):
            if rid not in current:
                del self._online[rid]

    async def _probe(self, ip: str) -> bool:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, self._port), timeout=self.TIMEOUT_SEC)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False
