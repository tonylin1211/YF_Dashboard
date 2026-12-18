# 多券商期權帳務與自動平倉系統｜系統設計書 SD（v3.0 單一程式碼庫與雙獨立實例）

**版本 3.0　｜　2026-12-19　｜　Python 開發、部署與維運基準（永豐 + 凱基）**

本設計書對應 [Guard_SA_v3.0.md](Guard_SA_v3.0.md) 之 FR16–FR18，完全向下相容 v1.0（T01–T20）與 v2.0（T21–T33）。核心目標為定義統一的 `BrokerAdapter` 抽象介面、凱基 `KgiBrokerAdapter` 介接規格，以及 Linux Mint 雙獨立實例的隔離部署標準。

---

## 1　雙獨立實例部署拓撲與程式碼結構

```mermaid
flowchart TB
  subgraph Codebase["單一程式碼庫 (guard-core + UI)"]
    Core["GuardEngine / SpreadValuation / ComboGate / Telegram"]
    Proto["BrokerAdapter Protocol"]
    Core --> Proto
  end

  subgraph Inst1["實例 1：guard-sinopac.service (.venv-sinopac)"]
    Cfg1["config.sinopac.yaml + .env.sinopac"]
    Adp1["ShioajiBrokerAdapter (shioaji)"]
    DB1[("data/sinopac_live.db")]
    Port1["127.0.0.1:8001 (深紅主題)"]
    Adp1 <-->|"TLS / Stream"| B1["永豐期貨主機"]
  end

  subgraph Inst2["實例 2：guard-kgi.service (.venv-kgi)"]
    Cfg2["config.kgi.yaml + .env.kgi"]
    Adp2["KgiBrokerAdapter (kgisuperpy + libCGCrypt.so)"]
    DB2[("data/kgi_live.db")]
    Port2["127.0.0.1:8002 (深藍主題)"]
    Adp2 <-->|"TLS / SWQuote"| B2["凱基期貨主機"]
  end

  Proto -.->|"執行期依設定載入"| Adp1
  Proto -.->|"執行期依設定載入"| Adp2
```

### 專案目錄規劃（選用依賴分離）
```text
option-guard/
├── pyproject.toml              # 定義核心依賴與 optional-dependencies: [sinopac], [kgi]
├── src/guard/
│   ├── core/                   # 100% 共用：engine, valuation, rules, combo_gate, reconciler
│   ├── adapters/
│   │   ├── base.py             # BrokerAdapter Protocol、BrokerCapabilities、統一領域模型
│   │   ├── factory.py          # 依 config.broker.type 動態延遲匯入對應 Adapter
│   │   ├── replay/             # 離線回放 Adapter（共用測試基準）
│   │   ├── shioaji/            # 永豐實作（僅於 [sinopac] 環境載入）
│   │   └── kgi/                # 凱基實作（僅於 [kgi] 環境載入）
│   ├── audit/                  # SQLite WAL、TelegramNotifier（帶 instance/broker 前綴）
│   └── api/                    # FastAPI + Vue 3（依 instance 設定渲染主題色與標籤）
├── configs/
│   ├── config.sinopac.yaml
│   └── config.kgi.yaml
└── deploy/systemd/
    ├── guard-sinopac.service
    └── guard-kgi.service
```

> **延遲匯入（Lazy Import）原則**：`adapters/factory.py` 僅在 `broker.type == "sinopac"` 時匯入 `shioaji`，僅在 `broker.type == "kgi"` 時匯入 `kgisuperpy`，確保 `.venv-sinopac` 不必安裝凱基套件，`.venv-kgi` 亦不必安裝永豐套件。

---

## 2　統一 `BrokerAdapter` 抽象介面（`adapters/base.py`）

核心引擎僅依賴以下不可變能力宣告與 Protocol，徹底解耦券商實作：

