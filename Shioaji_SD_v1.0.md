# 永豐期權帳務與自動平倉系統｜系統設計書 SD

**版本 1.0　｜　2026-12-17　｜　Python 開發、測試與維運基準**

對應同版 SA 的 FR01–FR10。隨附 YAML 為離線資料契約。本文定義實作行為與開發驗收條件，所有延遲、輪詢、額度及門檻示例均須以測試結果校準。系統尚未實作或接入券商。

## 1　部署與模組

第一版採 Linux Mint 單機常駐服務。建議 Python 3.11、Shioaji、FastAPI、Uvicorn 單 worker、Pydantic v2、SQLAlchemy 2、Alembic、SQLite WAL、前端 Vue 3 + TypeScript 靜態檔，pytest 與 Playwright 驗收。建置時先驗證目標 Python 與 Shioaji wheel 相容，鎖定實測套件與雜湊。正式環境禁止熱重載及多 worker。若改為多主機，須另設跨主機排他與交易權限隔離。

```mermaid
flowchart TD
  UI["瀏覽器"] -->|HTTPS 指令| API["FastAPI 權限與版本檢查"]
  API --> Engine["單一事件處理器"]
  Broker["永豐 Shioaji"] -->|行情與回報| Adapter["SDK 介接層"]
  Adapter --> Engine
  Engine --> Risk["部位核對與規則判斷"]
  Risk --> Gate["送單前檢查與保留"]
  Gate -->|唯一送單入口| Adapter
  Adapter -->|查詢或平倉| Broker
  Engine --> DB["SQLite 交易與稽核"]
  Gate --> DB
  Engine -->|WebSocket| UI
  Engine --> Notify["告警與心跳"]
```

|程式模組|責任與界面|
|---|---|
|bootstrap / config|取得作業系統檔案鎖，遷移 DB、載入密鑰參照、環境與帳戶白名單，建立唯一 SDK session|
|adapters/shioaji|把 SDK 型別轉成不可變事件。封裝 login、查帳、合約、訂閱、查單、平倉及撤單，其他模組不得直接引用 SDK|
|adapters/replay|讀取固定時鐘及 JSONL 事件，支援延遲、重複、拒單、部分成交及斷線注入|
|portfolio / calendar|全量快照、部位版本、商品規格、日夜盤與結算截止、人工異動辨識|
|valuation / rules|Decimal 純函式，輸入部位、行情、規則及時間，輸出估值和觸發理由，不寫 DB|
|execution / reconciliation|交易鎖、保留量、送單、成交去重、對帳及停止控制|
|api / projections|查詢唯讀投影、指令驗證、權限及增量推播，頁面只提交意圖|
|audit / notification|持久化操作及事件、通知重試與日誌清理；外部監督程序偵測主程式停止|

SDK callback 只複製必要欄位與時間，以 thread-safe queue 移交事件迴圈。SDK 呼叫交由專用執行緒序列化，避免阻塞 UI。停止旗標以執行緒安全方式優先設置。停止與送單交界以同一短鎖決定先後，已越過送單界線者視為在途。行情判斷逐筆執行，UI 可每 250 ms 合併畫面。委託及成交走高優先序佇列。佇列滿、資料缺口或 DB 無法寫入時立即切斷送單權，保留告警、重新同步，禁止用合併過的畫面行情計算確認筆數。

## 2　券商介接契約

以官方 Python 文件所述 1.7.6 以後的 Trade 回報更新行為為設計基準。實作時用鎖定版本做介面測試，不能混用不同世代的訂閱或委託範例。方括號索引見第 11 節。

