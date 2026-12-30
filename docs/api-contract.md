# robot-dispatch — API 契約（v1）

前端與後端皆以本文件為準。所有端點掛在 `/api` 前綴下（WS 除外）。
變更本契約需同步更新前端、測試與本文件。

## 系統

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/health` | — | `{ok: true, mqtt_connected: true\|false\|null}`（`null`＝未啟用 MQTT） |
| GET | `/api/system/info` | — | `{host, url, wifi_ip, eth_ip}`（url 用 host port 8530） |

## Robots（精簡 registry）

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/robots` | — | `[{id, name, ip, enabled, created_at, active_run_id\|null, online:true\|false\|null}]` |
| POST | `/api/robots` | `{name, ip}` | 201 `{ok, id}` |
| PUT | `/api/robots/{id}` | `{name, ip}` | `{ok}` |
| DELETE | `/api/robots/{id}` | — | `{ok}` |
| POST | `/api/robots/{id}/ping` | — | `{ok, serial, pose}` 或 `{ok:false, error}` |
| GET | `/api/robots/{id}/locations` | — | `{ok, locations:[{id, name, type}]}` |
| GET | `/api/robots/{id}/shelves` | — | `{ok, shelves:[{id, name}]}` |
| POST | `/api/robots/{id}/test-playground` | — | `{ok:true, jupyter:true, kachaka_api:"<ver>"}`；Jupyter 通但缺套件 `{ok:false, jupyter:true, kachaka_api:null, error}`；連不上 `{ok:false, jupyter:false, error}` |

備註：`online` 是 TCP `:26400` 活性探測的結果（待命／執行中／離線三態的第三態）；
`null`＝尚未探測，UI 視為在線。ping/locations/shelves 走 kachaka-sdk-toolkit 查詢（executor），機器人需在線；
離線執行本身不需要 Pi↔robot gRPC。`test-playground` 走機器人 JupyterLab（`:26501`，
密碼 `kachaka`）登入後在 terminal 內 `import kachaka_api`——現場前置只剩「機器人 App
開啟『カチャカ API 有効化』並重開機」與「Playground 有 kachaka_api ≥ 3.17」兩項，
不需要在機器人上佈任何金鑰。

## 路線範本

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/routes/templates` | — | `[{id, name, route_type, shelf_name, stops, default_timeout, loop_laps, pinned_robot_id, created_at}]` |
| POST | `/api/routes/templates` | 見下方 body | 201 `{ok, id}` |
| PUT | `/api/routes/templates/{id}` | 同 POST | `{ok}` |
| DELETE | `/api/routes/templates/{id}` | — | `{ok}` |

Body 範例：

```json
{
  "name": "晨間補貨",
  "route_type": "shelf",
  "shelf_name": "S01",
  "stops": [{"name": "護理站A", "timeout_sec": 90}, {"name": "護理站B"}],
  "default_timeout": 120,
  "loop_laps": 3,
  "pinned_robot_id": null
}
```

驗證規則：`route_type ∈ {shelf, location}`；`route_type='shelf'` ⇒ `shelf_name` 必填；
`loop_laps >= 0`（0 = 無限圈，直到取消）；`stops` 非空。

stops 項目可帶 `sound`（選填，`^[A-Za-z0-9_-]{1,64}$`）：到站語音的**音檔庫名稱**。
派遣時 Pi 端查表 `data/sounds/<sound>.wav`（缺檔／非法名稱→略過該音、照常派遣），
WAV 隨腳本經 JupyterLab contents API 推到機器人 `/home/kachaka/kiosk_sounds/<stem>.wav`
（每次部署重推，不信任機器人殘留——韌體更新會清空 `/home/kachaka`）；執行器啟動時
以內容雜湊命名（`<stem>-<sha1[:8]>`）冪等 AddSound，到站經機上 gRPC 播放——離線可用，
不打斷移動。**Pi 不做 TTS 生成**：音檔一律由工程師在 Mac 以
robot-voice pipeline 生成後 scp 至 Pi `data/sounds/`（`<name>.wav`＋選填 `<name>.json`
sidecar：`{label, text, langs, seconds}`）。

## 語音庫（Sounds）

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/sounds` | — | `[{name, label, text, langs, seconds, size_bytes, modified_at}]`（掃 `data/sounds/`，sidecar 缺欄位時 label=name、seconds 讀 WAV header） |
| GET | `/api/sounds/{name}/audio` | — | `audio/wav`（試撥用；非法名 400、缺檔 404） |