```python
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Protocol

@dataclass(frozen=True)
class BrokerCapabilities:
    broker_type: str                  # "sinopac" | "kgi" | "replay"
    supports_sim_combo_order: bool    # 永豐 False；凱基待 PoC 確認
    supports_native_spread_key: bool  # 永豐 False；凱基 True (spKey)
    sim_trading_hours_only: bool      # 凱基 True (營業日 10:00-22:00)
    min_order_interval_ms: int        # 凱基 SIM 須 >= 1000 ms
    max_quote_subscriptions: int      # 永豐 160 (內部預算)；凱基依 SWQuote 實測設定

class BrokerAdapter(Protocol):
    @property
    def capabilities(self) -> BrokerCapabilities: ...

    def connect_and_login(self) -> AccountIdentity: ...
    def verify_ca_signing(self) -> bool: ...
    def disconnect(self) -> None: ...

    # 帳務與部位查詢（回傳統一領域模型，金額皆為 Decimal）
    def fetch_margin(self) -> MarginSnapshot: ...
    def fetch_positions(self) -> list[PositionItem]: ...
    def fetch_open_orders(self) -> list[BrokerOrderView]: ...
    def fetch_realized_pnl(self, date_from: str, date_to: str) -> list[RealizedPnlItem]: ...

    # 行情訂閱（統一轉譯為不可變 QuoteBookEvent / TradeTickEvent 推入 queue）
    def subscribe_quotes(self, contract_keys: list[str], on_event: Callable[[QuoteEvent], None]) -> None: ...
    def unsubscribe_quotes(self, contract_keys: list[str]) -> None: ...

    # 唯一送單與撤單介面（強制 LMT / IOC / Cover）
    def place_single_close_order(self, req: SingleCloseRequest) -> OrderDispatchResult: ...
    def place_combo_close_order(self, req: ComboCloseRequest) -> OrderDispatchResult: ...
    def cancel_order(self, broker_key: str) -> CancelResult: ...
    def sync_order_status(self, broker_key: str | None = None) -> list[OrderStatusUpdate]: ...
```

---

## 3　凱基 `KgiBrokerAdapter`（`kgisuperpy`）介接契約

### 3.1 登入、帳號綁定與 Linux 憑證簽章
- **啟動登入**：呼叫 `kgi.login(id=..., password=..., simulation=(mode == "SIM"))`，透過 `set_FutAccount()` 精確比對設定檔白名單之帳號末碼，找不到即停止（符合 FR01）。
- **Linux 簽章庫**：於 `guard-kgi.service` 透過 `LD_LIBRARY_PATH` 或系統路徑載入 `libCGCrypt.so`，`LIVE` 模式啟動時強制執行 `verify_ca_signing()` 驗證，失敗直接鎖定停單。
- **測試時段防呆**：當 `mode == "SIM"` 且不在營業日 `10:00–22:00` 時，主動標示「凱基測試主機非開放時段」並阻止無效連線重試。

### 3.2 帳務與部位映射（原生 `spKey` 整合）
- **帳務 (`FutAccount.Margin`)**：
  - `EQUITY` $\rightarrow$ `equity`、`IAMT` $\rightarrow$ `initial_margin`、`MAMT` $\rightarrow$ `maintenance_margin`、`EXCESS` $\rightarrow$ `available_margin`。
- **部位 (`FutAccount.PositionDetail`)**：
  - 除標準契約、方向、口數、均價外，額外讀取 `SPREAD`（`Y`/`N`）、`spKey`（複式單組合單號）及第二腳資訊（`ComID2`, `CP2`, `StrikePrice2`），寫入統一模型之 `native_spread_key` 選用欄位。
  - **與 v2.0 SQLite 硬持久化整合**：當 `native_spread_key` 存在且兩腳皆齊全時，候選配對引擎可直接標記為「券商原生配對建議」供操作者一鍵確認並寫入 SQLite WAL；重啟後仍以 SQLite 紀錄與券商最新快照雙重核對，任一腳缺失即觸發 `BROKEN_PAIR` 告警。

### 3.3 即時行情（強制採用 `SWQuote`）
- 因凱基 `FutQuote` 僅提供 `TXF`（大台），`KgiBrokerAdapter` 針對所有期權契約（`TMF` 微台、`TXO` 週三／週五／月選）**統一透過 `SWQuote.subscribe` 訂閱 `Orderbook`（最佳五檔）與 `MatchInfo`（成交）**。
- Callback 執行緒僅複製買賣五檔價量、來源時戳與試撮標記，轉為不可變 `QuoteEvent` 投入主引擎 Thread-safe Queue，不於 Callback 中執行任何計算或 DB 寫入。

### 3.4 委託與回報（單腳與複式）
- **送單**：透過 `FutOrder.create_order` 封裝單腳與複式平倉委託，嚴格鎖定限價（`LMT`）、`IOC` 與平倉倉別（`Cover`），禁止 `ROD`、`MKT` 與開新倉。
- **回報**：監聽 `FutAccount.ExecReport`，依 `Market` 欄位區分單式與選擇權複式（`Market=3`），將雙腳成交明細映射為統一 `ComboLegFillEvent` 供對帳器執行嚴格去重。

---

## 4　嚴格 YAML v3.0 設定契約擴充

於既有 YAML 頂層新增必填 `instance` 與 `broker` 區塊（其餘 `execution`、`combo_execution`、`telegram`、`spread_rules` 完全沿用 v2.0）：

