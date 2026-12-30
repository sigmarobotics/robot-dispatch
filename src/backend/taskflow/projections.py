"""離線路線回報 → route_runs／route_stop_logs 的欄位投影。

圈數、站點推進、到站／確認／逾時的流水帳——與入列／優先序／出隊／取消毫無關係，
只是把一則回報攤成幾個欄位變更。

終態（completed／failed）**不在這裡**：那一步要收束佇列帳本、放行機器人、推播，是
決策，留在 core（`_close` ＋ `on_route_done`）。
"""

from taskflow import ledger, narrator


async def route_report(db, notifier, run_id: str, event: str, stop_index, lap,
                       now: str, stops: list, label: str, robot_id) -> None:
    """把一則非終態回報投影進 DB。

    事件：lap_started / moving / arrived / shake_confirmed / timeout /
    lap_completed。沒有欄位變更的事件（lap_completed＝只推播）安靜略過。
    """
    if event == "lap_started" and lap is not None:
        await ledger.set_lap(run_id, lap)
    elif event == "moving" and stop_index is not None:
        await ledger.set_current_stop(run_id, stop_index)
    elif event == "arrived" and stop_index is not None:
        location_name = stops[stop_index]["name"] if stop_index < len(stops) else ""
        await ledger.log_arrival(run_id, lap or 1, stop_index, location_name, now)
    elif event == "shake_confirmed" and stop_index is not None:
        await ledger.confirm_stop(run_id, lap or 1, stop_index, now)
    elif event == "timeout" and stop_index is not None:
        await ledger.timeout_stop(run_id, lap or 1, stop_index, now)
        stop_name = stops[stop_index]["name"] if stop_index < len(stops) else ""
        await narrator.route_stop_timeout(db, notifier, label, lap or 1,
                                          stop_name, robot_id)
