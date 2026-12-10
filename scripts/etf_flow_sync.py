# -*- coding: utf-8 -*-
"""etf_flow_sync.py — ETF 每日快照 + 资金流（申赎口径）+ 宽基分类，写入 `data/etf_flow.db`。

目的：复刻「重点ETF资金看板」里可公开复刻的部分：
- 当日 20 大 ETF 成交额榜（代码/名称/成交额/涨跌幅/占比）
- 宽基分类（沪深300/中证1000/中证500/科创50/中证A500/创业板指/上证50/其他宽基/创业板50/双创50/中证2000/国证2000）
- 净流入（申赎口径）＝ 份额变化 × IOPV/收盘价：**从本脚本上线的第一个交易日起自建**
  （免费源只有「当日快照份额」，没有历史份额序列，故无法回填）

数据源：akshare `fund_etf_spot_em`（东财 ETF 实时快照，含最新份额/成交额/换手/折溢价）
用法：
  python scripts/etf_flow_sync.py --mode daily     # 约 30~40s
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
DB = os.path.join(ROOT, "data", "etf_flow.db")
LOGDIR = os.path.join(ROOT, "data", "logs")

# 宽基分类（按名称关键词，顺序敏感：更具体的在前）
CATEGORIES = [
    ("沪深300", ["沪深300"]),
    ("中证1000", ["中证1000"]),
    ("中证500", ["中证500"]),
    ("科创50", ["科创50"]),
    ("中证A500", ["A500"]),
    ("创业板50", ["创业板50"]),
    ("创业板指", ["创业板"]),
    ("上证50", ["上证50"]),
    ("双创50", ["双创50", "科创创业50"]),
    ("中证2000", ["中证2000"]),
    ("国证2000", ["国证2000"]),
    ("其他宽基", ["上证指数", "上证180", "上证380", "中证800", "中证100", "中证A50", "A50",
                 "中证A100", "深证100", "深证成指", "科创100", "科创200", "北证50", "MSCI",
                 "中证全指", "国证A指", "A股ETF", "中证红利", "红利低波"]),
]
# 策略/风格类 ETF 不算「宽基」（机构看板只列纯宽基股票 ETF）：
# 例：159967 创业板成长ETF华夏、红利低波、价值、质量、动量、等权、增强、策略、优选……
STRATEGY_KEYWORDS = ["成长", "价值", "红利", "低波", "质量", "动量", "等权", "增强",
                     "策略", "优选", "精选", "龙头", "ESG", "碳中和", "低碳"]

CATEGORY_ORDER = [c for c, _ in CATEGORIES] + ["其他"]

DDL = [
    """CREATE TABLE IF NOT EXISTS etf_snapshot (
        code TEXT, date TEXT, name TEXT, price REAL, pct REAL, amount REAL, volume REAL,
        turnover REAL, shares REAL, total_cap REAL, iopv REAL, premium REAL,
        PRIMARY KEY (code, date))""",
    """CREATE TABLE IF NOT EXISTS etf_flow_daily (
        code TEXT, date TEXT, name TEXT, shares REAL, prev_shares REAL, share_delta REAL,
        price REAL, nav REAL, net_flow REAL, pct REAL, amount REAL,
        PRIMARY KEY (code, date))""",
    """CREATE TABLE IF NOT EXISTS etf_broad_map (
        code TEXT PRIMARY KEY, category TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS etf_category_daily (
        date TEXT, category TEXT, etf_count INTEGER, amount REAL, net_flow REAL, pct_avg REAL,
        PRIMARY KEY (date, category))""",
    """CREATE TABLE IF NOT EXISTS etf_meta (k TEXT PRIMARY KEY, v TEXT)""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "etf_flow.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def classify(name: str) -> str | None:
    nm = str(name or "")
    if any(k in nm for k in STRATEGY_KEYWORDS):
        return None
    for cat, kws in CATEGORIES:
        if any(k in nm for k in kws):
            return cat
    return None


def _num(v):
    try:
        if v is None:
            return None
        f = float(v)
        return f if f == f else None  # NaN → None
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("daily",), default="daily")
    a = ap.parse_args()
    t0 = time.time()
    os.makedirs(LOGDIR, exist_ok=True)
    con = sqlite3.connect(DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()

    import akshare as ak
    try:
        df = ak.fund_etf_spot_em()
    except Exception as e:  # noqa: BLE001
        log(f"!! fund_etf_spot_em 失败: {type(e).__name__}: {str(e)[:160]}")
        return 1
    log(f"ETF 快照: {len(df)} 行")
    # 数据日期（东财返回'数据日期'列）
    date = ""
    if "数据日期" in df.columns:
        vals = [str(x)[:10].replace("-", "") for x in df["数据日期"].dropna().unique()]
        if vals:
            date = vals[0]
    if not date:
        date = datetime.now().strftime("%Y%m%d")
    log(f"数据日期: {date}")

    rows, map_rows = [], []
    now = datetime.now().isoformat(timespec="seconds")
    for _, r in df.iterrows():
        code = str(r.get("代码", "")).strip()
        if not code:
            continue
        name = str(r.get("名称", "")).strip()
        price = _num(r.get("最新价"))
        pct = _num(r.get("涨跌幅"))
        amount = _num(r.get("成交额"))
        volume = _num(r.get("成交量"))
        turnover = _num(r.get("换手率"))
        shares = _num(r.get("最新份额"))
        total_cap = _num(r.get("总市值"))
        iopv = _num(r.get("IOPV实时估值"))
        premium = _num(r.get("基金折价率"))
        rows.append((code, date, name, price, pct, amount, volume, turnover,
                     shares, total_cap, iopv, premium))
        cat = classify(name)
        if cat:
            map_rows.append((code, cat, now))
    con.executemany(
        "INSERT OR REPLACE INTO etf_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.execute("DELETE FROM etf_broad_map")
    con.executemany("INSERT OR REPLACE INTO etf_broad_map VALUES (?,?,?)", map_rows)
    con.commit()
    log(f"etf_snapshot: {len(rows)} 行 | 宽基映射: {len(map_rows)} 只")

    # ---- 资金流：需要上一交易日快照 ----
    prev = con.execute("SELECT MAX(date) FROM etf_snapshot WHERE date<?", (date,)).fetchone()[0]
    flows, cat_stat = [], {}
    if prev:
        prev_rows = {r[0]: r[1] for r in con.execute(
            "SELECT code, shares FROM etf_snapshot WHERE date=?", (prev,))}
        snap = {r[0]: r for r in con.execute(
            "SELECT code, name, shares, price, iopv, pct, amount FROM etf_snapshot WHERE date=?", (date,))}
        cat_map = {r[0]: r[1] for r in con.execute("SELECT code, category FROM etf_broad_map")}
        for code, (nm, shares, price, iopv, pct, amount) in snap.items():
            ps = prev_rows.get(code)
            if shares is None or ps is None:
                continue
            delta = shares - ps
            nav = iopv if iopv else price
            net_flow = delta * nav if nav else None
            flows.append((code, date, nm, shares, ps, delta, price, nav, net_flow, pct, amount))
            cat = cat_map.get(code)
            if cat:
                st = cat_stat.setdefault(cat, {"n": 0, "amount": 0.0, "flow": 0.0, "pcts": []})
                st["n"] += 1
                st["amount"] += amount or 0.0
                if net_flow is not None:
                    st["flow"] += net_flow
                if pct is not None:
                    st["pcts"].append(pct)
        con.executemany(
            "INSERT OR REPLACE INTO etf_flow_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)", flows)
        cat_rows = [(date, cat, st["n"], st["amount"], st["flow"],
                     sum(st["pcts"]) / len(st["pcts"]) if st["pcts"] else None)
                    for cat, st in cat_stat.items()]
        con.executemany(
            "INSERT OR REPLACE INTO etf_category_daily VALUES (?,?,?,?,?,?)", cat_rows)
        con.commit()
        log(f"etf_flow_daily: {len(flows)} 行（对比 {prev} 份额）| 宽基分类 {len(cat_rows)} 类")
    else:
        log("首日：仅落地快照，份额变化/净流入需等下一交易日")

    con.execute("INSERT OR REPLACE INTO etf_meta VALUES ('last_sync', ?)", (now,))
    con.execute("INSERT OR REPLACE INTO etf_meta VALUES ('last_date', ?)", (date,))
    con.execute("INSERT OR REPLACE INTO etf_meta VALUES ('note', ?)",
                ("快照=东财 fund_etf_spot_em；净流入=份额变化×IOPV/收盘（申赎口径近似），自 20261106 起累积",))
    con.commit()
    con.close()
    log(f"══ 完成: {date} 快照{len(rows)}只 / 宽基映射{len(map_rows)}只 / 耗时 {time.time()-t0:.0f}s ══")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
