# -*- coding: utf-8 -*-
"""第 2 批：同花顺财报三大表入库（利润表/资产负债表/现金流量表）。

口径：`period=quarterly` + 时间区间 10 年（2016-10-30 ~ 2026-10-30）→ 每只票每张表 **1 次请求**
即可覆盖 2016Q4 起的全部报告期。单只接口，多线程 + 限流 + 429 退避。

产物（写入 data/kline.db）：
  fin_income / fin_balance / fin_cashflow
  主键 (code, period_end)；含 fiscal_year / fiscal_period / report_date 元数据。

用法（后台跑，约 20-30 分钟）:
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_financials.py --workers 6
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_financials.py --limit 50   # 试跑
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
OUTDIR = os.path.join(ROOT, "output", "db_maintenance")
CST = timezone(timedelta(hours=8))
START_MS = int(datetime(2016, 10, 30, tzinfo=CST).timestamp() * 1000)
END_MS = int(datetime(2026, 10, 30, tzinfo=CST).timestamp() * 1000)

SCHEMA = {
    "fin_income": """CREATE TABLE IF NOT EXISTS fin_income (
        code TEXT, period_end TEXT, fiscal_year INTEGER, fiscal_period TEXT,
        report_date TEXT, currency TEXT,
        operating_income REAL, operating_costs REAL, operating_expenses REAL,
        sales_fee REAL, manage_fee REAL, research_and_development_expenses REAL,
        operating_profit REAL, interest_expenses REAL, profit_total REAL,
        income_tax_expense REAL, net_profit REAL, parent_holder_net_profit REAL,
        basic_eps REAL, source TEXT DEFAULT 'hithink', PRIMARY KEY (code, period_end))""",
    "fin_balance": """CREATE TABLE IF NOT EXISTS fin_balance (
        code TEXT, period_end TEXT, fiscal_year INTEGER, fiscal_period TEXT,
        report_date TEXT, currency TEXT,
        assets_total REAL, total_current_assets REAL, non_current_nets_total REAL,
        cash REAL, accounts_receivable REAL, total_debt REAL, holder_equity_total REAL,
        source TEXT DEFAULT 'hithink', PRIMARY KEY (code, period_end))""",
    "fin_cashflow": """CREATE TABLE IF NOT EXISTS fin_cashflow (
        code TEXT, period_end TEXT, fiscal_year INTEGER, fiscal_period TEXT,
        report_date TEXT, currency TEXT,
        act_cash_flow_net REAL, invest_cash_flow_net REAL, financing_cash_flow_net REAL,
        pay_fixed_assets_etc_cash REAL, pay_dividends_profits_interest_cash REAL,
        cash_equivalents_net_addition REAL,
        source TEXT DEFAULT 'hithink', PRIMARY KEY (code, period_end))""",
}
PATHS = {"fin_income": "/api/a-share/financials/income-statements",
         "fin_balance": "/api/a-share/financials/balance-sheets",
         "fin_cashflow": "/api/a-share/financials/cash-flow-statements"}
FIELDS = {
    "fin_income": ["operating_income", "operating_costs", "operating_expenses", "sales_fee",
                   "manage_fee", "research_and_development_expenses", "operating_profit",
                   "interest_expenses", "profit_total", "income_tax_expense", "net_profit",
                   "parent_holder_net_profit", "basic_eps"],
    "fin_balance": ["assets_total", "total_current_assets", "non_current_nets_total", "cash",
                    "accounts_receivable", "total_debt", "holder_equity_total"],
    "fin_cashflow": ["act_cash_flow_net", "invest_cash_flow_net", "financing_cash_flow_net",
                     "pay_fixed_assets_etc_cash", "pay_dividends_profits_interest_cash",
                     "cash_equivalents_net_addition"],
}

DB_LOCK = threading.Lock()


def d8(ms):
    return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d") if ms else None


def to_thscode(code: str) -> str:
    p3, p2 = code[:3], code[:2]
    if p3 in ("600", "601", "603", "605", "688", "689"):
        return f"{code}.SH"
    if p3 in ("920", "430", "830", "870") or p2 in ("43", "83", "87"):
        return f"{code}.BJ"
    return f"{code}.SZ"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--interval", type=float, default=0.05)
    a = ap.parse_args()
    os.makedirs(OUTDIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    logp = os.path.join(OUTDIR, f"hithink_financials_{stamp}.log")

    import hithink_source as hs
    hs.MIN_INTERVAL = a.interval
    from hithink_source import request

    con = sqlite3.connect(KLINE, timeout=900, check_same_thread=False)  # 多线程写库，靠 DB_LOCK 串行
    for d in SCHEMA.values():
        con.execute(d)
    con.commit()
    codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM kline_daily ORDER BY code")]
    if a.limit:
        codes = codes[:a.limit]
    # 断点续跑：已三表都有数据的 code 跳过
    done = {r[0] for r in con.execute(
        "SELECT code FROM fin_income INTERSECT SELECT code FROM fin_balance "
        "INTERSECT SELECT code FROM fin_cashflow")}
    todo = [c for c in codes if c not in done]
    print(f"code 总数 {len(codes):,} | 已完成 {len(done):,} | 本次待跑 {len(todo):,}", flush=True)

    t0 = time.time()
    stat = {"codes": 0, "rows": 0, "err": 0}
    lg = open(logp, "w", encoding="utf-8")

    def w(msg):
        line = f"[{datetime.now():%H:%M:%S}] {msg}"
        print(line, flush=True)
        lg.write(line + "\n")
        lg.flush()

    def work(code):
        ths = to_thscode(code)
        got = 0
        for table, path in PATHS.items():
            try:
                d = request(path, {"thscode": ths, "period": "quarterly",
                                   "start": START_MS, "end": END_MS}, retries=2)
            except Exception:  # noqa: BLE001
                continue
            items = d.get("item") or []
            if not items:
                continue
            rows = []
            for it in items:
                pe = d8(it.get("period_end_ms"))
                if not pe:
                    continue
                vals = [it.get(f) for f in FIELDS[table]]
                rows.append((code, pe, it.get("fiscal_year"), it.get("fiscal_period"),
                             d8(it.get("report_date_ms")), it.get("currency"), *vals))
            if rows:
                cols = ", ".join(["code", "period_end", "fiscal_year", "fiscal_period",
                                  "report_date", "currency"] + FIELDS[table])
                ph = ",".join(["?"] * (6 + len(FIELDS[table])))
                with DB_LOCK:
                    con.executemany(f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({ph})", rows)
                    con.commit()
                got += len(rows)
        return code, got

    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        futs = {pool.submit(work, c): c for c in todo}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                code, n = f.result()
                stat["codes"] += 1
                stat["rows"] += n
            except Exception:  # noqa: BLE001
                stat["err"] += 1
            if i % 200 == 0:
                el = time.time() - t0
                eta = el / i * (len(todo) - i)
                w(f"进度 {i}/{len(todo)} | 行 {stat['rows']:,} | 失败 {stat['err']} | "
                  f"{el/60:.0f}min | ETA {eta/60:.0f}min")
    w(f"DONE {json.dumps(stat, ensure_ascii=False)} | {time.time()-t0:.0f}s")
    for t in SCHEMA:
        w(f"  {t}: {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:,} 行 / "
          f"{con.execute(f'SELECT COUNT(DISTINCT code) FROM {t}').fetchone()[0]:,} 只")
    lg.close()
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
