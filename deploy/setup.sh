#!/bin/bash
set -euo pipefail

# 底下的 cp 走相對路徑（docker-compose.yml、z2m-restore.sh、wifi-agent.py…都在
# deploy/ 內），從 repo 根目錄呼叫會複製到 dev 版的 compose——掛載路徑不同，開機
# 還原永遠不執行。先切到腳本自己的目錄，從哪裡呼叫都一樣。
cd "$(dirname "$0")"

echo "=== Robot Dispatch — First-time Setup ==="

# ── Mutual exclusion: the predecessor stacks (sigma-button-*) use the same ports ──
if command -v docker &> /dev/null; then
    if docker ps --format '{{.Names}}' | grep -qE 'sigma-button-(controller|offline)'; then
        echo "ERROR: a predecessor stack (sigma-button-*) is running on this machine."
        echo "It uses the same ports and must not run together with this one."
        echo "Stop it first: run docker compose down in its directory under /opt/app/"
        exit 1
    fi
fi

# ── Docker ──
if ! command -v docker &> /dev/null; then
    echo "Installing Docker..."
    curl -fsSL https://get.docker.com | sh
    sudo usermod -aG docker "$USER"
    echo "Docker installed. Please log out and back in, then re-run this script."
    exit 0
fi

# ── Docker network (restrict to 10.255.255.0/24 to avoid LAN conflicts) + log driver ──
# Sites power-cycle the Pi by pulling the plug, which leaves NUL holes in files on
# the SD card. The default json-file reader aborts at the first unparseable line,
# so one hole hides every later entry (docker/for-linux#140) — exactly when a power
# cut needs investigating. The local driver survives that; rotation caps growth.
DAEMON_JSON=/etc/docker/daemon.json
if [ ! -f "$DAEMON_JSON" ] || ! grep -q default-address-pools "$DAEMON_JSON" \
   || ! grep -q '"log-driver": "local"' "$DAEMON_JSON"; then
    echo "Configuring Docker subnet (10.255.255.0/24) + local log driver..."
    sudo tee "$DAEMON_JSON" > /dev/null << 'JSON'
{
  "default-address-pools": [
    { "base": "10.255.255.0/24", "size": 28 }
  ],
  "log-driver": "local",
  "log-opts": {
    "max-size": "20m",
    "max-file": "3"
  }
}
JSON
    sudo systemctl restart docker
fi

# ── Persistent journal ──
# RPi OS ships /usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf with
# Storage=volatile, so every system log dies on reboot — exactly when a power cut
# needs investigating. The drop-in must sort after 40- to win, and journald needs
# an explicit flush to move off /run.
JOURNAL_DROPIN=/etc/systemd/journald.conf.d/99-sigma-persistent.conf
if [ ! -f "$JOURNAL_DROPIN" ]; then
    echo "Enabling persistent journal..."
    sudo mkdir -p /etc/systemd/journald.conf.d
    sudo tee "$JOURNAL_DROPIN" > /dev/null << 'CONF'
[Journal]
Storage=persistent
SystemMaxUse=200M
CONF
    sudo systemctl restart systemd-journald
    sudo journalctl --flush
fi

# ── Zigbee dongle udev rule ──
echo "Setting up Zigbee dongle udev rule..."
echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", SYMLINK+="zigbee"' | sudo tee /etc/udev/rules.d/99-zigbee.rules > /dev/null
sudo udevadm control --reload-rules && sudo udevadm trigger
if [ -e /dev/zigbee ]; then
    echo "Zigbee dongle found at /dev/zigbee -> $(readlink /dev/zigbee)"
else
    echo "Warning: Zigbee dongle not detected. Plug it in and run: sudo udevadm trigger"
fi

# ── App directory ──
APP_DIR=/opt/app/robot-dispatch
sudo mkdir -p "$APP_DIR"
sudo chown "$USER:$USER" "$APP_DIR"

cp docker-compose.yml "$APP_DIR/"
# z2m 容器啟動前的還原腳本（compose 以 ./z2m-restore.sh 掛進容器）。
cp z2m-restore.sh "$APP_DIR/"
mkdir -p "$APP_DIR/data" "$APP_DIR/mosquitto" "$APP_DIR/mosquitto/data" \
         "$APP_DIR/zigbee2mqtt" "$APP_DIR/data/z2m-snapshots" "$APP_DIR/data/app-snapshots"

# ── Mosquitto config ──
if [ ! -f "$APP_DIR/mosquitto/mosquitto.conf" ]; then
    cat > "$APP_DIR/mosquitto/mosquitto.conf" << 'CONF'
