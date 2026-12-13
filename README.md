# Raspberry Pi Arduino 控制端

Raspberry Pi 側的 Flask 應用：接收來自 PC / 網頁控制端的 HTTP 指令，透過 USB 序列埠轉發給
Arduino，控制一台車：Camera lift、Ceiling（前 / 後）、Dixie、HAT、Table（前 / 後）共 5 種、7 台。

這個應用主要是 Arduino 的 API 端點，是網頁/PC 控制端跟實體機構之間唯一的橋樑。

另外在 **`http://<Pi 的 IP>:5000/`** 有一個**唯讀的本機網頁**（英文介面，風格同 PC 的 Motion Control Center），
只用來看這一台 Pi：Arduino 連線狀態、機台名稱、最近一次心跳、序列埠設定，以及最近 50 個指令和 Arduino 的回應
（`/api/log`，不論從哪裡送的）。**它不能送任何指令**：會動機構的操作只在 PC 控制中心做（同一套確認視窗與鎖定）。
控制中心 Devices 頁的 **Pi page ↗** 會在新分頁開啟這個網頁。**同一台 Pi 同時只跑一個指令**，不論指令來自 PC、ACQUA
還是腳本：前一個還沒結束時，後來的會立刻收到 `409`，PC 端顯示 **Busy**。

**沒接 Arduino 也能啟動**：容器、API、本機網頁照常運作，狀態顯示 No Arduino；插上 Arduino 後
下一個請求就會自動連上，不需要重啟或重建容器。

**這份文件是給負責網頁/PC 控制端開發的人看的**——你不需要知道序列埠怎麼開、
怎麼解析多行回應，只需要照下面「API 端點」與「Arduino 指令表」呼叫 HTTP API 就好。

## 系統架構

```
PC：Motion Control Center (port 5001) + Beszel hub (port 8090)
        │  HTTP API                         ▲ WebSocket（健康資料，選用）
        ▼                                   │
Raspberry Pi ── docker compose ─────────────┼───────────────────────────
  ├── arduino-controller (Flask, port 5000)  ← 這個 repo：API + 唯讀本機網頁
  │       │  Serial over USB (115200)       │
  │       ▼                                 │
  │   Arduino（這台 Pi 控制的那台車的韌體，.env 的 CART）
  └── beszel-agent（選用，回報 CPU / 記憶體 / 溫度）
```

### 檔案結構

```
app.py               Flask：API 端點 + 唯讀本機網頁路由，序列埠協定處理
commands.py          韌體指令表（按鈕、逾時、Home all 順序，依 CART 分 5 種車）——PC 控制中心從 /api/commands 讀它
templates/index.html 唯讀本機網頁（英文介面）：狀態 + 最近的指令，不能送指令
static/style.css     樣式（PC 控制中心樣式的複本，兩邊外觀一致）
static/app.js        本機網頁的前端邏輯（只讀 /api/status、/api/log）
tests/               pytest，用假的序列埠模擬韌體
docker-compose.yml   arduino-controller + 選用的 beszel-agent
.github/workflows/   CI：跑測試、build arm64/amd64 image 推到 GHCR
.env.example         每台 Pi 的設定範本
```

> 多台 Pi 建議用 PC 專案的 Ansible（`../pc-led-controller/deploy/ansible/`）一次部署，
> 見「部署到多台 Pi」。下面的手動步驟適合單台或除錯。

---

## 快速開始

### 需要的硬體

- Raspberry Pi（3B+ 或更新）
- 一台車的 Arduino（每台 Pi 接一片，`.env` 的 `CART` 要填對那台車）
- USB 線連接 Pi 和 Arduino
- Pi 與 PC 在同一個區域網路

### 步驟 1：準備 Pi 環境（每台新的 Pi 第一次做一次）

這一步決定 Docker 容器能不能正常上網。**照順序做完並通過最後的驗證再往下**，可以避免後面 build 時卡在「pip 裝不了套件」的網路坑。

```bash
sudo apt update

# 1a. 安裝 iptables —— Docker 靠它建立容器對外的網路（NAT）規則。
#     Raspberry Pi OS trixie / Debian 13 預設可能只有 nftables、缺 iptables，
#     少了它 Docker 的容器會完全連不出網路。
sudo apt install -y iptables

# 1b. 用官方腳本安裝最新版 Docker。
#     不要用 apt 的 docker.io（trixie 上版本偏舊，nftables 環境容易出容器網路問題），
#     官方腳本裝的是最新穩定版，並附帶正確的 systemd 設定。
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh

# 1c.（選用）把自己加進 docker 群組，之後不用每個指令都 sudo。登出再登入才生效。
sudo usermod -aG docker $USER

# 1d. 驗證容器網路正常 —— 這步通過再往下。
#     會印出一個 IP（如 151.101.0.223）代表容器能解析並連到外網。
docker run --rm python:3.11-slim python -c "import socket; print(socket.gethostbyname('pypi.org'))"
```

> 若 1d 沒印出 IP、而是 `Temporary failure in name resolution` 或卡住，
> 代表容器網路不通，跳到「故障排除 → 容器連不上網路 / build 裝不了套件」照做，修好再回來。

### 步驟 2：部署應用

```bash
# 2a. 取得程式碼
git clone <這個 repo>
cd pi-arduino-connection-test-0717

# 2b. 建立這台 Pi 的專屬設定
cp .env.example .env
nano .env                 # 至少要改 PI_ID

# 2c. 啟動（第一次會自動 build image）
sudo docker compose up -d

# 2d. 查看日誌（確認 Arduino 有連上）
sudo docker compose logs -f
```

啟動成功的話，日誌會出現：

```
[pi-01] Connecting to Arduino on /dev/ttyUSB0 at 115200...
[pi-01] Arduino Connected!
```

### 替代方案：不用 Docker 直接執行