|動作|介接點與處理|
|---|---|
|啟動 [1]|建立對應模擬或正式 Shioaji 實例。以 api.login 取得帳戶，依 broker_id、account_id、期貨類別精確選取。按所用版本完成憑證啟用及權限檢查。簽章不可用時不得 LIVE|
|帳務 [2]|api.margin(account=指定期貨帳戶)，不使用銀行餘額 API 替代。存 raw 與接收時間，原始敏感識別先遮罩|
|未平倉 [3]|api.list_positions(account=指定期貨帳戶)，讀 FuturePosition.id、code、direction、quantity、price、last_price、pnl。id 僅輔助查明細|
|已實現 [4]|api.list_profit_loss 依帳戶與日期區間查詢，必要時 list_profit_loss_detail。限制每次 31 日，快取已結算日，缺欄回 null|
|即時行情 [5]|依真實到期 contract 以 api.subscribe 訂閱 Tick 與 BidAsk。逐筆取成交、五檔價量、來源時間與試撮標記。移除無部位且無在途需求的訂閱|
|委託 [6]|明確指定 sj.FuturesOrder 的 account、action、price、quantity、price_type=LMT、order_type=IOC、octype=Cover，傳給 api.place_order。僅允許經驗證的期權契約|
|委成 [7]|api.set_order_callback 註冊委託與成交。api.list_trades() 取得已知全帳戶清單後按帳戶過濾。啟動、斷線或疑義時才用 api.update_status 補查，必要時 api.cancel_order(trade)|
|限制 [8]|官方頁面列帳務合計 25 次／5 秒、委託相關合計 250 次／10 秒、訂閱 200、每人最多 5 連線、每日登入 1,000 次。部署前重新核對並預留其他程式用量|
|模擬 [9]|官方模擬清單列 list_positions、list_profit_loss，未列 margin。REPLAY 用測試帳務，SIM 缺值標示不可用，OBSERVE 比對正式帳務。不得以假值通過 LIVE 檢查|

內部預算以滑動視窗限制帳務 8 次／5 秒、委託相關 10 次／10 秒，預留 2 次供撤單或查單。每個契約的兩種訂閱各算一次，內部上限 160，保護中的商品優先。多分頁共用同一連線與快照。用量逼近上限先停歷史查詢，若影響交易檢核則停止送單並告警。登入重試採 2、5、15、30、60 秒加隨機抖動，連續五次失敗暫停等待介入，認證錯誤直接停止。

### 帳務欄位字典

|畫面|Margin 欄位|顯示規則|
|---|---|---|
|前日、今日餘額及存提|yesterday_balance、today_balance、deposit_withdrawal|臺幣，正負號保留|
|權益數、權益總值|equity、equity_amount|分開呈現，不推導替換|
|原始、維持、可動用|initial_margin、maintenance_margin、available_margin|可動用欄註明券商出金口徑|
|加收、追繳、風險指標|plus_margin、margin_call、risk_indicator|保留原值，特殊值及比例單位未驗證前停用該指標規則|
|期貨未平倉及平倉|future_open_position、future_settle_profitloss|券商值，不加上即時估值|
|選擇權參考損益|option_open_position、option_settle_profitloss|分別標示未平與已平|
|費稅、權利金收支|fee、tax、royalty_revenue_expenditure|不重複扣減已含費稅的損益|

每次查詢記 request_id、起訖時間、來源與成功狀態。單一來源同時只允許一個請求，遲到的舊結果不可覆寫新版。無來源時戳時僅標示「接收時間」。欄位缺漏、型別錯誤、非有限數值不得轉成零。帳務新鮮度以成功接收時間計算，不能保證券商內部計價的時間。

## 3　領域模型與持久化

時間以 UTC 微秒保存，介面 ISO 8601 含時區，交易日以 Asia/Taipei 及交易所行事曆判定。間隔用 monotonic clock。價格與金額從字串建立 Decimal，SQL 以十進位字串保存，由 Python 計算，不做字串數字排序。顯示才四捨五入，口數為整數。所有表按環境、帳戶隔離，LIVE 與 SIM 使用不同資料庫。