listener 1883
allow_anonymous true
persistence true
persistence_location /mosquitto/data/
log_dest stdout
CONF
fi

# ── Zigbee2MQTT config ──
# Prefer the dongle's stable by-id path (machine-bound, no udev dependency);
# fall back to the udev symlink when the dongle is not plugged in yet.
# adapter: ember for SONOFF ZBDongle-E (EmberZNet 7.4+); z2m 2.x deprecated ezsp.
ZIGBEE_PORT=$(ls /dev/serial/by-id/ 2>/dev/null | grep -i -m1 'sonoff\|zigbee' || true)
if [ -n "$ZIGBEE_PORT" ]; then
    ZIGBEE_PORT="/dev/serial/by-id/$ZIGBEE_PORT"
    echo "Zigbee dongle by-id: $ZIGBEE_PORT"
else
    ZIGBEE_PORT=/dev/zigbee
    echo "Warning: no dongle in /dev/serial/by-id — using /dev/zigbee (udev rule)"
fi
if [ ! -f "$APP_DIR/zigbee2mqtt/configuration.yaml" ]; then
    cat > "$APP_DIR/zigbee2mqtt/configuration.yaml" << CONF
mqtt:
  base_topic: zigbee2mqtt
  server: mqtt://mosquitto
serial:
  port: $ZIGBEE_PORT
  adapter: ember
frontend:
  port: 8080
advanced:
  log_level: info
permit_join: false
CONF
fi

# ── WiFi agent (host service, stdlib only) ──
echo "Installing WiFi agent..."
cp wifi-agent.py "$APP_DIR/"

# Polkit rule for NetworkManager access
sudo tee /etc/polkit-1/rules.d/50-sigma-wifi.rules > /dev/null << RULE
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager") === 0 &&
        subject.user === "$USER") {
        return polkit.Result.YES;
    }
});
RULE

sudo cp sigma-wifi.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable sigma-wifi

# ── HDMI kiosk: 開機自動全螢幕顯示操作畫面 ──
echo "Setting up HDMI kiosk..."
cp kiosk.sh "$APP_DIR/"
chmod +x "$APP_DIR/kiosk.sh"

# labwc 會「同時」執行 /etc/xdg/labwc/autostart 與使用者檔（非取代），
# 故此處只追加 kiosk 一行，不得複製系統項目（會跑出兩份 panel/desktop）
mkdir -p "$HOME/.config/labwc"
if ! grep -q kiosk.sh "$HOME/.config/labwc/autostart" 2>/dev/null; then
    echo "/usr/bin/lwrespawn $APP_DIR/kiosk.sh &" >> "$HOME/.config/labwc/autostart"
fi

# 雙 HDMI 鏡像：兩孔皆 1080p、位置重疊 (0,0) ＝ 同畫面（kanshi 依實際接孔套用；
# 全部斷線時 labwc 只剩虛擬 NOOP 輸出，不套任何 profile）
mkdir -p "$HOME/.config/kanshi"
cat > "$HOME/.config/kanshi/config" << 'KANSHI'
profile dual-mirror {
	output HDMI-A-1 enable mode 1920x1080 position 0,0
	output HDMI-A-2 enable mode 1920x1080 position 0,0
}
profile hdmi1-only {
	output HDMI-A-1 enable position 0,0
}
profile hdmi2-only {
	output HDMI-A-2 enable position 0,0
}
KANSHI
pkill -HUP kanshi 2>/dev/null || true

# 螢幕永不休眠（kiosk 常駐顯示）
if command -v raspi-config &> /dev/null; then
    sudo raspi-config nonint do_blanking 1
fi

# ── Desktop shortcut ──
DESKTOP_DIR="$HOME/Desktop"
if [ -d "$DESKTOP_DIR" ]; then
    cat > "$DESKTOP_DIR/robot-dispatch.desktop" << 'SHORTCUT'
[Desktop Entry]
Type=Link
Name=Robot Dispatch
Comment=Robot task dispatcher
Icon=applications-internet
URL=http://localhost:8530
SHORTCUT
    chmod +x "$DESKTOP_DIR/robot-dispatch.desktop"
    echo "Desktop shortcut created."
fi

echo ""
echo "=== Setup complete ==="
echo "Next steps:"
echo "  1. Verify Zigbee dongle: ls -la /dev/zigbee"
echo "  2. cd $APP_DIR && docker compose pull && docker compose up -d"
echo "  3. sudo systemctl start sigma-wifi"
echo "  4. 每台機器人 App 開啟「カチャカ API 有効化」並重開機（JupyterLab :26501 即可用，"
echo "     無需佈金鑰），確認 Playground 已安裝 kachaka_api"