不想用 Docker 的話，跳過上面步驟 1、2，直接跑：

```bash
pip3 install -r requirements.txt

# 需要序列埠權限，加完要重新登入才生效
sudo usermod -a -G dialout $USER

PI_ID=pi-01 python3 app.py
```

在 Windows PC 上開發測試也可以這樣跑，序列埠填 COM 名稱（裝置管理員 → 連接埠）：

```powershell
$env:SERIAL_PORT="COM3"; $env:PI_ID="pi-test"; python app.py
```

> 直接執行時**不會讀 `.env` 檔**（那是 Docker Compose 的功能）。
> 設定要直接帶在指令前面，或用 `export` 設成環境變數。
> 另外此時連接埠固定是 5000，`HOST_PORT` 只對 Docker 有效。

---

## 設定

**所有設定都集中在 `.env`，不需要改程式碼或 `docker-compose.yml`。**

| 變數 | 說明 | 預設值 |
|---|---|---|
| `PI_ID` | 這台 Pi 的識別碼。多台務必各自不同，且要跟 PC 端新增裝置時填的 Device ID 一致（健康監控也用它當名稱） | `pi-001`（`.env.example` 範例為 `pi-01`） |
| `CART` | 這台 Pi 控制的車：`camera-lift` / `ceiling` / `dixie` / `hat` / `table`。決定 `/api/commands` 給哪一份指令表（網頁顯示哪些按鈕），見 `commands.py` 的 `CARTS`。**必填**，沒填或填錯服務會拒絕啟動 | （無） |
| `SERIAL_PORT` | Arduino 接在哪個序列埠 | `/dev/ttyUSB0` |
| `BAUD_RATE` | 鮑率，必須與 Arduino 韌體 `Serial.begin()` 的數字一致 | `115200` |
| `HOST_PORT` | 對外開放的連接埠，PC 端連這個（**僅 Docker 有效**） | `5000` |
| `COMMAND_TIMEOUT` | 單一指令最長容許耗時（秒）。天車韌體的校正/歸位指令是阻塞的，真機低速模式單趟可能超過 30 秒。PC 控制中心從 `/api/status` 讀這個值，不用在 PC 端另外設定 | `130` |
| `MAX_COMMAND_TIMEOUT` | 單一請求的 `timeout` 欄位上限（秒） | `300` |
| `PI_IMAGE` | 選用。用 CI 建好的 image（例如 `ghcr.io/frank931023/pi-arduino-connection-test-0717:main`）取代在 Pi 上 build | 空（在 Pi 上 build） |
| `COMPOSE_PROFILES` | 選用。設成 `monitoring` 才會一併啟動 beszel-agent | 空（不啟動） |
| `BESZEL_HUB_URL` / `BESZEL_KEY` / `BESZEL_TOKEN` | 選用。健康監控用，直接複製 PC 控制中心 **⚙** 給的值，見「健康監控」 | 空 |

改完重啟即可生效：

```bash
sudo docker compose up -d
```

### 為什麼設定放在 `.env`

`.env` **不進版控**（見 `.gitignore`），所以每台 Pi 有自己的值，而 `docker-compose.yml` 在所有 Pi 上完全相同。這代表：

```bash
git pull && sudo docker compose up -d --build
```

更新程式時**永遠不會跟你這台的設定衝突**。設定若寫死在 compose 檔裡，每台 Pi 都會背著一個不能 commit 的本地修改。

### 找出 Arduino 的序列埠

```bash
ls -l /dev/serial/by-id/
```

- **建議直接填 by-id 的完整路徑**（例如 `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0`）：
  拔插或多接一個 USB 裝置時不會變號
- 或填 tty 名稱：正版 Uno / Mega（16U2 晶片）通常是 `/dev/ttyACM0`，
  CH340 晶片的副廠板通常是 `/dev/ttyUSB0`

`docker-compose.yml` 掛的是整個 `/dev`（不是用 `devices:` 映射單一裝置），再用 `device_cgroup_rules`
只放行 USB 序列埠（`ttyUSB*`、`ttyACM*`）。所以：

- 沒接 Arduino 時容器照樣啟動（`devices:` 遇到不存在的裝置會讓容器根本起不來）
- 拔掉重插、編號從 `ttyUSB0` 變 `ttyUSB1` 都不用重建容器，改 `.env` 再 `docker compose up -d` 即可

---

## Arduino 韌體協定

Pi 端的 `send_command()` 是照這份協定實作的，網頁/PC 控制端不用管序列埠細節，
但**下面這幾條規則會直接反映在 `/api/command` 的回應裡**，串接時要知道：

- 回應是**多行純文字**，行數不固定，但**一定以下列其中一行收尾**：
  - `OK` —— 指令執行完畢（指令處理是阻塞的，`OK` 出現時動作已經真的做完）
  - `ERROR` —— 指令看不懂、參數不對，或執行時出了問題；前面幾行通常是原因
- **查詢指令**（`SXP`、`EGP`、`RP`…）先回數值那一行，再回 `OK`，例如 `["120", "OK"]`。
- **數值超出範圍時韌體會先回一行原因**，例如升降機 `ESP,200` 會回
  `Range must be between 82cm to 182cm`。Pi 看到這種拒絕行（開頭是 `Range must be between`）
  就當成 `ERROR` 結束，再多等 0.5 秒把後面跟著的 `OK` / `ERROR` 一起讀掉，
  免得那行留在緩衝區、被下一個指令當成自己的結尾。
- 結果行之後韌體會印提示字元 `>> `（後面沒有換行），它會黏在下一個回應第一行的前面。Pi 讀每一行時
  先把開頭的 `>>` 拿掉，否則下一個指令只回 `OK` 時會讀成 `>> OK`，一直等到逾時。