|表|主要欄位及約束|
|---|---|
|instrument|contract_key PK，exchange、code、expiry、strike、right、multiplier、tick_schedule、limits、calendar_version。以實際契約唯一識別，禁用連續月代碼|
|account_snapshot|snapshot_id PK，account、trading_day、received_at、status、payload、source。索引 account + received_at|
|position_snapshot / position_item|批次 id、完整性、時間及各列 contract_key、side、qty、avg、pnl、epoch、revision。整批成功才取代上一版|
|protection_group / group_member|group_id、purpose、position_key、epoch。有效成員不可同時綁定自動規則|
|rule_version|PK(rule_id, version)，json、hash、created_by、created_at、validation。不可變更，撤回產生新版|
|activation|activation_id PK，rule_id、version、position_key、epoch、revision、basis、expires_at、state、actor。有效狀態對部位設唯一部分索引|
|close_intent|intent_id PK，activation_id UNIQUE、reason、quote_id、snapshot_id、requested、reserved、limit_price、state、trace_id。一次授權至多一個意圖|
|broker_order|intent_id UNIQUE，broker_key、sent_at、ack_at、status、cum_filled、cancelled、raw_ref。已知 broker_key 在帳戶及交易日內唯一|
|fill|account、trading_day、broker_key、deal_id 組合唯一，qty、price、exchange_ts。缺可靠成交識別則進疑義流程|
|audit_event / alert_outbox|event_id、trace_id、seq、type、ts、actor、before_after、reason、delivery_state、attempts。事件只增補，通知結果獨立更新|
|command / runtime|command_id UNIQUE、payload_hash、response、mode、halted、heartbeat、config_version。重送同鍵同內容回原結果，異內容拒絕|

position_key = 帳戶 + 真實契約 + 原始多空方向。從零再開新倉、反向、無法證明持倉連續或重啟時，建立新 epoch。數量或均價改變才更新 revision，單純價格波動不改版。外部異動使舊授權失效。若新舊兩次查詢間曾先平再開且淨量相同，快照本身無法辨識，需依賴完整回報與跨通路核對。無法驗證時不開放該契約實單。

## 4　設定契約與計算

隨附 YAML 是 v1 格式。以 safe_load 加重複鍵拒絕、禁止自訂標籤及別名、檔案上限 256 KiB，Pydantic strict、extra=forbid，所有欄位必填，null 僅限明訂欄位。匯入只產生草稿。環境、帳戶、allow_live、風控上限與秘密參照只能由主機管理，頁面或匯入不得提升權限。DB 保存已核准版本，原始檔變更須重新匯入，不自動覆蓋。匯出移除秘密並令所有規則 disabled。

|欄位|規格|
|---|---|
|environment / account_alias|REPLAY、SIM、OBSERVE、LIVE。別名須符合主機帳戶對照。DEMO 僅允許離線|
|poll / retention|時間為正整數，stale 大於輪詢週期加一次 timeout。保留日數 1–3650，重試間隔僅供讀取|
|execution|僅接受 LMT、IOC、Cover、auto_resubmit=false。口數及次數上限為正整數，跳數非負，所有 timeout、TTL、buffer 為正|
|groups|物件陣列，每組 id、purpose、members。member 含 contract_key、side。同一部位不得重複加入|
|rules|id 唯一、contract_key、side=LONG/SHORT、classification=INDEPENDENT/GROUPED、session=DAY/NIGHT。GROUPED 只允許告警。enabled 只表達候選狀態，不能代替授權|
|metric|PRICE、POINTS、PERCENT、TWD。stop_loss、take_profit 為正十進位字串或 null，不允許同時 null。PRICE 依多空檢查成本上下界及合法跳動|
|quantity_mode|ALL 時 quantity=null，若總量超單筆上限拒絕啟用。FIXED 需正整數且不超可平量或上限，禁止無聲縮量|
|confirm_events / confirm_window_ms|1–20 筆，時間窗為正整數毫秒。每條規則獨立保留同側命中的事件時間序列|
|alerts|null 表示不啟用，額度與風險指標用低於，account_loss_twd 為正損失額，達到即警示。外部通知只存管道別名|

帳戶損失告警以本交易日起始權益總值 E0 和起始累計存提 D0 為基準，變動 = E_now − E0 − (D_now − D0)。僅在存提正負、重置點及基準時間經驗證後使用。中途啟動且缺基準時顯示不可用。同一異常按帳戶、原因與契約去重，恢復後重現立即通知。

### 4.1　行情與訊號

以買一 bid、賣一 ask 評估多單 P=bid、空單 P=ask。需雙邊正價正量、bid ≤ ask、時戳合理、非試撮、未延遲且符合當前時段。行情年齡同時檢查本機接收間隔及校時後的來源時間。舊序號、重複訊息不計次，無可靠序號時以來源時間與五檔內容指紋去重。行情中斷即清除連續計數。觀察價差由合法價梯計算，跨級距逐跳計數，不能全程套用起始 tick。

