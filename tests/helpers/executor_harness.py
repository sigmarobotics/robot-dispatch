"""機器人端執行器（`src/backend/executors/`）的載入 harness。

執行器是真的 .py 檔：在機器人上與 `_common.py`、`<執行器>_config.json` 躺在同一個
目錄，由 python3 直接跑起來。測試照同一個形狀載入——參數寫成 config.json、假的
`kachaka_api` 塞進 sys.modules、再從檔案 import 模組（每次都是新的一份，
module-level 的狀態不會跨測試殘留）。

`Namespace` 是「執行器模組＋共用層」的合併視圖：讀取以執行器優先、共用層兜底；
寫入落在名字真正住的那個模組——測試把 `CLEANUP_POLL_SEC` 調小、把 `_arm_imu` 換掉時，
改的必須是執行器實際會讀到的那一份。
"""

import atexit
import importlib
import importlib.util
import json
import os
import shutil
import signal
import sys
import tempfile
import types

EXEC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..",
    "src", "backend", "executors"))

# 參數檔的落腳處（載入時覆寫同一個檔；執行器只在 import 當下讀一次）。
_CONFIG_DIR = tempfile.mkdtemp(prefix="kiosk-executor-config-")
atexit.register(shutil.rmtree, _CONFIG_DIR, ignore_errors=True)


class Namespace:
    """執行器模組（優先）＋ 共用層的合併命名空間。"""

    def __init__(self, module, common):
        self._modules = (module, common)

    def __getitem__(self, key):
        for module in self._modules:
            if hasattr(module, key):
                return getattr(module, key)
        raise KeyError(key)

    def __setitem__(self, key, value):
        for module in self._modules:
            if hasattr(module, key):
                setattr(module, key, value)
                return
        setattr(self._modules[0], key, value)


def _evict(monkeypatch, name):
    """把模組踢出 sys.modules（測試結束時連新載入的那一份一起移除）。"""
    monkeypatch.setitem(sys.modules, name, None)
    sys.modules.pop(name, None)


def load(monkeypatch, name, config, client_cls, pb2=None):
    """載入執行器：name＝route_executor，config＝這一趟的參數。

    pb2＝掛在假 `kachaka_api` 上的 `pb2`（收尾的非阻斷下令與 run pack 指紋都要用它；
    測試一律給真的 `kachaka_api.generated.kachaka_api_pb2`，見 helpers/command_stub）。
    不帶＝沒有 pb2，碰到它的路徑會丟 AttributeError 並被執行器降級處理。

    run pack 落地目錄每次給一份新的（機器人上是 /home/kachaka/_runs），測試可直接斷言。
    """
    fake_api = types.ModuleType("kachaka_api")
    fake_api.KachakaApiClient = client_cls
    if pb2 is not None:
        fake_api.pb2 = pb2
    monkeypatch.setitem(sys.modules, "kachaka_api", fake_api)
    # 退場收尾與取消收尾的硬上限（arm_exit_deadline／arm_cleanup_deadline）是真的
    # signal.alarm：跑完整趟的測試會在幾十秒後把 SIGALRM 打進 pytest 自己。
    monkeypatch.setattr(signal, "alarm", lambda seconds: 0)
    monkeypatch.setenv("KIOSK_RUN_PACK_DIR",
                       tempfile.mkdtemp(dir=_CONFIG_DIR, prefix="runs-"))

    path = os.path.join(_CONFIG_DIR, name + "_config.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False)
    monkeypatch.setenv("KIOSK_EXECUTOR_CONFIG", path)

    monkeypatch.syspath_prepend(EXEC_DIR)      # 執行器的 `import _common` 靠這個
    importlib.invalidate_caches()
    _evict(monkeypatch, "_common")

    spec = importlib.util.spec_from_file_location(
        name, os.path.join(EXEC_DIR, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)            # __name__ != "__main__"：main 不會自己跑
    return Namespace(module, sys.modules["_common"])
