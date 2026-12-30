import json
import os

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from main import _state
from services.app_snapshot import app_snapshot
from services.sound_library import SOUND_NAME_RE
from utils.logger import get_logger

logger = get_logger("routers.settings")
router = APIRouter()

DEFAULT_GRPC_ADDRESS = "100.94.1.1:26400"


async def _get_setting(key: str, default: str = "") -> str:
    db = _state["db"]
    async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else default


async def _set_setting(key: str, value: str) -> None:
    db = _state["db"]
    await db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    await db.commit()
    app_snapshot.notify_changed()


@router.get("/system/info")
async def system_info(request: Request):
    wifi_url = os.environ.get("WIFI_AGENT_URL", "http://host.docker.internal:8001")
    wifi_ip = ""
    eth_ip = ""
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            resp = await client.get(f"{wifi_url}/status")
            data = resp.json()
            wifi_ip = data.get("ip", "")
            eth_ip = data.get("eth_ip", "")
    except Exception:
        pass
    # Primary IP: prefer wifi, fallback to eth, then request header
    ip = wifi_ip or eth_ip or request.headers.get("host", "unknown").split(":")[0]
    return {"host": ip, "url": f"http://{ip}:8530", "wifi_ip": wifi_ip, "eth_ip": eth_ip}


@router.get("/settings/notify")
async def get_notify_settings():
    result = {"bot_token": "", "chat_id": "", "enabled": False}
    raw = await _get_setting("telegram_config")
    if raw:
        try:
            config = json.loads(raw)
            result["bot_token"] = config.get("bot_token", "")
            result["chat_id"] = config.get("chat_id", "")
            result["enabled"] = bool(result["bot_token"] and result["chat_id"])
        except json.JSONDecodeError:
            pass
    return result


class NotifyConfig(BaseModel):
    bot_token: str
    chat_id: str


@router.put("/settings/notify")
async def update_notify_settings(body: NotifyConfig, request: Request):
    config = json.dumps({"bot_token": body.bot_token.strip(), "chat_id": body.chat_id.strip()})
    await _set_setting("telegram_config", config)

    notifier = _state.get("notifier")
    if notifier:
        notifier.configure(body.bot_token, body.chat_id)
        notifier.host_url = f"http://{request.headers.get('host', 'unknown')}"

    return {"ok": True, "enabled": bool(body.bot_token.strip() and body.chat_id.strip())}


@router.post("/settings/notify/test")
async def test_notify(request: Request):
    notifier = _state.get("notifier")
    if not notifier or not notifier.enabled:
        return {"ok": False, "error": "Telegram not configured"}
    host = request.headers.get("host", "unknown")
    success = await notifier.send(f"🔔 Sigma 離線路線通知測試成功！\n📍 http://{host}")
    return {"ok": success}


@router.get("/settings/pi-url")
async def get_pi_url():
    return {"url": await _get_setting("pi_url")}


class PiUrlConfig(BaseModel):
    url: str


@router.put("/settings/pi-url")
async def update_pi_url(body: PiUrlConfig):
    url = body.url.strip().rstrip("/")
    if url and not url.startswith("http"):
        url = f"http://{url}"
    await _set_setting("pi_url", url)
    dispatcher = _state.get("route_dispatcher")
    if dispatcher:
        dispatcher.set_pi_url(url)
    return {"ok": True, "url": url}


@router.get("/settings/offline-route")
async def get_offline_route_settings():
    raw = await _get_setting("offline_return_retries", "2")
    return {
        "return_retries": int(raw) if raw.isdigit() else 2,
        "reset_shelf_before_move":
            (await _get_setting("offline_reset_shelf_before_move", "false")) == "true",
    }


class OfflineRouteConfig(BaseModel):
    return_retries: int
    reset_shelf_before_move: bool


@router.put("/settings/offline-route")
async def update_offline_route_settings(body: OfflineRouteConfig):
    # Capped: each retry blocks the robot for a full command timeout, so an
    # unbounded value would strand it instead of surfacing the failure.
    if not 0 <= body.return_retries <= 10:
        raise HTTPException(400, "return_retries must be between 0 and 10")
    await _set_setting("offline_return_retries", str(body.return_retries))
    await _set_setting(
        "offline_reset_shelf_before_move",
        "true" if body.reset_shelf_before_move else "false",
    )
    dispatcher = _state.get("route_dispatcher")
    if dispatcher:
        dispatcher.set_return_retries(body.return_retries)
        dispatcher.set_reset_shelf_before_move(body.reset_shelf_before_move)
    return {
        "ok": True,
        "return_retries": body.return_retries,
        "reset_shelf_before_move": body.reset_shelf_before_move,
    }


@router.get("/settings/ingest")
async def get_ingest_settings():
    """機器回報 token 的狀態。token 本身不外露，只給尾四碼供現場核對。"""
    token = await _get_setting("ingest_token")
    return {
        "required": (await _get_setting("ingest_token_required", "false")) == "true",
        "token_tail": f"…{token[-4:]}" if token else "",
    }


class IngestConfig(BaseModel):
    required: bool


@router.put("/settings/ingest")
async def update_ingest_settings(body: IngestConfig):
    # token 不從 API 改：換掉會讓在途腳本的回報全被擋（只在首次啟動時生成）。
    await _set_setting("ingest_token_required", "true" if body.required else "false")
    return {"ok": True, "required": body.required}


SYSTEM_SOUND_KEYS = ("arrival", "departure", "timeout", "completed")


@router.get("/settings/system-sounds")
async def get_system_sounds():
    result = {k: None for k in SYSTEM_SOUND_KEYS}
    raw = await _get_setting("system_sounds")
    if raw:
        try:
            data = json.loads(raw)
            for k in SYSTEM_SOUND_KEYS:
                result[k] = data.get(k) or None
        except json.JSONDecodeError:
            pass
    return result


class SystemSoundsConfig(BaseModel):
    arrival: str | None = None  # per-stop default; a stop's own sound overrides
    departure: str | None = None
    timeout: str | None = None
    completed: str | None = None


@router.put("/settings/system-sounds")
async def update_system_sounds(body: SystemSoundsConfig):
    values = {}
    for k in SYSTEM_SOUND_KEYS:
        v = (getattr(body, k) or "").strip()
        if v and not SOUND_NAME_RE.match(v):
            raise HTTPException(400, f"invalid sound name for {k}")
        values[k] = v or None
    await _set_setting("system_sounds", json.dumps(values))
    return {"ok": True, **values}


@router.get("/settings/grpc-address")
async def get_grpc_address():
    return {"address": await _get_setting("grpc_address", DEFAULT_GRPC_ADDRESS)}


class GrpcAddressConfig(BaseModel):
    address: str


@router.put("/settings/grpc-address")
async def update_grpc_address(body: GrpcAddressConfig):
    address = body.address.strip() or DEFAULT_GRPC_ADDRESS
    await _set_setting("grpc_address", address)
    dispatcher = _state.get("route_dispatcher")
    if dispatcher:
        dispatcher.set_grpc_address(address)
    return {"ok": True, "address": address}
