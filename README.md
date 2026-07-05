# 保險理賠關聯式資料庫設計

以 `任意險賠案號碼`（case_no）為錨點,把五份 CSV 整合成正規化的關聯式資料庫,
同時規劃好未來擴充到 1000+ 案號、並串接向量資料庫的路徑。

## 檔案

```
rdb_design/
├── data/                  # 原始五份 CSV
├── data_loader.py         # 讀檔、清編碼、正規化（沿用既有模組）
├── schema.sql             # 正式環境 DDL（PostgreSQL 方言，附其他方言對照）
├── migrate_to_rdb.py      # Demo：用 SQLite 實際跑一次搬遷，驗證 schema 可行
└── insurance_claims.db    # 執行 migrate_to_rdb.py 後產生的 SQLite 資料庫
```

## 核心設計決策

### 1. `case_no` 是「串接錨點」，不是每張表的實體 PK

原始需求是「用任意險賠案號碼把所有資料串起來」。但案號在來源資料裡的 grain
是一對多（一案有多個受害人、多筆結次、多筆理賠項目），無法直接當每張表的
PK（PK 只能對應一列）。

解法：**每張表用 surrogate key 當實體 PK，但每張表都保留 `case_no` 欄位並建
索引**。任何時候都能用 `WHERE case_no = ?` 一次撈出一個案件的完整資料——這
才是「串接」實際要達成的效果，且不受子表列數影響。

### 2. Victim 拆成「人」與「結次事件」兩層

同一受害人可能有多筆結次（分期理賠、追加給付）。如果不拆開，同一個人會被
當成好幾筆獨立紀錄，容易在後續分析或送進 LLM 時把「同一人的不同結次」誤判
成「不同人」，也會讓「這個人總共賠多少」這類彙總查詢變得困難。

拆法：
- `victims`：依「姓名隱碼＋證件隱碼」在同一案件內去重，一人一列
- `claim_episodes`：一人可有多筆結次事件，`injury_type`/`disability_level`
  等會隨結次變動的欄位放這層

驗證結果：五份 CSV 裡原始有 8 筆「人×結次」組合，正規化後收斂成 **5 位真
實受害人**，且理賠金額不再互相混淆（見 `migrate_to_rdb.py` 執行結果）。

### 3. 醫院／醫師獨立成主檔

擴充到 1000 案號後，同一家醫院、同一位醫師會在資料裡重複出現非常多次。獨
立成 `hospitals`／`doctors` 主檔並用外鍵引用：
- 避免同一家醫院被存成一千種字串變體
- 之後要做「哪家醫院案件量最多」這類統計，直接 `GROUP BY hospital_id`，不
  需要處理字串比對的髒資料問題

### 4. `embedding_sources`：關聯式資料庫與向量資料庫的橋樑

這張表不是業務資料，是專門設計來銜接向量資料庫的：

| 欄位 | 用途 |
|---|---|
| `case_no` | 回連到案件，讓向量檢索結果永遠能追溯到結構化資料 |
| `entity_type` / `entity_id` | 記錄這段文字是從哪張表的哪一列產生的（例如 `victim` + `victim_id`） |
| `text_content` | 真正要送去 embedding 的攤平文字 |
| `content_hash` | 內容的 hash，只有變更時才需要重新 embedding，避免每次全量重跑 |
| `embedding_model` | 記錄用哪個模型產生向量，之後要換模型（例如換成 Gemini 的 embedding）方便追蹤哪些資料需要重新處理 |

**運作方式**：向量資料庫本身只存 `(source_id, embedding_vector)`；真正的文
字內容與可追溯的結構化來源都留在 `embedding_sources`（進而回連到
`cases`/`victims`/`claim_items` 等表）。向量檢索出 `source_id` 後，回頭查
這張表就能拿到完整上下文，這就是關聯式資料庫（system of record）與向量資
料庫（衍生索引）的分工方式。

`migrate_to_rdb.py` 目前示範每個案件產生一筆案件摘要文字；正式環境建議依
你的 RAG 檢索粒度，額外為每位受害人、每筆理賠項目也各產生一筆
`entity_type='victim'` / `'claim_item'` 的細粒度文字，讓向量檢索可以命中
更精確的片段。

## 一個重要提醒：JOIN 展開（fan-out）陷阱

`claim_items` 和 `medical_visits` 都是掛在 `claim_episodes` 底下的「一對
多」子表。如果在同一個查詢裡把兩者都 `JOIN` 進來，會得到卡氏積——5 筆理
賠項目 × 3 筆看診紀錄 = 15 列，且每筆理賠金額會被重複列出 3 次。

這在產生 embedding 文字或做金額加總時特別危險：如果沒注意到，會把同一筆
金額算 3 次。正確做法（`migrate_to_rdb.py` 裡都有示範）：
1. **分開查詢**：理賠項目跟就醫紀錄各自下一個查詢，應用層再組合
2. **用 JSON 聚合**：SQLite 用 `json_group_array`，PostgreSQL 用
   `json_agg`，把子表資料收斂成單一 JSON 欄位，一個案件/一個人一列，不會
   展開相乘

## 擴充到 1000 案號的注意事項

以目前 5 案號的資料量估算（5案→105筆跨表總紀錄），1000 案號大概會落在
2-3 萬筆跨表紀錄的量級，對任何主流 RDBMS（PostgreSQL/MySQL/SQL Server）
都很輕鬆，不需要特別的分區或分表設計。需要注意的是：

