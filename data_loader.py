# -*- coding: utf-8 -*-
"""
data_loader.py
----------------
負責讀取五份保險理賠原始 CSV，處理編碼問題、欄位正規化，
並補上跨檔案共用的合併鍵（join key），輸出乾淨的 pandas.DataFrame。

五份檔案與其角色：
    1. 五筆測試資料.csv   -> 案件主檔（事故 / 肇責資訊）
    2. 受害人請求明細.csv -> 受害人理賠請求項目（可多筆）
    3. 受害人醫療明細.csv -> 受害人就醫紀錄（醫院 / 醫師，可多筆）
    4. 承保資訊.csv       -> 保單承保之第三人責任險種與保額
    5. 理賠資訊.csv       -> 實際理賠給付（任意險 + 強制險）

檔案編碼並不一致（有 UTF-16 / Big5 / UTF-8），此模組統一嘗試多種編碼，
並將所有欄位的合併鍵標準化為字串、去除頭尾空白。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# 依實際觀察結果預先指定每個檔案最可能的編碼，並保留候補清單以防再次變動
ENCODING_CANDIDATES = ["utf-8", "utf-16", "big5", "cp950", "gb18030"]

# 三個欄位在多數檔案中共同構成「一個理賠結次」的複合鍵
CASE_KEY = "任意險賠案號碼"
SEQ_KEY = "任意險結次號"
POLICY_KEY = "任意險保單號碼"


def _read_csv_robust(path: Path) -> pd.DataFrame:
    """依序嘗試常見編碼讀取 CSV，直到成功為止。"""
    last_err = None
    for enc in ENCODING_CANDIDATES:
        try:
            df = pd.read_csv(path, encoding=enc, dtype=str)
            logger.info("讀取成功: %s (encoding=%s, shape=%s)", path.name, enc, df.shape)
            return df
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"無法讀取 {path}，已嘗試編碼 {ENCODING_CANDIDATES}") from last_err


def _clean_columns(df: pd.DataFrame) -> pd.DataFrame:
    """去除欄位名稱與所有字串內容頭尾空白，統一 (null) 字樣為缺值。"""
    df = df.copy()
    df.columns = [c.strip() for c in df.columns]
    for c in df.columns:
        if df[c].dtype == object:
            df[c] = df[c].astype(str).str.strip()
            df[c] = df[c].replace({"(null)": None, "nan": None, "": None, "None": None})
    return df


def _make_case_seq_key(df: pd.DataFrame) -> pd.DataFrame:
    """若同時存在 賠案號碼/結次號/保單號碼，組出唯一結次鍵 case_seq_key。"""
    df = df.copy()
    parts = []
    if CASE_KEY in df.columns:
        parts.append(df[CASE_KEY].fillna(""))
    if SEQ_KEY in df.columns:
        parts.append(df[SEQ_KEY].fillna(""))
    if POLICY_KEY in df.columns:
        parts.append(df[POLICY_KEY].fillna(""))
    if parts:
        key = parts[0]
        for p in parts[1:]:
            key = key.str.cat(p, sep="||")
        df["case_seq_key"] = key
    return df


@dataclass
class InsuranceDataset:
    """整合五份 CSV 後的資料集容器。"""

    cases: pd.DataFrame          # 案件主檔（五筆測試資料）
    victim_claims: pd.DataFrame  # 受害人請求明細
    victim_medical: pd.DataFrame  # 受害人醫療明細
    coverage: pd.DataFrame       # 承保資訊
    payments: pd.DataFrame       # 理賠資訊

    def summary(self) -> str:
        lines = [
            f"案件主檔 (cases):        {len(self.cases)} 筆",
            f"受害人請求明細 (claims): {len(self.victim_claims)} 筆",
            f"受害人醫療明細 (medical):{len(self.victim_medical)} 筆",
            f"承保資訊 (coverage):     {len(self.coverage)} 筆",
            f"理賠資訊 (payments):     {len(self.payments)} 筆",
        ]
        return "\n".join(lines)


def load_dataset(data_dir: str | Path) -> InsuranceDataset:
    """讀取指定資料夾下五份標準檔名的 CSV，回傳整合後的 InsuranceDataset。"""
    data_dir = Path(data_dir)

    file_map = {
        "cases": "五筆測試資料.csv",
        "victim_claims": "受害人請求明細.csv",
        "victim_medical": "受害人醫療明細.csv",
        "coverage": "承保資訊.csv",
        "payments": "理賠資訊.csv",
    }

    dfs = {}
    for key, filename in file_map.items():
        path = data_dir / filename
        if not path.exists():
            raise FileNotFoundError(f"找不到檔案: {path}")
        df = _read_csv_robust(path)
        df = _clean_columns(df)
        df = _make_case_seq_key(df)
        dfs[key] = df

    return InsuranceDataset(**dfs)


if __name__ == "__main__":
    ds = load_dataset(Path(__file__).parent / "data")
    print(ds.summary())
    print("\n案件主檔欄位:", list(ds.cases.columns))
