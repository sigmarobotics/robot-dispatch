"""run pack 讀取端點（證據層唯讀）。

    GET /api/runs            已收到的 run pack（run_id ＋ mtime，新的在前）
    GET /api/runs/{run_id}   原檔

寫入那一側在 `routers/routes.py` 的離線回報端點（機器人回報夾帶／`event="run_pack"`），
落地在 `services/run_packs`。這兩支只給維運與 `scripts/pull_raw.sh` 抓證據用。
"""

from fastapi import APIRouter, HTTPException

from services import run_packs

router = APIRouter()


@router.get("/runs")
async def list_runs():
    return {"runs": run_packs.listing()}


@router.get("/runs/{run_id}")
async def get_run_pack(run_id: str):
    pack = run_packs.read(run_id)
    if pack is None:
        raise HTTPException(404, f"查無 run pack {run_id}")
    return pack
