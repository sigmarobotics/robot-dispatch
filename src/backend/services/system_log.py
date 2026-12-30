"""Persist system-level events to action_logs.

Anything important enough for a Telegram ping must also be queryable in the
UI's 動作記錄 (2026-07-11 user feedback: zombie interruption reached Telegram
but left no trace in the system log). Rows carry button_id NULL and
trigger='system' so the existing logs table/UI renders them as-is.
"""

from __future__ import annotations

from datetime import datetime, timezone


async def log_system_event(
    db,
    action: str,
    detail: str,
    robot_id: str | None = None,
    template_id: str | None = None,
    ok: bool = False,
) -> None:
    await db.execute(
        "INSERT INTO action_logs (button_id, trigger, action, template_id, robot_id, "
        "result_ok, result_detail, executed_at) VALUES (NULL, 'system', ?, ?, ?, ?, ?, ?)",
        (action, template_id, robot_id, 1 if ok else 0, detail,
         datetime.now(timezone.utc).isoformat()),
    )
    await db.commit()
