# 永豐期權帳務與自動平倉系統｜系統設計書 SD（v2.0 垂直價差複式平倉與 Telegram 通知）

**版本 2.0.1　｜　2026-12-19　｜　Python 開發、測試與維運基準（含永豐 SIM 實測邊界修訂）**

本設計書對應 [Shioaji_SA_v2.0.md](Shioaji_SA_v2.0.md) 之 FR11–FR15，並完全向下相容 [Shioaji_SD_v1.0.md](Shioaji_SD_v1.0.md)（v1.0 單腳功能與 T01–T20 驗收測試維持 100% 不破壞）。所有券商複式 API 介面均已於本機實測核對 **`shioaji==1.8.1`** SDK 原始型別定義；即時通知介面參考使用者既有 `tonylin1211/ptt_monitor/notifier.py` 之 Telegram Bot 架構並強化安全性與非同步重試。

---

## 1　系統演進架構與兩階段交付邊界

```mermaid
flowchart TD
  Broker["永豐 Shioaji 1.8.1"] -->|"雙腳 BidAsk v1 串流"| Adapter["ShioajiBrokerAdapter"]
  Adapter --> Engine["單一事件處理器 (GuardEngine)"]
  Engine --> SpreadVal["SpreadValuationEngine (純 Decimal + HWM)"]
  SpreadVal -->|"Phase 1 OBSERVE"| ObsLog["記錄 OBSERVE_ONLY + 稽核"]
  SpreadVal -->|"Phase 2 SIM/LIVE"| ComboGate["ComboExecutionGate (唯一複式送單入口)"]
  ComboGate -->|"place_comboorder (LMT/IOC/Cover)"| Adapter
  ComboGate -->|"受控重試 (<=N次, <=總滑價頂)"| ComboGate
  ComboGate -->|"重試耗盡 / UNKNOWN -> MANUAL (零拆腿)"| Notify["多通路告警派送 (LOCAL / TELEGRAM / SMTP)"]
  ObsLog --> Notify
  Notify --> TG["TelegramNotifier (Bot API + HTML 跳脫)"]
  Engine --> DB["SQLite WAL (含 HWM 與重試持久化)"]
  Engine --> UI["Vue 3 儀表板 (P01-P04)"]
```

### Phase 1 與 Phase 2 實作邊界表

| 模組 | Phase 1（`OBSERVE` 先行上線） | Phase 2（`REPLAY` 全測 → 1 口 `LIVE` 冒煙 → `LIVE` 實單） |
|---|---|---|
| **垂直價差群組與估值** | 完整實作 `SpreadGroup` 綁定、候選辨識、純 Decimal 組合淨價與雙腳點差／時間差過濾 | 沿用 Phase 1，無須重寫 |
| **HWM 與移動停利／保本／硬停損** | 完整實作 SQLite HWM 持久化、防抖確認、`OBSERVE_ONLY` 模擬觸發記錄與 P02/P03 預覽面板 | 啟用實際觸發轉送 `ComboExecutionGate` |
| **Telegram 即時通知** | 完整實作 `TelegramNotifier`（參考 `ptt_monitor/notifier.py`，升級 `HTML` 跳脫、5s 超時、10/30/120s 退避重試、Token 脫敏與 P04 測試鈕），於 `OBSERVE` 實測收發 | 接軌複式平倉完成／重試耗盡轉 `MANUAL` 即時推播（並支援 SMTP 備援） |
| **複式原生下單 (`place_comboorder`)** | 僅定義 Protocol 與 `ReplayBrokerAdapter` 離線回放測試；`OBSERVE` 強制封鎖實單 | 實作 `ShioajiBrokerAdapter.place_combo_close_order()`、通過 `REPLAY` T27–T31 與 1 口極小額 `LIVE` 冒煙關卡（T32）後開放常態使用 |

---

## 2　永豐 `shioaji==1.8.1` 複式單介接契約（實測核對版）

本節介面均已直接核對 `.venv` 中安裝之 `shioaji==1.8.1`（`_core.pyi`）：