系統語音（到站預設／出發／逾時／完成，隨每次派遣一併部署）綁定存於 settings：

| Method | Path | Request | Response |
|---|---|---|---|
| GET/PUT | `/api/settings/system-sounds` | `{arrival, departure, timeout, completed}`（值＝音檔名或 null） | GET 回同形狀；PUT 回 `{ok, ...}`（非法名 400） |

`arrival` 為**每站預設**：stops 未帶 `sound` 的站播它；站上自選音檔即覆蓋。

播放時序（避開機器人自身語音，2026-07-11）：`departure`/`timeout`/`completed`
播畢（腳本依內嵌 `seconds` 等待）才送出下一個移動指令——因為機器人在每個移動
指令開始時會用日文自報目的地；到站則先等 1 秒讓機器人自身「叮」聲結束再播。

## 派遣與執行

| Method | Path | Request | Response |
|---|---|---|---|
| POST | `/api/routes/dispatch` | `{template_id, loop_laps?, pinned_robot_id?}` 或 inline `{stops, route_type, shelf_name?, default_timeout?, loop_laps?}` | `{ok, run_id, robot_id, status}`（status：`offline_running` 或 `queued`；部署失敗 HTTP 200 回 `{ok:false, error, run_id, robot_id}`——run 已建立標 failed，前端可追蹤；輸入錯誤（範本不存在／無 stops／未設定 `pi-url`）才回 400） |

派遣時序（多機器人）：

- **回報位址是派遣的前置條件**：`settings/pi-url` 是空的時候，`dispatch()` 在建 run
  之前就擋下，回 HTTP 400 `{"detail": "未設定回報位址：請至設定頁「系統」填入 Pi 在機器人網段的 http://<ip>:8530"}`
  ——沒有回報位址的 run 派出去只會變成後台一筆零回報、追不回來的殭屍。排隊期間位址被
  清空也算數：出隊部署前再守一次，那時 run 已經存在，改走 `failed` 路徑（Telegram＋系統紀錄）。
- **入列與挑機**在 `asyncio.Lock` 臨界區內做：輪派挑一台（排除執行中、`stuck`、
  liveness 明確離線者），釘機的 run 只等自己那台；沒機器人可用即入 FIFO 佇列
  （`route:queued`）。
- **釘機（`pinned_robot_id`）只活在記憶體**：執行期記在佇列裡，重啟後只有
  `route_templates.pinned_robot_id` 撿得回來——派遣時臨時指定（body 的 `pinned_robot_id`
  覆蓋範本值）的釘機不落 DB，後端重啟後那筆排隊中的 run 退回輪派。
- **部署前不 pre-kill**：先問機器人上有沒有活著的執行器（JupyterLab terminal 內
  `pgrep`，兩支執行器 pattern 都算——同一台機器人可能同時被kiosk 使用）。
  三態：忙碌 → run 塞回**佇列頭**（絕不劫走跑到一半的路線）；空閒 → 部署；
  **判讀不出／Jupyter 連不上 → 這一趟標 `failed`**（Telegram＋系統紀錄，不重排）。
  「不可達 ≠ 空閒」在這裡只保證不會把它當成空閒硬派下去，不是留在佇列裡無限重試
  ——部署當下問不到機器人就沒有東西好等（kiosk 語意，與已退場的 SSH 版一致）。
- **「不可達→視為未知，一律不動作繼續等」只適用 watcher 對帳**（下一條）：那時任務
  已經在機器人上跑，問不到就不判它的生死；部署當下問不到是另一回事，見上一條。
- **部署中取消不復活**：`mark_running` 以 rowcount 守衛，部署完成時若該 run 已被
  取消即改送 `signal_cancel`，不會被寫回 `offline_running`。
- **取消凍結窗 15 秒**（per-robot，`time.monotonic()`）：被取消的 run 的遲到事件在
  窗內丟棄，避免 re-seed 殭屍 active；取消 K1 不會凍住 K2 的回報。
- **watcher 每 15s** 對帳：心跳（`last_report_at`）斷超過 **90s** 才去問機器人，
  執行器已停 → 標 `interrupted`、釋放機器人、出隊下一筆＋Telegram 通知；不可達 → 不動。
