"""還原端驗收（deploy/z2m-restore.sh）。

正式跑法是 z2m 容器啟動前無條件蓋回最新完整代；這裡拿 tmp 目錄假裝 /snapshots 與
/app/data（腳本的兩個路徑可用 env 覆寫），直接 subprocess 跑它。

演練的是「壞掉的那次開機」：configuration.yaml 被斷電清零時，還原要挑對代、跳過
沒寫完的代，而且沒有快照時絕不能動到現況（寧可讓 z2m 用手上的檔起來）。
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "z2m-restore.sh"


def _gen(snap_dir: Path, name: str, config: str, *, meta: bool = True) -> Path:
    gen = snap_dir / name
    gen.mkdir(parents=True)
    (gen / "configuration.yaml").write_text(config)
    (gen / "database.db").write_text(f"db of {name}\n")
    if meta:
        (gen / "meta.json").write_text(
            json.dumps({"ts": 1, "reason": "devices_changed", "hashes": {}}))
    return gen


@pytest.fixture
def dirs(tmp_path):
    snap, data = tmp_path / "snapshots", tmp_path / "data"
    snap.mkdir()
    data.mkdir()
    (data / "configuration.yaml").write_text("")      # 斷電清零的現況
    return snap, data


def _run(snap: Path, data: Path):
    result = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True,
        env={**os.environ, "SNAP_DIR": str(snap), "DATA_DIR": str(data)})
    assert result.returncode == 0, result.stderr   # 還原失敗絕不擋 z2m 啟動
    return result


def test_restores_latest_complete_generation(dirs):
    snap, data = dirs
    _gen(snap, "gen-1000", "seq: 1\n")
    _gen(snap, "gen-2000", "seq: 2\n")

    out = _run(snap, data).stdout
    assert (data / "configuration.yaml").read_text() == "seq: 2\n"
    assert (data / "database.db").read_text() == "db of gen-2000\n"
    assert "gen-2000" in out
    assert not list(data.glob("*.restore-tmp"))


def test_skips_tmp_and_metaless_generations(dirs):
    """.tmp＝還沒 rename 就斷電；無 meta.json＝那一代沒寫完。兩者都不算數，
    要退回真正完整的上一代（deploy 端與 snapshot_store._gens 的判準一致）。"""
    snap, data = dirs
    _gen(snap, "gen-1000", "seq: 1\n")
    _gen(snap, "gen-2000", "seq: 2\n", meta=False)
    _gen(snap, "gen-3000.tmp", "seq: 3\n")

    _run(snap, data)
    assert (data / "configuration.yaml").read_text() == "seq: 1\n"


def test_no_snapshot_leaves_data_untouched(dirs):
    """一代都沒有（首次部署／快照目錄沒掛上）：現況原封不動，也不留 restore-log。"""
    snap, data = dirs
    (data / "configuration.yaml").write_text("mqtt: {}\n")

    out = _run(snap, data).stdout
    assert (data / "configuration.yaml").read_text() == "mqtt: {}\n"
    assert "略過還原" in out
    assert not (data / "restore-log.jsonl").exists()


def test_appends_one_restore_log_line(dirs):
    """snapshot.status() 的 last_restore 讀這個檔的最後一行——每次開機一行。"""
    snap, data = dirs
    _gen(snap, "gen-1000", "seq: 1\n")
    (snap / "gen-1000" / "coordinator_backup.json").write_text("{}\n")

    _run(snap, data)
    _run(snap, data)

    lines = (data / "restore-log.jsonl").read_text().splitlines()
    assert len(lines) == 2
    entry = json.loads(lines[-1])
    assert entry["gen"] == "gen-1000"
    assert entry["files"] == ["configuration.yaml", "database.db",
                              "coordinator_backup.json"]
    assert entry["ts"] > 0