### 2.1 建構原生複式平倉單（標準鎖定寫法）
針對已持有的賣近買遠垂直價差（賣腳契約 $C_{\text{short}}$、買腳契約 $C_{\text{long}}$），平倉方向必然是「**買回賣方腳 (`Action.Buy`) + 賣出買方腳 (`Action.Sell`)**」：

```python
# 1. 建構帶明確平倉方向的兩腳 ComboBase（保留 category/root 資訊供 SDK 識別）
leg_buy_back = sj.ComboBase.from_contract(short_leg_contract, sj.Action.Buy)
leg_sell_out = sj.ComboBase.from_contract(long_leg_contract, sj.Action.Sell)
combo_contract = sj.ComboContract(legs=[leg_buy_back, leg_sell_out])

# 2. 建立強制平倉限價 IOC 複式委託（明確指定 ComboType.PriceSpread）
combo_order = sj.ComboOrder(
    price=float(net_limit_price),               # 由純 Decimal 價梯進位後轉 float
    quantity=order_qty,                         # 正整數，雙腳等口數
    price_type=sj.FuturesPriceType.LMT,         # 僅允許 LMT
    time_in_force=sj.OrderType.IOC,             # 僅允許 IOC（嚴禁 ROD / MKT）
    octype=sj.FuturesOCType.Cover,              # 強制鎖定 Cover 平倉
    combo_type=sj.ComboType.PriceSpread,        # 明確指定垂直價差
    account=self._fut_account,
)

# 3. 唯一送單入口呼叫
combo_trade: sj.ComboTrade = self._api.place_comboorder(
    combo_contract=combo_contract,
    order=combo_order,
    timeout=self.cfg.execution.order_ack_timeout_ms,
)
```

### 2.2 永豐 `SIM` 實測邊界與 Phase 2 上線前關卡（2026-12-19 實測修訂）
2026-12-19 以具交易／模擬權限之 API Key 於 `shioaji==1.8.1` + `Shioaji(simulation=True)` 實機探測結果確認：
- **永豐 `SIM` 明確不支援複式委託與複式查單**：呼叫 `api.place_comboorder()` 與 `api.update_combostatus()` 皆直接由 SDK 拋出 `ShioajiValueError: Combo orders are not available in paper/simulation mode`（但 `SIM` 可用於新 API Key 的單式期貨模擬下單測通、`list_positions`、`list_trades`、`margin` 與雙腳行情訂閱測試）。
- **SDK 預設欄位風險備忘**：建構 `sj.ComboOrder(...)` 時若未顯式傳入 `action`，`shioaji==1.8.1` 會預設帶入 `action=Action.Sell`，同時兩支腳 `ComboBase` 各自也帶有 `action=Buy/Sell`。

因此，**Phase 2 程式碼完成後，改採「雙關卡驗證」並留存完整 JSONL LOG 證據，全部通過始得常態啟用 `LIVE` 複式自動平倉**：
1. **關卡一（`REPLAY` 全狀態機驗收 T27–T31）**：於離線回放完整驗證 `LMT/IOC/Cover` 契約鎖定、有限次重試、部分成交口數遞減、重試耗盡／超滑價頂轉 `MANUAL` + Telegram、`RETRY_WAIT` 期間 `halt()` 中止、以及收到 `sj.OrderOutcomeUnknownError` 時轉 `UNKNOWN` 絕不重送。
2. **關卡二（正式盤人工監看下 1 口極小額 `LIVE` 冒煙 T32）**：
   - 於操作者全程人工監看下，以 **1 口極窄／低權利金深價外 Bear Call Spread 與 Bull Put Spread** 各執行 1 次 `LIVE` 複式平倉冒煙驗證。
   - 核對 `ComboOrder.action` 與 `ComboBase.action` 之組合方向、`net_limit_price` 正負號、`api.update_combostatus(account=...)`、`api.list_combotrades()` 與 `ComboStatus.deals` 雙腳成交結構及帳務對帳 100% 一致。