- Arduino 會**主動、不定期**插入心跳行 `HB,<開機至今毫秒>,<IDLE|BUSY>`，Pi 端已經
  濾掉了，不會出現在 `arduino_response` 裡，網頁端不需要處理這個格式。
- 有些指令（校正、歸位）會阻塞好幾秒到數十秒才回 `OK`，**這是正常現象，不是逾時**。
  真機校正單趟可能超過 30 秒，呼叫這類指令時建議在 `/api/command` 帶較長的 `timeout`
  （見下方 API 說明）。
- **超出行程**：例如 `SXMA,2000` 若超過目前校正出的最大行程，韌體回一行 `Exceeded Max travel.`
  再以 `ERROR` 收尾，機構沒動。
- **移動前必須先校正過**：沒跑過對應軸的 `C`（校正）指令，EEPROM 裡的行程上限是 −1，
  該軸的 `M`（移動）指令會一律回 `Exceeded Max travel.`。建議的開機流程是每軸先
  `C`（校正）→ `H`（歸位）→ 才開始下移動指令；校正值存在 EEPROM，重開機不用重跑。

### 指令表

`/api/command` 的 `command` 欄位直接轉發給 Arduino。帶數值的指令寫成 `<指令>,<數值>`（例如 `SXMA,500`）。
每種車的韌體不同（`.env` 的 `CART` 決定網頁顯示哪一組），完整清單在 `commands.py`：

**所有滑軌**（HAT、Ceiling 的 X / Y / Z，Dixie、Table 的 Y）

| 指令 | 說明 |
|---|---|
| `SXC` / `SYC` / `SZC` | 校正（已經校正過，不用再做；沒有按鈕，從自訂指令送） |
| `SXH` / `SYH` / `SZH` | 歸位，歸位開關 = 0 |
| `SXP` / `SYP` / `SZP` | 查詢目前位置（mm） |
| `SXMA,<mm>` / `SYMA,<mm>` / `SZMA,<mm>` | 移動到絕對位置（mm） |
| `SXMR,<mm>` / `SYMR,<mm>` / `SZMR,<mm>` | 相對移動（mm） |

**各車特有的**

| 車（`CART`） | 指令 |
|---|---|
| Camera lift cart（`camera-lift`） | `EGP` 查詢升降高度；`ESP,<cm>` 升降到 82 ~ 182 cm（1 cm 為單位，不用歸位）；滑軌 `SXH` / `SXC` / `SXP`，`SXML` 左邊攝影機移到中間、`SXMR` 右邊攝影機移到中間（**這台的 `SXMR` 不是相對移動**），位置只有 0 或最大兩種 |
| Ceiling cart（`ceiling`，前 / 後） | X / Y / Z 滑軌；`RH` 旋轉歸位、`RM,<度>` 旋轉（-180 ~ 180）、`RP` 查詢角度；`ERC` 讀 EEPROM 的前 / 後（`F` / `R`） |
| Dixie cart（`dixie`） | `RT` 攝影機轉到上面、`RB` 轉到下面、`RP` 查詢（`T` / `B`）、`RH` 歸位、`RC` 校正；Y 滑軌 |
| HAT cart（`hat`） | X / Y / Z 滑軌；`RC` / `RH` / `RP` / `RM,<度>` 旋轉（-180 ~ 180，0 度正對房間前方）；`?` 查詢機台名稱 |
| Table cart（`table`，前 / 後） | `TO,<mm>` 打開桌面到 725 ~ 775 mm、`TF` 收起、`TH` 歸位、`TP` 查詢、`TC` 校正（量馬達要走幾步到最上面）；Y 滑軌；`ERC` 讀前 / 後 |

- Arduino 重開機（打開序列埠、斷電）後會忘記位置：滑軌、旋轉、桌面要先**歸位**才能用絕對位置移動
- 校正（`SXC` / `SYC` / `SZC` / `RC` / `TC`）與 `EWC,<F|R>`（改寫 EEPROM 的前 / 後）刻意不做成按鈕：校正一次就存在 EEPROM，真的需要時從自訂指令送
- `?`（問機台名稱）不論從哪裡送——`/api/status` 每幾秒的檢查、Test（`/api/ping`）、自訂指令打 `?`——都是同一套：最多等 3 秒，有回話就算數，不要求 `OK`，所以不會卡住。只回名稱、沒有 `OK` 的韌體也算有回應（`arduino_result` 是 `null`）：等滿 3 秒後當成 connected，下一個指令送出前先清掉序列埠緩衝（避免遲到的 `OK` 被當成下一個指令的結尾）；完全不回話才是 disconnected

---

## API 端點

所有 `/api/` 回應都是 JSON，且都含 `pi_id` 欄位。

> `GET /` 是唯讀的本機網頁（HTML），不是 API。它只讀 `/api/status` 和 `/api/log`。

### `GET /api/health`

程序存活檢查，**不碰序列埠**，所以永遠很快回 200（Docker healthcheck、Ansible 用）。
沒接 Arduino 時一樣是 200——Flask 本身沒問題。

```json
{ "status": "success", "pi_id": "pi-01", "app_version": "main@1a2b3c4", "cart": "hat" }
```

### `GET /api/commands`

韌體指令表（`commands.py`），PC 控制中心用它產生按鈕，**改韌體指令只要改 `commands.py`**。
每個指令的 `timeout` 都已填好：沒特別指定的（校正、歸位、移動）就是 `COMMAND_TIMEOUT`。
內容依 `CART` 而定（5 種車各一份）。`move` 是絕對移動（PC 的「Home & park」也用它）、`move_by` 是相對移動；
有 `min` / `max` 的是韌體文件寫的範圍，網頁會擋掉超出的值。
只查詢、不會動的按鈕帶 `"query": true`（`SXP` 之類的位置、`ERC`）；其他按鈕都會動，PC 控制中心送之前會先跳確認視窗。

