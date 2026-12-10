# -*- coding: utf-8 -*-
"""rebuild_tushare.py — Tushare 数据接入(免费权限: 基础资料/每日指标/曾用名).

用法:
  python scripts/rebuild_tushare.py --basic         # 股票基础资料 + 曾用名(1-2 请求)
  python scripts/rebuild_tushare.py --daily         # 每日指标全历史(2018 起, ~40 分钟)
  python scripts/rebuild_tushare.py --daily --days 250   # 每日指标最近 250 交易日
  python scripts/rebuild_tushare.py --all
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))
DB = os.path.join(ROOT, "data", "kline.db")


def _init_tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS daily_basic (
        code TEXT, date TEXT, close REAL, turnover_rate REAL, volume_ratio REAL,
        pe REAL, pe_ttm REAL, pb REAL, ps_ttm REAL, dv_ratio REAL,
        total_mv REAL, circ_mv REAL,
        PRIMARY KEY (code, date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS name_history (
        ts_code TEXT, name TEXT, start_date TEXT, end_date TEXT,
        ann_date TEXT, change_reason TEXT,
        PRIMARY KEY (ts_code, name, start_date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS share_float (
        ts_code TEXT, ann_date TEXT, float_date TEXT, float_share REAL,
        float_ratio REAL, holder_name TEXT, share_type TEXT,
        PRIMARY KEY (ts_code, float_date, holder_name))""")
    con.execute("""CREATE TABLE IF NOT EXISTS dividend (
        ts_code TEXT, end_date TEXT, ann_date TEXT, div_proc TEXT,
        stk_div REAL, cash_div REAL, cash_div_tax REAL,
        record_date TEXT, ex_date TEXT, pay_date TEXT,
        PRIMARY KEY (ts_code, end_date, div_proc))""")
    con.commit()


def run_basic():
    from tushare_source import fetch_stock_basic, fetch_namechange
    con = sqlite3.connect(DB, timeout=120)
    _init_tables(con)
    # 1. stock_basic → 补 stock_list(上市日期/行业/地区) + 新增列
    cols = [d[1] for d in con.execute("PRAGMA table_info(stock_list)")]
    for col in ("industry", "area", "market"):
        if col not in cols:
            con.execute(f"ALTER TABLE stock_list ADD COLUMN {col} TEXT")
    data = fetch_stock_basic()
    print(f"stock_basic: {len(data)} 只", flush=True)
    for d in data:
        con.execute(
            "UPDATE stock_list SET listed_date=COALESCE(NULLIF(?, ''), listed_date), "
            "industry=?, area=?, market=? WHERE code=?",
            (d["list_date"], d["industry"], d["area"], d["market"], d["code"]))
    con.commit()
    n_upd = con.execute("SELECT COUNT(*) FROM stock_list WHERE industry IS NOT NULL AND industry != ''").fetchone()[0]
    print(f"  stock_list 补行业/上市日: {n_upd} 只", flush=True)

    # 2. namechange → name_history
    nc = fetch_namechange()
    if nc:
        con.executemany(
            "INSERT OR REPLACE INTO name_history VALUES (?,?,?,?,?,?)",
            [(d["ts_code"], d["name"], d["start_date"], d["end_date"], d["ann_date"], d["change_reason"]) for d in nc])
        con.commit()
    print(f"namechange: {len(nc)} 行", flush=True)
    con.close()


def run_daily(days: int = 0):
    """每日指标全历史(2018 起)或最近 N 交易日. 按 trade_date 逐日拉(每次全市场)."""
    from tushare_source import fetch_daily_basic
    con = sqlite3.connect(DB, timeout=120)
    _init_tables(con)
    # 交易日列表(本地日历)
    cal = sorted(json.load(open(os.path.join(ROOT, "data", "trade_calendar.json"), encoding="utf-8")))
    dates = [d.replace("-", "") for d in cal if d >= "2018-01-01" and d <= "2026-12-31"]
    # 已有日期跳过
    done = set(str(r[0]) for r in con.execute("SELECT DISTINCT date FROM daily_basic"))
    todo = [d for d in dates if d not in done]
    if days:
        todo = todo[-days:]
    print(f"daily_basic: 待拉 {len(todo)} 交易日 (已完成 {len(done)})", flush=True)

    t0 = time.time()
    total = 0
    for i, d in enumerate(todo):
        try:
            rows = fetch_daily_basic(d)
            if rows:
                con.executemany(
                    "INSERT OR REPLACE INTO daily_basic VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                con.commit()
                total += len(rows)
        except Exception as e:
            print(f"  [{d}] EXC: {str(e)[:70]}", flush=True)
        if (i + 1) % 50 == 0 or i + 1 == len(todo):
            el = time.time() - t0
            spd = (i + 1) / el if el else 0
            print(f"  [{i+1}/{len(todo)}] {d} +{total:,} 行 {spd:.2f}日/s ETA {(len(todo)-i-1)/spd:.0f}s", flush=True)
    r = con.execute("SELECT COUNT(*), COUNT(DISTINCT date), MIN(date), MAX(date) FROM daily_basic").fetchone()
    print(f"=== daily_basic: {r[0]:,} 行 / {r[1]} 天 / {r[2]} ~ {r[3]} ===", flush=True)
    con.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    days = 0
    for i, a in enumerate(args):
        if a == "--days" and i + 1 < len(args):
            days = int(args[i + 1])
    do_basic = "--basic" in args or "--all" in args or (not args)
    do_daily = "--daily" in args or "--all" in args
    if do_basic:
        run_basic()
    if do_daily:
        run_daily(days=days)