### 2.3 複式淨價跳動級距檢核（Tick Ladder）
- 選擇權垂直價差淨價依期交所價差跳動單位檢核（以淨價絕對值 $|p|$ 對照 `TXO_STD` 級距表，並保留符號；允許淨價為正、零或負數，並檢查不得超出雙腳各自漲跌停推導之合法淨價上下限）。
- 平倉方向滑價調整永遠朝「**願意付出更高淨平倉成本**」方向移動 $k$ 跳（$P_{\text{limit}} = \text{step\_net\_ticks}(P_{\text{net}}, +k)$），以增加買回平倉成交機率。

---

## 3　SQLite WAL 資料庫擴充 Schema（Alembic 遷移 v2）

維持 v1.0 全表按環境與帳戶隔離、UTC 微秒時間與 Decimal 字串原則，新增 6 張資料表：

| 資料表 | 主要欄位與唯一性約束 | 設計目的 |
|---|---|---|
| `spread_group` | `spread_id` PK、`account_alias`、`label`（操作者自訂名稱）、`strategy_type` (`BEAR_CALL_SPREAD` / `BULL_PUT_SPREAD`)、`short_position_key`、`long_position_key`、`short_contract_key`、`long_contract_key`、`expiry_date`、`strike_width`、`allocated_qty`、`entry_short_price`、`entry_long_price`、`entry_net_credit`、`cost_source` (`LOT_DSEQ` / `BROKER_AVG` / `OPERATOR_CONFIRMED`)、`short_dseq_json`、`long_dseq_json`、`binding_source` (`OPERATOR_MANUAL` / `CANDIDATE_CONFIRMED` / `IMPORTED_YAML`)、`status` (`ACTIVE` / `BROKEN_PAIR` / `CLOSED`)、`status_reason`、`short_epoch`、`short_revision`、`long_epoch`、`long_revision`、`created_at_us`、`updated_at_us`、`archived_at_us` | **硬持久化**每一組垂直價差之雙腳配對、成本基準與 `dseq` 批號參照，徹底避免斷線或重啟遺失配對 |
| `spread_leg_allocation` | `alloc_id` PK、`spread_id` FK、`account_alias`、`position_key`、`leg_role` (`SHORT_LEG` / `LONG_LEG`)、`allocated_qty`、`active`。UNIQUE(`spread_id`, `position_key`) + 索引(`account_alias`, `position_key`, `active`) | 支援**多組價差同時並存**（含不同組共用同履約價多口拆分配對），於 `BEGIN IMMEDIATE` 內強制檢核總分配口數不變量：$\sum_{\text{active}} \text{allocated\_qty}(pk) \le \text{broker\_qty}(pk)$；且與單腳獨立規則互斥（已分配口數須從獨立單腳可平量中扣除，預設禁止同時設為 `INDEPENDENT`） |
| `spread_rule_version` | PK(`rule_id`, `version`)、`spread_id`、`account_alias`、`rule_json`、`rule_hash`、`created_by`、`created_at_us` | 不可變垂直價差規則版本表（支援樂觀鎖 `If-Match`） |
| `spread_activation` | `activation_id` PK、`rule_id`、`version`、`spread_id`、`short_epoch`、`short_revision`、`long_epoch`、`long_revision`、`basis_json`、`expires_at_us`、`state`、`actor`、`created_at_us`、`updated_at_us`。有效狀態 (`ARMED`/`TRIGGERED`) 對 `spread_id` 建唯一部分索引 | 確保同一價差組同時至多僅一筆有效授權 |
| `spread_trailing_state` | `activation_id` PK、`hwm_profit_pts`、`lowest_close_cost`、`breakeven_armed`、`breakeven_armed_at_us`、`trailing_armed`、`trailing_armed_at_us`、`last_valid_eval_us`、`updated_at_us` | 持久化高水位 (HWM) 與保本／移動停利啟動狀態，斷線重啟不遺失 |
| `combo_close_intent` | `intent_id` PK、`activation_id` UNIQUE、`spread_id`、`trace_id`、`trigger_reason` (`HARD_SL`/`BREAKEVEN_STOP`/`HARD_TP`/`TRAILING_TP`)、`requested_qty`、`reserved_qty`、`max_attempts`、`attempts_used`、`initial_eval_net_price`、`max_limit_price`（總滑價硬頂）、`state`、`outcome`、`detail_message`、`created_at_us`、`updated_at_us` | 一次授權至多一個複式平倉意圖，嚴格管制重試次數與總滑價硬頂 |
| `combo_attempt` | `attempt_id` PK、`intent_id` FK、`attempt_no` (1..N)、`broker_key`、`sent_limit_price`、`qty`、`status`、`cum_filled`、`cancelled_qty`、`reject_reason`、`sent_at_us`、`ack_at_us`。UNIQUE(`intent_id`, `attempt_no`) | 完整記錄每一次受控 `IOC` 重試與結果 |
| `combo_leg_fill` | `fill_id` PK、`intent_id`、`attempt_id`、`account_alias`、`trading_day`、`broker_key`、`contract_key`、`leg_role` (`SHORT_CLOSE`/`LONG_CLOSE`)、`deal_id`、`qty`、`price`、`exchange_ts_us`。UNIQUE(`account_alias`, `trading_day`, `broker_key`, `contract_key`, `deal_id`) | 對應 `ComboStatus.deals` 雙腳逐筆成交嚴格去重 |

