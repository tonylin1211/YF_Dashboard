# 永豐期權帳務與自動平倉系統（Shioaji Guard v1.0）

本系統依據 [Shioaji_SA_v1.0.md](Shioaji_SA_v1.0.md) 與 [Shioaji_SD_v1.0.md](Shioaji_SD_v1.0.md) 開發，提供**單一帳戶、單實例、可稽核、可重啟恢復**的永豐期貨與選擇權帳務監控、保護分類及自動平倉儀表板。

---

## 一、核心安全鐵則（絕不妥協）

1. **僅限平倉（Close-Only）**：所有自動送單強制鎖定 `LMT`（限價）、`IOC`（立即成交否則取消）、`Cover`（平倉）、`auto_resubmit: false`，絕不開新倉、不反手、不加碼、不自動追單或轉倉。
2. **四模式嚴格隔離**：`REPLAY`（離線展示）→ `SIM`（模擬）→ `OBSERVE`（正式唯讀觀察）→ `LIVE`（正式實單，須明確 `allow_live: true` 且簽章憑證有效）。不同模式與帳戶使用各自獨立的 SQLite WAL 資料庫檔案。
3. **啟動／重啟／還原預設停單**：每次啟動、異常崩潰重啟或備份還原後，一律強制 `halted=true` 並清空舊授權，必須由操作者完成二次密碼驗證與帳戶末四碼核對後，才可啟用該盤別授權。
4. **指定帳戶白名單防誤連**：找不到設定的 `(broker_id, account_id)` 立即拒絕啟動，絕不回退第一帳戶。
5. **查詢失敗絕不當成空倉**：券商查詢逾時或錯誤時保留前次部位並標記 `ERROR` 暫停平倉，僅在明確收到空陣列時才認定 `EMPTY`。
6. **未分類與保護群組禁自動平倉**：新開倉預設 `UNCLASSIFIED`（禁平倉）；屬於避險／價差群組 (`GROUPED`) 之部位第一版僅告警、嚴禁單腿自動平倉。
7. **防機敏外洩**：所有金鑰、憑證路徑、身分證字號、密碼與 Cookie 均嚴禁寫入 YAML、前端或日誌，日誌輸出層自動套用 `redact_text / redact_obj` 遮蔽。

---

## 二、目錄結構

```text
Monitor_Dashboard/
├── config/
│   ├── replay.yaml           # 離線 REPLAY 展示設定（免券商金鑰）
│   ├── observe.yaml          # 正式行情唯讀 OBSERVE 設定範本
│   ├── live.yaml             # 正式實單 LIVE 設定範本
│   └── rules_example.yaml    # P03 規則草稿匯入範例
├── deploy/
│   ├── env.example           # 環境變數範本（複製後 chmod 600）
│   ├── shioaji-guard.service # systemd 主服務範本
│   └── shioaji-watchdog.service # systemd 獨立心跳監督程序範本
├── frontend/                 # Vue 3 + TypeScript + Vite 儀表板原始碼與 dist/
├── src/shioaji_guard/
│   ├── bootstrap/            # 單實例鎖、嚴格 YAML 驗證、每日 JSONL 日誌與脫敏
│   ├── domain/               # Decimal 領域模型、枚舉與可控時鐘
│   ├── db/                   # SQLite WAL Schema、BEGIN IMMEDIATE、熱備份與安全還原
│   ├── valuation/            # 跨級距跳動單位 (tick_rules) 與純 Decimal 規則評估／防抖
│   ├── portfolio/            # 期交所日夜盤行事曆與全量部位 Epoch/Revision 追蹤
│   ├── adapters/             # ReplayBrokerAdapter 與 ShioajiBrokerAdapter (shioaji 1.8.1)
│   ├── execution/            # 唯一送單入口 (ExecutionGate)、六道核檢與亂序去重對帳
│   ├── audit/                # 告警派送重試 (10/30/120s)、安全 CSV 與獨立 Watchdog
│   ├── api/                  # FastAPI REST API、RBAC/CSRF、GuardEngine 與 WebSocket
│   └── cli.py                # `shioaji-guard` 命令列工具
├── tests/                    # 完整覆蓋 T01–T20 驗收測試與 SA 五大數值範例
├── LOGS/                     # 依日期整理的結構化 JSONL 日誌（LOGS/YYYY-MM-DD/*.jsonl）
├── data/                     # SQLite WAL 資料庫與單實例鎖（執行時自動建立）
└── backups/                  # SQLite 線上熱備份輸出目錄
```