```json
{ "status": "success", "pi_id": "pi-05", "cart": "hat", "cart_label": "HAT cart", "default_timeout": 130,
  "home_sequence": ["SXH", "SYH", "SZH", "RH"],
  "groups": [ { "title": "X Axis", "range": "mm from home",
                "actions": [ { "cmd": "SXH", "label": "Home", "timeout": 130 },
                             { "cmd": "SXP", "label": "Position", "timeout": 10, "query": true } ],
                "move": { "prefix": "SXMA", "label": "Move to", "unit": "mm", "timeout": 130 },
                "move_by": { "prefix": "SXMR", "label": "Move by", "unit": "mm", "timeout": 130 } },
              { "title": "Rotation", "range": "-180° – 180°", "actions": [ ... ],
                "move": { "prefix": "RM", "label": "Rotate to", "unit": "°", "min": -180, "max": 180, "timeout": 130 } } ] }
```

### `GET /api/status`

回報這台 Pi 與 Arduino 的狀態。PC 端就是靠它來決定顯示哪種燈號。

**這個端點永遠回 200**（只要 Flask 活著），Arduino 的死活看 `arduino_status` 欄位。

```json
{ "status": "success", "pi_id": "pi-01", "arduino_status": "connected", "rig_name": "Ceiling Rig Front",
  "app_version": "main@1a2b3c4", "cart": "hat", "command_timeout": 130, "max_command_timeout": 300 }
```

`command_timeout` / `max_command_timeout` / `app_version` / `cart` 每次都會回，PC 控制中心用它們決定逾時、顯示版本。

**有指令正在跑時**（不論誰送的）不會去碰序列埠，立刻回 `busy` 和正在跑的指令：

```json
{ "status": "success", "pi_id": "pi-01", "arduino_status": "busy",
  "running": { "command": "SXC", "seconds": 12.4 }, ... }
```

Arduino 有問題時多帶一個 `arduino_error`，直接告訴你是哪一種：

```json
{
  "status": "success",
  "pi_id": "pi-01",
  "arduino_status": "disconnected",
  "arduino_error": "TIMEOUT_NO_TERMINAL"
}
```

有心跳資料時（指令執行期間剛好收到）會多一個 `heartbeat` 欄位：

```json
{
  "status": "success",
  "pi_id": "pi-01",
  "arduino_status": "connected",
  "rig_name": "Ceiling Rig Front",
  "heartbeat": { "millis": 12000, "arduino_state": "IDLE", "seconds_ago": 1.8 }
}
```

