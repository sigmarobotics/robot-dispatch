#!/usr/bin/env python3
"""Minimal WiFi management agent. Runs on host, exposes nmcli via HTTP.
No pip dependencies — stdlib only.
"""

import asyncio
import json
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs


async def run(cmd):
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode, (stdout or stderr).decode().strip()


async def wifi_status():
    code, out = await run(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL,MODE", "dev", "wifi"])
    if code != 0:
        return {"connected": False, "ssid": "", "ip": "", "signal": 0, "mode": "unknown", "error": out}
    ssid, signal, mode = "", 0, "client"
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 4 and parts[0] == "yes":
            ssid, signal = parts[1], int(parts[2]) if parts[2].isdigit() else 0
            mode = "ap" if parts[3] == "AP" else "client"
            break
    ip = ""
    if ssid:
        _, out2 = await run(["nmcli", "-t", "-f", "IP4.ADDRESS", "dev", "show", "wlan0"])
        for line in out2.splitlines():
            if line.startswith("IP4.ADDRESS"):
                ip = line.split(":", 1)[1].split("/")[0]
                break
    # Also grab eth0 IP if available
    eth_ip = ""
    _, out3 = await run(["nmcli", "-t", "-f", "IP4.ADDRESS", "dev", "show", "eth0"])
    for line in (out3 or "").splitlines():
        if line.startswith("IP4.ADDRESS"):
            eth_ip = line.split(":", 1)[1].split("/")[0]
            break
    return {"connected": bool(ssid), "ssid": ssid, "ip": ip, "signal": signal, "mode": mode, "eth_ip": eth_ip}


async def wifi_scan():
    await run(["nmcli", "dev", "wifi", "rescan"])
    await asyncio.sleep(2)
    code, out = await run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list"])
    if code != 0:
        return {"networks": [], "error": out}
    networks, seen = [], set()
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        in_use, ssid = parts[0] == "*", parts[1]
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        networks.append({
            "ssid": ssid,
            "signal": int(parts[2]) if parts[2].isdigit() else 0,
            "security": parts[3] or "Open",
            "in_use": in_use,
        })
    networks.sort(key=lambda n: (-n["in_use"], -n["signal"]))
    return {"networks": networks}


async def wifi_connect(ssid, password):
    await run(["nmcli", "dev", "disconnect", "wlan0"])
    await asyncio.sleep(1)
    await run(["nmcli", "connection", "delete", ssid])
    if password:
        code, out = await run([
            "nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
            "con-name", ssid, "ssid", ssid,
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
        ])
        if code != 0:
            return {"ok": False, "error": out}
        code, out = await run(["nmcli", "connection", "up", ssid])
    else:
        code, out = await run(["nmcli", "dev", "wifi", "connect", ssid])
    if code != 0:
        return {"ok": False, "error": out}
    return {"ok": True, "message": f"Connected to {ssid}"}


async def hotspot_start(ssid, password):
    if password:
        cmd = ["nmcli", "dev", "wifi", "hotspot", "ifname", "wlan0",
               "ssid", ssid, "password", password]
        code, out = await run(cmd)
    else:
        # nmcli hotspot always requires password; use connection add for open AP
        await run(["nmcli", "connection", "delete", ssid])
        code, out = await run([
            "nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
            "con-name", ssid, "ssid", ssid,
            "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "ipv4.method", "shared", "ipv6.method", "disabled",
        ])
        if code != 0:
            return {"ok": False, "error": out}
        code, out = await run(["nmcli", "connection", "up", ssid])
    if code != 0:
        return {"ok": False, "error": out}
    return {"ok": True, "message": f"AP started: {ssid}"}


async def hotspot_stop():
    await run(["nmcli", "dev", "disconnect", "wlan0"])
    await asyncio.sleep(1)
    code, out = await run(["nmcli", "dev", "connect", "wlan0"])
    if code != 0:
        return {"ok": False, "error": out}
    return {"ok": True, "message": "AP stopped"}


async def wifi_connections():
    """List saved WiFi connections with autoconnect status."""
    code, out = await run([
        "nmcli", "-t", "-f", "NAME,TYPE,AUTOCONNECT,ACTIVE",
        "connection", "show",
    ])
    if code != 0:
        return {"connections": [], "error": out}
    connections = []
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        name, ctype, autoconnect, active = parts[0], parts[1], parts[2], parts[3]
        if ctype not in ("802-11-wireless", "wifi"):
            continue
        # Fetch the actual SSID for this connection
        ssid = name
        _, detail = await run([
            "nmcli", "-t", "-f", "802-11-wireless.ssid",
            "connection", "show", name,
        ])
        for dline in detail.splitlines():
            if dline.startswith("802-11-wireless.ssid:"):
                ssid = dline.split(":", 1)[1]
                break
        connections.append({
            "name": name,
            "ssid": ssid,
            "autoconnect": autoconnect == "yes",
            "active": active == "yes",
        })
    return {"connections": connections}


async def wifi_delete_connection(name):
    """Delete a saved WiFi connection profile."""
    # Prevent deleting the active connection
    code, out = await run([
        "nmcli", "-t", "-f", "NAME,ACTIVE", "connection", "show", name,
    ])
    for line in (out or "").splitlines():
        if line.startswith("GENERAL.STATE:") and "activated" in line.lower():
            return {"ok": False, "error": f"無法刪除使用中的連線: {name}"}
    code, out = await run(["nmcli", "connection", "delete", name])
    if code != 0:
        return {"ok": False, "error": out}
    return {"ok": True, "message": f"已刪除: {name}"}


async def wifi_set_autoconnect(name, enabled):
    """Enable or disable autoconnect for a saved WiFi connection."""
    value = "yes" if enabled else "no"
    code, out = await run([
        "nmcli", "connection", "modify", name,
        "connection.autoconnect", value,
    ])
    if code != 0:
        return {"ok": False, "error": out}
    return {"ok": True, "message": f"{name} autoconnect={'on' if enabled else 'off'}"}


async def _connection_for_interface(interface):
    """Resolve the active (or first bound) connection profile for an interface."""
    code, out = await run(["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", interface])
    if code == 0:
        for line in out.splitlines():
            if line.startswith("GENERAL.CONNECTION:"):
                name = line.split(":", 1)[1]
                if name and name != "--":
                    return name
    # Fall back to the first saved profile bound to this interface
    code, out = await run([
        "nmcli", "-t", "-f", "NAME,DEVICE,TYPE", "connection", "show",
    ])
    if code == 0:
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 2 and parts[1] == interface:
                return parts[0]
    return ""


async def ipconfig_get(interface):
    """Read the IPv4 config (method/address/gateway/dns) for an interface."""
    if interface not in ("eth0", "wlan0"):
        return {"ok": False, "error": f"unsupported interface: {interface}"}
    conn_name = await _connection_for_interface(interface)
    result = {
        "interface": interface, "method": "auto", "address": "",
        "gateway": "", "dns": [], "connection_name": conn_name,
    }
    if not conn_name:
        result["error"] = "no connection profile for interface"
        return result
    code, out = await run([
        "nmcli", "-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns",
        "connection", "show", conn_name,
    ])
    if code != 0:
        result["error"] = out
        return result
    for line in out.splitlines():
        key, _, value = line.partition(":")
        if value == "--":
            value = ""
        if key == "ipv4.method":
            result["method"] = "manual" if value == "manual" else "auto"
        elif key == "ipv4.addresses":
            result["address"] = value
        elif key == "ipv4.gateway":
            result["gateway"] = value
        elif key == "ipv4.dns":
            result["dns"] = [d.strip() for d in value.split(",") if d.strip()]
    if not result["address"]:
        # DHCP: report the live address instead
        _, out2 = await run(["nmcli", "-t", "-f", "IP4.ADDRESS", "dev", "show", interface])
        for line in (out2 or "").splitlines():
            if line.startswith("IP4.ADDRESS"):
                result["address"] = line.split(":", 1)[1]
                break
    return result


def _reapply_later(conn_name, delay=1.0):
    """Re-activate the connection after the HTTP response is sent, so the
    caller isn't cut off mid-response by the IP change."""
    def _work():
        import subprocess
        import time
        time.sleep(delay)
        subprocess.run(["nmcli", "connection", "up", conn_name],
                       capture_output=True, timeout=30)
    threading.Thread(target=_work, daemon=True).start()


async def ipconfig_set(interface, method, address="", gateway="", dns=None):
    """Set static (manual) or DHCP (auto) IPv4 config for an interface."""
    if interface not in ("eth0", "wlan0"):
        return {"ok": False, "error": f"unsupported interface: {interface}"}
    if method not in ("auto", "manual"):
        return {"ok": False, "error": f"method must be auto or manual: {method}"}
    conn_name = await _connection_for_interface(interface)
    if not conn_name:
        return {"ok": False, "error": f"no connection profile for {interface}"}
    if method == "manual":
        if not address or "/" not in address:
            return {"ok": False, "error": "address (CIDR, e.g. 192.168.1.121/24) is required"}
        args = ["nmcli", "connection", "modify", conn_name,
                "ipv4.method", "manual", "ipv4.addresses", address]
        if gateway:
            args += ["ipv4.gateway", gateway]
        if dns:
            args += ["ipv4.dns", " ".join(dns)]
    else:
        args = ["nmcli", "connection", "modify", conn_name,
                "ipv4.method", "auto", "ipv4.addresses", "",
                "ipv4.gateway", "", "ipv4.dns", ""]
    code, out = await run(args)
    if code != 0:
        return {"ok": False, "error": out}
    _reapply_later(conn_name)
    target = address if method == "manual" else "DHCP"
    return {"ok": True, "connection_name": conn_name,
            "message": f"{interface} → {target}，約 1 秒後套用；請至新位址重新連線"}


ROUTES = {
    ("GET", "/status"): lambda _: wifi_status(),
    ("GET", "/connections"): lambda _: wifi_connections(),
    ("GET", "/ipconfig"): lambda b: ipconfig_get(b.get("interface", "eth0")),
    ("POST", "/scan"): lambda _: wifi_scan(),
    ("POST", "/connect"): lambda b: wifi_connect(b["ssid"], b.get("password", "")),
    ("POST", "/autoconnect"): lambda b: wifi_set_autoconnect(b["name"], b["enabled"]),
    ("POST", "/connection/delete"): lambda b: wifi_delete_connection(b["name"]),
    ("POST", "/hotspot/start"): lambda b: hotspot_start(b.get("ssid", "SIGMA-SETUP"), b.get("password", "")),
    ("POST", "/hotspot/stop"): lambda _: hotspot_stop(),
    ("POST", "/ipconfig"): lambda b: ipconfig_set(
        b["interface"], b["method"], b.get("address", ""),
        b.get("gateway", ""), b.get("dns")),
}


class Handler(BaseHTTPRequestHandler):
    def _handle(self, method):
        parsed = urlparse(self.path)
        handler = ROUTES.get((method, parsed.path))
        if not handler:
            self.send_response(404)
            self.end_headers()
            return
        body = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if method == "POST":
            length = int(self.headers.get("Content-Length", 0))
            if length:
                body.update(json.loads(self.rfile.read(length)))
        result = asyncio.run(handler(body))
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass  # silent


async def auto_ap_on_boot(timeout=30):
    """Wait for WiFi connection; if none after timeout, start AP."""
    import time
    print(f"Waiting {timeout}s for WiFi connection...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = await wifi_status()
        if status["connected"] and status["mode"] == "client":
            print(f"WiFi connected: {status['ssid']} ({status['ip']})")
            return
        await asyncio.sleep(3)
    print("No WiFi connection — starting AP hotspot (SIGMA-SETUP)")
    await hotspot_start("SIGMA-SETUP", "")


if __name__ == "__main__":
    asyncio.run(auto_ap_on_boot())
    server = HTTPServer(("0.0.0.0", 8001), Handler)
    print("WiFi agent listening on 0.0.0.0:8001")
    server.serve_forever()
