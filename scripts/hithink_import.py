# -*- coding: utf-8 -*-
"""把同花顺 Market Dumps 导入主库（新增两张权威底表）。

产物（写入 data/kline.db）：
  kline_unadj(code, date, open, high, low, close, volume, amount, source)
      —— 全市场 10 年**未复权**日K（2016-10-31 起，约 1,036 万行）
  adj_event(code, ex_date, dividend_per_share, per_share_bonus,
            allotment_ratio, allotment_price, source)
      —— 全历史复权事件（1991 起，约 5.7 万行）

为什么要它：主库 kline_YYYY 是 qfq（基准=最新），除权一次全历史价格就整体重算、
无法审计也无法复现；有了「未复权价 + 复权事件」这两层事实，可以：
  1. 自算任意复权口径（qfq / hfq / 不复权）；
  2. 校验现有 qfq 是否与事件一致（见 scripts/hithink_reconcile.py）；
  3. 历史上游数据出错时可重放，不再依赖单一厂商的复权结果。

用法（需要 pyarrow，用系统 Python 跑，不动生产 venv）:
  C:\\Python314\\python.exe scripts\\hithink_import.py
  C:\\Python314\\python.exe scripts\\hithink_import.py --kind adj_event
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
DUMP_DIR = r"D:\小光工作区\projects\_hithink_dumps"
CST = timezone(timedelta(hours=8))
BATCH = 50_000

DDL = [
    """CREATE TABLE IF NOT EXISTS kline_unadj (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL, source TEXT DEFAULT 'hithink',
        PRIMARY KEY (code, date))""",
    "CREATE INDEX IF NOT EXISTS idx_kline_unadj_date ON kline_unadj(date)",
    """CREATE TABLE IF NOT EXISTS adj_event (
        code TEXT, ex_date TEXT, dividend_per_share REAL, per_share_bonus REAL,
        allotment_ratio REAL, allotment_price REAL, source TEXT DEFAULT 'hithink',
        PRIMARY KEY (code, ex_date))""",
    "CREATE INDEX IF NOT EXISTS idx_adj_event_code ON adj_event(code, ex_date)",
]


def d8(ms) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d")


def split_code(thscode: str):
    """'000001.SZ' -> ('000001','SZ')"""
    if not thscode:
        return None, None
    t = str(thscode)
    if "." in t:
        c, ex = t.split(".", 1)
        return c, ex.upper()
    return t, None


def import_daily_k(con) -> dict:
    p = os.path.join(DUMP_DIR, "a_share_daily_k_10y.parquet")
    print(f"读 {p} …", flush=True)
    tbl = pq.read_table(p, columns=["thscode", "date_ms", "open_price", "high_price",
                                    "low_price", "close_price", "volume", "turnover"])
    n = tbl.num_rows
    print(f"  {n:,} 行，开始写入 kline_unadj …", flush=True)
    con.execute("DELETE FROM kline_unadj")
    con.commit()
    t0 = time.time()
    got = 0
    buf = []
    for batch in tbl.to_batches(max_chunksize=BATCH):
        d = batch.to_pydict()
        for i in range(batch.num_rows):
            code, _ = split_code(d["thscode"][i])
            if not code:
                continue
            buf.append((code, d8(d["date_ms"][i]),
                        d["open_price"][i], d["high_price"][i], d["low_price"][i],
                        d["close_price"][i], d["volume"][i], d["turnover"][i]))
        if len(buf) >= BATCH:
            con.executemany("INSERT OR REPLACE INTO kline_unadj "
                            "(code,date,open,high,low,close,volume,amount) "
                            "VALUES (?,?,?,?,?,?,?,?)", buf)
            con.commit()
            got += len(buf)
            print(f"    {got:,}/{n:,} ({time.time()-t0:.0f}s)", flush=True)
            buf = []
    if buf:
        con.executemany("INSERT OR REPLACE INTO kline_unadj "
                        "(code,date,open,high,low,close,volume,amount) "
                        "VALUES (?,?,?,?,?,?,?,?)", buf)
        con.commit()
        got += len(buf)
    rows = con.execute("SELECT COUNT(*) FROM kline_unadj").fetchone()[0]
    return {"rows": rows, "elapsed": round(time.time() - t0, 1)}


def import_adj_event(con) -> dict:
    p = os.path.join(DUMP_DIR, "a_share_adjustment_factors.parquet")
    print(f"读 {p} …", flush=True)
    tbl = pq.read_table(p, columns=["thscode", "ex_date_ms", "dividend_per_share",
                                    "per_share_bonus", "allotment_ratio", "allotment_price"])
    # 同 (code, ex_date) 可能多条（同日多个事件）→ 求和聚合
    agg = {}
    for b in tbl.to_batches(max_chunksize=BATCH):
        d = b.to_pydict()
        for i in range(b.num_rows):
            code, _ = split_code(d["thscode"][i])
            if not code:
                continue
            k = (code, d8(d["ex_date_ms"][i]))
            cur = agg.get(k)
            vals = (float(d["dividend_per_share"][i] or 0),
                    float(d["per_share_bonus"][i] or 0),
                    float(d["allotment_ratio"][i] or 0),
                    float(d["allotment_price"][i] or 0))
            if cur is None:
                agg[k] = list(vals)
            else:
                # 配股价按加权（用比例加权，比例都为 0 时取较大者）
                cur[0] += vals[0]
                cur[1] += vals[1]
                if cur[2] + vals[2] > 0:
                    cur[3] = (cur[2] * cur[3] + vals[2] * vals[3]) / (cur[2] + vals[2])
                cur[2] += vals[2]
    con.execute("DELETE FROM adj_event")
    con.commit()
    rows = [(c, d, v[0], v[1], v[2], v[3]) for (c, d), v in agg.items()]
    con.executemany("INSERT OR REPLACE INTO adj_event "
                    "(code,ex_date,dividend_per_share,per_share_bonus,"
                    "allotment_ratio,allotment_price) VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    return {"raw": tbl.num_rows, "deduped": len(rows)}


def coverage(con) -> dict:
    print("\n=== 覆盖对照（hithink unadj vs 主库 qfq）===")
    r = con.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) "
                    "FROM kline_unadj").fetchone()
    print(f"  kline_unadj: {r[0]:,} 行 / {r[1]:,} 只 / {r[2]} ~ {r[3]}")
    r2 = con.execute("SELECT COUNT(*), COUNT(DISTINCT code) FROM adj_event").fetchone()
    print(f"  adj_event  : {r2[0]:,} 行 / {r2[1]:,} 只")
    print("  年度行数:", dict(sorted(Counter(
        [x[0][:4] for x in con.execute("SELECT date FROM kline_unadj")]).items())))
    # 主库缺失的 (code,date) —— 这是 hithink 能补的
    n_missing = con.execute("""
        SELECT COUNT(*) FROM kline_unadj u
        WHERE NOT EXISTS (SELECT 1 FROM kline_daily k WHERE k.code=u.code AND k.date=u.date)
    """).fetchone()[0]
    print(f"  主库 kline_daily 中缺失的 (code,date): {n_missing:,}")
    # 主库有、hithink 无（2016-10-31 之前属正常）
    n_old = con.execute("""
        SELECT COUNT(*) FROM kline_daily k
        WHERE k.date < '20161031'
    """).fetchone()[0]
    print(f"  主库 2016-10-31 之前的行（hithink 不含，属正常）: {n_old:,}")
    return {"unadj": r, "adj_event": r2, "missing_in_master": n_missing}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="all", help="all / daily-k / adj_event")
    a = ap.parse_args()
    con = sqlite3.connect(KLINE, timeout=1800)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    for d in DDL:
        con.execute(d)
    con.commit()
    t0 = time.time()
    if a.kind in ("all", "daily-k"):
        r = import_daily_k(con)
        print(f"  kline_unadj 写入完成: {r}")
    if a.kind in ("all", "adj_event"):
        r = import_adj_event(con)
        print(f"  adj_event 写入完成: {r}")
    print(f"\n总耗时 {time.time()-t0:.0f}s")
    cov = coverage(con)
    con.execute("ANALYZE")
    con.commit()
    con.close()
    print("\n完成。下一步: C:\\Python314\\python.exe scripts\\hithink_reconcile.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
