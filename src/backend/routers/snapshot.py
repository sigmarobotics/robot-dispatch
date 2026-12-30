"""快照端點（斷電韌性）。

兩個實例一起看／一起存：

    app   data/app.db（`app_snapshot`）
    z2m   configuration.yaml ＋ database.db ＋ coordinator_backup.json

    GET  /api/snapshot/status     兩個實例的狀態
    POST /api/snapshot/take       立刻存一代（內容沒變則不存，回 null）
    GET  /api/snapshot/download   最新一代打包成 tar.gz 下載

download 是刻意留的 off-device 出口：現場備份與原件在同一張 SD 卡上，卡壞了世代
會一起消失，唯一的解是有人把它抓走。
"""

import asyncio
import io
import tarfile

from fastapi import APIRouter, HTTPException, Response

from services.app_snapshot import app_snapshot
from services.z2m_snapshot import snapshot_service

router = APIRouter(prefix="/snapshot")

STORES = {"app": app_snapshot, "z2m": snapshot_service}


def _store(target: str):
    store = STORES.get(target)
    if store is None:
        raise HTTPException(400, "target 需為 app 或 z2m")
    return store


@router.get("/status")
async def snapshot_status():
    """ts 皆為 epoch 秒，時區換算交給前端。"""
    return {name: store.status() for name, store in STORES.items()}


@router.post("/take")
async def snapshot_take(target: str = ""):
    """手動存一代（不給 target 就兩個都存）。回傳每個實例這次存了哪一代（null＝
    內容沒變或未啟用）。存代含 fsync 與 VACUUM INTO，故丟給執行緒做。"""
    targets = STORES if not target else {target: _store(target)}
    return {name: await asyncio.to_thread(store.take, "manual")
            for name, store in targets.items()}


@router.get("/download")
async def snapshot_download(target: str = "app"):
    """最新一代打包成 tar.gz（世代都是幾十 KB～幾 MB，直接進記憶體）。"""
    store = _store(target)
    gen = store.latest_dir()
    if gen is None:
        raise HTTPException(404, "目前沒有可下載的快照")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(gen, arcname=gen.name)
    return Response(
        content=buf.getvalue(), media_type="application/gzip",
        headers={"Content-Disposition":
                 f'attachment; filename="{target}-{gen.name}.tar.gz"'})