```yaml
# 實例識別與隔離設定（每個實例必須唯一）
instance:
  instance_id: "kgi_main"          # 唯一實例代號，寫入日誌、檔名與 Telegram 前綴
  display_name: "凱基主帳戶"
  ui_theme_color: "#1D4ED8"        # 永豐建議 #B91C1C，凱基建議 #1D4ED8
  bind_host: "127.0.0.1"
  bind_port: 8002                  # 永豐 8001、凱基 8002
  db_path: "data/kgi_live.db"      # 獨立 SQLite WAL 檔案
  lock_file: "/run/option-guard/kgi_main.lock"

# 券商 Adapter 選擇（憑證與密碼嚴禁寫入 YAML，僅由對應 .env 注入）
broker:
  type: "kgi"                      # "sinopac" | "kgi" | "replay"
  account_alias: "KGI_FUT_MAIN"
  env_file: ".env.kgi"
```

---

## 5　Linux Mint 雙實例維運與安裝規範

1. **獨立虛擬環境建置**：
   - 永豐環境：`python3.11 -m venv .venv-sinopac && .venv-sinopac/bin/pip install -e ".[sinopac]"`
   - 凱基環境：`python3.11 -m venv .venv-kgi && .venv-kgi/bin/pip install -e ".[kgi]"`
2. **獨立 systemd 服務**：
   - `guard-sinopac.service` 執行 `.venv-sinopac/bin/guard-server --config configs/config.sinopac.yaml`。
   - `guard-kgi.service` 執行 `.venv-kgi/bin/guard-server --config configs/config.kgi.yaml`（並注入 `LD_LIBRARY_PATH` 指向 `libCGCrypt.so`）。
3. **心跳監督**：外部監督程序同時監控兩個實例的 `/api/v1/health` 端點，任一實例心跳逾 15 秒未更新即發送帶 `[SINOPAC]` 或 `[KGI]` 標記的 `CRITICAL` Telegram 告警，另一實例不受影響繼續運行。

---

## 6　v3.0 新增驗收測試矩陣（T34–T40）

| 編號 | 測試項目 | 條件與操作 | 必須觀察到的結果 |
|---|---|---|---|
| **T34** | 雙實例隔離與互斥 | 同時啟動 `sinopac` (8001) 與 `kgi` (8002)；嘗試誤設相同 DB 或 Port；強制 `kill -9` 永豐實例 | 重複 DB/Port 啟動即拒絕；永豐崩潰時凱基行情、HWM 與平倉完全不受影響 |
| **T35** | `BrokerAdapter` 契約一致性 | 以同一套規則與合成行情分別驅動 `Replay`、`Shioaji`、`Kgi` Adapter 單元測試 | 三者輸出的 `MarginSnapshot`、`PositionItem`、`QuoteEvent` 型別與 Decimal 精度 100% 一致 |
| **T36** | 凱基 `SWQuote` 行情與過濾 | 透過 `SWQuote` 訂閱微台與 `TXO` 五檔，注入試撮、無量與雙腳超時差封包 | 正確過濾無效報價，不污染 HWM 亦不誤觸停損／移動停利 |
| **T37** | 凱基原生 `spKey` 配對與斷腳 | 讀入含 `SPREAD=Y` 與 `spKey` 之多組垂直價差部位；模擬外部人工平掉其中一腳 | 自動產生正確候選配對並持久化；單腳消失立即轉 `BROKEN_PAIR` 並推播 `[KGI]` Telegram 告警 |
| **T38** | 能力宣告與 UI 防誤操作 | 同時開啟 8001 與 8002 瀏覽器視窗，檢視標頭色、分頁標題與 Telegram 推播 | 永豐紅／凱基藍清楚區分，實單二次確認顯示正確券商與末碼，Telegram 標頭無混淆 |
| **T39** | 凱基簽章自檢與 `SIM` 時段保護 | 移除 `libCGCrypt.so` 權限啟動 `LIVE`；於非營業日或 22:00 後啟動凱基 `SIM` | `LIVE` 簽章失敗即鎖定停單；`SIM` 非開放時段明確提示並阻擋無效重試 |
| **T40** | 凱基 1 口極小額 `LIVE` 複式冒煙 | 人工監看下以凱基帳戶執行 1 口極窄／低權利金 Bear Call 與 Bull Put 複式 `LMT/IOC/Cover` 平倉 | 確認 `FutOrder` 參數、淨價正負號、`ExecReport (Market=3)` 雙腳成交與庫存對帳 100% 一致 |