- **`run_max_duration_s`**（settings，預設 `0`＝停用）：超限即標 `failed` 並強停執行器；
  停不掉的機器人進 `stuck`（凍結該機出隊）＋Telegram 告警。`loop_laps=0`（無限圈）一律跳過。

按鈕綁定的一次性「移動」動作在該機器人有 active route 時拒絕（避免 cancel_all 劫走
路線）；`play_sound` 不受限。

| POST | `/api/routes/runs/{run_id}/cancel` | — | `{ok}`（執行中：DB 標 `cancelled`＋對機器人送**一次** SIGTERM 讓執行器自行收尾歸位；排隊中的直接出隊） |
| GET | `/api/routes/runs` | — | active runs：`[{id, template_id, robot_id, route_type, shelf_name, stops, default_timeout, total_laps, current_lap, current_stop, status, started_at, last_report_at}]` |
| GET | `/api/routes/runs/{run_id}` | — | run 欄位＋`stop_logs:[{lap, stop_index, location_name, arrived_at, confirmed_at, confirmed_by, timed_out, departed_at}]` |
| GET | `/api/routes/history?page&per_page` | — | `{runs:[...含 total_laps/current_lap/last_report_at], total, page, per_page}` |
| GET | `/api/routes/dispatcher/status` | — | `{queue_length, queue, active, last_assigned, stuck}` |

`active` 是 `{robot_id: run_id}`；`stuck` 是 `{robot_id: executor}`（執行器停不掉的
機器人，出隊對它凍結直到它真的空了）。

run status 值：`queued`｜`offline_running`｜`completed`｜`failed`｜`cancelled`｜`interrupted`。

## 機器人回報（executor → Pi）

| Method | Path | Request | Response |
|---|---|---|---|
| POST | `/api/routes/offline/report?t=<token>` | `{run_id, event, stop_index?, lap?, timestamp?, error?, shelf_at?, zone?}` | `{ok:true}`；被丟棄時 `{ok:false, error:"stale run"}` |

event 值：`lap_started`｜`moving`｜`arrived`｜`shake_confirmed`｜`timeout`｜
`lap_completed`｜`completed`｜`failed`｜`shelf_left_behind`。每筆 report 都更新
`route_runs.last_report_at`（＝心跳）。`completed`/`failed` 為終態，釋放機器人並觸發出隊。

被丟棄的回報一律回 `{"ok": false, "error": "stale run"}`（HTTP 仍是 200——回報是
best-effort，不讓機器人端為此重試）。守衛跑在帳本查詢之前，所以 **unknown run_id**
（查無此 run）與**已收束／取消凍結窗內的遲到事件**是同一個回應；舊字串
`"Run not found"` 只剩「守衛放行之後 run 才被刪掉」這種競態看得到。

`failed` 專用欄位：`error`（中止原因）、`shelf_at`（貨架最後已知位置）——Telegram 文案
為「⚠️ 執行失敗：`<error>`，貨架留在「`<shelf_at>`」」。

`shelf_left_behind` 是**只通知不進帳本**的事件（`zone`＝貨架被就地放下的區域）：取消
收尾歸位失敗時只有這一則講得出貨架在哪，故它不過取消凍結窗、不續心跳、不改 run 狀態，
只發 Telegram＋系統紀錄＋WS。

`?t=` 是回報驗證 token（`executor_config` 在部署時寫進 `report_url`）。灰度規則：
settings 沒有 token 時一律放行；token 不符但 `ingest_token_required=false` 時只記
warning 照收（升級瞬間在途的舊腳本不會整批被擋、心跳不會斷）；`required=true` 才回
401 `{"detail": "invalid ingest token"}`。

收尾語意（2026-07-30）：所有 lap 跑完後的 `return_shelf`／`return_home` 各自最多重試
`settings/offline-route.return_retries` 次（間隔 5 秒）。只要有一步用盡重試仍失敗，
腳本回報 **`failed`** 而非 `completed`——貨架被留在半路或機器人沒回充電座時不會顯示成完成。
`kachaka_api` 命令失敗是回傳 `Result(success=False, error_code)` 而非拋異常，故重試判斷
以 `.success` 為準，只有傳輸層錯誤才走例外路徑。

