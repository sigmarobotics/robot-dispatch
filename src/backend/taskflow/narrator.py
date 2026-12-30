"""事件 → 人話的唯一實作。

出口只有一條：`push()` ＝ Telegram 推播 ＋ `action_logs` 系統紀錄。凡是推得到手機上
的事，動作記錄頁一定查得到（2026-07-11 現場回饋：殭屍中斷只出現在 Telegram）。
"""

from services.system_log import log_system_event
from taskflow.events import call_safely


def run_label(stops: list, template_name: str | None) -> str:
    """通知用的人話稱呼——有模板用模板名，臨時派工用站點串（絕不出現 run UUID）。"""
    if template_name:
        return f"路線「{template_name}」"
    names = "→".join(s.get("name", "") for s in stops[:4])
    if len(stops) > 4:
        names += "…"
    return f"自選點位（{names}）"


async def push(db, notifier, action: str, message: str,
               robot_id: str | None = None, ok: bool = False) -> None:
    """推播＋落系統紀錄（順序照舊：先寫 DB，推播失敗不影響紀錄）。"""
    await log_system_event(db, action, message, robot_id=robot_id, ok=ok)
    await call_safely(getattr(notifier, "send", None), message)


# ── 派工 ──────────────────────────────────────────────────────────────────

async def deploy_failed(db, notifier, label: str, robot_id: str, error: str) -> None:
    await push(db, notifier, "deploy_failed",
               f"⚠️ {label} 部署失敗（{robot_id}）：{error}", robot_id=robot_id)


# ── 路線事件 ──────────────────────────────────────────────────────────────

async def route_stop_timeout(db, notifier, label: str, lap: int, stop_name: str,
                             robot_id: str | None) -> None:
    await push(db, notifier, "route_timeout",
               f"⏱️ {label} 第 {lap} 圈於「{stop_name}」等待逾時",
               robot_id=robot_id, ok=True)


async def route_terminal(db, notifier, event: str, label: str, robot_id: str | None,
                         error: str = "", shelf_at: str = "") -> None:
    """終態（completed／failed）。失敗原因與貨架最後位置只在這一則回報裡——不帶出去
    維運就得到現場一台一台找貨架。"""
    if event == "completed":
        await push(db, notifier, "route_completed", f"✅ {label} 已完成",
                   robot_id=robot_id, ok=True)
        return
    message = (f"⚠️ {label} 執行失敗"
               + (f"：{error}" if error else "")
               + (f"，貨架留在「{shelf_at}」" if shelf_at else ""))
    await push(db, notifier, "route_failed", message, robot_id=robot_id)


async def shelf_left_behind(db, notifier, label: str, robot_id: str | None,
                            zone: str = "") -> None:
    """取消收尾歸位失敗：貨架被就地放下。這是取消凍結窗唯一放行的事件——凍結窗防的是
    殘餘心跳 re-seed 殭屍 active，不是資訊本身，而貨架現在在哪一區沒有第二個地方講得
    出來。"""
    where = f"「{zone}」" if zone else "半路"
    await push(db, notifier, "shelf_left_behind",
               f"⚠️ {label} 取消：貨架留在{where}，需要人工歸位", robot_id=robot_id)


async def route_interrupted(db, notifier, label: str, robot_id: str) -> None:
    await push(db, notifier, "route_interrupted",
               f"⚠️ {label} 中斷（{robot_id} 腳本已停止且無終態回報）", robot_id=robot_id)


async def run_timeout(db, notifier, label: str, robot_id: str, limit_s: float) -> None:
    """跑超過絕對上限被強制收束（行程活著卻什麼都不做的死當）：只推給維運。"""
    await push(db, notifier, "route_max_duration",
               f"⚠️ {label} 超過 {int(limit_s / 60)} 分鐘未結束，"
               "已強制停止執行器並標記失敗", robot_id=robot_id)


async def executor_stuck(db, notifier, robot_id: str) -> None:
    """pkill 之後執行器仍活著：這台機器人已凍住（派下去只會撞 busy），等它消失。"""
    await push(db, notifier, "executor_stuck",
               f"🚨 {robot_id} 上的路線執行器停不掉，該機器人已暫停派工"
               "（執行器消失後自動恢復）", robot_id=robot_id)