另擴充既有告警派送：新增 `alert_channel_delivery`（PK `delivery_id`，`alert_id`、`channel` (`LOCAL`/`TELEGRAM`/`SMTP`)、`delivery_state`、`attempts`、`next_retry_at_us`、`last_error`），使 **Telegram 與 SMTP 各自獨立重試互不阻塞**（且當 Telegram 終敗時可自動備援觸發 SMTP，延續 `ptt_monitor/notifier.py` 之備援理念）。

### 3.1 多組價差之斷線重連與重啟配對還原演算法（`reconcile_spread_bindings`）
為確保**無論斷線、網路抖動或主機重啟，已綁定的多組垂直價差絕不混淆或遺失**，系統於「每次啟動、斷線重連完成、以及每次全量 `sync_positions()` 成功後」執行下列確定性核對演算法：

1. **載入硬持久化狀態**：從 SQLite WAL 讀取所有 `status = 'ACTIVE'` 之 `spread_group` 及其 `spread_leg_allocation`、`spread_trailing_state`（含 HWM）。
2. **查詢錯誤保護**：若本次 `list_positions()` 失敗或逾時（`DataStatus.ERROR`），**嚴禁修改或解除任何既有 `spread_group` 配對**，僅標記資料過期並暫停評估。
3. **逐組檢核雙腳存續**：
   - 若某組的 `short_position_key` 與 `long_position_key` 於最新券商快照**雙雙歸零** → 自動將該組狀態轉為 `CLOSED`（`archived_at_us = now`）、釋放 `spread_leg_allocation`，保留歷史 HWM 與稽核紀錄。
   - 若僅**單腳消失**（另一腳仍在）→ 無法構成完整價差，立即將該組標記 `BROKEN_PAIR`、失效其 `spread_activation`、發出 `CRITICAL` 告警（含 Telegram 推播）。
4. **依 `position_key` 核對總分配口數不變量**：
   - 針對每個仍存續的 `position_key`，加總所有引用該腳位之 `ACTIVE` 價差組口數 $S_{\text{alloc}} = \sum \text{allocated\_qty}$。
   - 若 $S_{\text{alloc}} \le \text{broker\_qty}(pk)$：
     - **重啟／重連正常復原 (`REBOUND_OK`)**：更新各組最新 `epoch / revision` 快照參照，完整保留每組的 `entry_net_credit`、`dseq` 參照與歷史 HWM（但若屬於盤中非預期縮減或均價變動，仍依 v1.0 鐵則使舊 `ARMED` 授權失效待人工覆核）。
   - 若 $S_{\text{alloc}} > \text{broker\_qty}(pk)$（代表外部人工平掉部分口數，系統無法判斷被平的是哪一組）：
     - **零猜測保護**：將**所有共用該 `position_key` 的有效價差組一律標記為 `BROKEN_PAIR`**、全面失效授權、發出 `CRITICAL` Telegram 告警，要求操作者於 P02 重新確認剩餘口數分配。
