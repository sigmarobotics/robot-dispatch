import json
import logging
import os
import sys
import uuid
from contextlib import asynccontextmanager

# logger 使用前先設好 root handler／格式——移植進來的模組（deployer、snapshot、
# database.connection…）用的是裸 logging.getLogger(__name__)，沒有 root handler 時
# INFO 全被丟掉、WARNING 只由 logging.lastResort 印到 stderr（無時間、無模組名）。
# uvicorn 的預設設定只配 uvicorn* 三個 logger，root 的 handlers 是空的。
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    stream=sys.stdout,
)

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from database.connection import connect, disconnect, get_db
from database.migrations import run_migrations
from services.ws_manager import WSManager
from services import deployer
from services.robot_registry import RobotRegistry
from services.robot_liveness import LivenessProbe
from services.action_executor import ActionExecutor
from services.button_manager import ButtonManager
from services.mqtt_service import MQTTService
from services.notifier import TelegramNotifier
from services.app_snapshot import app_snapshot
from services.z2m_snapshot import snapshot_service
from services import run_packs
from taskflow import TaskQueue
from utils.logger import get_logger

logger = get_logger("main")

_state: dict = {}


def _install_fake_robot_calls() -> None:
    """OFFLINE_MOCK_DEPLOYER=1：把機器人端的七支函式換成假的（Playwright E2E 用，
    現場沒有可連的機器人／Playground）。覆寫模組屬性，佇列的呼叫面完全不變。"""
    deployer.deploy = lambda ref, executor, config, sounds=None: {"ok": True}
    deployer.any_executor_running = lambda ref: False
    deployer.signal_cancel = lambda ref, executor: {"ok": True}
    deployer.stop = lambda ref, executor: {"ok": True}
    deployer.kill_orphans = lambda ref: {"ok": True}
    deployer.kill_run = lambda ref, executor, run_id: {"ok": True, "killed": False}
    deployer.check_playground = lambda ref: {
        "ok": True, "jupyter": True, "kachaka_api": "mock"}
    logger.warning("OFFLINE_MOCK_DEPLOYER=1 — 機器人端呼叫全部為假（無真部署）")


async def _ensure_ingest_token(db) -> None:
    """機器回報 token：首次啟動自動生成並落地，之後沿用（換 token 會讓在途的舊腳本
    回報失效，所以只在空的時候生）。派工時附進 report_url。"""
    async with db.execute(
        "SELECT value FROM settings WHERE key = 'ingest_token'"
    ) as cursor:
        row = await cursor.fetchone()
    if row and row[0]:
        return
    await db.execute(
        "INSERT INTO settings (key, value) VALUES ('ingest_token', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (uuid.uuid4().hex,))
    await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_path = os.environ.get("DB_PATH", "data/app.db")
    os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else "data", exist_ok=True)
    await connect(db_path)
    db = get_db()
    await run_migrations(db)
    logger.info("Database connected and migrated")

    # 斷電韌性：z2m 三檔（配對身分）與 app.db 各存世代快照。env 未掛路徑＝停用。
    snapshot_service.configure(
        os.environ.get("Z2M_DATA_DIR", ""), os.environ.get("Z2M_SNAPSHOT_DIR", ""))
    app_snapshot.configure(
        os.path.dirname(db_path) or ".", os.environ.get("APP_SNAPSHOT_DIR", ""),
        os.path.basename(db_path))
    app_snapshot.start_periodic()

    # 機器人回報的 run pack 落腳處（<DATA_DIR>/runs/<run_id>.json，證據層唯讀端點在
    # routers/runs.py）。與 app.db 同一個資料目錄，快照與備份一起帶走。
    run_packs.configure(os.path.dirname(db_path) or ".")

    sounds_dir = os.environ.get("SOUNDS_DIR", "data/sounds")
    # 部署時要推到機器人的 WAV 來源目錄
    deployer.configure(sounds_dir)
    if os.environ.get("OFFLINE_MOCK_DEPLOYER") == "1":
        _install_fake_robot_calls()
    await _ensure_ingest_token(db)
    ws_manager = WSManager()
    notifier = TelegramNotifier()
    liveness = LivenessProbe(db)
    task_queue = TaskQueue(db, ws_manager, notifier=notifier, liveness=liveness,
                           sounds_dir=sounds_dir)
    robot_registry = RobotRegistry()
    action_executor = ActionExecutor(db, sounds_dir=sounds_dir)
    button_manager = ButtonManager(db, ws_manager, task_queue, action_executor)

    # Load settings (Telegram + Pi report URL + container gRPC address).
    settings: dict = {}
    async with db.execute("SELECT key, value FROM settings") as cursor:
        async for row in cursor:
            settings[row[0]] = row[1]
    if "telegram_config" in settings:
        try:
            cfg = json.loads(settings["telegram_config"])
            notifier.configure(cfg.get("bot_token", ""), cfg.get("chat_id", ""))
        except json.JSONDecodeError:
            pass
    task_queue.set_pi_url(settings.get("pi_url", ""))
    task_queue.set_grpc_address(settings.get("grpc_address", "100.94.1.1:26400"))
    if settings.get("offline_return_retries", "").isdigit():
        task_queue.set_return_retries(int(settings["offline_return_retries"]))
    if "offline_reset_shelf_before_move" in settings:
        task_queue.set_reset_shelf_before_move(
            settings["offline_reset_shelf_before_move"] == "true"
        )
    if settings.get("run_max_duration_s", "").isdigit():
        task_queue.set_run_max_duration(int(settings["run_max_duration_s"]))

    await task_queue.rebuild_from_db()
    task_queue.start_watcher()
    liveness.start()

    mqtt_host = os.environ.get("MQTT_HOST", "")
    mqtt_service = None
    if mqtt_host:
        mqtt_port = int(os.environ.get("MQTT_PORT", "1883"))
        mqtt_service = MQTTService(host=mqtt_host, port=mqtt_port, ws_manager=ws_manager)
        mqtt_service.set_handler(button_manager.handle_message)
        await mqtt_service.start()

    _state.update({
        "db": db,
        "ws_manager": ws_manager,
        # 鍵名沿用（routers 與 ButtonManager 的呼叫面不變）；值是統一佇列。
        "route_dispatcher": task_queue,
        "robot_registry": robot_registry,
        "sounds_dir": sounds_dir,
        "liveness": liveness,
        "action_executor": action_executor,
        "button_manager": button_manager,
        "mqtt_service": mqtt_service,
        "notifier": notifier,
    })

    yield

    if mqtt_service:
        await mqtt_service.stop()
    await liveness.stop()
    await task_queue.stop_watcher()
    await disconnect()
    logger.info("Shutdown complete")


app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

from routers import ws, robots, routes, buttons, bindings, logs, settings, wifi, sounds, snapshot, runs  # noqa: E402
app.include_router(ws.router)
app.include_router(sounds.router, prefix="/api")
app.include_router(runs.router, prefix="/api")
app.include_router(robots.router, prefix="/api")
app.include_router(routes.router, prefix="/api")
app.include_router(buttons.router, prefix="/api")
app.include_router(bindings.router, prefix="/api")
app.include_router(logs.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(wifi.router, prefix="/api")
app.include_router(snapshot.router, prefix="/api")


@app.get("/api/health")
async def health():
    mqtt = _state.get("mqtt_service")
    return {
        "ok": True,
        "mqtt_connected": mqtt.is_connected() if mqtt else None,
    }


frontend_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.isdir(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")