## 按鈕與綁定

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/buttons` | — | `[{id, ieee_addr, name, paired_at, battery, last_seen}]` |
| PUT | `/api/buttons/{id}` | `{name}` | `{ok}` |
| DELETE | `/api/buttons/{id}` | — | `{ok}` |
| POST | `/api/buttons/pair` | — | `{ok}`（permit_join 120s） |
| POST | `/api/buttons/pair/stop` | — | `{ok}` |
| GET | `/api/bindings/{button_id}` | — | 見下方 |
| PUT | `/api/bindings/{button_id}` | 同 GET 形狀 | `{ok}`（delete-and-reinsert 三個 trigger slot） |

Bindings 形狀（V2）：

```json
{
  "button_id": 3,
  "bindings": {
    "single": {"action": "dispatch_route", "params": {"template_id": "..."}, "enabled": true},
    "double": {"action": "return_home", "params": {"robot_id": "K1"}, "enabled": true},
    "long": {"action": "play_sound", "params": {"robot_id": "K1", "sound": "arrival_a"}, "enabled": true}
  }
}
```

動作全集與 `params` 必填鍵：

| action | params 必填 | 說明 |
|---|---|---|
| `dispatch_route` | `template_id` | 經 dispatcher（輪派/佇列） |
| `cancel_active` | —（`robot_id` 選填，缺＝全取消） | 經佇列；帳本沒有 active 時**仍對機器人送一次停止訊號**，但**只送 route 執行器**（不動同機 kiosk 的互動任務）——上一次開機殘留的路線腳本要真的被停下。無 active 那條是背景送出、立即返回 `{ok, cancelled: [], signalled: [robot_id...]}`（按鈕的 MQTT handler 等不起 N 台 Jupyter 來回） |
| `return_home` | `robot_id` | 一次性動作（toolkit fire-and-accept） |
| `move_to_location` | `robot_id`, `location` | 〃 |
| `move_shelf` | `robot_id`, `shelf`, `location` | 〃 |
| `return_shelf` | `robot_id`（`shelf` 選填） | 〃 |
| `dock_shelf` / `undock_shelf` | `robot_id` | 〃 |
| `reset_shelf` | `robot_id`, `shelf` | reset_shelf_pose |
| `start_shortcut` | `robot_id`, `shortcut_id` | 〃 |
| `play_sound` | `robot_id`, `sound`（音檔庫名） | 上傳冪等（內容雜湊）後播放 |

一次性動作由 Pi 端 toolkit 直呼：gRPC 指令送達（accepted）即返回，機器人自主完成
——路線執行仍走 Playground 腳本。驗證失敗回 400。
另有 `GET /api/robots/{id}/shortcuts` → `{ok, shortcuts:[{id, name}]}` 供綁定 UI 下拉。

## 記錄與設定

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/logs?page&per_page` | — | action_logs（join 按鈕名稱） |
| GET/PUT | `/api/settings/notify` | `{bot_token, chat_id}` | `{ok, enabled}` |
| POST | `/api/settings/notify/test` | — | `{ok}`（實發 Telegram） |
| GET/PUT | `/api/settings/pi-url` | `{url}` | `{ok, url}`（執行器回報位址） |
| GET/PUT | `/api/settings/grpc-address` | `{address}` | `{ok, address}`（預設 `100.94.1.1:26400`） |
| GET/PUT | `/api/settings/offline-route` | `{return_retries, reset_shelf_before_move}` | `{ok, return_retries, reset_shelf_before_move}`（`return_retries` 0–10，預設 2，超界 400；`reset_shelf_before_move` 預設 false） |
| GET | `/api/settings/ingest` | — | `{required, token_tail}`（`token_tail`＝`…abcd`，token 本身不外露） |
| PUT | `/api/settings/ingest` | `{required}` | `{ok, required}` |
| GET/PUT | `/api/settings/system-sounds` | 見「語音庫」節 | 同上 |

`ingest_token` 本身**不開放 API 修改**：換掉會讓在途腳本的回報全被擋。它在首次啟動時
以 `uuid4().hex` 落地，之後只由部署管道下發給機器人。開關 `required` 的正確順序是
「確認機器人端腳本都帶 token 之後」才切 true。

無端點、只存在 `settings` 表的鍵：`run_max_duration_s`（run 絕對上限秒數，預設 `0`＝
停用；`0` 或無限圈路線一律跳過），啟動時載入 TaskQueue。