5. **跨機遷移與備份保證**：
   - `shioaji-guard backup` 與 `restore` 完整備份並還原 `spread_group`、`spread_leg_allocation` 與 `spread_trailing_state`（還原後仍強制 `halted=True` 與所有授權轉 `DISABLED`，但配對與成本基準完整無缺）。
   - `GET /api/v1/rules/export` 之安全 YAML 匯出同步納入所有 `ACTIVE` 價差組定義（無敏感資料、規則全為 `enabled: false`），方便跨筆電無痛還原配對。

---

## 4　嚴格 YAML v2.0 契約擴充

沿用 256 KiB 上限、禁重複鍵／錨點／別名／自訂標籤與 Pydantic `extra="forbid", strict=True`，於主設定檔新增選用區塊（未設定時完全相容 v1.0 設定檔）：

```yaml
# 垂直價差複式執行全域安全上限（零拆腿原則）
combo_execution:
  combo_type: PriceSpread          # 鎖定垂直價差
  price_type: LMT                  # 鎖定限價
  order_type: IOC                  # 鎖定 IOC（期交所不收 ROD）
  octype: Cover                    # 鎖定平倉
  allow_leg_split_fallback: false  # A 方案強制鎖定 false，嚴禁自動拆腿
  max_order_qty: 5                 # 單組單次平倉口數上限
  max_retry_attempts: 3            # 受控重試上限（1–5）
  retry_interval_ms: 2000          # 重試間隔（1000–5000 ms）
  per_attempt_slippage_ticks: 2    # 單次滑價跳數
  max_total_slippage_ticks: 6      # 全部重試累計總滑價硬頂
  max_leg_spread_ticks: 5          # 單腳最大允許點差
  max_combo_spread_ticks: 8        # 雙腳合計最大允許點差
  max_leg_skew_ms: 1500            # 雙腳五檔時間差上限

# Telegram Bot 即時通知設定（bot_token 與 chat_id 僅放 .env，嚴禁寫入 YAML！）
telegram:
  enabled: true
  min_severity: HIGH               # INFO / WARNING / HIGH / CRITICAL
  notify_on_observe_trigger: true  # Phase 1 OBSERVE 模擬觸發是否推播
  notify_on_combo_filled: true     # Phase 2 複式平倉完成是否推播
  rate_limit_per_minute: 15        # 非 CRITICAL 節流；CRITICAL 永不靜音
  fallback_to_smtp_on_fail: true   # 參考 ptt_monitor：Telegram 終敗時自動備援寄送 SMTP（若有設定）

# 已綁定垂直價差群組定義（可供安全匯出／跨機匯入重建硬持久化配對，不含任何敏感資訊）
spread_groups:
  - spread_id: "sp_20261223_c_40000_40200"
    label: "12W4 空頭價差 #1"
    strategy_type: BEAR_CALL_SPREAD
    short_contract_key: "TXO-20261223-40000-C"
    long_contract_key: "TXO-20261223-40200-C"
    allocated_qty: 1
    entry_short_price: "110"
    entry_long_price: "50"
    cost_source: OPERATOR_CONFIRMED

# 垂直價差規則範例（匯入／啟動載入一律 enabled: false，須經預覽啟用）
spread_rules:
  - id: spread_call_40000_40200
    spread_id: "sp_20261223_c_40000_40200"
    session: DAY
    quantity_mode: ALL
    quantity: null
    hard_sl_pct_of_credit: "100"       # 虧損達開倉淨收 100% 即硬停損（null 表停用）
    hard_sl_twd: null                  # 亦可用絕對虧損金額 TWD
    hard_tp_pct_of_credit: "85"        # 獲利達 85% 直接封頂停利
    breakeven_activate_pct: "35"       # 獲利達 35% 啟動移動保本
    breakeven_offset_pts: "2"          # 保本線留 +2 點覆蓋費稅
    trailing_activate_pct: "50"        # 獲利達 50% 啟動移動停利
    trailing_drawback_pts: "10"        # 自高水位回吐 10 點觸發出場
    trailing_drawback_pct: null        # 與 pts 二選一
    confirm_events: 2
    confirm_window_ms: 5000
    enabled: false
```

---

## 5　受控複式 `IOC` 重試與停止狀態機

