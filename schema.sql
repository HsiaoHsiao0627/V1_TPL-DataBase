-- ============================================================================
-- schema.sql
-- 保險理賠關聯式資料庫 schema
--
-- 設計原則：
--   - 每張表使用 surrogate key（BIGSERIAL / 自增 ID）當實體 PK，
--     不強行把 case_no 當每張表的 PK（因為子表本來就是一對多）。
--   - 所有子表都保留 case_no 欄位並建索引，確保能用
--     `WHERE case_no = ?` 一次撈出一個案件的完整關聯資料。
--   - CASE.case_no 建 UNIQUE 約束，作為「業務主鍵」，各表用它當 FK 對回主檔。
--
-- 語法採 PostgreSQL 方言（BIGSERIAL / TIMESTAMPTZ / TEXT），
-- 若要用其他資料庫，對應調整：
--   MySQL 8+   : BIGSERIAL -> BIGINT AUTO_INCREMENT，TIMESTAMPTZ -> DATETIME
--   SQL Server : BIGSERIAL -> BIGINT IDENTITY(1,1)，TIMESTAMPTZ -> DATETIME2
--   SQLite     : 參考 migrate_to_rdb.py（demo 版直接用 sqlite3 建表）
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. CASE：案件主檔（五筆測試資料.csv）
--    grain：一列 = 一個任意險賠案號碼
-- ---------------------------------------------------------------------------
CREATE TABLE cases (
    case_no             VARCHAR(20)     NOT NULL,
    policy_no           VARCHAR(64)     NOT NULL,
    ctpl_case_no        VARCHAR(20),                 -- 關聯之強制險賠案號碼（可為 NULL）
    ctpl_policy_no      VARCHAR(64),
    insured_name        VARCHAR(50),                 -- 被保險人
    accident_date       TIMESTAMPTZ,
    accident_area       VARCHAR(20),
    accident_cause      VARCHAR(10),                 -- 出險原因代碼
    fault_code          VARCHAR(100),                -- 肇責代碼
    own_fault_pct       NUMERIC(5,2),                -- 本車肇責比例
    other_fault_pct     NUMERIC(5,2),                -- 對方車肇責比例
    third_fault_pct     NUMERIC(5,2),                -- 其他肇責比例（非車輛）
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    CONSTRAINT pk_cases PRIMARY KEY (case_no)
);
COMMENT ON TABLE cases IS '案件主檔，對應五筆測試資料.csv，一列一案';

-- ---------------------------------------------------------------------------
-- 2. VICTIM：受害人主檔（依「人」去重，不含結次）
--    來源：受害人請求明細.csv + 受害人醫療明細.csv 共同欄位去重
-- ---------------------------------------------------------------------------
CREATE TABLE victims (
    victim_id           BIGSERIAL       PRIMARY KEY,
    case_no             VARCHAR(20)     NOT NULL REFERENCES cases(case_no),
    name_masked         VARCHAR(20)     NOT NULL,     -- 受害人姓名(隱碼)
    gender              VARCHAR(2),
    id_type             VARCHAR(20),                  -- 證件類別
    id_no_masked        VARCHAR(20),                  -- 證件號碼(隱碼)
    birth_ym_masked     VARCHAR(10),                  -- 出生年月(隱碼)
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    -- 同一案件內，姓名隱碼+證件隱碼 視為同一人（去重鍵）
    CONSTRAINT uq_victim_identity UNIQUE (case_no, name_masked, id_no_masked)
);
CREATE INDEX idx_victims_case_no ON victims(case_no);
COMMENT ON TABLE victims IS '受害人主檔，依姓名隱碼+證件隱碼在同一案件內去重，不含結次';