```python
# 純函式規格，參數已驗證，所有價格為 Decimal
def evaluate(rule, basis, book):
    d = 1 if basis.side == "LONG" else -1
    p = book.bid if d == 1 else book.ask
    g = d * (p - basis.avg)
    if rule.metric == "PRICE":
        sl = rule.stop_loss is not None and d * (p - rule.stop_loss) <= 0
        tp = rule.take_profit is not None and d * (p - rule.take_profit) >= 0
    else:
        v = g
        if rule.metric == "PERCENT":
            v = 100 * g / basis.avg
        elif rule.metric == "TWD":
            v = g * basis.qty * basis.multiplier
        sl = rule.stop_loss is not None and v <= -rule.stop_loss
        tp = rule.take_profit is not None and v >= rule.take_profit
    return "SL" if sl else "TP" if tp else None
```

每次有效五檔更新先判斷，再移除時間窗外事件；方向改變只保留新方向的第一筆。未命中即清空。N 筆成立時鎖定最末筆為觸發基準，TTL 從該筆開始。若同時有技術異常，停止優先。啟用時不追溯歷史行情。

### 4.2　下單前檢核與限價

1. 以 position_key 序列化處理，檢查授權、epoch、revision、帳戶、交易日、盤別、截止緩衝、商品白名單、分類、日曆及價梯版本。無法核對合約最後交易日或特殊休市時禁止交易。
2. 重新取得完整部位，核對已知委託和跨通路可見性。外部掛單與取消中委託未明時阻擋。同時有相反方向庫存且無法明確指定平倉對象時也阻擋。
3. 可平量 = max(0, 券商確認口數 − 外部有效平倉剩餘量 − 本系統尚未反映於庫存的保留量)。以委託識別去重，已成交但未同步的量仍保留。任何未決意圖均禁止第二筆。新查詢口數、成本或方向改變時取消本次觸發。
4. 固定口數取設定值，全平取已確認總量，須完全可平。檢查當時段次數上限及資料新鮮度。確認最新有效價格仍達原條件，且未超 TTL。短倉買回從觸發賣一向上移 k 個合法跳動，多倉賣出從觸發買一向下移 k 跳。若新對手價已超過此界限、觸及不合法價或超出漲跌範圍，阻擋並告警。不可追價重算上限。
5. 以 BEGIN IMMEDIATE 在同一交易檢查唯一性、寫意圖、保留口數、規則狀態及稽核。提交後送單前再檢停止旗標、最新行情和授權，寫入 DISPATCHING 並持久化後才呼叫 SDK 一次。中途異常不能靠資料庫回滾撤回外部交易。
6. 全部檢查失敗一律記原因。若已達確認筆數後被阻擋，轉 BLOCKED，需重新預覽與授權。若僅行情輸入無效，暫停計數，恢復後從零開始；斷線或持倉不明則解除授權。

## 5　執行狀態與對帳

規則狀態為 DRAFT → VALIDATED → ARMED → TRIGGERED → CONSUMED。未送出可進 BLOCKED、EXPIRED 或 DISABLED。任何重新授權產生新 activation_id。委託狀態獨立於規則，停止或過期不刪除在途委託。

|狀態|事件與動作|後續|
|---|---|---|
|RESERVED|已保留，未進外部呼叫|成功進 DISPATCHING。停止或重啟且可證明未送出則作廢|
|DISPATCHING|可能已送達券商，等回報|接受進 ACK，成交可直接進 PARTIAL 或 RECONCILING。逾時進 UNKNOWN|
|ACK / PARTIAL|接受或部分成交，彙總唯一成交|IOC 終態後進 RECONCILING，不能將剩餘當作已成交|
|CANCEL_PENDING|僅對本系統確定可撤的在途單要求撤銷|仍須接收成交，撤銷回覆後進 RECONCILING|
|UNKNOWN|網路中斷、SDK 例外、無確切單號、程序重啟|保留與鎖定不釋放，查券商訂單、成交與部位。無法唯一匹配進 MANUAL|
|RECONCILING|確認拒單、取消、未成交或成交結果，重新讀部位|確認一致進 DONE，逾時或差異進 MANUAL|
|DONE|記錄 FILLED、PARTIAL_CANCELLED、NO_FILL、REJECTED 或 CANCELLED|釋放保留，顯示實際餘量。未完全執行時發出高優先告警|
|MANUAL|追蹤碼與差異置頂|人工核對券商證據後再同步，確認無在途及帳務一致才可解除|

