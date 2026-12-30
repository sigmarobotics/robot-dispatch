"""IMU 搖晃規則（`_common._shake_count`）對實錄的回歸。

tests/testdata/imu/ 是五段實錄（2026-05-21 的四份取樣＋2026-10-05 fw 3.18.1 的
單向手轉）。15 筆滑動窗內的最大來回次數；門檻 ZC_THRESHOLD ≥ 2 才算搖晃。
單向手轉在舊的「相鄰變號、任一側超過」寫法下是 2（誤判），現在必須是 0。
"""

import csv
import importlib.util
import os

import pytest

from helpers.executor_harness import EXEC_DIR

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "imu")


@pytest.fixture
def common():
    spec = importlib.util.spec_from_file_location(
        "_common_imu_shake", os.path.join(EXEC_DIR, "_common.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _worst(common, name):
    with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
        gz = [float(r["gz"]) for r in csv.DictReader(f)]
    n = common.WINDOW_SAMPLES
    return max(common._shake_count(gz[max(0, k - n + 1):k + 1]) for k in range(len(gz)))


def test_shake_rule_on_real_recordings(common):
    got = {n: _worst(common, "imu_%s.csv" % n)
           for n in ("baseline", "push", "shake1", "shake4", "oneway_turn_20261005")}
    assert got == {"baseline": 0, "push": 1, "shake1": 2, "shake4": 5,
                   "oneway_turn_20261005": 0}, got
    assert common.ZC_THRESHOLD == 2 and common.WINDOW_SAMPLES == 15
