#!/bin/sh
# HDMI kiosk：等 app 健康後以全螢幕 Chromium 顯示操作畫面
# 由 ~/.config/labwc/autostart 以 lwrespawn 啟動（崩潰自動重啟）
URL=http://localhost:8530/
until curl -sf -o /dev/null "$URL"; do
    sleep 2
done
PROFILE="$HOME/.config/chromium-kiosk"
mkdir -p "$PROFILE"
# 硬斷電後 Chromium 會記錄異常結束，先改回正常避免「還原頁面」列
PREFS="$PROFILE/Default/Preferences"
if [ -f "$PREFS" ]; then
    sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"Crashed"/"exit_type":"Normal"/' "$PREFS"
fi
exec /usr/bin/chromium --kiosk "$URL" \
    --user-data-dir="$PROFILE" \
    --no-first-run --noerrdialogs --disable-infobars \
    --disable-session-crashed-bubble --hide-crash-restore-bubble \
    --autoplay-policy=no-user-gesture-required \
    --password-store=basic