---

## 三、安裝與建置步驟

### 1. 環境需求
- Linux (建議 Ubuntu 22.04+)，Python **3.11 或 3.12**（`shioaji==1.8.1` 官方支援版本）
- `uv` 套件管理工具
- Node.js 20+（僅建置前端靜態檔時需要）

### 2. 安裝後端與測試依賴
```bash
cd /home/tonymint223/Gemini/Monitor_Dashboard

# 安裝核心與開發測試依賴（離線 REPLAY / 測試不須 shioaji）
uv sync --python /usr/bin/python3.12 --extra dev

# 若準備連接永豐正式或模擬主機，加裝 shioaji：
uv sync --python /usr/bin/python3.12 --extra shioaji --extra dev
```

### 3. 建置 Vue 3 靜態儀表板
```bash
cd /home/tonymint223/Gemini/Monitor_Dashboard/frontend
npm install
npm run build
# 建置產物位於 frontend/dist/，FastAPI 啟動時會自動掛載於 http://127.0.0.1:8080/
```

---

## 四、快速上手操作範例（離線 `REPLAY` 模式）

### 步驟 1：驗證設定檔
```bash
uv run shioaji-guard validate --config config/replay.yaml
```
預期輸出 `[VALIDATE_OK]`，並列印帳戶遮罩、資料庫路徑、日誌目錄與設定指紋。

### 步驟 2：啟動儀表板伺服器
```bash
uv run shioaji-guard run --config config/replay.yaml
```
瀏覽器開啟 `http://127.0.0.1:8080/`：
- 操作者預設帳密（僅 REPLAY）：`operator` / `operator-replay-123`
- 唯讀檢視者預設帳密（僅 REPLAY）：`viewer` / `viewer-replay-123`

### 步驟 3：依 P01 → P02 → P03 → P04 完整演練
1. **P01 帳戶與風險總覽**：
   - 查看頂部固定列顯示 `REPLAY`、`DEMO (***9888)`、`HALTED 停單中`、`心跳正常`。
   - 於右側「啟用本次交易時段授權」輸入密碼 `operator-replay-123` 與帳戶末四碼 `9888`，選擇 `DAY` 並送出。
2. **P02 即時部位管理**：
   - 查看內建示範部位（微台 `TMF-20261216` 多單 1 口、賣權 `TXO-20261216-23000-P` 空單 2 口、保護群組 `TXO-20261218-23500-C` 空單 1 口）。
   - 將 `TMF-20261216` 點選 **「設為獨立」**（變為 `INDEPENDENT`）。
   - `TXO-20261218-23500-C` 已屬保護群組 (`GROUPED`)，系統強制禁止改設獨立或自動平倉。
3. **P03 規則與預覽啟用**：
   - 點選 `demo_tmf_long_sl_tp` 的 **「預覽試算並啟用」**。
   - 核對預覽視窗內的平均成本、反推停損／停利觸發價、當下對手評估價、預估保護限價 (IOC) 與風險聲明。
   - 30 秒內點擊 **「確認啟用規則」**（消耗一次性 `preview_token`，狀態變為 `ARMED`）。
4. **P04 委託稽核與異常處置**：
   - 檢視所有稽核事件、告警與平倉意圖追蹤鏈（`trace_id`），並可匯出防公式注入的安全 CSV。
   - 任何時刻可點擊頂部紅色 **「緊急停止並撤單」**，立即停單並僅撤銷本系統自有掛單（絕不碰觸外部手動掛單）。

---

## 五、正式連線設定（`OBSERVE` 與 `LIVE`）

1. **建立機密環境變數檔（絕勿提交至 Git）**：
   ```bash
   cp deploy/env.example .env
   chmod 600 .env
   # 填入 GUARD_OPERATOR_PASSWORD、GUARD_VIEWER_PASSWORD、SHIOAJI_API_KEY、SHIOAJI_SECRET_KEY
   # LIVE 模式另須填入 SHIOAJI_CA_PATH、SHIOAJI_CA_PASSWORD、SHIOAJI_PERSON_ID
   ```
