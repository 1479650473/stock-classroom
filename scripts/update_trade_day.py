# -*- coding: utf-8 -*-
"""每日更新 `trade_day`（交易日历 + 完整日判定）。

## 为什么需要
`trade_day` 以前只在**周五** `derive_weekly.bat`（`derive_suspend_history.py --apply`）里全量重建，
于是周一到周四数据页把"最新交易日"显示成上周五 → 当天/前一天的数据被标成「未来」，
`core_stale`、`数据新鲜 x/y` 的口径跟着错。
2026-11-05 实测：`trade_day` 停在 20261030，数据页因此把 11-04/11-05 的行情标成"未来"。

## 两种模式
- `--mode tail`（默认，目标 <2s）：只更新最近 60 个自然日
  * 从**年度分表**直接统计（`kline_2026` 上 0.14s；走 `kline_daily` 视图要 7.2s）
  * 保留历史行的 idx，新增日期顺延；`is_good` 用尾部邻域中位数判定（与全量逻辑一致：≥90% 算完整日）
- `--mode full`（约 5 分钟）：复用 `derive_suspend_history.build_trade_day()` 全量重建（逻辑完全一致）
  * 周五 `derive_weekly.bat` 里仍会跑全量，所以 tail 只负责日常增补

用法：
  .\\.update-venv\\Scripts\\python.exe scripts\\update_trade_day.py            # tail
  .\\.update-venv\\Scripts\\python.exe scripts\\update_trade_day.py --mode full
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

GOOD_RATIO = 0.90
TAIL_DAYS = 60

DDL = """CREATE TABLE IF NOT EXISTS trade_day (
    date TEXT PRIMARY KEY, idx INTEGER, n_stocks INTEGER, is_good INTEGER)"""


def _uri(p, mode="ro"):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode={mode}"


def tail_update(con, days: int = TAIL_DAYS) -> dict:
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    print(f"  tail 窗口: 最近 {days} 天（>= {cutoff}）")
    existing = dict(con.execute("SELECT date, idx FROM trade_day"))
    max_idx = con.execute("SELECT MAX(idx) FROM trade_day").fetchone()[0] or 0

    counts: dict[str, int] = {}
    years = sorted({cutoff[:4], datetime.now().strftime("%Y")})
    for y in years:
        t = f"kline_{y}"
        try:
            for d, n in con.execute(
                    f"SELECT date, COUNT(DISTINCT code) FROM {t} WHERE date>=? GROUP BY date", (cutoff,)):
                counts[str(d)] = int(n)
        except sqlite3.Error:
            continue
    if not counts:
        return {"updated": 0, "days": 0}

    nums = [counts[d] for d in sorted(counts)]
    med = statistics.median(nums)
    rows, added = [], 0
    for d in sorted(counts):
        idx = existing.get(d)
        if idx is None:
            max_idx += 1
            idx = max_idx
            added += 1
        rows.append((d, idx, counts[d], 1 if counts[d] >= GOOD_RATIO * med else 0))
    con.executemany("INSERT OR REPLACE INTO trade_day (date, idx, n_stocks, is_good) VALUES (?,?,?,?)", rows)
    con.commit()
    latest = con.execute("SELECT MAX(date) FROM trade_day").fetchone()[0]
    print(f"  更新 {len(rows)} 天（新增 {added}）| 中位数覆盖 {med:.0f} | trade_day 最新 {latest}")
    return {"updated": len(rows), "days": len(rows), "added": added, "latest": latest}


def full_update(con) -> dict:
    from derive_suspend_history import build_trade_day  # noqa: PLC0415
    print("  全量重建（复用 derive_suspend_history.build_trade_day）…")
    st = build_trade_day(con)
    latest = con.execute("SELECT MAX(date) FROM trade_day").fetchone()[0]
    print(f"  trade_day 最新 {latest} | {st}")
    return {**st, "latest": latest}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("tail", "full"), default="tail")
    ap.add_argument("--days", type=int, default=TAIL_DAYS)
    a = ap.parse_args()
    t0 = time.time()
    con = sqlite3.connect(_uri(KLINE, "rw"), uri=True, timeout=1800)
    con.execute(DDL)
    con.commit()
    con.execute("PRAGMA cache_size=-200000")
    print(f"=== trade_day 更新 mode={a.mode} ===")
    res = tail_update(con, a.days) if a.mode == "tail" else full_update(con)
    con.close()
    print(f"  耗时 {time.time()-t0:.1f}s")
    return 0 if res.get("latest") else 1


if __name__ == "__main__":
    raise SystemExit(main())
