"""統一任務佇列（taskflow）的測試 harness：假機器人端、通知 sink、兩台機器人的 DB。

機器人端（services.deployer 的五支模組函式）以假物件替換——真機上它們都是 Jupyter
來回，測試只關心佇列怎麼決策。DB 走 tmp 檔跑真的 migrations（多機器人的 robots 表與
FK 都要是真的）。
"""

import asyncio

import database.connection as db_conn
from database.migrations import run_migrations
from services import deployer
from taskflow.core import TaskQueue

ROBOTS = (("r1", "1.2.3.4"), ("r2", "1.2.3.5"))


class Robot:
    """假機器人端：記錄部署／停止，回應可逐次指定（所有機器人共用一份帳）。"""

    def __init__(self):
        self.deploy_results = []          # 逐次取用，用完回 default
        self.default_deploy = {"ok": True}
        self.executor_running = False     # any_executor_running 回什麼
        self.deployed = []                # 部署過的 (robot_ip, config)
        self.stopped = []                 # 殭屍強停 stop()：(executor, ip)
        self.signalled = []               # 取消 signal_cancel()：(executor, ip)
        self.stop_result = {"ok": True}   # stop 的回應（可換成「pkill 停不掉」）
        self.release = None               # threading.Event：設了就卡在部署中
        self.probes = []                  # any_executor_running 探測過的 ip
        self.probe_release = None         # threading.Event：設了就卡在探測中
        self.orphan_kills = []            # 孤兒強停 kill_orphans() 打過的 ip
        self.kill_result = {"ok": True}   # kill_orphans 的回應（可換成 SIGKILL 也殺不死）
        self.alive_runs = set()           # kill_run 看得到的「還活著的那一趟」run_id
        self.run_kills = []               # 精準強停 kill_run()：(ip, run_id, killed)

    def _next(self):
        if self.release is not None:
            self.release.wait(5)
        return self.deploy_results.pop(0) if self.deploy_results else self.default_deploy

    def deploy(self, ref, executor, config, sounds=None):
        # config＝executor_config 真的組出來的參數檔（不 mock 組裝，才驗得到語音／
        # token 這種「有沒有送到執行器」的事）。
        self.deployed.append((ref.ip, config))
        return self._next()

    def any_executor_running(self, ref):
        self.probes.append(ref.ip)
        if self.probe_release is not None:
            self.probe_release.wait(5)
        return self.executor_running

    def stop(self, ref, executor):
        """殭屍強停（驗證死透＋重試）。取消路徑不該碰它——碰了就會誤判成 stuck。"""
        self.stopped.append((executor, ref.ip))
        return self.stop_result

    def kill_orphans(self, ref):
        """孤兒強停：兩種執行器一發 SIGKILL（`stop` 的 SIGTERM 收不掉那一型）。"""
        self.orphan_kills.append(ref.ip)
        return self.kill_result

    def kill_run(self, ref, executor, run_id):
        """精準強停：只殺以這個 run_id 啟動的執行器，其他趟一律不碰。"""
        killed = run_id in self.alive_runs
        self.alive_runs.discard(run_id)
        self.run_kills.append((ref.ip, run_id, killed))
        return {"ok": True, "killed": killed}

    def signal_cancel(self, ref, executor):
        """取消用的輕量停止：送一發 SIGTERM 就回，沒有 alive 這種回覆。"""
        self.signalled.append((executor, ref.ip))
        return {"ok": True}

    def configs(self):
        return [config for _, config in self.deployed]


class Sink:
    """收集兩條出口（WS 廣播、Telegram 推播）的輸出。"""

    def __init__(self):
        self.broadcasts = []
        self.notices = []

    async def broadcast(self, event, data):
        self.broadcasts.append((event, data))

    async def send(self, message):
        self.notices.append(message)
        return True

    def events(self):
        return [e for e, _ in self.broadcasts]


class FakeLiveness:
    def __init__(self):
        self.state = {}

    def is_online(self, robot_id):
        return self.state.get(robot_id)


async def setup(monkeypatch, tmp_path, robots=ROBOTS, sounds_dir=None):
    """建 tmp DB、換掉機器人端相依、回 (queue, robot, sink)。"""
    await db_conn.connect(str(tmp_path / "queue.db"))
    db = db_conn.get_db()
    await run_migrations(db)
    for i, (robot_id, ip) in enumerate(robots):
        await db.execute(
            "INSERT INTO robots (id, name, ip, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
            (robot_id, robot_id, ip, f"2026-01-0{i + 1}T00:00:00"))
    await db.commit()

    robot = Robot()
    monkeypatch.setattr(deployer, "deploy", robot.deploy)
    monkeypatch.setattr(deployer, "any_executor_running", robot.any_executor_running)
    monkeypatch.setattr(deployer, "stop", robot.stop)
    monkeypatch.setattr(deployer, "kill_orphans", robot.kill_orphans)
    monkeypatch.setattr(deployer, "kill_run", robot.kill_run)
    monkeypatch.setattr(deployer, "signal_cancel", robot.signal_cancel)

    sink = Sink()
    queue = TaskQueue(db, sink, notifier=sink,
                      sounds_dir=str(sounds_dir or (tmp_path / "sounds")))
    queue.set_pi_url("http://localhost:8530")
    queue.set_grpc_address("100.94.1.1:26400")
    return queue, robot, sink


async def status(run_id):
    async with db_conn.get_db().execute(
        "SELECT status FROM route_runs WHERE id = ?", (run_id,)) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else None


async def until(cond, tries=300):
    """等某條件成立（給 to_thread 的部署真的進到執行緒的時間）。"""
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("條件一直沒成立")