-- ---------------------------------------------------------------------------
-- 3. CLAIM_EPISODE：理賠結次事件（受害人在某一結次下的理賠狀態）
--    來源：受害人請求明細.csv / 受害人醫療明細.csv 的 (case_no, seq_no) grain
-- ---------------------------------------------------------------------------
CREATE TABLE claim_episodes (
    episode_id          BIGSERIAL       PRIMARY KEY,
    case_no             VARCHAR(20)     NOT NULL REFERENCES cases(case_no),
    victim_id           BIGINT          NOT NULL REFERENCES victims(victim_id),
    seq_no              INT             NOT NULL,      -- 任意險結次號
    policy_no           VARCHAR(64),
    age                 INT,
    injury_type         VARCHAR(20),                   -- 受傷類型(醫療/失能/死亡)
    disability_level    VARCHAR(10),                   -- 失能等級
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    CONSTRAINT uq_claim_episode UNIQUE (case_no, victim_id, seq_no)
);
CREATE INDEX idx_claim_episodes_case_no ON claim_episodes(case_no);
CREATE INDEX idx_claim_episodes_victim_id ON claim_episodes(victim_id);
COMMENT ON TABLE claim_episodes IS '受害人在某一理賠結次下的狀態，一人可有多筆結次';

-- ---------------------------------------------------------------------------
-- 4. CLAIM_ITEM：理賠請求項目（受害人請求明細.csv 的「損失項目/核定金額」明細列）
-- ---------------------------------------------------------------------------
CREATE TABLE claim_items (
    item_id              BIGSERIAL      PRIMARY KEY,
    episode_id           BIGINT         NOT NULL REFERENCES claim_episodes(episode_id),
    case_no              VARCHAR(20)    NOT NULL REFERENCES cases(case_no),  -- 冗餘欄位，方便直接依案號查詢
    item_name             VARCHAR(50)   NOT NULL,       -- 損失項目
    item_category          VARCHAR(10),                 -- 損失項目標準化代碼（見下方註記）
    approved_amount         NUMERIC(14,2),               -- 核定金額（可為負數，代表調整/沖銷）
    cumulative_survey_amount  NUMERIC(14,2),             -- 累計查勘金額(即賠付金額)
    created_at              TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX idx_claim_items_episode_id ON claim_items(episode_id);
CREATE INDEX idx_claim_items_case_no ON claim_items(case_no);
COMMENT ON TABLE claim_items IS
    '受害人理賠請求項目明細，一結次可有多筆。注意：approved_amount 觀察到約4.7%為負數（調整/沖銷），
     item_name 來源資料有少量不符「數字.名稱」慣例的異常分類（如"01傷害醫療費用"、"10.強制醫療"），
     item_category 欄位用於存放經正規化後的標準分類代碼，item_name 保留原始值供追溯';

-- ---------------------------------------------------------------------------
-- 5. HOSPITAL / DOCTOR：主檔，去重供 1000+ 案件重複引用
-- ---------------------------------------------------------------------------
CREATE TABLE hospitals (
    hospital_id          SERIAL         PRIMARY KEY,
    hospital_code        VARCHAR(20),                      -- 醫院代碼，來源資料少量缺漏（僅有名稱無代碼）
    hospital_name        VARCHAR(100)   NOT NULL,
    dedup_key             VARCHAR(120)  NOT NULL UNIQUE     -- 去重鍵：有代碼用代碼，無代碼退回用名稱
);

CREATE TABLE doctors (
    doctor_id             SERIAL        PRIMARY KEY,
    doctor_name           VARCHAR(50)   NOT NULL UNIQUE     -- 醫師姓名(隱碼)
);
COMMENT ON TABLE hospitals IS '醫院主檔，跨案件去重共用';
COMMENT ON TABLE doctors IS '醫師主檔，跨案件去重共用';

-- ---------------------------------------------------------------------------
-- 6. MEDICAL_VISIT：受害人就醫紀錄（受害人醫療明細.csv）
-- ---------------------------------------------------------------------------
CREATE TABLE medical_visits (
    visit_id               BIGSERIAL    PRIMARY KEY,
    episode_id              BIGINT      NOT NULL REFERENCES claim_episodes(episode_id),
    case_no                  VARCHAR(20) NOT NULL REFERENCES cases(case_no),
    hospital_id               INT        REFERENCES hospitals(hospital_id),
    doctor_id                   INT      REFERENCES doctors(doctor_id),
    visit_type                    VARCHAR(10),        -- 住院或門診
    inpatient_days                  INT  DEFAULT 0,   -- 住院天數(含加護病房)
    created_at                        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_medical_visits_episode_id ON medical_visits(episode_id);
CREATE INDEX idx_medical_visits_case_no ON medical_visits(case_no);
CREATE INDEX idx_medical_visits_hospital_id ON medical_visits(hospital_id);
COMMENT ON TABLE medical_visits IS '受害人就醫紀錄，醫院/醫師以外鍵指向去重後的主檔';

-- ---------------------------------------------------------------------------
-- 7. COVERAGE：承保資訊（承保資訊.csv）
-- ---------------------------------------------------------------------------
CREATE TABLE coverages (
    coverage_id             BIGSERIAL   PRIMARY KEY,
    case_no                  VARCHAR(20) NOT NULL REFERENCES cases(case_no),
    seq_no                    INT,
    policy_no                  VARCHAR(64),
    coverage_type                VARCHAR(100) NOT NULL,  -- 第三人責任險險種
    insured_amount                 NUMERIC(14,2),        -- 保險金額
    created_at                       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_coverages_case_no ON coverages(case_no);
COMMENT ON TABLE coverages IS '保單承保之第三人責任險種與保額';

-- ---------------------------------------------------------------------------
-- 8. PAYMENT：理賠給付（理賠資訊.csv）
-- ---------------------------------------------------------------------------
CREATE TABLE payments (
    payment_id                BIGSERIAL PRIMARY KEY,
    case_no                    VARCHAR(20) NOT NULL REFERENCES cases(case_no),
    seq_no                      INT,
    policy_no                    VARCHAR(64),
    coverage_name                  VARCHAR(150),      -- 任意險付險種(多筆)
    payment_amount                   NUMERIC(14,2),   -- 任意險賠付金額
    payment_date                       DATE,          -- 任意險賠付日期
    ctpl_case_no                         VARCHAR(20), -- 關聯之強制險賠案號碼
    ctpl_policy_no                         VARCHAR(64),
    ctpl_amount                              NUMERIC(14,2),  -- 強制險賠付金額
    created_at                                 TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_payments_case_no ON payments(case_no);
COMMENT ON TABLE payments IS '實際理賠給付紀錄（任意險+強制險）';

-- ---------------------------------------------------------------------------
-- 9. EMBEDDING_SOURCE：向量資料庫的文字來源表（關聯式DB與向量DB的橋樑）
--
--    向量資料庫本身只存 (source_id, embedding_vector)，
--    真正的文字內容與可追溯的結構化來源都留在這張表，
--    確保向量檢索結果永遠能回溯到關聯式資料庫裡的原始紀錄。
-- ---------------------------------------------------------------------------
CREATE TABLE embedding_sources (
    source_id                BIGSERIAL  PRIMARY KEY,
    case_no                    VARCHAR(20) NOT NULL REFERENCES cases(case_no),
    entity_type                  VARCHAR(30) NOT NULL,  -- 例如 'case_summary','victim','claim_item','medical_visit'
    entity_id                      BIGINT,               -- 對應來源表的主鍵（例如 victim_id / episode_id）
    text_content                     TEXT NOT NULL,      -- 攤平後要送去 embedding 的文字
    embedding_model                    VARCHAR(50),      -- 記錄用哪個模型產生向量，方便之後重跑
    content_hash                         VARCHAR(64),    -- 文字內容的 hash，變更時才需要重新 embedding
    updated_at                             TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_embedding_sources_case_no ON embedding_sources(case_no);
CREATE INDEX idx_embedding_sources_entity ON embedding_sources(entity_type, entity_id);
COMMENT ON TABLE embedding_sources IS
    '向量資料庫的文字來源表：每列是一段待embedding的文字，向量DB用source_id回連此表取得原文與結構化上下文';

-- ============================================================================
-- 常用查詢範例（驗證「以案號串接所有資料」是否成立）
-- ============================================================================
-- 撈出某案件的完整資料（受害人 + 理賠項目 + 就醫紀錄 + 給付）：
--
-- SELECT c.*, v.*, ce.*, ci.*, mv.*, h.hospital_name, d.doctor_name
-- FROM cases c
-- LEFT JOIN victims v          ON v.case_no = c.case_no
-- LEFT JOIN claim_episodes ce  ON ce.victim_id = v.victim_id
-- LEFT JOIN claim_items ci     ON ci.episode_id = ce.episode_id
-- LEFT JOIN medical_visits mv  ON mv.episode_id = ce.episode_id
-- LEFT JOIN hospitals h        ON h.hospital_id = mv.hospital_id
-- LEFT JOIN doctors d          ON d.doctor_id = mv.doctor_id
-- WHERE c.case_no = '0101V2411044';