```mermaid
stateDiagram-v2
  [*] --> RESERVED : 通過六道核檢 + BEGIN IMMEDIATE 鎖定
  RESERVED --> ATTEMPT_DISPATCHING : 檢 halted==False -> 寫入 combo_attempt(#k)
  ATTEMPT_DISPATCHING --> DONE : 全數成交 + 雙腳 deals 與部位三方一致
  ATTEMPT_DISPATCHING --> RETRY_WAIT : 回報 IOC 0成交/部分成交 且 attempt < max_retry 且仍未超總滑價頂
  ATTEMPT_DISPATCHING --> MANUAL : 拒單 / 部分成交後剩餘量達上限 / 達重試上限
  ATTEMPT_DISPATCHING --> UNKNOWN : 逾時 / 斷線 / OrderOutcomeUnknownError
  RETRY_WAIT --> ATTEMPT_DISPATCHING : 間隔到期 + 重查 halted==False + 價差合規 + 計算新限價 <= max_limit_price
  RETRY_WAIT --> MANUAL : 重試前發現 halt() / 超總滑價硬頂 / 部位已變動
  UNKNOWN --> RECONCILING : 操作者或重連執行 update_combostatus 對帳
  RECONCILING --> DONE : 雙腳一致收斂
  RECONCILING --> MANUAL : 查無單號或雙腳帳務差異
```

### 關鍵安全不變量（Invariants）
1. **重試途中按下「緊急停止 (`halt`)」**：`_halt_dispatch_lock` 一旦設旗標，處於 `RETRY_WAIT` 的意圖**立即中止後續重試**，絕不再送出下一筆委託。
2. **部分成交保護**：若第 1 次複式 `IOC` 對 2 口只成交 1 口（IOC 取消其餘 1 口），下一輪重試口數**嚴格縮減為剩餘未平口數 `remaining_qty = 1`**，絕不重複下原口數造成超賣／反手！
3. **總滑價硬頂（`max_limit_price`）**：以初次觸發時的合法對手淨價 $P_0$ 鎖定 `max_limit_price = step_net_ticks(P_0, +max_total_slippage_ticks)`。後續重試若最新市場淨價已超過 `max_limit_price`，立即中止重試轉 `MANUAL` 並發 **Telegram CRITICAL** 通知，防止極端流動性真空下被天價成交。
4. **任何進入 `MANUAL` 或 `UNKNOWN` 的狀態**：同步觸發 `AlertSeverity.CRITICAL` 寫入 `alert_outbox` 與 `alert_channel_delivery(channel="TELEGRAM")`，且**永不受非 CRITICAL 去重或速率上限壓抑**。

---

## 6　Telegram Bot 即時通知模組設計（`audit/telegram.py`）

### 6.1 參考 `tonylin1211/ptt_monitor/notifier.py` 與交易級強化對照

| 項目 | `ptt_monitor/notifier.py` 原做法 | 本系統 v2.0 強化設計 |
|---|---|---|
| **API 端點** | `POST https://api.telegram.org/bot{token}/sendMessage` | 沿用相同官方 Bot API（使用專案既有的 `httpx`，無須額外新增 `requests` 依賴） |
| **憑證管理** | 放在 `config.yaml` 的 `bot_token` / `chat_id` | **嚴格改為僅由 `.env` (`chmod 600`) 注入**，並於啟動時自動加入 `redact_text()` 黑名單，防止錯誤訊息中的 URL 意外洩漏 Bot Token |
| **訊息格式** | `parse_mode: "Markdown"`（舊版 Markdown） | **改用 `parse_mode: "HTML"` + `html.escape()`**，徹底避免契約與事件代碼中的底線（如 `BEAR_CALL_SPREAD`、`HARD_SL`、`MAIN_FUT`）觸發 Telegram `400 can't parse entities` 退單 |
| **阻塞與重試** | 同步送出、無 timeout、失敗不重試 | 獨立背景 Outbox 執行緒 + `timeout=5.0s` + **`10s → 30s → 120s` 退避重試**（並尊重 Telegram `429 Retry-After`），絕不阻塞主事件處理器 |
| **備援通道** | Telegram 失敗依序 fallback 至 Teams / Email | 延續備援理念：`LOCAL` 永遠寫入，Telegram 終敗（`FAILED_FINAL`）且已設定 SMTP 時自動補發 Email，並於儀表板置頂告警 |