**對帳不變式**　無外部異動時，預期剩餘 = 送單前口數 − 確認成交總口數。成交均價 = Σ(成交價 × 口數) ÷ Σ口數，零成交為 null。成交彙總不能超過委託量，累計狀態與逐筆成交不得重複累加。順序顛倒時以唯一成交重建，終態不得被晚到 ACK 降級。晚到的新成交要重開對帳。已確認委託終態、成交一致及後續庫存符合三者缺一不可。固定平 1 口、原有 2 口，應顯示「委託全成，仍持有 1 口」。

程序重啟先強制 halted，再掃描未結意圖。DISPATCHING 之後一律視為可能已送，不自動重送。若缺單號，時間、數量與價格只供人工比對，不能單靠相似度解除鎖定。帳務讀取允許按照 YAML 的 1、3 秒延遲補查，交易指令不套用讀取重試。外部 SDK 不保證恰好執行一次，設計目標為每次授權最多發起一次呼叫，發生不確定性時停止。

## 6　前後端介面

根路徑 /api/v1。所有金額及報價用十進位字串，時間含時區，空值 null，口數為 JSON integer。登入採本機使用者密碼雜湊與短效 session，交易啟用再次驗證。變更需 CSRF token、Origin 檢查及 Idempotency-Key，版本更新帶 If-Match。停止端點不受版本衝突限制。禁止前端直接提交買賣方向、券商契約物件或自由格式下單。

|方法與路徑|輸入|回應|
|---|---|---|
|POST /session、DELETE /session|登入或登出|角色、過期時間或 204，登出不改已授權的後端時段|
|GET /overview|無|mode、account_mask、trading_day、health、margin、as_of、active_count、halted|
|GET /positions|side、expiry、protection 篩選|items、snapshot_id、revision、quote_age_ms、closeable、block_reasons|
|GET /realized|from、to、cursor|損益明細、來源、下一頁游標|
|GET /rules、POST /rules/import、GET /rules/export|版本或 YAML|規則版本、逐欄錯誤或安全匯出|
|POST /rules、PUT /rules/{id}|設定物件|201 及版本，更新產生新版本|
|POST /rules/{id}/preview|version、position_key、revision|試算、阻擋原因、一次性 preview_token，有效 30 秒|
|POST /control/arm|本次盤別、帳戶末碼、重新驗證證明|後端產生時段授權，到期自動撤銷|
|POST /rules/{id}/arm、POST /rules/{id}/disable|啟用附 preview_token、version、截止時間，停用附理由|activation_id、state、expires_at。啟用時重新驗證快照|
|POST /control/halt|cancel_owned 布林值、reason|halted、在途清單、撤單進度。禁止自動恢復|
|POST /reconcile|intent_id 或 account 範圍|202 與追蹤碼，只查詢不下單|
|GET /orders、GET /audit、GET /alerts|trace_id、時間、cursor、format|JSON 或 CSV，CSV 防試算表公式注入|
|POST /alerts/{id}/ack|說明|已讀時間，不解除交易鎖|
|GET /health、WS /events|服務狀態、last_seq|心跳、快照或異動，缺號要求重抓|

WebSocket 範例為合成資料。連線建立時先取得含 seq 的一致快照，再套用後續差異。每 2 秒送心跳，6 秒未收到則顯示離線、停用網頁啟用鍵，重新連線後刷新全量。網頁失聯不代表引擎已停止。

```json
{"seq":812,"type":"position.changed","ts":"2026-12-17T10:01:02+08:00","data":{"contract_key":"DEMO_OPT_A","side":"SHORT","qty":2,"avg":"100","ask":"150","gross_twd":"-5000","revision":7,"protection":"DISABLED"}}
```

錯誤結構為 code、message、trace_id、retryable、field_errors。401 未登入，403 無權，409 版本衝突或意圖未結，422 欄位錯誤，429 頻率超限，503 行情、帳務或服務不可用。交易狀態未知回 202 與意圖識別供追蹤，不回傳「可重試下單」。

