# -*- coding: utf-8 -*-
"""repair_day.py — 补齐某交易日缺失的股票日K / ETF日K（用于 update_daily 中途被杀后的恢复）。

背景（2026-11-07 实测）：
- update_daily 17:00 起跑时，部分行情源当天日线尚未发布（K线步骤 17:24、ETF 步骤 17:49），
  导致当日尾盘步骤只拿到 T-1；若再叠加任务被 0xC000013A 终止，就会整日缺失。
- `fill_missing_day.py` 复用管线三源回退，遇到坏代码（裸指数码等）会触发源熔断、拖很久；
  本脚本用「单源优先 + 逐代码超时 + 立即落库」快速补齐。

用法：
  python scripts/repair_day.py --date 20261106 --scope all
  python scripts/repair_day.py --date 20261106 --scope stocks --workers 8 --budget 900
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
LOGDIR = os.path.join(ROOT, "data", "logs")

# 明确不是股票的裸码指数（避免触发源熔断）；000001/000016/000688 等既是股票又是指数孪生，
# 这里只排除「纯指数」代码，其余交给指数守卫。
PURE_INDEX = {"000300", "000905", "000852", "399001", "399006", "399300", "399905",
              "399852", "899050", "000016"}


def log(msg: str):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    os.makedirs(LOGDIR, exist_ok=True)
    with open(os.path.join(LOGDIR, "repair_day.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _ro_conn():
    p = os.path.abspath(KLINE).replace("\\", "/")
    return sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=120)


def _rw_conn():
    return sqlite3.connect(KLINE, timeout=600)


def missing_codes(date: str, table: str) -> set[str]:
    conn = _ro_conn()
    y = date[:4]
    today = {r[0] for r in conn.execute(f"SELECT DISTINCT code FROM {table} WHERE date=?", (date,))}
    prev = conn.execute("SELECT MAX(date) FROM trade_day WHERE date<?", (date,)).fetchone()[0]
    before = {r[0] for r in conn.execute(f"SELECT DISTINCT code FROM {table} WHERE date=?", (prev,))}
    conn.close()
    miss = before - today
    log(f"{table}: {date} 有 {len(today)} 只 | 上一交易日({prev}) {len(before)} 只 | 缺 {len(miss)} 只")
    return miss


def repair_stocks(date: str, workers: int, budget: int) -> dict:
    from akshare_source import ak_fetch_kline
    from data_manager import _bulk_insert_kline  # noqa: SLF001
    miss = {c for c in missing_codes(date, f"kline_{date[:4]}") if c not in PURE_INDEX}
    log(f"股票待补 {len(miss)} 只（已剔除纯指数码）")
    t0 = time.time()
    updated = rows_n = 0
    failed: list[str] = []
    batch = []
    done = 0

    def _fetch(code):
        rows = ak_fetch_kline(code, days=10)
        return rows, code

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_fetch, c): c for c in sorted(miss)}
        for f in as_completed(futs):
            code = futs[f]
            done += 1
            if time.time() - t0 > budget:
                failed.extend(sorted(miss)[done - 1:])
                log(f"!! 时间预算 {budget}s 用尽，跳过剩余 {len(miss) - done} 只")
                break
            try:
                rows, _ = f.result(timeout=30)
            except Exception:  # noqa: BLE001
                rows = []
            hit = [r for r in (rows or []) if str(r[1]) == date]
            if hit:
                batch.extend(rows)
                updated += 1
            else:
                failed.append(code)
            if batch and done % 20 == 0:
                if batch:
                    conn = _rw_conn()
                    ins, _ = _bulk_insert_kline(conn, batch)
                    conn.commit()
                    conn.close()
                    rows_n += ins
                    batch = []
                log(f"  股票 [{done}/{len(miss)}] 成功 {updated} 失败 {len(failed)} +{rows_n} 行")
            if done >= len(miss):
                break
    if batch:
        conn = _rw_conn()
        ins, _ = _bulk_insert_kline(conn, batch)
        conn.commit()
        conn.close()
        rows_n += ins
    log(f"股票修复完成: 成功 {updated} / 失败 {len(failed)} / +{rows_n} 行 / {time.time()-t0:.0f}s")
    if failed:
        log(f"  失败样例: {failed[:10]}")
    _rejected = getattr(__import__("data_manager"), "LAST_IDENTITY_REJECTED", 0)
    globals()["LAST_FAILED"] = len(failed) + _rejected
    globals()["LAST_ATTEMPTED"] = len(miss)
    return {"updated": updated, "failed": len(failed), "rows": rows_n}


def repair_etf(date: str, workers: int, budget: int) -> dict:
    from data_manager import update_etf_kline
    t0 = time.time()
    rk = update_etf_kline(workers=workers, budget_secs=budget,
                          progress=lambda m, p=None: log(f"  ETF {m}"))
    log(f"ETF 修复完成: {rk} / {time.time()-t0:.0f}s")
    return rk


def verify(date: str) -> None:
    conn = _ro_conn()
    y = date[:4]
    n = conn.execute(f"SELECT COUNT(*) FROM kline_{y} WHERE date=?", (date,)).fetchone()[0]
    e = conn.execute("SELECT COUNT(*) FROM etf_daily WHERE date=?", (date,)).fetchone()[0]
    conn.close()
    log(f"校验: kline_{y}[{date}]={n} 行 | etf_daily[{date}]={e} 行")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--scope", choices=("stocks", "etf", "all"), default="all")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--budget", type=int, default=900, help="每类修复的时间预算(秒)")
    a = ap.parse_args()
    log(f"══ repair_day 开始 date={a.date} scope={a.scope} workers={a.workers} ══")    # UDC A-04: cross-process lock; a live owner => LOCKED(4)
    import atexit
    _lock_path = KLINE + ".repair_day.lock"
    try:
        _fd = os.open(_lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        _age = time.time() - os.path.getmtime(_lock_path) if os.path.exists(_lock_path) else 999
        if _age > 60:
            os.remove(_lock_path)
            _fd = os.open(_lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        else:
            print("[LOCKED] another repair_day process holds the lock", flush=True)
            return 4
    os.write(_fd, str(os.getpid()).encode())
    os.close(_fd)
    atexit.register(lambda: os.path.exists(_lock_path) and os.remove(_lock_path))

    if a.scope in ("etf", "all"):
        repair_etf(a.date, a.workers, a.budget)
    if a.scope in ("stocks", "all"):
        repair_stocks(a.date, a.workers, a.budget)
    verify(a.date)
    log("══ repair_day 结束 ══")
    _failed = globals().get("LAST_FAILED", 0)
    _attempted = globals().get("LAST_ATTEMPTED", 0)
    if _attempted and _failed >= _attempted:
        return 2
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
