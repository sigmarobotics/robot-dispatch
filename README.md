# robot-dispatch

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

各種指令進來，轉成對機器人的呼叫。跑在現場的 Raspberry Pi 上，把實體按鈕、網頁操作與 API
送來的指令收進同一個佇列，派給機器人執行，並追蹤到任務結束。

A bridge from commands to robots: Zigbee buttons, a tablet web UI and an HTTP API go in; queued, tracked robot tasks come out. Runs on a Raspberry Pi. By [Sigma Robotics 西格瑪機器人](https://www.sigmabot.com.tw/).

- **目前支援：** Kachaka（可登記多台）。其他廠牌尚未支援。
- **斷線也能跑完：** 任務在派遣時整份交給機器人，在機器人上執行，途中 WiFi 中斷不影響移動；連得上時才回報進度。
- **到站確認：** 搖晃車身即確認（以 IMU 判斷來回次數，單向轉動不算），逾時自動續行。
- **語音：** 播放預先產生的音檔，Pi 與機器人都不需要語音服務的 API key。

本專案是 [sigma-button-controller](https://github.com/sigmarobotics/sigma-button-controller)（已封存）的後繼版本。

## 系統拓撲

```mermaid
graph TB
    subgraph Mac["設定用電腦"]
        PIPE["語音產生工具<br/>輸出 WAV"]
    end

    subgraph Site["現場網路（WiFi / LAN）"]
        subgraph Pi["Raspberry Pi 5（Docker Compose）"]
            APP["app（FastAPI + 前端）<br/>:8530"]
            SOUNDS[("data/sounds/<br/>音檔庫 WAV＋sidecar")]
            MQTT["mosquitto<br/>:1883"]
            Z2M["zigbee2mqtt<br/>:8531"]
            AGENT["wifi-agent（host systemd）<br/>:8001 nmcli"]
        end
        DONGLE["SONOFF Zigbee USB<br/>/dev/serial/by-id/…"]
        BTN["SONOFF SNZB-01 按鈕 ×N"]
        TABLET["操作員平板<br/>（瀏覽器 → :8530）"]
    end

    subgraph Robot["Kachaka 機器人 ×N（可進 WiFi 死區）"]
        subgraph PG["Playground 容器"]
            SCRIPT["route_executor.py ＋ _common.py<br/>＋ route_executor_config.json"]
        end
        GRPC["機上 gRPC :26400<br/>移動＋Sound API"]
        SCRIPT -->|"內部網路 100.94.1.1:26400<br/>（不經 WiFi）"| GRPC
    end

    PIPE -->|"scp WAV＋sidecar<br/>（一次性部署）"| SOUNDS
    BTN -.Zigbee.-> DONGLE --> Z2M --> MQTT --> APP
    TABLET -->|HTTP/WS| APP
    APP -->|"JupyterLab :26501 上傳執行器＋config.json＋音檔<br/>（需 WiFi，僅部署時）"| PG
    SCRIPT -->|"HTTP 回報進度<br/>（WiFi 可達時 best-effort）"| APP
    APP -->|Telegram 通知| TG["Telegram"]
    OP["操作員"] -->|搖晃車身確認| SCRIPT
```

## 功能

- **多站路線**：棚車（move_shelf）與地點（move_to_location）兩型態
- **路線循環/班次**：N 圈或無限循環（取消為止），回報帶圈數
- **IMU 搖晃確認**：到站搖晃車身即確認，逾時自動續行
- **到站/系統語音**：每站可綁音檔（未綁播系統「到站」預設）；出發/逾時/完成三系統語音；
  時序避讓機器人自身語音（見下節）
- **Zigbee 按鈕**：single/double/long 綁定完整動作集——派遣路線／取消執行中／
  回充電座／重置貨架位置／播放音檔／移動到位置／搬還對接放下貨架／執行捷徑；
  5 秒防抖（裝置重送與重複按壓不會雙重派遣）
- **忙碌檢查與佇列**：部署前經 JupyterLab 實測機器人上有無執行中執行器（**不 pre-kill**，
  絕不劫走跑到一半的路線）；忙碌則排隊、判讀不出／Jupyter 連不上則該趟標 failed；
  取消後 15 秒凍結窗擋掉遲到
  事件；背景 watcher（15s）出隊＋殭屍對帳（心跳斷 90s 且執行器已停 → 標 interrupted、
  釋放機器人）
- **斷電韌性快照**：zigbee2mqtt 三檔（`configuration.yaml`／`database.db`／
  `coordinator_backup.json`）與 `app.db` 各留 5 代原子世代快照，z2m 容器每次開機在
  entrypoint 內無條件蓋回最新一代——現場拔插頭關機不會清空 Zigbee 網路、按鈕不必重配；
  UI 可看世代狀態、手動存一代、下載最新一代帶走
- **Telegram 通知**：逾時／失敗／完成／部署失敗／中斷，同步寫入系統動作記錄；
  訊息以路線名稱（或自選點位清單）標示
- **Pi 固定 IP／WiFi 管理**：UI 掃描連線、自動連線開關、救援熱點開關、靜態 IP
- **平板優先 UI**：Sigma Robotics Design System 2026（Ink/Paper/Red/Navy，系統字型堆疊）

## 語音系統

音檔在設定用的電腦上先產生好（任何能輸出 WAV 的工具都可以），
Pi 與機器人**不生成、不持有 API key**：

```mermaid
sequenceDiagram
    participant Mac as 設定用電腦
    participant Pi as Pi（音檔庫）
    participant R as 機器人

    Mac->>Mac: 產生 WAV
    Mac->>Pi: scp name.wav + name.json（設定階段，一次性）
    Note over Pi: UI 綁定：每站音檔／系統語音<br/>（出發、到站預設、逾時、完成）
    Pi->>R: 派遣時經 JupyterLab contents API 推 WAV<br/>至 /home/kachaka/kiosk_sounds/（每次重推）
    R->>R: 執行器啟動以內容雜湊命名（stem-sha1[:8]）冪等 AddSound
    R->>R: 事件點 PlaySound（機上 gRPC，離線可用）
```

播放時序（機器人在每個移動指令開始會用日文自報目的地、到站會發提示音）：

- **出發／逾時／完成**：播畢我們的音檔（腳本依內嵌秒數等待）**才送出下一個移動指令**
- **到站**：先等 1 秒讓機器人自身提示音結束，再播到站語音

## Port 配置

| Host Port | 服務 |
|---|---|
| 8530 | app（FastAPI＋前端） |
| 8531 | zigbee2mqtt Web UI |
| 1883 | mosquitto |

## 開發

```bash
uv venv .venv && uv pip install -r requirements.txt
PYTHONPATH=src/backend .venv/bin/uvicorn main:app --port 8530 --reload
.venv/bin/pytest tests/ -v          # 單元/整合測試
npx playwright test                  # E2E（自帶 mock deployer 伺服器）
```

Docker：

```bash
docker compose up --build
curl http://localhost:8530/api/health
```

環境變數：`DB_PATH`（預設 `data/app.db`）、`SOUNDS_DIR`（預設 `data/sounds`）、
`MQTT_HOST/MQTT_PORT`、`WIFI_AGENT_URL`、`OFFLINE_MOCK_DEPLOYER=1`（測試用假部署）、
`Z2M_DATA_DIR`／`Z2M_SNAPSHOT_DIR`／`APP_SNAPSHOT_DIR`（快照來源與世代目錄，未設＝該
快照停用）。

## 部署（Pi）

映像由 GitHub Actions 建置推至 `ghcr.io/sigmarobotics/robot-dispatch`
（multi-arch：amd64/arm64）。

1. 首次：`deploy/setup.sh`（Docker、`daemon.json` 子網＋`local` log driver、
   persistent journal、udev、wifi-agent systemd、HDMI kiosk 自動全螢幕、
   z2m/mosquitto 設定骨架、快照世代目錄 `data/z2m-snapshots`／`data/app-snapshots`）。
   **不再產生／佈署任何 SSH 金鑰**。`zigbee2mqtt/configuration.yaml` 的 `serial.port`
   為 dongle 的 `/dev/serial/by-id/` 路徑——**每支 dongle 不同，部署新機需替換**。
2. 更新：**先把 compose 與還原腳本同步上去，再拉 image**。setup.sh 是把檔案「複製」
   到 `$APP_DIR`（不是在 Pi 上 git checkout），只 `docker compose pull` 的話 Pi 上跑
   的仍是舊 compose——z2m 不會釘版、不會有開機還原 entrypoint、app 也拿不到三個快照
   env，整套斷電韌性靜默失效。
   ```bash
   cd <repo>/deploy && ./setup.sh          # 或至少：
   # cp deploy/docker-compose.yml deploy/z2m-restore.sh /opt/app/robot-dispatch/
   cd /opt/app/robot-dispatch
   docker login ghcr.io          # 需 read:packages 權限的 token
   docker compose pull && docker compose up -d
   ```
   `z2m-restore.sh` 缺檔時 dockerd 會把掛載點建成**目錄**，entrypoint 的還原被
   `|| echo` 吃掉、z2m 照常啟動——下一次拔插頭就是全場按鈕重配，所以這一步不能省。
   zigbee2mqtt 釘在 `2.14.1`：compose 覆寫 entrypoint（開機還原）會清掉 image 的
   CMD，`command:` 寫回的是該版實測值——**換版必須重新確認 CMD**。
3. 音檔部署：產生音檔後
   `scp <name>.wav <name>.json <user>@<pi>:/opt/app/robot-dispatch/data/sounds/`。
4. 換 Zigbee dongle（或 SD 卡移到新板後 dongle 不同）：`serial.port` 是 by-id 路徑，
   直接改 `configuration.yaml` 會在 z2m 下次啟動時被最新一代快照蓋回，所以要讓新設定
   先成為最新一代：
   ```bash
   cd /opt/app/robot-dispatch
   docker compose stop zigbee2mqtt                      # 停掉 crash loop，免得還原蓋回
   sudo sed -i "s#port: /dev/serial/by-id/.*#port: /dev/serial/by-id/$(ls /dev/serial/by-id/ | grep -i sonoff | head -1)#" zigbee2mqtt/configuration.yaml
   curl -s -X POST 'localhost:8530/api/snapshot/take?target=z2m'   # 新設定入代
   docker compose start zigbee2mqtt                     # 還原新代 → ember 依 coordinator_backup.json 在新協調器重建同一網路
   ```
   實測（2026-09-09）：兩顆已配對 SNZB-01P 免重配，啟動即回報電量。

   z2m 網頁（:8531）改設定（`log_level`／`availability` 等，裝置清單沒變）也會自動
   入代——`bridge/info` 與 `bridge/devices` 同為快照觸發點，不必手動打 take。

## API 契約

見 [`docs/api-contract.md`](docs/api-contract.md) — 前端與後端都以它為準。

## 機器人前置需求

1. 機器人 App 開啟「カチャカ API 有効化」並重開機——之後 JupyterLab
   （`http://<robot-ip>:26501`，密碼 `kachaka`）即可用，**機器人上不需要佈任何金鑰**。
2. Playground 容器需安裝 `kachaka_api`（未裝則執行器立即 crash）；語音播放需
   **≥ 3.17**（Sound API）。
3. UI「機器人」頁的「Playground 檢查」按鈕一次回答這兩件事
   （`POST /api/robots/{id}/test-playground`：Jupyter 通不通、`kachaka_api` 版本）。

## 授權

程式碼採 [Apache License 2.0](LICENSE)。Sigma Robotics 名稱與 logo 不在授權範圍內。
