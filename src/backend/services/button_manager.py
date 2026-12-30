import json
import time
from datetime import datetime, timezone

import aiosqlite

from services.ws_manager import WSManager
from services.z2m_snapshot import snapshot_service
from utils.logger import get_logger

logger = get_logger("button_manager")


class ButtonManager:
    """Zigbee button events → dispatch/cancel routes or one-shot robot actions."""

    # The SNZB-01 can re-send an action, and operators re-press when nothing
    # visibly happens during the ~5s offline deploy — either way the duplicate
    # would double-dispatch (observed 2026-07-11: two singles 3s apart queued
    # a second run that looked like an endless loop).
    PRESS_COOLDOWN_SEC = 5.0

    def __init__(
        self,
        db: aiosqlite.Connection,
        ws_manager: WSManager,
        task_queue,
        action_executor=None,
    ):
        self._db = db
        self._ws = ws_manager
        self._dispatcher = task_queue
        self._executor = action_executor
        self._recent_presses: dict[tuple[str, str], float] = {}

    async def handle_message(self, msg: dict) -> None:
        msg_type = msg.get("type")
        if msg_type == "device_joined":
            await self._on_device_joined(msg)
        elif msg_type == "device_announce":
            await self._on_device_announce(msg)
        elif msg_type == "button_action":
            await self._on_button_action(msg)
        elif msg_type == "bridge_devices":
            # 裝置清單變動 → 存一代 z2m 快照（斷電清零時靠它救回配對）。
            snapshot_service.notify_bridge_devices()

    async def _on_device_joined(self, msg: dict) -> None:
        ieee = msg["ieee_addr"]
        async with self._db.execute(
            "SELECT id FROM buttons WHERE ieee_addr = ?", (ieee,)
        ) as cursor:
            if await cursor.fetchone():
                logger.info(f"Device {ieee} already paired, skipping")
                return

        now = datetime.now(timezone.utc).isoformat()
        await self._db.execute(
            "INSERT INTO buttons (ieee_addr, name, paired_at) VALUES (?, ?, ?)",
            (ieee, ieee, now),
        )
        await self._db.commit()
        logger.info(f"New device paired: {ieee}")

        async with self._db.execute(
            "SELECT id, ieee_addr, name, paired_at FROM buttons WHERE ieee_addr = ?",
            (ieee,),
        ) as cursor:
            row = await cursor.fetchone()

        await self._ws.broadcast("device_paired", {
            "id": row[0],
            "ieee_addr": row[1],
            "name": row[2],
            "paired_at": row[3],
        })

    async def _on_device_announce(self, msg: dict) -> None:
        ieee = msg["ieee_addr"]
        now = datetime.now(timezone.utc).isoformat()
        await self._db.execute(
            "UPDATE buttons SET last_seen = ? WHERE ieee_addr = ?", (now, ieee)
        )
        await self._db.commit()

    async def _on_button_action(self, msg: dict) -> None:
        ieee = msg["ieee_addr"]
        trigger = msg["action"]
        now = datetime.now(timezone.utc).isoformat()

        # Update battery + last_seen
        if msg.get("battery") is not None:
            await self._db.execute(
                "UPDATE buttons SET battery = ?, last_seen = ? WHERE ieee_addr = ?",
                (msg["battery"], now, ieee),
            )
        else:
            await self._db.execute(
                "UPDATE buttons SET last_seen = ? WHERE ieee_addr = ?", (now, ieee),
            )
        await self._db.commit()

        # Broadcast button activity so frontend refreshes last_seen
        await self._ws.broadcast("button:activity", {
            "ieee_addr": ieee,
            "trigger": trigger,
            "battery": msg.get("battery"),
            "last_seen": now,
        })

        async with self._db.execute(
            "SELECT id FROM buttons WHERE ieee_addr = ?", (ieee,)
        ) as cursor:
            button_row = await cursor.fetchone()
        if not button_row:
            logger.warning(f"Unknown button: {ieee}")
            return

        button_id = button_row[0]

        now_mono = time.monotonic()
        last = self._recent_presses.get((ieee, trigger))
        self._recent_presses[(ieee, trigger)] = now_mono
        if last is not None and now_mono - last < self.PRESS_COOLDOWN_SEC:
            logger.info(
                f"Debounced {trigger} on {ieee} ({now_mono - last:.1f}s since last press)")
            return

        async with self._db.execute(
            "SELECT action, params FROM bindings "
            "WHERE button_id = ? AND trigger = ? AND enabled = 1",
            (button_id, trigger),
        ) as cursor:
            binding = await cursor.fetchone()

        if not binding:
            logger.info(f"No binding for button {ieee} trigger={trigger}")
            return

        action, params_json = binding
        try:
            params = json.loads(params_json or "{}")
        except json.JSONDecodeError:
            params = {}
        logger.info(f"Button {ieee} trigger={trigger} -> {action}")

        if action == "dispatch_route":
            result = await self._dispatcher.dispatch(template_id=params.get("template_id"))
        elif action == "cancel_active":
            # 委派給佇列：帳本沒 active 時它仍會對機器人送一次停止訊號（前一次開機
            # 殘留的腳本要真的被停下），這裡自己判斷 active 只會回一句「沒有任務」。
            result = await self._dispatcher.cancel_active(params.get("robot_id"))
        elif self._executor:
            robot_id = params.get("robot_id")
            active = self._dispatcher.get_status().get("active", {})
            # A movement one-shot would cancel the route's in-flight command
            # (cancel_all) and hijack the robot; PlaySound is a plain RPC and
            # coexists with movement.
            if action != "play_sound" and robot_id and robot_id in active:
                result = {"ok": False, "error": f"robot {robot_id} busy with active route {active[robot_id]}"}
            else:
                result = await self._executor.execute(robot_id, action, params)
        else:
            logger.warning(f"No executor for binding action: {action}")
            return

        await self._log_action(button_id, trigger, action, params, result)

    async def _log_action(self, button_id, trigger, action, params, result) -> None:
        now = datetime.now(timezone.utc).isoformat()
        template_id = params.get("template_id")
        robot_id = params.get("robot_id")
        await self._db.execute(
            "INSERT INTO action_logs (button_id, trigger, action, template_id, robot_id, "
            "result_ok, result_detail, executed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (button_id, trigger, action, template_id, robot_id,
             1 if result.get("ok") else 0, json.dumps(result), now),
        )
        await self._db.commit()
        await self._ws.broadcast("action_executed", {
            "button_id": button_id,
            "trigger": trigger,
            "action": action,
            "params": params,
            "result": result,
        })
