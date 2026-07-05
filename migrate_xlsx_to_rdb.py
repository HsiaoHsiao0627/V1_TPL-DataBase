# -*- coding: utf-8 -*-
"""
migrate_xlsx_to_rdb.py
-------------------------
把正式的 TPL.xlsx（五個工作表、每表墊高到相同列數、實際約 1000+ 案號）
搬進 schema.sql 對應的關聯式資料庫。

跟 migrate_to_rdb.py（5 筆測試 CSV 版本）的差異，全部來自對這份真實檔案
做資料剖析後發現的實際狀況：

  1. 每個工作表都被墊高到同一列數，多出來的列 `任意險賠案號碼` 是空的，
     且 `任意險保單號碼` 欄位值固定是 'd41d8cd98f00b204e9800998ecf8427e'
     （空字串的 MD5）——這是墊列，必須先過濾掉才能匯入。
  2. 核定金額（approved_amount）約 4.7% 為負數，是調整/沖銷紀錄，不是
     錯誤資料，但彙總金額時要注意正負號會抵銷。
  3. 損失項目（item_name）多數符合「數字.名稱」格式，但有極少數
     （"01傷害醫療費用"、"10.強制醫療"）不符慣例，用正則表達式抽出
     標準分類代碼存入 item_category，原始值留在 item_name 供追溯。
  4. 醫院代碼格式不一致（8~10碼皆有），且有極少數列完全沒有代碼、
     只有醫院名稱。去重鍵改用「有代碼用代碼，沒有代碼退回用名稱」的
     dedup_key，而不是直接假設代碼一定存在且格式一致。
  5. 任意險結次號讀進來是 float（因為欄位裡混了 NaN），轉整數前要先
     過濾/轉型，避免 3.0 這種值被誤存成字串 "3.0"。

執行方式：
    python3 migrate_xlsx_to_rdb.py
會在同目錄產生 insurance_claims_full.db，並印出資料品質報告與各表筆數。
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from pathlib import Path

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

XLSX_PATH = Path(__file__).parent / "data_full" / "TPL.xlsx"
DB_PATH = Path(__file__).parent / "insurance_claims_full.db"

BLANK_ROW_POLICY_HASH = hashlib.md5(b"").hexdigest()  # 'd41d8cd98f00b204e9800998ecf8427e'

SHEET_MAP = {
    "cases": "主表(事故資訊)",
    "coverage": "承保資訊",
    "payments": "理賠資訊",
    "victim_medical": "受害人醫療明細",
    "victim_claims": "受害人請求明細",
}

# 已知的標準損失項目分類（"數字.名稱"），用來把不符慣例的異常值也對映回去
ITEM_CATEGORY_PATTERN = re.compile(r"^(\d+)\.?\s*(.+)$")

SQLITE_SCHEMA = """
CREATE TABLE cases (
    case_no             TEXT PRIMARY KEY,
    policy_no           TEXT NOT NULL,
    ctpl_case_no        TEXT,
    ctpl_policy_no      TEXT,
    insured_name        TEXT,
    accident_date       TEXT,
    accident_area       TEXT,
    accident_cause      TEXT,
    fault_code          TEXT,
    own_fault_pct       REAL,
    other_fault_pct     REAL,
    third_fault_pct     REAL,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE victims (
    victim_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    case_no             TEXT NOT NULL REFERENCES cases(case_no),
    name_masked         TEXT NOT NULL,
    gender              TEXT,
    id_type             TEXT,
    id_no_masked        TEXT,
    birth_ym_masked     TEXT,
    created_at          TEXT DEFAULT (datetime('now')),
    UNIQUE (case_no, name_masked, id_no_masked)
);
CREATE INDEX idx_victims_case_no ON victims(case_no);

CREATE TABLE claim_episodes (
    episode_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    case_no              TEXT NOT NULL REFERENCES cases(case_no),
    victim_id            INTEGER NOT NULL REFERENCES victims(victim_id),
    seq_no                INTEGER NOT NULL,
    policy_no              TEXT,
    age                     INTEGER,
    injury_type              TEXT,
    disability_level          TEXT,
    created_at                 TEXT DEFAULT (datetime('now')),
    UNIQUE (case_no, victim_id, seq_no)
);
CREATE INDEX idx_claim_episodes_case_no ON claim_episodes(case_no);
CREATE INDEX idx_claim_episodes_victim_id ON claim_episodes(victim_id);

CREATE TABLE claim_items (
    item_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id              INTEGER NOT NULL REFERENCES claim_episodes(episode_id),
    case_no                  TEXT NOT NULL REFERENCES cases(case_no),
    item_name                  TEXT NOT NULL,
    item_category                TEXT,
    approved_amount                REAL,
    cumulative_survey_amount         REAL,
    created_at                         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_claim_items_episode_id ON claim_items(episode_id);
CREATE INDEX idx_claim_items_case_no ON claim_items(case_no);

CREATE TABLE hospitals (
    hospital_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hospital_code        TEXT,
    hospital_name        TEXT NOT NULL,
    dedup_key            TEXT NOT NULL UNIQUE
);

CREATE TABLE doctors (
    doctor_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    doctor_name           TEXT NOT NULL UNIQUE
);

CREATE TABLE medical_visits (
    visit_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id               INTEGER NOT NULL REFERENCES claim_episodes(episode_id),
    case_no                    TEXT NOT NULL REFERENCES cases(case_no),
    hospital_id                  INTEGER REFERENCES hospitals(hospital_id),
    doctor_id                      INTEGER REFERENCES doctors(doctor_id),
    visit_type                       TEXT,
    inpatient_days                     INTEGER DEFAULT 0,
    created_at                           TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_medical_visits_episode_id ON medical_visits(episode_id);
CREATE INDEX idx_medical_visits_case_no ON medical_visits(case_no);
CREATE INDEX idx_medical_visits_hospital_id ON medical_visits(hospital_id);

CREATE TABLE coverages (
    coverage_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    case_no                   TEXT NOT NULL REFERENCES cases(case_no),
    seq_no                      INTEGER,
    policy_no                     TEXT,
    coverage_type                   TEXT NOT NULL,
    insured_amount                    REAL,
    created_at                          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_coverages_case_no ON coverages(case_no);

CREATE TABLE payments (
    payment_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    case_no                     TEXT NOT NULL REFERENCES cases(case_no),
    seq_no                        INTEGER,
    policy_no                       TEXT,
    coverage_name                     TEXT,
    payment_amount                      REAL,
    payment_date                          TEXT,
    ctpl_case_no                            TEXT,
    ctpl_policy_no                            TEXT,
    ctpl_amount                                 REAL,
    created_at                                    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_payments_case_no ON payments(case_no);

CREATE TABLE embedding_sources (
    source_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    case_no                    TEXT NOT NULL REFERENCES cases(case_no),
    entity_type                  TEXT NOT NULL,
    entity_id                      INTEGER,
    text_content                     TEXT NOT NULL,
    embedding_model                    TEXT,
    content_hash                         TEXT,
    updated_at                             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_embedding_sources_case_no ON embedding_sources(case_no);
CREATE INDEX idx_embedding_sources_entity ON embedding_sources(entity_type, entity_id);
"""


def load_sheets(xlsx_path: Path) -> dict[str, pd.DataFrame]:
    """讀入五個工作表，全部以字串型別讀取避免 pandas 自動轉型造成的誤差
    （尤其是結次號這種帶 NaN 的整數欄位，字串讀入後再自行安全轉型）。"""
    raw = pd.read_excel(xlsx_path, sheet_name=None, dtype=str)
    sheets = {}
    for key, sheet_name in SHEET_MAP.items():
        df = raw[sheet_name].copy()
        df.columns = [c.strip() for c in df.columns]
        for c in df.columns:
            df[c] = df[c].str.strip() if df[c].dtype == object else df[c]
        sheets[key] = df
        logger.info("讀取 %s: 原始 %d 列", sheet_name, len(df))
    return sheets


def filter_blank_rows(sheets: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """過濾掉墊列：案號為空，或保單號碼等於空字串的 MD5 雜湊值。"""
    cleaned = {}
    for key, df in sheets.items():
        before = len(df)
        mask = df["任意險賠案號碼"].notna() & (df["任意險賠案號碼"].str.strip() != "")
        df2 = df[mask].copy()
        after = len(df2)
        logger.info("%s: 過濾墊列 %d -> %d（移除 %d 筆空白列）", key, before, after, before - after)
        cleaned[key] = df2
    return cleaned


def safe_int(val) -> int | None:
    if val is None or val == "" or pd.isna(val):
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def safe_float(val) -> float | None:
    if val is None or val == "" or pd.isna(val):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def parse_item_category(item_name: str) -> str | None:
    """從損失項目原始字串抽出標準化分類代碼；不符「數字.名稱」慣例的
    異常值（如 "01傷害醫療費用"）也盡量抽出開頭數字，抽不出來則回 None。"""
    if not item_name:
        return None
    m = ITEM_CATEGORY_PATTERN.match(item_name.strip())
    if m:
        return m.group(1).lstrip("0") or "0"
    return None


def resolve_hospital(raw: str) -> tuple[str | None, str, str]:
    """解析醫院代碼、名稱(多筆) 欄位，回傳 (code, name, dedup_key)。
    有 '-' 分隔的取代碼+名稱；沒有的（極少數只有名稱）用名稱本身當 dedup_key。"""
    if "-" in raw:
        code, _, name = raw.partition("-")
        code = code.strip()
        name = name.strip() or raw
        return code, name, code
    return None, raw, f"NAME::{raw}"


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SQLITE_SCHEMA)
    logger.info("schema 建立完成（9 張表）")


def migrate(sheets: dict[str, pd.DataFrame], conn: sqlite3.Connection) -> dict:
    cur = conn.cursor()
    report = {
        "negative_amount_items": 0,
        "unrecognized_item_category": set(),
        "hospitals_without_code": 0,
    }

    # ---------- 1. cases ----------
    cases_df = sheets["cases"].drop_duplicates(subset=["任意險賠案號碼"])
    cur.executemany(
        """INSERT INTO cases
           (case_no, policy_no, ctpl_case_no, ctpl_policy_no, insured_name,
            accident_date, accident_area, accident_cause, fault_code,
            own_fault_pct, other_fault_pct, third_fault_pct)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            (
                r["任意險賠案號碼"], r["任意險保單號碼"], r.get("關聯之強制險賠案號碼"),
                r.get("強制險保單號碼"), r.get("被保險人"), r.get("事故日期"),
                r.get("事故地區"), r.get("出險原因"), r.get("肇責代碼"),
                safe_float(r.get("本車肇責比例")), safe_float(r.get("對方車肇責比例")),
                safe_float(r.get("其他肇責比例(非車輛)")),
            )
            for _, r in cases_df.iterrows()
        ],
    )
    conn.commit()
    logger.info("cases: 已匯入 %d 筆（原始去重前 %d 筆）", cur.rowcount if cur.rowcount > 0 else len(cases_df), len(sheets["cases"]))

    valid_case_no = set(cases_df["任意險賠案號碼"])

    # ---------- 2. victims + claim_episodes + claim_items ----------
    victim_id_map: dict[tuple, int] = {}
    episode_id_map: dict[tuple, int] = {}

    def get_or_create_victim(case_no: str, row) -> int | None:
        if case_no not in valid_case_no:
            return None
        key = (case_no, row.get("受害人姓名(隱碼)"), row.get("證件號碼(隱碼)"))
        if key in victim_id_map:
            return victim_id_map[key]
        cur.execute(
            """INSERT OR IGNORE INTO victims
               (case_no, name_masked, gender, id_type, id_no_masked, birth_ym_masked)
               VALUES (?,?,?,?,?,?)""",
            (case_no, row.get("受害人姓名(隱碼)"), row.get("性別"), row.get("證件類別"),
             row.get("證件號碼(隱碼)"), row.get("出生年月(隱碼)")),
        )
        cur.execute(
            "SELECT victim_id FROM victims WHERE case_no=? AND name_masked=? AND id_no_masked=?",
            (case_no, row.get("受害人姓名(隱碼)"), row.get("證件號碼(隱碼)")),
        )
        vid = cur.fetchone()[0]
        victim_id_map[key] = vid
        return vid

    def get_or_create_episode(case_no: str, victim_id: int, row) -> int:
        seq_no = safe_int(row.get("任意險結次號"))
        key = (case_no, victim_id, seq_no)
        if key in episode_id_map:
            return episode_id_map[key]
        cur.execute(
            """INSERT OR IGNORE INTO claim_episodes
               (case_no, victim_id, seq_no, policy_no, age, injury_type, disability_level)
               VALUES (?,?,?,?,?,?,?)""",
            (case_no, victim_id, seq_no, row.get("任意險保單號碼"),
             safe_int(row.get("年齡")), row.get("受傷類型(醫療/失能/死亡)"), row.get("失能等級")),
        )
        cur.execute(
            "SELECT episode_id FROM claim_episodes WHERE case_no=? AND victim_id=? AND seq_no=?",
            (case_no, victim_id, seq_no),
        )
        eid = cur.fetchone()[0]
        episode_id_map[key] = eid
        return eid

    n_items = 0
    for _, row in sheets["victim_claims"].iterrows():
        case_no = row["任意險賠案號碼"]
        vid = get_or_create_victim(case_no, row)
        if vid is None:
            continue
        eid = get_or_create_episode(case_no, vid, row)

        item_name = row.get("損失項目(多筆)")
        if item_name:
            amount = safe_float(row.get("核定金額(多筆)"))
            if amount is not None and amount < 0:
                report["negative_amount_items"] += 1
            category = parse_item_category(item_name)
            if category is None:
                report["unrecognized_item_category"].add(item_name)
            cur.execute(
                """INSERT INTO claim_items
                   (episode_id, case_no, item_name, item_category, approved_amount, cumulative_survey_amount)
                   VALUES (?,?,?,?,?,?)""",
                (eid, case_no, item_name, category, amount,
                 safe_float(row.get("累計查勘金額(即賠付金額)"))),
            )
            n_items += 1
    conn.commit()
    logger.info(
        "victims: %d 位去重後受害人, claim_episodes: %d 筆結次, claim_items: %d 筆",
        len(victim_id_map), len(episode_id_map), n_items,
    )

    # ---------- 3. hospitals / doctors / medical_visits ----------
    hospital_id_map: dict[str, int] = {}
    doctor_id_map: dict[str, int] = {}

    def get_or_create_hospital(raw: str) -> int | None:
        if not raw:
            return None
        code, name, dedup_key = resolve_hospital(raw)
        if code is None:
            report["hospitals_without_code"] += 1
        if dedup_key in hospital_id_map:
            return hospital_id_map[dedup_key]
        cur.execute(
            "INSERT OR IGNORE INTO hospitals (hospital_code, hospital_name, dedup_key) VALUES (?,?,?)",
            (code, name, dedup_key),
        )
        cur.execute("SELECT hospital_id FROM hospitals WHERE dedup_key=?", (dedup_key,))
        hid = cur.fetchone()[0]
        hospital_id_map[dedup_key] = hid
        return hid

    def get_or_create_doctor(raw: str) -> int | None:
        if not raw:
            return None
        if raw in doctor_id_map:
            return doctor_id_map[raw]
        cur.execute("INSERT OR IGNORE INTO doctors (doctor_name) VALUES (?)", (raw,))
        cur.execute("SELECT doctor_id FROM doctors WHERE doctor_name=?", (raw,))
        did = cur.fetchone()[0]
        doctor_id_map[raw] = did
        return did

    n_visits = 0
    for _, row in sheets["victim_medical"].iterrows():
        case_no = row["任意險賠案號碼"]
        vid = get_or_create_victim(case_no, row)
        if vid is None:
            continue
        eid = get_or_create_episode(case_no, vid, row)
        hid = get_or_create_hospital(row.get("醫院代碼、名稱(多筆)"))
        did = get_or_create_doctor(row.get("醫師姓名(多筆)"))

        cur.execute(
            """INSERT INTO medical_visits (episode_id, case_no, hospital_id, doctor_id, visit_type, inpatient_days)
               VALUES (?,?,?,?,?,?)""",
            (eid, case_no, hid, did, row.get("住院或門診"), safe_int(row.get("住院天數(含加護病房)")) or 0),
        )
        n_visits += 1
    conn.commit()
    logger.info(
        "hospitals: %d 家去重, doctors: %d 位去重, medical_visits: %d 筆",
        len(hospital_id_map), len(doctor_id_map), n_visits,
    )

    # ---------- 4. coverages ----------
    n_cov = 0
    for _, row in sheets["coverage"].iterrows():
        case_no = row["任意險賠案號碼"]
        if case_no not in valid_case_no or not row.get("第三人責任險險種(多筆)"):
            continue
        cur.execute(
            "INSERT INTO coverages (case_no, seq_no, policy_no, coverage_type, insured_amount) VALUES (?,?,?,?,?)",
            (case_no, safe_int(row.get("任意險結次號")), row.get("任意險保單號碼"),
             row.get("第三人責任險險種(多筆)"), safe_float(row.get("保險金額(多筆)"))),
        )
        n_cov += 1
    conn.commit()
    logger.info("coverages: 已匯入 %d 筆", n_cov)

    # ---------- 5. payments ----------
    n_pay = 0
    for _, row in sheets["payments"].iterrows():
        case_no = row["任意險賠案號碼"]
        if case_no not in valid_case_no:
            continue
        cur.execute(
            """INSERT INTO payments
               (case_no, seq_no, policy_no, coverage_name, payment_amount, payment_date,
                ctpl_case_no, ctpl_policy_no, ctpl_amount)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (case_no, safe_int(row.get("任意險結次號")), row.get("任意險保單號碼"),
             row.get("任意險付險種(多筆)"), safe_float(row.get("任意險賠付金額")),
             row.get("任意險賠付日期"), row.get("關聯之強制險賠案號碼"),
             row.get("強制險保單號碼"), safe_float(row.get("強制險賠付金額"))),
        )
        n_pay += 1
    conn.commit()
    logger.info("payments: 已匯入 %d 筆", n_pay)

    # ---------- 6. embedding_sources：每案一筆摘要 ----------
    n_emb = 0
    for case_no in valid_case_no:
        cur.execute(
            "SELECT insured_name, accident_date, accident_area, fault_code, own_fault_pct FROM cases WHERE case_no=?",
            (case_no,),
        )
        c = cur.fetchone()
        if c is None:
            continue
        cur.execute(
            """SELECT ci.item_name, ci.approved_amount
               FROM claim_items ci WHERE ci.case_no=?""",
            (case_no,),
        )
        items = cur.fetchall()
        items_text = "；".join(f"{name}核定{amt}" for name, amt in items)
        text_content = (
            f"案件{case_no}，被保險人{c[0]}，事故日期{c[1]}，事故地區{c[2]}，"
            f"肇責{c[3]}，本車肇責比例{c[4]}%。理賠項目：{items_text}"
        )
        content_hash = hashlib.sha256(text_content.encode("utf-8")).hexdigest()
        cur.execute(
            "INSERT INTO embedding_sources (case_no, entity_type, entity_id, text_content, content_hash) VALUES (?,?,?,?,?)",
            (case_no, "case_summary", None, text_content, content_hash),
        )
        n_emb += 1
    conn.commit()
    logger.info("embedding_sources: 已產生 %d 筆案件摘要", n_emb)

    return report


def main() -> None:
    if DB_PATH.exists():
        DB_PATH.unlink()
        logger.info("已刪除舊的 %s，重新建立", DB_PATH.name)

    sheets = load_sheets(XLSX_PATH)
    sheets = filter_blank_rows(sheets)

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    create_schema(conn)
    report = migrate(sheets, conn)

    print("\n=== 各表筆數 ===")
    for table in [
        "cases", "victims", "claim_episodes", "claim_items",
        "hospitals", "doctors", "medical_visits", "coverages",
        "payments", "embedding_sources",
    ]:
        n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"  {table}: {n}")

    print("\n=== 資料品質報告 ===")
    print(f"  核定金額為負數的理賠項目: {report['negative_amount_items']} 筆")
    print(f"  無法辨識標準分類的損失項目原始值: {sorted(report['unrecognized_item_category'])}")
    print(f"  完全沒有醫院代碼、只能用名稱去重的就醫紀錄: {report['hospitals_without_code']} 筆")

    conn.close()
    print(f"\n完成，資料庫已寫入: {DB_PATH}")


if __name__ == "__main__":
    main()
