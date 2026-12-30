"""執行器測試共用的假 `client.stub`（收尾的非阻斷下令用）。

收尾不再走 SDK 的 blocking 包裝：那一層被他方 `cancel_command` 覆蓋時可能永不返回
（kachaka_api 3.17.5 base.py:213-249 無 timeout，而 3.18.1 對被覆蓋的指令不一定發佈
結果），HIL 2026-09-25 兩輪各留下一個只能 `pkill -9` 的殭屍。改成「非阻斷下令＋帶
期限的狀態輪詢」之後，假 client 也要有 stub。

語意對齊舊 blocking 包裝：下令即記進 `client.moves`（同樣的 tuple 形狀）、即刻完成、
成功。兩個注入點取代舊測試的手法：

- `client.fail_kinds = {"return_shelf": 11102}`——原本是直接換掉 `client.return_shelf`；
- `client.on_command = fn`——原本是包住 `client.return_shelf` 再催一次 SIGTERM。

結果要等 `_common` 的 watcher 執行緒取走才算送達；取走之前 `get_command_state` 一律回
RUNNING，否則收尾的輪詢會先看到閒置、把這一步當成「沒有結果就結束了」。
"""

import threading

from kachaka_api.generated import kachaka_api_pb2 as pb2

PENDING = pb2.CommandState.Value("COMMAND_STATE_PENDING")
RUNNING = pb2.CommandState.Value("COMMAND_STATE_RUNNING")

SHELF_ID_PREFIX = "shelf-id-"      # 本專案 FakeResolver 的前綴（kiosk 用 "id-"）


def _shelf_name(shelf_id: str) -> str:
    """假 resolver 的反向（`resolve_shelf_id_or_name` 回 SHELF_ID_PREFIX + 名字）。"""
    return (shelf_id[len(SHELF_ID_PREFIX):]
            if shelf_id.startswith(SHELF_ID_PREFIX) else shelf_id)


def _describe(command):
    """pb2.Command → (kind, 舊 blocking 包裝會記下的 moves tuple)。"""
    field = command.WhichOneof("command")
    kind = field[:-len("_command")]
    msg = getattr(command, field)
    if kind == "move_to_pose":
        return kind, ("move_to_pose", msg.x, msg.y, msg.yaw)
    if kind == "move_to_location":
        return kind, ("move_to", msg.target_location_id)
    if kind == "move_shelf":
        return kind, ("move_shelf", _shelf_name(msg.target_shelf_id),
                      msg.destination_location_id)
    if kind == "return_shelf":
        return kind, ("return_shelf", _shelf_name(msg.target_shelf_id))
    if kind == "return_home":
        return kind, ("return_home",)
    if kind == "undock_shelf":
        return kind, ("undock_shelf",)
    raise AssertionError("unexpected command: %s" % field)


class CommandStub:
    """`client.stub`：只實作收尾用到的三支 RPC，其餘（IMU、指紋）丟例外讓呼叫端降級。"""

    def __init__(self, client):
        self._client = client
        self._lock = threading.RLock()
        self._cursor = 100
        self._pending = []          # [(cursor, command_id, success, error_code)]

    def StartCommand(self, request, timeout=None):
        with self._lock:
            kind, move = _describe(request.command)
            code = int(getattr(self._client, "fail_kinds", {}).get(kind, 0))
            self._client.moves.append(move)
            if code == 0 and kind in ("return_shelf", "undock_shelf"):
                self._client.carrying = ""     # 成功才放掉（同舊 blocking 包裝）
            self._cursor += 1
            cid = "cmd-%d" % self._cursor
            self._pending.append((self._cursor, cid, code == 0, code))
        hook = getattr(self._client, "on_command", None)
        if hook:
            hook()
        return pb2.StartCommandResponse(result=pb2.Result(success=True),
                                        command_id=cid)

    def GetCommandState(self, request, timeout=None):
        with self._lock:
            return pb2.GetCommandStateResponse(
                metadata=pb2.Metadata(cursor=self._cursor),
                state=RUNNING if self._pending else PENDING,
                command=pb2.Command())

    def GetLastCommandResult(self, request, timeout=None):
        want = request.metadata.cursor
        with self._lock:
            for row in list(self._pending):
                if row[0] > want:
                    self._pending.remove(row)
                    return pb2.GetLastCommandResultResponse(
                        metadata=pb2.Metadata(cursor=row[0]),
                        result=pb2.Result(success=row[2], error_code=row[3]),
                        command_id=row[1])
            return pb2.GetLastCommandResultResponse(
                metadata=pb2.Metadata(cursor=want))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def unimplemented(*args, **kwargs):
            raise RuntimeError("stub RPC not implemented: " + name)
        return unimplemented


def attach(client):
    """把 stub 與收尾輪詢要用的兩個查詢裝到假 client 上。"""
    client.stub = CommandStub(client)
    client.fail_kinds = {}
    client.on_command = None
    client.get_command_state = lambda: _state(client)
    return client


def _state(client):
    resp = client.stub.GetCommandState(pb2.GetRequest())
    return resp.state, resp.command
