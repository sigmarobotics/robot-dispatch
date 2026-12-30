"""一台機器人的連線座標。

deployer 的每一支公開函式都吃 `ref`（id／ip／grpc_address 綁在一起），呼叫端不必
各自去 robots 表撈 IP、也不必各自從 settings 讀 gRPC 位址。多機器人下 `id` 就是
robots 表的主鍵。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RobotRef:
    id: str
    ip: str
    grpc_address: str


async def resolve(db, robot_id: str, grpc_address: str = "") -> RobotRef | None:
    """由 robots 表解析一台機器人。查無此機回 None（呼叫端決定 404 還是略過）。"""
    async with db.execute(
        "SELECT ip FROM robots WHERE id = ?", (robot_id,)
    ) as cursor:
        row = await cursor.fetchone()
    if not row:
        return None
    return RobotRef(id=robot_id, ip=row[0], grpc_address=grpc_address)
