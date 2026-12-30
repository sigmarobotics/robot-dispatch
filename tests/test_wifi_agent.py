import importlib.util
import os

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "wifi_agent",
    os.path.join(os.path.dirname(__file__), "..", "deploy", "wifi-agent.py"),
)
wifi_agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wifi_agent)


class FakeRun:
    """Capture nmcli argv and return canned output per command prefix."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    async def __call__(self, cmd):
        self.calls.append(cmd)
        for prefix, resp in self.responses.items():
            if " ".join(cmd).startswith(prefix):
                return resp
        return 0, ""


@pytest.fixture
def no_reapply(monkeypatch):
    reapplied = []
    monkeypatch.setattr(wifi_agent, "_reapply_later", lambda name, delay=1.0: reapplied.append(name))
    return reapplied


@pytest.mark.asyncio
async def test_ipconfig_set_manual_argv(monkeypatch, no_reapply):
    fake = FakeRun({
        "nmcli -t -f GENERAL.CONNECTION dev show eth0": (0, "GENERAL.CONNECTION:Wired connection 1"),
    })
    monkeypatch.setattr(wifi_agent, "run", fake)
    result = await wifi_agent.ipconfig_set(
        "eth0", "manual", "192.168.1.121/24", "192.168.1.1", ["8.8.8.8", "1.1.1.1"]
    )
    assert result["ok"] is True
    modify = [c for c in fake.calls if "modify" in c][0]
    assert modify == [
        "nmcli", "connection", "modify", "Wired connection 1",
        "ipv4.method", "manual", "ipv4.addresses", "192.168.1.121/24",
        "ipv4.gateway", "192.168.1.1", "ipv4.dns", "8.8.8.8 1.1.1.1",
    ]
    assert no_reapply == ["Wired connection 1"]


@pytest.mark.asyncio
async def test_ipconfig_set_auto_clears_fields(monkeypatch, no_reapply):
    fake = FakeRun({
        "nmcli -t -f GENERAL.CONNECTION dev show wlan0": (0, "GENERAL.CONNECTION:FactoryNet"),
    })
    monkeypatch.setattr(wifi_agent, "run", fake)
    result = await wifi_agent.ipconfig_set("wlan0", "auto")
    assert result["ok"] is True
    modify = [c for c in fake.calls if "modify" in c][0]
    assert modify == [
        "nmcli", "connection", "modify", "FactoryNet",
        "ipv4.method", "auto", "ipv4.addresses", "",
        "ipv4.gateway", "", "ipv4.dns", "",
    ]


@pytest.mark.asyncio
async def test_ipconfig_set_manual_requires_cidr(monkeypatch, no_reapply):
    monkeypatch.setattr(wifi_agent, "run", FakeRun({
        "nmcli -t -f GENERAL.CONNECTION dev show eth0": (0, "GENERAL.CONNECTION:Wired connection 1"),
    }))
    result = await wifi_agent.ipconfig_set("eth0", "manual", "192.168.1.121")
    assert result["ok"] is False
    assert "CIDR" in result["error"]
    assert no_reapply == []


@pytest.mark.asyncio
async def test_ipconfig_set_rejects_unknown_interface(no_reapply):
    result = await wifi_agent.ipconfig_set("eth9", "manual", "10.0.0.2/24")
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_ipconfig_get_parses_manual(monkeypatch):
    fake = FakeRun({
        "nmcli -t -f GENERAL.CONNECTION dev show eth0": (0, "GENERAL.CONNECTION:Wired connection 1"),
        "nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns connection show": (
            0,
            "ipv4.method:manual\nipv4.addresses:192.168.1.121/24\n"
            "ipv4.gateway:192.168.1.1\nipv4.dns:8.8.8.8,1.1.1.1",
        ),
    })
    monkeypatch.setattr(wifi_agent, "run", fake)
    result = await wifi_agent.ipconfig_get("eth0")
    assert result["method"] == "manual"
    assert result["address"] == "192.168.1.121/24"
    assert result["gateway"] == "192.168.1.1"
    assert result["dns"] == ["8.8.8.8", "1.1.1.1"]
    assert result["connection_name"] == "Wired connection 1"


@pytest.mark.asyncio
async def test_ipconfig_get_auto_falls_back_to_live_ip(monkeypatch):
    fake = FakeRun({
        "nmcli -t -f GENERAL.CONNECTION dev show eth0": (0, "GENERAL.CONNECTION:Wired connection 1"),
        "nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns connection show": (
            0, "ipv4.method:auto\nipv4.addresses:--\nipv4.gateway:--\nipv4.dns:--",
        ),
        "nmcli -t -f IP4.ADDRESS dev show eth0": (0, "IP4.ADDRESS[1]:192.168.1.121/24"),
    })
    monkeypatch.setattr(wifi_agent, "run", fake)
    result = await wifi_agent.ipconfig_get("eth0")
    assert result["method"] == "auto"
    assert result["address"] == "192.168.1.121/24"