## 7　資安、日誌與通知

- 預設綁定 127.0.0.1，使用本機 TLS、同源限制、HttpOnly、Secure、SameSite=Strict cookie。禁止公開網際網路存取。主機服務帳號無管理員權限。金鑰、憑證密碼置於 OS 金鑰庫或 systemd credentials，憑證檔限服務帳號讀取。秘密不可出現在 YAML、前端、Git、命令列或日誌。
- 每個事件寫 JSON 結構化日誌，含 UTC、交易日、模式、等級、模組、追蹤碼、契約、規則版本、部位版本、行情年齡、延遲、錯誤代碼。交易稽核另存觸發前後值、五檔摘要、保留量、授權者、券商回覆與最終結果。帳號以別名替代，不記完整身分證、token、原始登入例外或憑證路徑。
- LOCAL 畫面與檔案為基本通知，另支援 SMTP TLS。重大事件包含 UNKNOWN、非預期部位、未平餘量、斷線、授權失效及停止失敗。通知送達失敗採 10、30、120 秒重試，最終失敗置頂並寫本機系統日誌。獨立監督程序每 5 秒讀心跳，逾 15 秒告警。整機停電需異機監測才可通知。
- 每日離峰依 retention 清理已輪替日誌、已結稽核與舊備份，記錄清理數量、大小與失敗原因。未結案件及其關聯紀錄不刪除。DB 用 SQLite backup API 線上備份，採加密磁碟及備份加密，每月測試還原。資料庫、備份和日誌設容量告警，無法持久化立即停單。

## 8　啟停與故障處置

|狀況|自動處理|人工確認|
|---|---|---|
|啟動或升級|單例鎖、時鐘同步、DB 完整性、套件版本、交易日曆、帳戶及未結單檢查|核對永豐畫面與系統，逐項授權|
|行情過期或無對手價|停止該契約計數，標示未受保護；有效後重新累計|確認流動性與訂閱權限，必要時券商端處置|
|帳務查詢失敗|保留前值、顯示查詢錯誤，交易檢核失敗。逾 stale 門檻解除授權|查詢恢復後核對部位及數值|
|斷線或電腦休眠|全域停單，重建 session、訂閱、帳務與在途單|確認資料完整後重新授權|
|委託逾時|禁止重送，收集單號及回報，鎖定契約|先查券商委託、成交及未平倉，再判斷是否需人工處理|
|緊急停止|先禁止送出新單，再依選項嘗試撤銷自有掛單，繼續接收回報|逐張確認，尤其是撤單途中成交及平台外掛單|
|版本回退|停止授權、完成對帳、備份 DB，再切換已驗證版本|不可用舊備份直接恢復交易，須重建最新帳況|

建議由 systemd 管理服務，異常重啟一律維持停單。每日開盤前檢查憑證到期、時鐘、儲存空間、通知測試、行事曆及商品主檔。收盤後產出交易日彙總，列出觸發、阻擋、成交、拒絕、異常及未解除案件。跨午夜不得重置時段計數。

## 9　測試與追溯矩陣

下表為開發驗收腳本，並非已通過的實單測試。使用固定時鐘、可控回報順序及可記錄呼叫次數的假 SDK。另以 SIM 及正式唯讀補足介接驗證。