1. **醫院／醫師去重的匹配邏輯要更嚴謹**：目前用「醫院代碼」精確比對去重，
   1000 案號後如果資料來源不同批次的醫院代碼填寫方式不一致（例如有無前
   導零、代碼異動），去重會失效變成重複建檔。建議上線前針對醫院代碼格式
   做資料清理規則。
2. **`victims` 的去重鍵要重新評估**：目前用「姓名隱碼＋證件隱碼」在
   **同一案件內**去重，這是因為姓名隱碼（如「李\*喜」）本身無法跨案件辨識
   同一人。如果業務上同一人可能出現在多個案件（例如慣犯或重複被害人），
   現有設計不會把他們關聯起來；這需要有未隱碼的內部身分識別碼才能做到，
   屬於資料源頭的限制，不是 schema 能單獨解決的。
3. **`embedding_sources` 的增量更新**：1000 案號之後，理賠資料會持續更
   新（新結次、金額修正等）。用 `content_hash` 比對內容是否變更，只對有
   變更的列重新呼叫 embedding API，避免每次都全量重新 embedding（省 API
   成本，Gemini embedding API 是計費的）。

## 接下來：Gemini API 整合

`embedding_sources.text_content` 就是要送進 Gemini embedding API
（例如 `text-embedding-004` 或後續版本）的來源。流程會是：

```
embedding_sources (RDB)  →  批次讀取 content_hash 有變更的列
                          →  呼叫 Gemini embedding API 產生向量
                          →  寫入向量資料庫（source_id + vector）
                          →  更新 embedding_sources.embedding_model 欄位
```

之前 Graph RAG 專案裡 `rag_pipeline.py` 的 `_call_claude` / `_call_ollama`
雙後端設計，同樣的模式可以套用在這裡：檢索邏輯不變，只是把「LLM 生成後
端」換成「embedding 後端」，一樣可以做成可切換的介面。

---

## 附錄：正式 1000+ 筆資料（TPL.xlsx）匯入紀錄

`migrate_xlsx_to_rdb.py` 已經針對正式檔案（`data_full/TPL.xlsx`，五個工作
表，每表墊高到 4591 列）實際跑過一次，以下是對這份真實資料做剖析後發現、
且已經在腳本裡處理掉的狀況：

### 發現的資料品質問題

| 問題 | 現象 | 處理方式 |
|---|---|---|
| 墊列 | 每個工作表都被墊高到相同列數（4591），多出來的列 `任意險賠案號碼` 為空，`任意險保單號碼` 固定是 `d41d8cd98f00b204e9800998ecf8427e`（空字串的 MD5） | 匯入前先過濾案號為空的列，五個工作表分別濾掉 0～3551 筆不等 |
| 負數核定金額 | 4591 筆理賠項目中有 218 筆（約4.7%）核定金額為負數 | 視為合法的調整/沖銷紀錄予以保留，但在 `claim_items` 表加註解提醒彙總時要注意正負號 |
| 損失項目分類不一致 | 多數符合「數字.名稱」格式（1.財物損失…9.其它），但出現「01傷害醫療費用」「10.強制醫療」等不同編碼規則 | 新增 `item_category` 欄位，用正則表達式從原始字串抽出標準化分類代碼，原始值仍保留在 `item_name` 供追溯 |
| 醫院代碼格式不一致 | 多數10碼，少量8~9碼，且有1筆完全沒有代碼（只有醫院名稱「昱榮中醫診所」） | `hospitals` 表新增 `dedup_key` 欄位：有代碼用代碼去重，沒代碼時退回用名稱去重，避免同一家醫院被拆成多筆 |
| 結次號型別 | Excel 讀入後因欄位含 NaN 導致變成 float（3.0 而非 3） | 用 `safe_int()` 統一安全轉型，NaN 轉為 NULL |

### 實際匯入結果（1040 個案件）

```
cases: 1040          victims: 1156（去重後）    claim_episodes: 1467
claim_items: 4591     hospitals: 575（去重後）   doctors: 1232（去重後）
medical_visits: 2294  coverages: 3060            payments: 2411
embedding_sources: 1040（每案一筆摘要）
```

### 你可以怎麼跑

```bash
pip install pandas openpyxl
python3 migrate_xlsx_to_rdb.py
```

會在同目錄產生 `insurance_claims_full.db`，並印出各表筆數與資料品質報告。
若要接正式 PostgreSQL/MySQL，做法是：
1. 用 `schema.sql`（已同步更新 `item_category`／`cumulative_survey_amount`／
   `hospitals.dedup_key` 等欄位）在正式資料庫建表
2. 把 `migrate_xlsx_to_rdb.py` 裡的 `sqlite3.connect(...)` 換成該資料庫的
   connector（例如 `psycopg2.connect(...)`），SQL 語法（`INSERT OR IGNORE`
   等 SQLite 專屬語法除外）大致相容，只有少數 upsert 語法需要對應調整
   （PostgreSQL 用 `INSERT ... ON CONFLICT DO NOTHING`）
3. 1000 案號、約 2 萬筆跨表紀錄的量級，單機 PostgreSQL/MySQL 完全足以應付，
   不需要分表分庫；`case_no` 上的索引已經涵蓋你最常見的查詢模式（依案號
   撈出整案資料）
