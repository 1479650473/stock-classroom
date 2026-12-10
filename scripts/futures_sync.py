# -*- coding: utf-8 -*-
"""期货数据接入：股指期货 + 商品期货主连日K → `data/futures.db`。

## 为什么加
股票/债券之外，缺整个期货维度。期货主连能提供：
- **股指期货**：基差（IF/IH/IC/IM vs 现货指数）、贴水幅度（对冲成本/市场情绪）、跨期价差；
- **商品期货**：上游成本（铜/铝/螺纹/原油/煤焦）、通胀链条（农产品/化工）、贵金属避险。

## 数据源（2026-11-05 实测，akshare 1.18.64）
`ak.futures_zh_daily_sina(symbol="IF0")` —— 新浪主连，实测 **52/52 全部可用**，
每条 800~5,300 行，最新均到 2026-11-05，单条约 0.6s；全量刷新约 40~60s。

## 表（data/futures.db）
- `futures_daily(code,date,open,high,low,close,volume,hold,settle)`
- `futures_meta(code,name,category,exchange,listed_from,updated_at)` —— listed_from 由首次数据日期回填

## 分类
- `index` 股指期货（中金所）：IF0 沪深300 / IH0 上证50 / IC0 中证500 / IM0 中证1000
- `metal` 金属、`energy` 能源、`agri` 农产品、`chem` 化工、`other` 其他

用法：
  .\\.update-venv\\Scripts\\python.exe scripts\\futures_sync.py --mode daily   # 全量刷新（约 40~60s）
  .\\.update-venv\\Scripts\\python.exe scripts\\futures_sync.py --mode daily --codes IF0,IC0
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "futures.db")
LOGDIR = os.path.join(ROOT, "data", "logs")

# code: (名称, 分类, 交易所)
FUTURES = {
    # ── 股指期货（中金所）──
    "IF0": ("沪深300股指", "index", "CFFEX"),
    "IH0": ("上证50股指", "index", "CFFEX"),
    "IC0": ("中证500股指", "index", "CFFEX"),
    "IM0": ("中证1000股指", "index", "CFFEX"),
    # ── 上期所 / 能源中心 ──
    "CU0": ("沪铜", "metal", "SHFE"), "AL0": ("沪铝", "metal", "SHFE"),
    "ZN0": ("沪锌", "metal", "SHFE"), "AU0": ("沪金", "metal", "SHFE"),
    "AG0": ("沪银", "metal", "SHFE"), "RB0": ("螺纹钢", "metal", "SHFE"),
    "HC0": ("热卷", "metal", "SHFE"), "NI0": ("沪镍", "metal", "SHFE"),
    "SN0": ("沪锡", "metal", "SHFE"), "SS0": ("不锈钢", "metal", "SHFE"),
    "RU0": ("橡胶", "metal", "SHFE"), "BU0": ("沥青", "energy", "SHFE"),
    "FU0": ("燃油", "energy", "SHFE"), "SP0": ("纸浆", "other", "SHFE"),
    "SC0": ("原油", "energy", "INE"), "LU0": ("低硫燃油", "energy", "INE"),
    "NR0": ("20号胶", "other", "INE"), "EC0": ("集运欧线", "other", "INE"),
    # ── 大商所 ──
    "M0": ("豆粕", "agri", "DCE"), "Y0": ("豆油", "agri", "DCE"),
    "P0": ("棕榈油", "agri", "DCE"), "A0": ("豆一", "agri", "DCE"),
    "C0": ("玉米", "agri", "DCE"), "JD0": ("鸡蛋", "agri", "DCE"),
    "L0": ("塑料", "chem", "DCE"), "V0": ("PVC", "chem", "DCE"),
    "PP0": ("聚丙烯", "chem", "DCE"), "J0": ("焦炭", "energy", "DCE"),
    "JM0": ("焦煤", "energy", "DCE"), "I0": ("铁矿石", "metal", "DCE"),
    "EG0": ("乙二醇", "chem", "DCE"), "EB0": ("苯乙烯", "chem", "DCE"),
    "PG0": ("LPG", "energy", "DCE"), "LH0": ("生猪", "agri", "DCE"),
    # ── 郑商所 ──
    "SR0": ("白糖", "agri", "CZCE"), "CF0": ("棉花", "agri", "CZCE"),
    "TA0": ("PTA", "chem", "CZCE"), "MA0": ("甲醇", "chem", "CZCE"),
    "FG0": ("玻璃", "other", "CZCE"), "SA0": ("纯碱", "chem", "CZCE"),
    "RM0": ("菜粕", "agri", "CZCE"), "OI0": ("菜油", "agri", "CZCE"),
    "AP0": ("苹果", "agri", "CZCE"), "UR0": ("尿素", "chem", "CZCE"),
    "PK0": ("花生", "agri", "CZCE"), "PX0": ("对二甲苯", "chem", "CZCE"),
    # ── 广期所 ──
    "SI0": ("工业硅", "metal", "GFEX"), "LC0": ("碳酸锂", "metal", "GFEX"),
}

DDL = [
    """CREATE TABLE IF NOT EXISTS futures_daily (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, hold REAL, settle REAL, PRIMARY KEY (code, date))""",
    "CREATE INDEX IF NOT EXISTS idx_futures_date ON futures_daily(date)",
    """CREATE TABLE IF NOT EXISTS futures_meta (
        code TEXT PRIMARY KEY, name TEXT, category TEXT, exchange TEXT,
        listed_from TEXT, updated_at TEXT)""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "futures_sync.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def num(v):
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return None if f != f else f
    except Exception:  # noqa: BLE001
        return None


def d8(v) -> str:
    return str(v).replace("-", "")[:8]


def sync_code(con, code: str) -> int:
    import akshare as ak
    name, cat, exch = FUTURES[code]
    df = ak.futures_zh_daily_sina(symbol=code)
    if df is None or len(df) == 0:
        raise ValueError("空结果")
    rows = [(code, d8(r["date"]), num(r["open"]), num(r["high"]), num(r["low"]),
             num(r["close"]), num(r["volume"]), num(r["hold"]), num(r["settle"]))
            for _, r in df.iterrows()]
    con.executemany(
        "INSERT OR REPLACE INTO futures_daily "
        "(code,date,open,high,low,close,volume,hold,settle) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.execute(
        "INSERT OR REPLACE INTO futures_meta (code,name,category,exchange,listed_from,updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (code, name, cat, exch, rows[0][1], datetime.now().isoformat(timespec="seconds")))
    con.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("daily", "full"), default="daily")
    ap.add_argument("--codes", default=None, help="只同步指定代码，逗号分隔")
    a = ap.parse_args()
    con = sqlite3.connect(DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()
    t0 = time.time()
    codes = list(FUTURES)
    if a.codes:
        codes = [c.strip().upper() for c in a.codes.split(",") if c.strip() in FUTURES]
        if not codes:
            log("!! --codes 无有效代码")
            return 1
    ok = rows = 0
    fails = []
    for code in codes:
        try:
            n = sync_code(con, code)
            ok += 1
            rows += n
            log(f"  {code} {FUTURES[code][0]}: {n} 行")
        except Exception as e:  # noqa: BLE001
            fails.append(code)
            log(f"!! {code} 失败: {type(e).__name__}: {str(e)[:120]}")
    stat = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) FROM futures_daily").fetchone()
    log(f"══ 完成 ok={ok}/{len(codes)} fail={len(fails)} 写入 {rows} | 库内 {stat[0]} 行 / "
        f"{stat[1]} 个合约 / {stat[2]} ~ {stat[3]} | 耗时 {time.time()-t0:.0f}s ══")
    con.close()
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
