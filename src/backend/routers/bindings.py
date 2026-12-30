import json
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from main import _state
from services.app_snapshot import app_snapshot
from services.sound_library import SOUND_NAME_RE

router = APIRouter()
TRIGGERS = ["single", "double", "long"]

# Per-action parameter rules — the full set.
# "required": params keys that must be non-empty; "robot": params.robot_id
# must name the robot to command (dispatch/cancel resolve robots themselves).
ACTION_RULES = {
    "dispatch_route": {"required": ["template_id"], "robot": False},
    "cancel_active": {"required": [], "robot": False},
    "return_home": {"required": [], "robot": True},
    "move_to_location": {"required": ["location"], "robot": True},
    "move_shelf": {"required": ["shelf", "location"], "robot": True},
    "return_shelf": {"required": [], "robot": True},
    "dock_shelf": {"required": [], "robot": True},
    "undock_shelf": {"required": [], "robot": True},
    "reset_shelf": {"required": ["shelf"], "robot": True},
    "start_shortcut": {"required": ["shortcut_id"], "robot": True},
    "play_sound": {"required": ["sound"], "robot": True},
}


class BindingAction(BaseModel):
    action: str
    params: dict = {}
    enabled: bool = True


class BindingsUpdate(BaseModel):
    single: BindingAction | None = None
    double: BindingAction | None = None
    long: BindingAction | None = None


def _validate(binding: BindingAction) -> None:
    rules = ACTION_RULES.get(binding.action)
    if not rules:
        raise HTTPException(400, f"action must be one of {sorted(ACTION_RULES)}")
    for key in rules["required"]:
        if not binding.params.get(key):
            raise HTTPException(400, f"{binding.action} binding requires params.{key}")
    if rules["robot"] and not binding.params.get("robot_id"):
        raise HTTPException(400, f"{binding.action} binding requires params.robot_id")
    sound = binding.params.get("sound")
    if sound and not SOUND_NAME_RE.match(sound):
        raise HTTPException(400, "invalid sound name")


@router.get("/bindings/{button_id}")
async def get_bindings(button_id: int):
    db = _state["db"]
    result = {"button_id": button_id, "bindings": {t: None for t in TRIGGERS}}
    async with db.execute(
        "SELECT trigger, action, params, enabled FROM bindings WHERE button_id = ?",
        (button_id,),
    ) as cursor:
        async for row in cursor:
            trigger, action, params_json, enabled = row
            try:
                params = json.loads(params_json or "{}")
            except json.JSONDecodeError:
                params = {}
            result["bindings"][trigger] = {
                "action": action,
                "params": params,
                "enabled": bool(enabled),
            }
    return result


@router.put("/bindings/{button_id}")
async def update_bindings(button_id: int, body: BindingsUpdate):
    db = _state["db"]
    for trigger in TRIGGERS:
        binding = getattr(body, trigger)
        if binding is not None:
            _validate(binding)

    now = datetime.now(timezone.utc).isoformat()
    await db.execute("DELETE FROM bindings WHERE button_id = ?", (button_id,))
    for trigger in TRIGGERS:
        binding = getattr(body, trigger)
        if binding:
            await db.execute(
                "INSERT INTO bindings (button_id, trigger, action, params, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (button_id, trigger, binding.action, json.dumps(binding.params),
                 1 if binding.enabled else 0, now),
            )
    await db.commit()
    app_snapshot.notify_changed()
    return {"ok": True}