2. **先以 `OBSERVE` 唯讀模式驗證帳務與行情**：
   - 編輯 `config/observe.yaml`，將 `account_id` 改為您的永豐期貨帳號。
   - 執行：
     ```bash
     uv run shioaji-guard validate --config config/observe.yaml
     uv run shioaji-guard run --config config/observe.yaml --env-file .env
     ```
   - 確認帳戶權益、保證金、持倉與五檔報價皆準確無誤，且確認 `OBSERVE` 模式確實無法啟用自動平倉。
3. **確認穩定後再切換至 `LIVE` 實單**：
   - 編輯 `config/live.yaml`（確認 `allow_live: true`、單筆口數上限、滑價跳數與 SMTP 告警設定）。
   - 透過反向代理（如 Nginx + TLS）提供 HTTPS，並維持 `api.require_https_cookie: true`。

---

## 六、詳細 LOG 記錄與查詢範例

本系統所有日誌皆以 **JSON Lines（`.jsonl`）** 格式依台北日期自動分目錄整理，並於跨日自動壓縮（`.jsonl.gz`）：

```text
LOGS/
└── 2026-12-15/
    ├── app.jsonl         # 核心引擎、規則評估、送單核檢、對帳、API 操作完整軌跡
    └── watchdog.jsonl    # 獨立心跳監督程序檢查與異常紀錄
```

### 每筆 JSONL 欄位結構
| 欄位 | 說明 |
|---|---|
| `ts_utc` / `ts_taipei` | UTC 與台北時區 ISO-8601 時間戳記 |
| `trading_day` | 歸戶交易日（含夜盤跨午夜歸戶） |
| `mode` | 執行模式（`REPLAY` / `SIM` / `OBSERVE` / `LIVE`） |
| `level` / `service` / `module` | 等級、服務名、模組名 |
| `event_code` | 標準事件代碼（如 `ENGINE_CONNECTED`、`RULE_ARMED`、`ORDER_DISPATCHED`、`EMERGENCY_HALT`） |
| `trace_id` | 全流程追蹤碼（串接訊號 → 意圖 → 委託 → 成交 → 稽核） |
| `contract_key` / `rule_version` / `position_revision` | 關聯契約與版本 |
| `reason` / `details` | 已自動脫敏之事件詳情 |

### 常用日誌查詢指令範例
```bash
# 1. 即時追蹤今日所有事件（人類可讀格式）
tail -f LOGS/$(date +%Y-%m-%d)/app.jsonl | jq -r '[.ts_taipei, .level, .module, .event_code, .trace_id // "-", .reason] | @tsv'

# 2. 依特定 trace_id 追蹤單筆平倉完整生命週期
grep "tr-abc123" LOGS/2026-12-15/app.jsonl | jq .

# 3. 篩選所有 ERROR 或 WARNING 事件
jq 'select(.level == "ERROR" or .level == "WARNING")' LOGS/2026-12-15/app.jsonl
```

---

## 七、維運工具（備份、安全還原、清理與 Watchdog）

```bash
# 1. 啟動獨立心跳監督程序（每 5 秒檢查，主服務停擺逾 15 秒立即寫入 watchdog.jsonl 告警）
uv run shioaji-guard watchdog --config config/replay.yaml --interval 5 --stale 15

# 2. SQLite 線上熱備份（不中斷主服務）
uv run shioaji-guard backup --config config/replay.yaml

# 3. 從備份安全還原（還原後強制 halted=true 並停用所有 ARMED 規則）
uv run shioaji-guard restore --config config/replay.yaml --backup backups/replay_demo_20261215T020000Z.db

# 4. 過期日誌清理（先 --dry-run 試算；自動保護含 UNKNOWN/MANUAL 未結案件之交易日）
uv run shioaji-guard cleanup --config config/replay.yaml --dry-run
uv run shioaji-guard cleanup --config config/replay.yaml
```

若以 `systemd` 常駐部署，請參考並調整 [deploy/shioaji-guard.service](deploy/shioaji-guard.service) 與 [deploy/shioaji-watchdog.service](deploy/shioaji-watchdog.service)。

