"""機器人端執行器的參數檔（config.json）組裝。

機器人上真正在跑的是 `src/backend/executors/route_executor.py`（共用層
`_common.py`），由 deployer 原樣上傳；這一支只負責把「這一趟要做什麼」組成一份
config.json 一起上傳，執行器開頭讀它。

（早期這裡是一支 str.format() 模板產生器，整支執行器的邏輯貼在字串
裡。真 .py 化之後那段邏輯在 `executors/` 只剩一份，這裡剩下組 dict。）

`resolve_sounds()` 是語音那一半：把系統語音（settings.system_sounds）與逐站綁定
折疊成執行器吃的一張表，key 就是站索引字串——機器人端不必再分辨「這站有沒有綁
語音」。
"""

from __future__ import annotations

import json
import os

from services import sound_library
from utils.logger import get_logger

logger = get_logger("executor_config")

LOCAL_GRPC = "localhost:26400"
PLAYGROUND_GRPC = "100.94.1.1:26400"  # Playground 容器內固定位址：settings 清空 grpc_address 時的保底

SYSTEM_SOUND_KEYS = ("arrival", "departure", "timeout", "completed")

# 這份程式碼的身分（run pack 的 code 欄，部署時由 env 帶入）：git sha 與 image tag。
# 空＝未知：run pack 照樣成立，但 code.sha 是 impact field，ingest 會把空值當「raw
# 有洞」而擋在定案之前。
CODE_SHA_ENV = "CODE_SHA"
IMAGE_TAG_ENV = "IMAGE_TAG"


def code_identity() -> dict:
    """run pack 的 `code` 欄（部署時的 git sha 與 image tag，讀不到就留空字串）。"""
    return {"sha": os.environ.get(CODE_SHA_ENV, "") or "",
            "image": os.environ.get(IMAGE_TAG_ENV, "") or ""}


def _grpc_candidates(grpc_address: str) -> list[str]:
    """gRPC 候選位址：settings 的容器內位址優先，Playground 固定位址與 localhost 兜底（去重、保序）。"""
    candidates: list[str] = []
    for addr in [grpc_address, PLAYGROUND_GRPC, LOCAL_GRPC]:
        if addr and addr not in candidates:
            candidates.append(addr)
    return candidates


def build_route(run_id, stops, route_type, shelf_name, default_timeout,
                total_laps, pi_url, grpc_address, sounds=None, ingest_token="",
                return_retries=2, reset_shelf_before_move=False,
                auto_homing_restore=True, cleanup_max_s=120.0,
                target="", verifies=None, stop_move_retries=1) -> dict:
    """多站配車路線的 route_executor_config.json。

    stops: [{"name": 地點/層架目的地名, "timeout_sec": 可選}]
    sounds: `resolve_sounds()` 的輸出 {key: {"base": WAV 檔名 stem, "seconds": 秒數}}；
            對應的 WAV 由 deployer 推到機器人 /home/kachaka/kiosk_sounds/。
    ingest_token: 回報驗證 token，接在 report URL 的 `?t=`；空＝不帶（舊行為）。
    return_retries / reset_shelf_before_move: 收尾重試次數與歸架前姿態重置（設定頁）。

    收尾政策與 run pack 的派工端欄位（容器裡讀不到 settings，只能隨 config 下發）：
    - `auto_homing_restore`：收尾要把 auto-homing 還原成的值（站點期望值）。存「進場
      時看到的值」會把上一趟被 SIGKILL 留下的 False 一路傳染下去。
    - `cleanup_max_s`：取消收尾的總上限（執行器自己 SIGALRM 保底）。
    - `stop_move_retries`：到站移動失敗的額外重試次數；用完仍失敗＝整趟 failed（配送型
      路線一站失敗即整趟失敗）。
    - `target`／`verifies`／`code`：run pack 的欄位。verifies 只有派工端知道（執行器
      不猜，ingest 也從不做模糊比對）；code 由部署時的 env 帶入。
    """
    return {
        "run_id": run_id,
        "stops": stops,
        "route_type": route_type,
        "shelf_name": shelf_name or "",
        "default_timeout": default_timeout,
        "total_laps": total_laps,
        "report_url": (pi_url + "/api/routes/offline/report"
                       + (f"?t={ingest_token}" if ingest_token else "")),
        "grpc_candidates": _grpc_candidates(grpc_address),
        "sounds": sounds or {},
        "return_retries": int(return_retries),
        "reset_shelf_before_move": bool(reset_shelf_before_move),
        "auto_homing_restore": bool(auto_homing_restore),
        "cleanup_max_s": float(cleanup_max_s),
        "stop_move_retries": int(stop_move_retries),
        "target": target or "",
        "verifies": list(verifies or []),
        "code": code_identity(),
    }


async def _system_sound_names(db) -> dict:
    async with db.execute(
        "SELECT value FROM settings WHERE key = 'system_sounds'"
    ) as cursor:
        row = await cursor.fetchone()
    if not row or not row[0]:
        return {}
    try:
        data = json.loads(row[0])
    except json.JSONDecodeError:
        return {}
    return {k: data[k] for k in SYSTEM_SOUND_KEYS if data.get(k)}


async def resolve_sounds(db, stops: list[dict], sounds_dir: str) -> dict:
    """把系統語音與逐站綁定折疊成執行器吃的 {key: {"base", "seconds"}}。

    - 每一站一個 key（`"0".."n-1"`）：站內綁定的 `sound` 優先，沒綁就用系統的
      arrival——折疊在 Pi 端做完，機器人只認站索引。
    - `departure`／`timeout`／`completed` 三個系統語音維持原 key。
    - 名字不在語音庫（缺檔或非法名）就略過那一個 key，不讓整趟派工失敗。

    `base` 是 WAV 檔名 stem，deployer 據此把檔案推到機器人；AddSound 的名稱由執行
    器自己算 `stem-sha1[:8]`（內容雜湊冪等），Pi 端不再算。
    """
    system = await _system_sound_names(db)
    default_arrival = system.pop("arrival", None)
    wanted: dict[str, str] = {}
    for i, stop in enumerate(stops):
        # per-stop binding overrides the system-wide arrival default
        name = (stop.get("sound") or "").strip() or default_arrival
        if name:
            wanted[str(i)] = name
    wanted.update(system)

    specs: dict[str, dict] = {}
    for key, name in wanted.items():
        path = sound_library.wav_path(sounds_dir, name)
        if not path:
            logger.warning(f"sound '{name}' (for {key}) not in library — skipped")
            continue
        # seconds 隨行：執行器要等 clip 播畢才下一個移動指令（機器人自己會在那裡
        # 講一段內建 TTS）。讀不到長度時用 3.0，與執行器的 fallback 同值。
        specs[key] = {"base": name, "seconds": sound_library.wav_seconds(path) or 3.0}
    return specs