### 6.2 環境變數定義（僅存 `.env`，嚴禁進 Git／YAML）
```dotenv
# Telegram Bot 推播憑證（可透過 @BotFather 建立 Bot 取得）
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```

### 6.3 脫敏與安全保護
- 所有傳送本文必先經過 `redact_text()` 過濾，且任何 HTTP 例外紀錄在寫入 `LOGS/YYYY-MM-DD/app.jsonl` 前必自動遮蔽 `bot<TOKEN>` 字串，確保日誌與訊息雙重零洩密。

---

## 7　API 與 WebSocket 擴充契約

在現有 `/api/v1` 下新增（全部承襲既有 HttpOnly Cookie + CSRF + Origin + RBAC + 冪等與樂觀鎖規則）：

| 端點 | 方法 | 權限 | 功能說明 |
|---|---|---|---|
| `/api/v1/spreads` | `GET` | `VIEWER+` | 查詢所有已綁定垂直價差組（含即時合成淨價、HWM、啟動狀態、報價品質）與自動偵測候選配對清單 |
| `/api/v1/spreads` | `POST` | `OPERATOR` | 手動確認綁定一組賣近買遠垂直價差（檢核同到期、同 Call/Put、賣近買遠、1:1 等口數、未重複歸組） |
| `/api/v1/spreads/{spread_id}` | `DELETE` | `OPERATOR` | 解除價差綁定（僅於無 `ARMED` 規則且無在途複式意圖時允許） |
| `/api/v1/spreads/{spread_id}/rules` | `POST` / `PUT` | `OPERATOR` | 建立／更新不可變垂直價差規則版本（支援 `If-Match` 樂觀鎖） |
| `/api/v1/spreads/{spread_id}/rules/{rule_id}/preview` | `POST` | `OPERATOR` | 試算開倉淨收、最大風險、即時平倉淨價、各條觸發線、重試與總滑價上限，核發 30 秒一次性 `preview_token` |
| `/api/v1/spreads/{spread_id}/rules/{rule_id}/arm` | `POST` | `OPERATOR` | 使用一次性 `preview_token` 啟用規則（`OBSERVE` 模式允許啟用「模擬監控告警模式 `OBSERVE_ARMED`」，但嚴格禁止任何送單） |
| `/api/v1/spreads/{spread_id}/rules/{rule_id}/disable` | `POST` | `OPERATOR` | 立即停用規則並保存當時 HWM 稽核紀錄 |
| `/api/v1/notifications/telegram/test` | `POST` | `OPERATOR` | 發送一則安全測試訊息至已設定之 Telegram `chat_id` 並回傳送達結果與 `trace_id` |

WebSocket `/api/v1/events` 新增事件類型：`SPREAD_QUOTE_UPDATE`（含最新淨價與 HWM）、`SPREAD_TRIGGERED`、`COMBO_ATTEMPT_UPDATE`、`TELEGRAM_DELIVERY_STATUS`。

---

## 8　v2.0 驗收測試矩陣（T21–T33）

