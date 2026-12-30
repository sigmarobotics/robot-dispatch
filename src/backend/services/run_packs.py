"""機器人回報的 run pack 落地層（`<DATA_DIR>/runs/<run_id>.json`）。

一趟驗證＝一包證據（sigma skill Findings Rules · Evidence）：機器人端的執行器在結束
時把「這一趟在什麼設定下跑出什麼結果」寫成 run.json（機器人上留一份），隨終態回報
（或取消路徑另送的 `event="run_pack"`）送回來，這裡原樣存檔。判讀／狀態計算不在這一
層——Pi 只負責把證據收下來，之後由 `scripts/pull_raw.sh` 收進 raw 層、`/sigma ingest`
那端讀。

**不過帳本守衛**：取消凍結窗會把遲到的事件整包丟掉，但證據不是事件——run pack 正是
取消那一趟最該留下的東西。所以回報端點在守衛之前就把它存掉。

路徑安全：`run_id` 由機器人端帶回來（即使它本來就是 Pi 自己發的），一律只接
`[A-Za-z0-9._-]` 且不以 `.` 開頭——這是唯一由回報 body 決定檔名的地方。

寫檔走 tmp＋`os.replace`：現場 Pi 天天硬斷電，半寫的 JSON 會讓整趟的證據變成無法判讀
的垃圾（而不是「上一版」）。
"""

import json
import os
import re

from utils.logger import get_logger

logger = get_logger("run_packs")

_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_DATA_DIR = "data"      # 由 configure() 注入（main 從 DB_PATH 的目錄給）


def configure(data_dir: str) -> None:
    """設定證據落腳的資料目錄（run pack 存在它底下的 `runs/`）。"""
    global _DATA_DIR
    _DATA_DIR = data_dir or "data"


def root() -> str:
    return os.path.join(_DATA_DIR, "runs")


def clean_run_id(raw) -> str:
    """回 run_id 本身；不是安全的單一檔名片段就回 ""（呼叫端一律當「不存這筆」）。"""
    if not isinstance(raw, str) or not _SAFE_RUN_ID.match(raw.strip()):
        return ""
    return raw.strip()


def store(run_id, pack) -> str:
    """存一包 run pack，回實際存檔的 run_id（沒存回 ""）。

    同一個 run_id 後送的覆寫前送的：取消／終態那一發是在 auto-homing 還原之後才組的
    ——它知道的比終態回報裡夾帶的那一份多。
    """
    rid = clean_run_id(run_id)
    if not rid or not isinstance(pack, dict):
        logger.warning(f"[RunPack] 丟棄無效的 run pack：run_id={run_id!r}")
        return ""
    path = os.path.join(root(), rid + ".json")
    try:
        os.makedirs(root(), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(pack, f, ensure_ascii=False, indent=2)
        os.replace(path + ".tmp", path)
    except OSError as e:
        logger.error(f"[RunPack] 寫檔失敗 {rid}: {e}")
        return ""
    logger.info(f"[RunPack] stored {rid} ({len(pack.get('verifies') or [])} verifies)")
    return rid


def listing() -> list[dict]:
    """已收到的 run pack：run_id 與 mtime（新的在前）。"""
    try:
        names = os.listdir(root())
    except OSError:
        return []
    out = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            st = os.stat(os.path.join(root(), name))
        except OSError:
            continue
        out.append({"run_id": name[:-5], "mtime": st.st_mtime})
    return sorted(out, key=lambda row: row["mtime"], reverse=True)


def read(run_id) -> dict | None:
    """原檔內容；run_id 不合法／檔案不存在／內容壞掉一律回 None。"""
    rid = clean_run_id(run_id)
    if not rid:
        return None
    try:
        with open(os.path.join(root(), rid + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