|案例|SA|條件與操作|必須觀察到的結果|
|---|---|---|---|
|T01|01|多帳戶且指定帳號不存在|不得退回預設帳號，零送單|
|T02|02|依序輸入 equity、equity_amount 不同值與缺值|分欄一致，缺值不顯示零，歷史費稅不重扣|
|T03|03|持倉 2 口後超時，再成功回空陣列|前者保留過期值，後者空倉，舊授權失效|
|T04|04|亂序、試撮、空檔、過期、跨價梯|無效資料不計數，跨級距依合法跳動|
|T05|05|匯入未知欄位、負口數、錯側停損、同版並行修改|逐欄拒絕或 409，舊規則保持原狀|
|T06|06|重播 SA 五組數字案例|方向、毛損益、等號及不觸發結果一致|
|T07|06|短 2 口，均價 100，賣一 150，乘數 50，TWD 停損 5000|達標，FIXED 1 僅買回 1 口|
|T08|06|兩筆確認，中間插入重複、失效或窗外資料|重複不計，失效清空，窗外不觸發|
|T09|06、08|同筆訊號重播 100 次，送單後再穿越另一門檻|同一授權僅一個 intent，SDK 至多一次|
|T10|07|微台與 Sell Call 群組、價差保護腿、新未分類部位|三者均無單腿交易|
|T11|03、08|訊號後人工減倉、同契約掛單或換月|阻擋並失效，不追新契約|
|T12|08|委託 2 口成交 1 口，IOC 取消 1 口，重複成交回報|成交只記 1，庫存餘 1，告警且不補送|
|T13|08|先收到成交再收到 ACK、逾時後收到成交|不倒退、不重送，核對後才完成|
|T14|08、09|在 RESERVED、DISPATCHING、收到成交未寫庫時分別斷電|重啟不重送，未知狀態保留待查|
|T15|09|停止與送單同時發生，撤單途中成交|停止線後無新單，先前單完整對帳|
|T16|09|夜盤跨日、特殊休市、最後交易日、時鐘偏移|正確歸戶，不在禁送期間下單|
|T17|10|日誌到期、未結案件、秘密字串、通知故障|過期清除、未結保留、無秘密外洩、補送有紀錄|
|T18|01、09|唯讀下嘗試啟用、偽造帳號、重播 preview_token|全部拒絕，無交易呼叫|
|T19|02、04|30 個契約每秒合計 300 筆跑 30 分鐘，開 3 個分頁|符合 SA 延遲目標，查詢不隨分頁增加|
|T20|08、10|磁碟滿、事件佇列溢位、備份還原|停單並告警，還原後不可自動啟用|

## 10　建置順序與正式環境待驗證事項

1. 建立 domain、假 SDK、回放時鐘及資料庫遷移。先實作 T01–T08，固定測試資料與期待值。
2. 建立只讀介接、P01/P02、資料時效標示及歷史查詢。逐欄核對權益、風險指標、選擇權均價與期貨跨日成本。
3. 完成 P03、版本管理、觸發預覽、P04、稽核及通知。用故障注入驗證 T09–T20。
4. 模擬與正式唯讀分別出具比對紀錄，記錄 SDK 版本、帳戶類型、商品、日期、輸入、預期、實際與差異。確認日夜盤 Cover 適用性、IOC 支援、跨通路掛單可見性、委託及成交唯一鍵、實際回報順序、合約乘數及價梯。未驗證項目維持封鎖。
5. 實單開放需帳戶本人另行授權。驗收證據包括遮罩後的委成與部位核對、緊急停止演練、異常復原結果及回退版本。測試門檻不得沿用為實際交易建議。

## 11　官方來源

以下為設計參考，實作及升版時重新確認。

1. 永豐 [金鑰與憑證](https://sinotrade.github.io/zh/tutor/prepare/token/) 與 [登入](https://sinotrade.github.io/zh/tutor/login/)
2. 永豐 [保證金與帳務欄位](https://sinotrade.github.io/zh/tutor/accounting/margin/)
3. 永豐 [未實現損益與部位](https://sinotrade.github.io/zh/tutor/accounting/position/)
4. 永豐 [已實現損益](https://sinotrade.github.io/zh/tutor/accounting/profit_loss/)
5. 永豐 [期貨選擇權即時行情](https://sinotrade.github.io/zh/tutor/market_data/streaming/futures/)
6. 永豐 [期貨選擇權委託](https://sinotrade.github.io/zh/tutor/order/FutureOption/)
7. 永豐 [查詢狀態](https://sinotrade.github.io/zh/tutor/order/UpdateStatus/) 與 [委託成交回報](https://sinotrade.github.io/zh/tutor/callback/orderdeal_event/)
8. 永豐 [使用限制](https://sinotrade.github.io/zh/tutor/limit/)
9. 永豐 [模擬模式](https://sinotrade.github.io/zh/tutor/simulation/)
10. 臺灣期貨交易所 [臺指選擇權契約規格及每點價值](https://www.taifex.com.tw/cht/2/tXO)