### Phase 1 驗收案例（`OBSERVE` 監控 + HWM 移動停利 + Telegram 通知）
- **T21 垂直價差配對驗證**：正確接受 Bear Call ($K_S < K_L$) 與 Bull Put ($K_S > K_L$)；嚴格拒絕不同到期日、Call 混 Put、買近賣遠 Debit Spread、或已屬其他群組／獨立規則之重複綁定。
- **T22 組合淨值與雙腳品質過濾**：驗證 $P_{\text{net}} = \text{ask}_S - \text{bid}_L$ 純 Decimal 精度；任一腳試撮、無量、過期、單腳點差超限、雙腳合計點差超限或兩腳時間差超 `max_leg_skew_ms` 時，絕不更新 HWM 亦不累加確認次數。
- **T23 移動保本與移動停利狀態機**：驗證 SA 範例 V1–V4（未達啟動線不移動、達啟動線後 HWM 單調上升、回吐命中 `TRAILING_TP`、獲利回落命中 `BREAKEVEN_STOP`、同筆多條件命中時 `HARD_SL` 優先）。
- **T24 HWM 持久化與部位異動失效**：驗證 HWM 寫入 SQLite 重啟後不遺失（且重啟仍強制 `halted=True`）；盤中任一腳口數或均價變動時，組合授權立即自動失效並告警。
- **T25 `OBSERVE` 模擬觸發零實單**：驗證 `OBSERVE` 模式下命中硬停損／移動停利只寫 `OBSERVE_ONLY` 稽核與推播通知，Adapter 送單次數嚴格為 `0`。
- **T26 Telegram Bot 通知、HTML 跳脫、Token 脫敏與退避重試**：驗證 Telegram Bot API 正常發送（含帶底線代碼如 `BEAR_CALL_SPREAD`、`HARD_SL` 不觸發解析失敗）、失敗時依 `10/30/120s` 獨立重試不阻塞主事件迴圈、終敗時正確觸發 SMTP 備援、日誌與錯誤訊息絕不洩漏 `TELEGRAM_BOT_TOKEN`，且 `CRITICAL` 告警不受一般節流靜音。
- **T33 多組價差硬持久化、重啟自動重綁、歧義拒猜與斷腳偵測**：
  1. 帳戶同時存在 2 組同到期 Call 價差（含共用 `40000C(S)` 2 口拆分配給 `40200C(L)` 1 口與 `40300C(L)` 1 口）：驗證候選引擎不自動猜配、操作者手動綁定寫入 SQLite WAL 且強制 $\sum \text{allocated\_qty} \le \text{broker\_qty}$（超配被拒 422）。
  2. 模擬斷線重連與完整程序重啟：驗證兩組配對、各自開倉淨收與 HWM 100% 自動恢復（且重啟仍維持 `halted=True`），且查詢失敗 (`ERROR`) 絕不抹除既有配對。
  3. 模擬外部人工平掉 1 口共用腳使實際口數 `< 總分配口數`：驗證兩組同時轉 `BROKEN_PAIR`、授權失效並發送 `CRITICAL` Telegram 告警；若雙腳均歸零則自動歸檔 `CLOSED`。

### Phase 2 驗收案例（`REPLAY` 狀態機全測 + 1 口極小額 `LIVE` 冒煙關卡）
- **T27 原生複式 `LMT/IOC/Cover` 契約鎖定**：驗證唯一送單入口 `ComboExecutionGate` 送出的 `ComboOrder` 必為 `PriceSpread + LMT + IOC + Cover`，且複式淨價符合合法價梯；任何嘗試送 `ROD`/`MKT`/`New` 或拆腿送單皆被拒絕。
- **T28 受控有限次重試成功收斂**：模擬第 1 次複式 `IOC` 0 成交、第 2 次重試於總滑價硬頂內全成，驗證 `combo_attempt` 完整紀錄 2 次嘗試、`combo_leg_fill` 雙腳去重正確、最終收斂 `DONE`。
- **T29 部分成交口數遞減防反手**：模擬 2 口垂直價差第 1 次複式 `IOC` 成交 1 口，驗證第 2 次重試口數嚴格縮減為 `1` 口，絕不超平。
- **T30 重試耗盡或突破總滑價硬頂轉 `MANUAL` + Telegram**：驗證達最大重試次數或最新淨價突破 `max_limit_price` 時，立即中止、絕不自動拆腿、鎖定 `MANUAL` 並即刻推播 `CRITICAL` Telegram 告警。
- **T31 重試等待期間緊急停止 (`halt`)**：模擬意圖處於 `RETRY_WAIT` 時操作者點擊緊急停止，驗證零後續重試送出，安全收斂。
- **T32 1 口極小額 `LIVE` 人工監看冒煙關卡**（因永豐 `SIM` 實測明確拒絕 `place_comboorder`）：在完成 T27–T31 且操作者全程人工監看下，以 1 口極低權利金／窄價差之 Bear Call 與 Bull Put 於正式盤各執行 1 次複式平倉冒煙，核對 `place_comboorder`、`ComboOrder.action`、`update_combostatus`、`ComboStatus.deals` 雙腳成交與淨價正負號完全正確後，始開放常態自動平倉。