## 快照（斷電韌性）

現場靠拔插頭關機，SD 卡上的檔案會被寫到一半。兩個世代快照實例：

| target | 快照內容 | 來源目錄 | 世代目錄 |
|---|---|---|---|
| `app` | `app.db`（`VACUUM INTO`，取一致快照不鎖線上寫入） | `dirname(DB_PATH)` | env `APP_SNAPSHOT_DIR` |
| `z2m` | `configuration.yaml`＋`database.db`＋`coordinator_backup.json` | env `Z2M_DATA_DIR`（唯讀掛載） | env `Z2M_SNAPSHOT_DIR` |

env 未設＝該實例停用（`status().enabled=false`）。保留 5 代，內容與上一代相同即不存。

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/snapshot/status` | — | `{app: <status>, z2m: <status>}` |
| POST | `/api/snapshot/take?target=app\|z2m` | —（不給 target ＝兩個都存） | `{<target>: {ts, reason, gen}\|null}`（null＝內容沒變或未啟用；target 非法 400） |
| GET | `/api/snapshot/download?target=app\|z2m` | — | `application/gzip`（最新一代 tar.gz；沒有快照 404、target 非法 400） |

`<status>` 形狀：

```json
{
  "enabled": true,
  "last_snapshot": {"ts": 1757400000, "reason": "manual", "gen": "gen-1757400000123"},
  "generations": 5,
  "last_error": null,
  "last_restore": {"ts": 1757390000, "gen": "gen-1757300000456",
                   "files": ["configuration.yaml", "database.db"]}
}
```

ts 一律 epoch 秒（時區換算交給前端）；`gen` 是世代目錄名 `gen-<epochms>`（字典序＝時間序）。
`reason` 值：app 為 `data_changed`／`periodic`／`manual`，z2m 為 `startup`／`devices_changed`／`manual`。

觸發點：z2m 收到 `bridge/devices` 即去抖 5 秒存一代；app 在 robots／templates／bindings／
buttons／settings 的寫入端點成功後去抖 5 秒存一代，另有 24h 週期。

`last_restore` ＝還原端寫的最後一行 `restore-log.jsonl`（`{ts, gen, files}`）。還原不在
app 裡做，而是包在 z2m 容器自己的 entrypoint（`deploy/z2m-restore.sh`）——compose 的
one-shot 服務在 Pi 重開機時不會被重跑——每次開機無條件蓋回最新完整代。日誌落在 z2m
資料目錄：容器內 `/app/data/restore-log.jsonl`，repo 內即 `zigbee2mqtt/restore-log.jsonl`
（已入 `.gitignore`）；app 從唯讀掛載的 `Z2M_DATA_DIR` 讀它。

## WiFi / 網路（proxy → host wifi-agent :8001）

既有：`GET /api/wifi/status`、`GET /api/wifi/connections`、
`POST /api/wifi/scan | connect | autoconnect | connection/delete | hotspot/start | hotspot/stop`

新增（固定 IP）：

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/api/wifi/ipconfig?interface=eth0\|wlan0` | — | `{interface, method:"auto"\|"manual", address:"192.168.1.50/24", gateway, dns:[...], connection_name}` |
| POST | `/api/wifi/ipconfig` | `{interface, method, address?, gateway?, dns?}` | `{ok, message}`（先回應，約 1s 後背景 reapply） |

## WebSocket

`WS /ws` — 事件（`{"event": "...", "data": {...}}`）：

| Event | Payload | 時機 |
|---|---|---|
| `route:offline_started` | `{run_id, robot_id}` | 部署成功 |
| `route:queued` | `{run_id}` | 無空閒機器人 |
| `route:offline_report` | `{run_id, event, stop_index, lap, timestamp}` | 每筆機器人回報 |
| `route:cancelled` | `{run_id}` | 取消 |
| `button:activity` | `{ieee_addr, trigger, battery, last_seen}` | 按鈕按下 |
| `action_executed` | `{button_id, trigger, action, result}` | 綁定觸發後 |
| `device_paired` | `{id, ieee_addr, name, paired_at}` | 配對成功 |
| `pair_started` / `pair_stopped` | `{timeout}` / `{}` | 配對開關 |
| `mqtt:state` | `{connected}` | MQTT 連線變化 |