| `arduino_error` | 意義 |
|---|---|
| `SERIAL_DISCONNECTED` | 序列埠開不起來——USB 沒接，或 `SERIAL_PORT` 設錯 |
| `TIMEOUT_NO_TERMINAL` | 埠開得起來，指令也送出去了，但等到 `COMMAND_TIMEOUT` 秒都沒收到 `OK`/`ERROR`——韌體沒燒錄、`BAUD_RATE` 不符，或這個指令真的需要更長時間 |
| `DESYNC_RECOVERY_TIMEOUT` | 上一個**移動等指令**逾時造成錯位，嘗試重新對齊時又逾時了——通常代表 Arduino 已經沒在回應。`?` 沒回答不會造成錯位（見[回應是 `TIMEOUT_NO_TERMINAL`](#回應是-timeout_no_terminal)） |
| `ERROR: ...` | 讀寫過程出錯，通常是 USB 中途被拔掉 |

> **這個端點會真的送一次 `?`（查詢天車名稱），而不是只檢查序列埠開得起來。**
> 韌體沒燒錄或 `BAUD_RATE` 設錯時，埠一樣開得成功、Arduino 卻永遠不回話——
> 只檢查 `is_open` 的話 PC 會顯示綠燈，燈卻不會亮。
> 代價是 PC 每次輪詢（預設 5 秒）都會產生一次序列埠往返，對 Arduino 來說微不足道。
> 這次查詢最多等 3 秒，所以指令要排隊也只會被它擋住幾秒。

### `GET|POST /api/ping`

實際送一則 `?` 給 Arduino 並等到 `OK`/`ERROR`。

**成功 200：**
```json
{
  "status": "success",
  "pi_id": "pi-01",
  "rig_name": "Ceiling Rig Front",
  "arduino_response": ["Ceiling Rig Front", "OK"]
}
```

**Arduino 沒接／沒回應 503：**
```json
{ "status": "error", "pi_id": "pi-01", "error": "SERIAL_DISCONNECTED" }
```

**有指令正在跑 409**（格式同下方 `/api/command` 的 409）。

### `POST /api/command`

直接把字串丟給 Arduino，用於上方「指令表」列出的任何指令（`SXMA,500`、`RC`、`ESP,120` 等）。

```
Content-Type: application/json
{ "command": "SXMA,500" }
```

可選的 `timeout` 欄位（秒，大於 0、最多 `MAX_COMMAND_TIMEOUT`）覆蓋預設的 `COMMAND_TIMEOUT`：

```
Content-Type: application/json
{ "command": "SXC", "timeout": 60 }
```

**成功 200：**
```json
{
  "status": "success",
  "pi_id": "pi-01",
  "command": "SXMA,500",
  "arduino_result": "OK",
  "arduino_response": ["Calling move x", "Max Travel = 10001", "moving toward: 5000", "OK"],
  "arduino_session": "3fa9c2-4"
}
```

`arduino_session`（`/api/status`、`/api/ping` 也有）：Arduino 這次開機的識別，**每次 Arduino 重開機都會變**
（打開序列埠會讓 Mega 重開：容器重啟、Pi 重開、USB 重插；心跳的 millis 倒退也算）。
重開後韌體把當下位置當成 0，之前的位置全部失準。PC 控制中心比對這個值，決定移動前要不要先歸位。

`arduino_result` 也可能是 `"ERROR"`——代表韌體拒絕或做不了這個指令（打錯字、超出範圍），
但**連線本身是正常的**，所以 HTTP 狀態仍是 200，不是 503。原因在 `arduino_response` 裡，例如：

```json
{ "arduino_result": "ERROR", "arduino_response": ["Range must be between 82cm to 182cm", "ERROR"] }
```

超出行程也一樣是 `ERROR`，原因行是 `Exceeded Max travel.`。

**400**：body 無效、`command` 是空的、含換行或超過 64 字元，或 `timeout` 不是數字／超出範圍
**409**：另一個指令還在跑（不會排隊，立刻回）：
```json
{ "status": "error", "pi_id": "pi-01", "error": "BUSY", "running": { "command": "SXC", "seconds": 12.4 } }
```
**503**：Arduino 斷線或逾時（見上方 `arduino_error` 表）

### `GET /api/log`

這台 Pi 最近 50 個指令的紀錄，**最新在上**，不論是 PC 控制中心、ACQUA 還是腳本送的都算
（按 Test 的 `/api/ping` 會記；`/api/status` 每幾秒自動送的 `?` 不記）。紀錄存在記憶體裡：容器重啟就清空。
正在跑的指令也在裡面，`lines` 是到目前為止收到的行，所以可以邊跑邊看 Arduino 回了什麼。

```json
{ "status": "success", "pi_id": "pi-01", "now": 1765260000.5,
  "running": { "command": "RB", "seconds": 1.2 },
  "log": [
    { "id": 8, "command": "RB", "at": 1765259999.3, "lines": ["Rotating"], "running": true, "seconds": 1.2,
      "result": null, "error": null },
    { "id": 7, "command": "ESP,200", "at": 1765259990.0, "running": false, "seconds": 0.1,
      "lines": ["Range must be between 82cm to 182cm", "ERROR"], "result": "ERROR", "error": null } ] }
```

- `result`：`"OK"` / `"ERROR"`；沒收到收尾（逾時、斷線）時是 `null`，原因在 `error`（例如 `TIMEOUT_NO_TERMINAL`）
- `at` 與 `now` 都是 Pi 的時鐘（Unix 秒）。PC 用 `now - at` 算多久以前，Pi 與 PC 時鐘不準也不影響

### 狀態碼一覽

| 狀態碼 | 意義 |
|---|---|
| `200` | 指令送達 Arduino，且收到 `OK`/`ERROR` 收尾（`ERROR` 是韌體拒絕或做不了，不是連線問題） |
| `400` | 請求本身有問題（body 無效、參數缺失或格式錯） |
| `409` | 這台 Pi 正在跑另一個指令（`running` 欄位說明是哪一個） |
| `503` | Flask 活著，但 Arduino 連不上、沒回應，或逾時 |

**`503` 是刻意的設計。** Arduino 被拔掉時如果照樣回 200，PC 端會顯示綠燈「連線正常」，但燈根本不會亮——這種「壞掉卻不出聲」的狀況最難 debug。現在 Arduino 一斷，PC 端立刻顯示黃色的 **No Arduino**。

---

## ⚠️ 給更新 PC / 網頁控制端的人：跟舊版 API 的差異

這個 Pi 端原本是為了一個簡單的 LED 亮度測試寫的（`PING`/`SET:<0-255>`），現在改成
對接天車韌體，**下列變更會直接讓舊的呼叫端出問題**，串接/更新網頁控制端時要處理：

| 項目 | 舊行為 | 新行為 | 影響 |
|---|---|---|---|
| `POST /api/set_brightness` | 存在，接收 `{"value": 0-255}` | **已移除**，這個路徑現在回 404 | 任何呼叫這支 API 的功能（例如亮度滑桿）會整個失效，不是回錯誤訊息而是直接 404 |
| `GET/POST /api/ping` 回應 | `{"response": "OK"}`，`response` 是字串 | `{"rig_name": "...", "arduino_response": [...]}`，**沒有 `response` 這個 key 了**，改成陣列 `arduino_response` | 如果呼叫端讀 `data.response` 會拿到 `undefined`/`None` |
| `POST /api/command` 回應 | `{"arduino_response": "OK"}`，字串 | `{"arduino_result": "OK"或"ERROR", "arduino_response": [...]}`，**字串變成陣列** | 如果呼叫端把 `arduino_response` 當字串直接顯示，畫面會變成印出一個陣列而不是一行文字；要改成 join 或逐行渲染 |
| `GET /api/status` 的 `arduino_error` 值 | `NO_RESPONSE_FROM_ARDUINO` | `TIMEOUT_NO_TERMINAL`，另外新增 `DESYNC_RECOVERY_TIMEOUT` | 如果呼叫端用字串比對這個值來決定顯示文字，要更新對照表 |
| `GET /api/status` | 只有 `arduino_status`/`arduino_error` | 多了 `rig_name`（連線成功時）、`heartbeat`（剛好收到心跳時） | 沒用到的話不影響，但可以拿來加強顯示（例如顯示天車 IDLE/BUSY 狀態） |

**目前這個 repo 同一台機器上，`../pc-led-controller` 專案就是直接受影響的呼叫端**：
它的 `/api/pi/<id>/command`、`/api/pi/<id>/test` 分別轉發到這裡的 `/api/command`、`/api/ping`。
它的後端是直接把 Pi 的整包 JSON 包成 `pi_response` 原樣轉發，不會因為欄位改變而直接 500。

> **狀態：已對接完成。** `pc-led-controller`（現名 Motion Control Center）已經移除亮度滑桿與
> `/api/pi/<id>/brightness`，改成一整排對應本文件「指令表」的按鈕（依車種從 `/api/commands` 產生，加上自訂指令），
> 並正確處理 `arduino_response` 是陣列、`arduino_result` 分
> `OK`/`ERROR`、超出範圍的原因行（`Range must be between …`、`Exceeded Max travel.`）這些格式，Devices 頁的指令區顯示這裡的 `/api/log`。按鈕與逾時從 `/api/commands` 讀取，`arduino_status: "busy"`
> 與 `409` 顯示成 **Busy**。細節見 `../pc-led-controller/README.md`。

---

## 健康監控（選用，Beszel agent）

PC 端控制中心內建 [Beszel](https://github.com/henrygd/beszel) hub，可以在控制中心網頁上直接看到每台 Pi 的
CPU、記憶體、磁碟、溫度、運行時間，點進去還有歷史圖表與告警。每台 Pi 只需要跑一個很小的 agent（約 4 MB）。

`docker-compose.yml` 已經包含 `beszel-agent` 服務，但**預設不啟動**（放在 `monitoring` profile 裡）。啟用方式：

1. 在 PC 控制中心網頁左側點 **⚙（Monitoring setup）**，複製它給的四行
   （`COMPOSE_PROFILES`、`BESZEL_HUB_URL`、`BESZEL_KEY`、`BESZEL_TOKEN`）
2. 貼到這台 Pi 的 `.env`，並確認 **`PI_ID` 跟 PC 端的 Device ID 一樣**（例如 `pi-01`）——
   agent 在 Beszel 裡的名稱就是 `PI_ID`，控制中心靠這個名稱對應裝置
3. 套用：

```bash
git pull
docker compose up -d        # 會一併啟動 beszel-agent
docker compose logs beszel-agent | tail   # 看到 "WebSocket connected" 就成功了
```

幾秒內控制中心網頁那台裝置就會出現 **Health** 區塊。

- agent 是**主動連到 PC** 的（WebSocket），PC 不需要連進 Pi；但 Pi 必須連得到 PC 的 `8090` 埠
  （Windows PC 記得在防火牆開放 8090，見 PC 端 README）。
- agent 用 `network_mode: host` 才讀得到 Pi 本身的網路流量，並以唯讀方式掛 `docker.sock`，
  所以 Beszel 也會顯示這台 Pi 上每個容器（包含 Arduino 控制服務）的資源用量。
- 不想監控某台 Pi：`.env` 不加那四行即可，`docker compose up -d` 只會啟動 Arduino 服務。

---

## 部署到多台 Pi

### 推薦：Ansible

PC 專案的 `deploy/ansible/` 會對 inventory 裡的每台 Pi：裝 Docker → 取得程式碼（或拉 image）→ 自動找出
Arduino 的序列埠 → 產生 `.env`（含健康監控設定）→ 啟動 → 等健康檢查通過 → 註冊到 PC 控制中心。
可以重複執行，沒有變更時什麼都不會動。見 `../pc-led-controller/deploy/ansible/README.md`。

> 每台新 Pi 還是要先確認容器網路正常（「步驟 1」的 1a 與 1d：Raspberry Pi OS trixie 要先裝 iptables）。

### 手動

每台的步驟完全一樣，只有 `.env` 內容不同。**每台新 Pi 都要先做一次「步驟 1：準備 Pi 環境」**（裝 iptables + 官方 Docker），再跑下面的部署：

```bash
git clone <這個 repo> && cd pi-arduino-connection-test-0717
cp .env.example .env
nano .env
sudo docker compose up -d
```

**Pi 1** 的 `.env`（Camera lift cart）：
```ini
PI_ID=pi-01
CART=camera-lift
SERIAL_PORT=/dev/ttyACM0
```

**Pi 5** 的 `.env`（HAT cart）：
```ini
PI_ID=pi-05
CART=hat
SERIAL_PORT=/dev/ttyACM0
```

> 正版 Uno / Mega 通常是 `/dev/ttyACM0`，CH340 晶片的副廠板是 `/dev/ttyUSB0`。

然後在 PC 控制中心新增裝置，**Device ID 要跟該台的 `PI_ID` 一致**（健康監控也靠它對應）：

| Device ID | 位址 |
|---|---|
| `pi-01` | `192.168.1.100:5000` |
| `pi-02` | `192.168.1.101:5000` |

要啟用健康監控，再把 PC 控制中心 **⚙** 給的四行加到每台的 `.env`，見「健康監控」。

### 用預先建好的 image 部署

push 到 `main` 時，GitHub Actions（`.github/workflows/image.yml`）會先跑測試，再 build arm64 + amd64
image 推到 GHCR：`:main`（最新）、`:sha-<commit>`（固定版本）、`:v1.2.3`（打 tag 時）。
image 裡帶著版本號（`APP_VERSION`），PC 控制中心會顯示每台 Pi 跑的是哪一版。

每台 Pi 的 `.env` 加一行，之後更新只要 pull：

```ini
PI_IMAGE=ghcr.io/frank931023/pi-arduino-connection-test-0717:main
```

```bash
docker compose pull && docker compose up -d
```

> GHCR 的 package 預設是 private：到 GitHub → Packages → 該 image → Package settings 改成 public，
> 或在每台 Pi 上先 `docker login ghcr.io`。

`.env` 已列入 `.dockerignore`，不會被打包進 image，設定與 image 是分離的。

---

## 測試

**自動測試**（不需要 Arduino，用假的序列埠模擬韌體：心跳過濾、desync 恢復、busy、輸入驗證）：

```bash
pip install -r requirements.txt pytest
python -m pytest
```

**手動測試**：

```bash
# 在 Pi 本機
curl http://localhost:5000/api/health
curl http://localhost:5000/api/status
curl http://localhost:5000/api/ping
curl -X POST http://localhost:5000/api/command \
  -H "Content-Type: application/json" -d '{"command": "SXMA,500"}'

# 從 PC（假設 Pi 是 192.168.1.100）
curl http://192.168.1.100:5000/api/ping
```

---

## 故障排除

### 容器起不來，說找不到裝置

```
error gathering device information ... /dev/ttyUSB0: no such file or directory
```

這是**舊版** `docker-compose.yml`（用 `devices:` 映射單一裝置）才會有的錯誤：裝置不存在時容器根本起不來。
`git pull` 拿到新版（掛整個 `/dev`）後，沒接 Arduino 也能啟動，狀態會顯示 No Arduino。

### 在 Windows PC 上 `docker compose up` 後一直是 No Arduino

正常。Docker Desktop 不能把 Windows 的 COM 埠交給容器，容器裡看不到 Arduino，但 API 和網頁都能用來開發。
要在 PC 上接真的 Arduino 測試，改用「不用 Docker 直接執行」，`SERIAL_PORT` 填 `COM3` 之類的名稱。

### 日誌顯示 `Arduino not available on ...: Permission denied`

Docker 方式應該不會遇到（容器內是 root）。直接執行時：

```bash
sudo usermod -a -G dialout $USER
# 重新登入才會生效
```

### API 回 503 / PC 端顯示「🟡 No Arduino」

代表 Flask 正常但序列埠不通。依序檢查：

1. `lsusb` 和 `ls -la /dev/tty*` — USB 線接好了嗎？
2. `.env` 的 `SERIAL_PORT` 跟實際的裝置對得上嗎？
3. `.env` 的 `BAUD_RATE` 跟韌體的 `Serial.begin()` 一致嗎？
4. 韌體真的有燒錄，而且會回應 `?` 嗎？

手動測序列埠：

```bash
sudo apt install -y screen
sudo screen /dev/ttyUSB0 115200
# 打 ? 然後按 Enter，應該看到天車名稱那一行,接著是 OK
# 離開：Ctrl+A 然後按 K
```

> USB 中途被拔掉不需要重啟容器——程式會自動嘗試重連（每 5 秒最多一次），插回去就會恢復。

### 回應是 `TIMEOUT_NO_TERMINAL`

序列埠開得起來、指令也送出去了，但等了 `COMMAND_TIMEOUT` 秒都沒收到
`OK`/`ERROR`——**這是「線接好了、但軟體那端不對，或指令真的還在跑」的訊號**。通常是：

- 韌體沒燒錄，或版本太舊不認得這個指令的收尾格式
- `BAUD_RATE` 跟韌體的 `Serial.begin()` 不一致（能開埠，但收到的是亂碼）
- 這個指令（例如真機校正）本來就需要更久，`COMMAND_TIMEOUT` 或請求裡的 `timeout` 設太短

對照 `SERIAL_DISCONNECTED`（埠根本開不起來，多半是 USB 沒接或 `SERIAL_PORT` 設錯），
這兩個錯誤指向完全不同的地方，不要搞混。

一般指令（例如移動）出現一次 `TIMEOUT_NO_TERMINAL` 之後，下一次請求會先花時間嘗試讀掉那個遲到的
`OK`/`ERROR`（desync 恢復，因為機構可能還在動）；如果那次也逾時，就會回報 `DESYNC_RECOVERY_TIMEOUT`，
代表 Arduino 這段時間內完全沒有再回應過。

`?`（狀態檢查、Test）沒收到回答則**不會**進入 desync：`?` 不會動到機構，沒有值得等的結果，
遲到的回答在下一個指令前清掉，下次照常再問 `?`。所以 Arduino 開機時剛好沒回答的那一次 `?`，
不會讓這台 Pi 從此一直顯示 No Arduino；Arduino 一回話，下一次狀態檢查或 Test 就恢復。

### PC 連不到這台 Pi

```bash
hostname -I                 # 確認 Pi 的 IP
sudo ufw status             # 防火牆有擋嗎
sudo ufw allow 5000
```

### 容器連不上網路 / build 裝不了套件

**症狀**——`docker compose build` 卡在 `pip install`，retry 五次後失敗：

```
WARNING: Retrying ... [Errno -3] Temporary failure in name resolution
ERROR: No matching distribution found for Flask==2.3.3
```

照「步驟 1」裝好環境的新 Pi 不會遇到。**會遇到的多半是之前用舊方式(`apt install docker.io`)裝過、環境沒收乾淨的機器**。這不是 DNS 設定或程式碼問題，而是**容器連不出網路**——`Temporary failure in name resolution` 只是表象，容器連 DNS 查詢的封包都送不出去。

**先分辨是「容器網路」還是「純 DNS」**（`python:3.11-slim` build 時就會下載，測試很快）：

```bash
# 測 1:容器能不能把域名解析成 IP
docker run --rm python:3.11-slim python -c "import socket; print(socket.gethostbyname('pypi.org'))"

# 測 2:繞過 DNS,直接用 IP 連(分辨是 NAT/路由 還是 DNS)
docker run --rm python:3.11-slim python -c "import socket; socket.create_connection(('151.101.0.223',443),5); print('IP OK')"
```

- 測 2 **timeout** → 容器封包出不去，是 **NAT/路由問題**，用下面 A 修。
- 測 2 印出 `IP OK`、只有測 1 失敗 → 是**純 DNS 問題**，用下面 B 修。

#### A. NAT 壞掉:`iptables` 缺失 → dockerd 帶著 `--iptables=false` 啟動

**因果鏈**（Raspberry Pi OS trixie / Debian 13 實際踩過）：系統只有 `nftables`、缺 `iptables` 套件 → Docker 少了它會啟動失敗，於是有人在 systemd unit 加上 `--iptables=false` 硬讓它能開機 → 但這代表 **Docker 不建立容器的對外 NAT(MASQUERADE)規則** → 容器封包出不去。（`docker pull` 卻正常，因為 pull 是 daemon 走**主機網路**、不經過容器 NAT——這就是「主機能上網、容器不行」的來源。）

**確認：**

```bash
apt-cache policy iptables                  # 壞掉時是 Installed/Candidate: (none)
ps aux | grep dockerd | grep -v grep       # 看 dockerd 是否帶著 --iptables=false
sudo iptables -t nat -L POSTROUTING -n     # 壞掉時 POSTROUTING 是空的,沒有 MASQUERADE
cat /proc/sys/net/ipv4/ip_forward          # 要是 1;若為 0:sudo sysctl -w net.ipv4.ip_forward=1
```

**修復（依序執行）：**

```bash
# 1. 修 apt 索引(iptables 顯示 no candidate 時多半是索引損壞)並裝回 iptables
sudo rm -rf /var/lib/apt/lists/*
sudo apt-get update
sudo apt-get install -y iptables
apt-cache policy iptables                  # 確認 Candidate 有版本了(如 1.8.11-2)

# 2. 升級 Docker 到官方最新版(舊版 27.x 在 trixie/nftables 上問題較多)
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh

# 3. 移除人為加的 --iptables=false,讓官方預設 unit 接手
sudo mv /etc/systemd/system/docker.service /etc/systemd/system/docker.service.disabled

# 4. 重載 + 重啟 daemon(同時換上新引擎、重讀 iptables、重建 NAT 規則)
sudo systemctl daemon-reload
sudo systemctl restart docker
```

> 若第 3 步 `/etc/systemd/system/docker.service` 是你要保留的自訂設定（不是只為了那個 flag），
> 就別整份移走，改用手術式移除參數：
> ```bash
> sudo sed -i 's/ --iptables=false//g' /etc/systemd/system/docker.service
> sudo systemctl daemon-reload && sudo systemctl restart docker
> ```

**驗證：**

```bash
docker version                                       # Server > Engine > Version 應為 29.x
ps aux | grep dockerd | grep -v grep                 # dockerd 後面不再有 --iptables=false
sudo iptables -t nat -L POSTROUTING -n               # 這次會出現 MASQUERADE 那行
docker run --rm python:3.11-slim python -c "import socket; print(socket.gethostbyname('pypi.org'))"
```

最後印出 IP 就代表通了，重新 `docker compose build --no-cache && docker compose up -d`。

#### B. 純 DNS 問題(公司/內網環境)

容器的上游 DNS 是從主機 `/etc/resolv.conf` 抄的。若測 2 是 `IP OK`、只有解析不到，在 `/etc/docker/daemon.json` 指定內網 DNS：

```bash
cat /etc/resolv.conf                 # 先看主機用的內網 DNS,例:172.17.112.6 / 172.19.31.1
sudo nano /etc/docker/daemon.json
```

```json
{
  "dns": ["172.17.112.6", "172.19.31.1"]
}
```

```bash
sudo systemctl restart docker
```

> ⚠️ 內網環境**不要**填 `8.8.8.8`(Google DNS),公司防火牆常會擋外部 DNS,反而更慘。填主機 `/etc/resolv.conf` 裡實際在用的那組。

---

## 設計備註

幾個不明顯但重要的實作決定：

- **序列埠有加鎖**：Flask 預設多執行緒，同時進來的請求會搶同一個序列埠。沒有鎖的話「寫入 → 讀回應」會交錯，A 請求讀到 B 的回應。天車韌體本身也是單執行緒阻塞、沒有指令佇列，同一時間本來就只能有一個指令在跑，鎖在這裡是雙重必要。
- **讀到 `OK`/`ERROR` 才算完成，不是讀一行就好**：天車韌體回應是多行的，且中途會安靜好幾秒（校正動作阻塞），用「讀一行」或「多久沒回應」都會在指令做完之前提早結束。
- **心跳行 `HB,...` 會被濾掉**：韌體隨時可能插入心跳，必須先過濾掉才能正確判斷回應內容跟結尾訊號。
- **逾時後標記 desync，下一指令前先重新對齊**：逾時通常不代表 Arduino 死了，只是還在做，稍後才吐出 `OK`。那行遲到的 `OK` 如果留在緩衝區，會被下一個指令誤認成自己的回應，之後每個回應都會錯位。
- **`ERROR` 不等於連線失敗**：韌體拒絕指令（打錯字、超出範圍）會回原因加 `ERROR`，但連線本身正常，所以 HTTP 狀態仍是 200（用 `arduino_result` 欄位分辨），503 只保留給真正的連線問題。
- **斷線回 503 而非 200**：理由見上方「狀態碼一覽」。
- **序列埠會自動重連**：連線失敗不會讓 Flask 掛掉，之後每 5 秒最多重試一次（避免每個請求都卡在重連上）。
- **同一時間只跑一個指令，第二個立刻 409**：序列埠鎖只保證不交錯；沒有這層的話，第二個指令會排隊等前一個
  130 秒的校正，呼叫端多半先逾時。`/api/status` 也看這個狀態：有指令在跑就回 `busy`、不去搶序列埠，
  PC 才不會因為等不到回應而把正在工作的 Pi 誤判成離線。
- **指令表放在 Pi**：韌體跟著 Pi 走，所以按鈕、逾時、Home all 順序由 Pi 的 `/api/commands` 提供，
  PC 與本機網頁不再各自維護一份（以前兩份 `app.js` 要同步改）。
- **gunicorn 只能 1 個 worker**：序列埠握把和指令鎖都在程序記憶體裡，多個 worker 會各自開序列埠、各自上鎖。
  並行靠 `--threads`。
- **`request.get_json(silent=True)` 而非 `request.json`**：Flask 2.3 的 `request.json` 在 Content-Type 不是 JSON 時會直接拋 415，`request.json or request.form` 這種寫法的 form 分支永遠輪不到執行。

---

## 相關文件

- **Raspberry Pi 端（你在這裡）**：`./app.py`
- **PC 控制中心**：`../pc-led-controller/`

## 許可證

MIT