---

## 八、常見異常排錯手冊（Runbook）

| 異常狀況 | 系統自動保護行為 | 操作者處置步驟 |
|---|---|---|
| **案件進入 `UNKNOWN` 或 `MANUAL`** | 該部位與新時段授權鎖定，絕不自動重送 | 1. 登入永豐官方軟體（大戶投／好神通）確認實際成交與庫存<br>2. 於 P04 點擊「立即執行全量唯讀對帳」<br>3. 確認 `trace_id` 對應委託已收斂後再重新評估 |
| **查詢部位逾時 (`POSITION_QUERY_FAILED`)** | 保留前一次已知部位並標記 `ERROR`，暫停自動平倉（絕不當空倉） | 檢查網路與永豐連線狀態，恢復後系統會自動重新全量同步 |
| **WebSocket 離線超過 6 秒** | 前端顯示紅色離線橫幅，自動停用送單與啟用按鈕（保留緊急停止） | 確認主程序與反向代理是否存活；必要時直接至券商官方介面撤單 |
| **磁碟空間不足 (`free_mib < min_free_mib`)** | 立即拒絕新授權與送單並發送告警 | 執行 `shioaji-guard cleanup` 或移出舊備份釋放空間 |
| **事件佇列滿載 (`EVENT_QUEUE_OVERFLOW`)** | 立即觸發 `halt()` 與 `CRITICAL` 告警，絕不靜默丟棄成交／委託 | 檢查主機 CPU／IO 負載與日誌 `LOGS/YYYY-MM-DD/app.jsonl`，排查後重啟並核對部位 |
| **Watchdog 報 `HEARTBEAT_TIMEOUT`** | 寫入 `watchdog.jsonl` 並告警 | 立即至券商端確認既有掛單與持倉，確認主服務狀態與系統日誌 |

---

## 九、v2.0 Phase 1：多組垂直價差監控、移動停利與 Telegram 通知

本系統已依 [Shioaji_SA_v2.0.md](Shioaji_SA_v2.0.md) 與 [Shioaji_SD_v2.0.md](Shioaji_SD_v2.0.md) 完成 **Phase 1（`OBSERVE` 模式驗證）**：
1. **多組賣近買遠垂直價差硬持久化**：
   - 於 **P02 即時部位管理** 使用「一鍵無歧義候選綁定」或「手動綁定垂直價差精靈」（支援多組並存與共用履約價拆分配對，強制總分配口數 $\le$ 券商實際口數）。
   - 配對關係、成本基準與高水位（HWM）即時寫入 SQLite WAL，斷線或重啟自動復原；若單腳消失或共用腳口數不足則自動轉 `BROKEN_PAIR` 並發 `CRITICAL` 告警。
2. **移動停利／保本／硬停損（`OBSERVE_ARMED` 零實單模擬）**：
   - 於 **P03 規則與預覽啟用** 建立垂直價差規則並經 30 秒一次性預覽啟用；系統依雙腳合法五檔計算合成平倉淨成本 $P_{\text{net}} = \text{ask}_S - \text{bid}_L$ 並持久化高水位（絕不使用 `last` 價），命中時寫入 `OBSERVE_ONLY` 稽核並推播 Telegram。
3. **啟用 Telegram Bot 即時通知**：
   - 在 `.env` 中填入：
     ```dotenv
     TELEGRAM_BOT_TOKEN=您的BotToken
     TELEGRAM_CHAT_ID=您的ChatID
     ```
   - 在設定檔（如 `config/observe.local.yaml`）加入：
     ```yaml
     telegram:
       enabled: true
       min_severity: HIGH
       notify_on_observe_trigger: true
       fallback_to_smtp_on_fail: true
     ```
   - 重啟服務後，至 **P04 點擊「發送 Telegram 測試訊息」** 即可即時驗證手機推播。

---

## 十、自動化驗收測試（T01–T26、T33）

本專案包含覆蓋 v1.0 **T01–T20** 與 v2.0 Phase 1 **T21–T26、T33** 的完整自動化測試套件：

```bash
cd /home/tonymint223/Gemini/Monitor_Dashboard
uv run pytest -v
```
