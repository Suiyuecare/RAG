# 已核准制度的派讀與派訓

`policy_dispatch.py` 是後端程式庫，預設關閉。它只讀取已核准的制度快照，不新增知識、不啟動排程，也沒有公開 HTTP 入口。關閉時保留原流程，已發送的任務由學苑的時效與撤權機制處理。

## 服務端接線

1. 公文服務以已驗證的來源連線交付 `knowledge.policy.effective.v1`。依該連線在後端登記的法人與單位選用服務實例。禁止從信封或瀏覽器取得發送者身分、服務範圍、簽收人或核准判定。
2. 由獨立的權責單位核准紀錄提供 `lookup(entity, unit, policy_id)`。回傳 `Release` 或查無對照。每次讀取最新狀態。另由公文端 authorize_policy 比對原始信封與簽核狀態，接收及查詢均複查。欄位 `payload` 由核准資料重建，限 `legal_entity_id`、`org_unit_id`、`source_id`、`policy_id`、`revision`、`effective_on`、`training_required`。穩定制度編號與原單編號用 UUID。制度版序是正整數，和知識提案 UUID 分別保存。新版需重新核准與對照。
3. `status` 為 `approved` 才可交付。`revoked` 表示明確撤銷。`readers` 是目前有權讀取的在職人員 UUID 集合，型別為 frozenset。實際出勤單位、法人、角色及權限由服務端核實。學苑另依已核定的名單及課程建立任務。身分或授權異動應同步更新兩端。開啟文件時，`identity(entity, unit)` 從受驗證的當次工作階段取得本人 UUID，未授權則拒絕。
4. `document_id`、`proposal_id`、`basis_id` 分別對應受管快照的 `id`、`revision`、`basis`。只處理 `kind=policy`。預設使用治理版 `knowledge_sync.snapshot`。該快照只涵蓋已核准、有效且可供全員閱讀的知識。缺少模組、無快照、無對照、受限文件或依據不符時不得回退查詢舊庫。若另有受限來源，須先提供能查核該範圍的後端讀取介面。有效起迄日以台北日期計，終日含當天。
5. 啟用前準備專用 SQLite 連線，資料庫放在受限的持久目錄，避開 Git、備份匯出和雲端共享。每個工作程序使用獨立連線並共用同一個本機資料庫。事件表只保存識別碼、信封、文件指紋、時間及交付結果，無正文、姓名或名單。應保護識別碼並依組織規定保存及清理。

下例的連線、查核及登入函式均由伺服器注入，僅供已驗證的後端使用。不要把資料庫密碼寫入程式碼。

```python
from policy_dispatch import PolicyDispatch

service = PolicyDispatch(
    db, legal_entity_id=binding.entity, org_unit_id=binding.unit,
    lookup=current_approval, identity=current_employee, enabled=feature_enabled,
    authorize_event=edoc_bridge.authorize_policy,
)
# 受信公文收件程序
count = edoc_bridge.deliver(
    "knowledge.policy.effective.v1",
    lambda event: service.receive(event, authenticated_producer=binding.producer),
)
# 學苑 integrations/erp 提供 knowledge_relay 及專用 SQL 轉接
query = knowledge_relay.postgres_query(academy_connection)
results = service.cycle(knowledge_relay, query)
```

公文收到 accepted 或 duplicate 只表示接收紀錄已入庫。由主機的受控任務分開執行 cycle，在學苑現行證明到期前完成下一輪。受理結果分別記錄，held 或 retry 交由維運核對後重試。學苑同時承接派讀及必要的派訓，由學苑將待辦交給 Core。不要再把同一制度從公文直派或由其他工作頁重建任務。只有學苑的本人簽讀與合格課程完成紀錄可結案。

## 現行版與異常處理

- `current(policy_id, revision)` 回傳 7 個欄位及原事件 ID，只供受信服務查核。`open_policy(policy_id, revision)` 另驗本人權限後給核准原文及引文，顯示時應以純文字或經安全處理的 Markdown 呈現。讀取不代表簽收。
- 來源、版本或指紋衝突時保留原紀錄並拒收。新版完成查核後關閉舊版，保留舊回執。改版過渡期若舊依據已停用，新版審核未完成，兩版都不能使用。
- `reconcile(policy_id)` 只對明確撤銷或已過期的對照停用本機版本。下次 cycle 以空證明取消學苑驗證，失敗保留重試。查核暫時失敗不改成本機永久撤銷。學苑的 renew 會嘗試送出空證明，連線中斷時依學苑證明期限停止使用。
- 閱讀及訓練均轉交原始信封。每次嘗試保留同一冪等鍵，由接收端去重。派發程序中斷後，其他工作程序等 120 秒租約屆滿再試。伺服器應使用有逾時上限的專用連線。不要將逾時推定為派發成功。
- 關閉開關時停止呼叫整合程序。沒有自動發布、正式資料移轉、後台權限變更或通知。離線測試可執行 `python3 -B -m unittest -v test_policy_dispatch`。
