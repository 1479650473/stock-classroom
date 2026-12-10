# -*- coding: utf-8 -*-
"""全市场拉取通达信 xdxr（gbbq 除权除息）→ 入库 adj_event_tdx（作为第三方复权事件源）。

为什么需要：主库 qfq 是东财口径，我们已能用「hithink 未复权价 + hithink 事件」复现到
中位 0.0000%；但 ~4.4% 的票 p95>1%。抽查最差 8 只发现 **事件本身不一致**：
  000564  hithink 缺 20170717 / 20180713 / 20211231 三个除权日
  600734  hithink 多 20220215
即「qfq 对不上」的根因是**事件表不全/不准**，而不是模型错。通达信 xdxr 是独立第三方，
把它拉下来做仲裁源：谁的事件能让复权结果更贴近主库 qfq，就用谁。

字段换算：TDX fenhong/songzhuangu/peigu 单位是「每 10 股」→ 除以 10 变成每股，
与 hithink adj_event 的 dividend_per_share / per_share_bonus / allotment_ratio 对齐。

用法:
  .\.tdx-venv\Scripts\python.exe scripts\tdx_pull_events.py --workers 4
  .\.tdx-venv\Scripts\python.exe scripts\tdx_pull_events.py --limit 50   # 试跑
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
SERVERS = [("124.71.187.122", 7709), ("180.153.18.170", 7709),
           ("115.238.56.198", 7709), ("122.51.120.217", 7709)]
DDL = """CREATE TABLE IF NOT EXISTS adj_event_tdx (
    code TEXT, ex_date TEXT, dividend_per_share REAL, per_share_bonus REAL,
    allotment_ratio REAL, allotment_price REAL, source TEXT DEFAULT 'tdx',
    PRIMARY KEY (code, ex_date))"""


def market_of(code: str) -> int:
    if code[0] in "69":
        return 1
    if code[:2] in ("43", "83", "87", "92"):
        return 2
    return 0


def connect():
    from tdxpy.hq import TdxHq_API
    for host, port in SERVERS:
        api = TdxHq_API(heartbeat=False)
        try:
            if api.connect(host, port, time_out=6) and api.get_finance_info(1, "600519"):
                return api
            api.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    _env = os.environ.get("TDX_SERVER", "")
    a = ap.parse_args()
    if _env and ":" in _env:
        h, p = _env.split(":")
        SERVERS.insert(0, (h, int(p)))

    con = sqlite3.connect(KLINE, timeout=900, check_same_thread=False)
    con.execute(DDL)
    con.execute("CREATE INDEX IF NOT EXISTS idx_adj_tdx_code ON adj_event_tdx(code)")
    con.commit()
    codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM kline_unadj ORDER BY code")]
    if a.limit:
        codes = codes[:a.limit]
    print(f"待拉取 {len(codes):,} 只", flush=True)
    lock = threading.Lock()
    stat = {"ok": 0, "empty": 0, "err": 0, "rows": 0}
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        fut = {pool.submit(fetch_all, codes[i::max(1, a.workers)]): i for i in range(max(1, a.workers))}
        for f in as_completed(fut):
            try:
                ok, empty, err, rows = f.result()
                stat["ok"] += ok
                stat["empty"] += empty
                stat["err"] += err
                stat["rows"] += rows
            except Exception as e:  # noqa: BLE001
                print(f"  worker ERR {type(e).__name__}: {str(e)[:120]}")
    print(f"DONE {stat}  {time.time()-t0:.0f}s", flush=True)
    print(f"  adj_event_tdx: {con.execute('SELECT COUNT(*) FROM adj_event_tdx').fetchone()[0]:,} 行 / "
          f"{con.execute('SELECT COUNT(DISTINCT code) FROM adj_event_tdx').fetchone()[0]:,} 只")
    con.close()
    return 0


def fetch_all(codes):
    api = connect()
    if api is None:
        return (0, 0, len(codes), 0)
    ok = empty = err = rows = 0
    buf = []
    for i, code in enumerate(codes):
        try:
            raw = api.get_xdxr_info(market_of(code), code) or []
        except Exception:  # noqa: BLE001
            err += 1
            try:
                api.disconnect()
            except Exception:  # noqa: BLE001
                pass
            api = connect() or api
            continue
        recs = []
        for r in raw:
            if r.get("category") != 1:
                continue
            y, m, d = r.get("year"), r.get("month"), r.get("day")
            if not (y and m and d):
                continue
            recs.append((code, f"{int(y):04d}{int(m):02d}{int(d):02d}",
                         (r.get("fenhong") or 0) / 10.0,
                         (r.get("songzhuangu") or 0) / 10.0,
                         (r.get("peigu") or 0) / 10.0,
                         r.get("peigujia") or 0.0))
        if recs:
            ok += 1
            rows += len(recs)
            buf.extend(recs)
        else:
            empty += 1
        if i % 500 == 499:
            print(f"  [{threading.current_thread().name}] {i+1}/{len(codes)} ok={ok} empty={empty} err={err}", flush=True)
    try:
        api.disconnect()
    except Exception:  # noqa: BLE001
        pass
    # 写库用独立连接，避免跨线程复用
    c2 = sqlite3.connect(KLINE, timeout=900)
    c2.execute(DDL)
    c2.executemany("INSERT OR REPLACE INTO adj_event_tdx "
                   "(code,ex_date,dividend_per_share,per_share_bonus,allotment_ratio,allotment_price) "
                   "VALUES (?,?,?,?,?,?)", buf if buf else [])
    c2.commit()
    c2.close()
    return (ok, empty, err, rows)


if __name__ == "__main__":
    raise SystemExit(main())
