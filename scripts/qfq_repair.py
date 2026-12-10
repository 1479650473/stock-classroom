# -*- coding: utf-8 -*-
"""修复主库 qfq 里「明显不可能」的行（保守阈值），可回滚。

判定（只挑铁错的，不碰 1~6% 的口径差异）：
    |主库qfq / 复算 − 1| > 30%   或   主库 qfq ≤ 0
修复值 = raw × F(t)（比例模型，四舍五入 2 位）；OHLC 同比例缩放；
volume/amount/turnover 不动（成交量额不复权）。

产物：output/db_maintenance/qfq_repair_<stamp>.json（回滚清单：原 OHLC）
用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_repair.py --dry-run
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_repair.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
OUT = os.path.join(ROOT, "output", "db_maintenance")


def rhu(x):
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def load_events(c, code):
    ev = c.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                   "allotment_price FROM adj_event_best WHERE code=? ORDER BY ex_date",
                   (code,)).fetchall()
    if ev:
        return ev
    return c.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()


def factors(rows, ev):
    dates = [r[0] for r in rows]
    raw = {r[0]: r[4] for r in rows}
    last = dates[-1]
    ratios = []
    for ex, dv, bn, ar, apx in sorted(e for e in ev if e[0] <= last):
        prev = None
        for d in reversed(dates):
            if d < ex:
                prev = raw[d]
                break
        if not prev or prev <= 0:
            continue
        m = 1.0 + (bn or 0) + (ar or 0)
        cc = (dv or 0) - (ar or 0) * (apx or 0)
        r = (prev - cc) / (prev * m)
        if 0.01 < r < 20:
            ratios.append((ex, r))
    ratios.sort()
    prod, ri, out = 1.0, len(ratios) - 1, {}
    for d in reversed(dates):
        while ri >= 0 and ratios[ri][0] > d:
            prod *= ratios[ri][1]
            ri -= 1
        out[d] = prod
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--threshold", type=float, default=0.30)
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    con = sqlite3.connect(KLINE, timeout=900)
    c = con.cursor()
    c.execute("PRAGMA journal_mode=WAL")
    codes = [r[0] for r in c.execute("SELECT DISTINCT code FROM kline_unadj ORDER BY code")]
    print(f"扫描 {len(codes)} 只（阈值 ±{a.threshold*100:.0f}%）")

    updated = []           # (year, code, date, new_o,new_h,new_l,new_c)
    rollback = defaultdict(list)   # code -> [[date, old_o,old_h,old_l,old_c]]
    for i, code in enumerate(codes, 1):
        rows = c.execute("SELECT date,open,high,low,close FROM kline_unadj "
                         "WHERE code=? AND close>0 ORDER BY date", (code,)).fetchall()
        if len(rows) < 20:
            continue
        F = factors(rows, load_events(c, code))
        years = defaultdict(list)
        for d, o, h, l, cl in rows:
            years[d[:4]].append(d)
        for yr, ds in years.items():
            try:
                mq = dict((d, (mo, mh, ml, mc)) for d, mo, mh, ml, mc in c.execute(
                    f"SELECT date,open,high,low,close FROM kline_{yr} WHERE code=?", (code,)))
            except sqlite3.OperationalError:
                continue
            for d, o, h, l, cl in rows:
                if d[:4] != yr or d not in mq:
                    continue
                mo, mh, ml, mc = mq[d]
                f = F[d]
                pred = rhu(cl * f)
                if not pred or pred <= 0:
                    continue
                broken = (mc is None or mc <= 0 or abs(mc / pred - 1) > a.threshold)
                if not broken:
                    continue
                updated.append((yr, code, d, rhu(o * f), rhu(h * f), rhu(l * f), pred))
                rollback[code].append([d, mo, mh, ml, mc])
        if i % 1000 == 0:
            print(f"  {i}/{len(codes)} … 命中 {len(updated):,} 行", flush=True)

    print(f"\n命中 {len(rollback)} 只 / {len(updated):,} 行")
    for code, rs in sorted(rollback.items(), key=lambda kv: -len(kv[1]))[:12]:
        print(f"  {code}: {len(rs):>5} 行  例 {rs[0][0]} 原close={rs[0][4]}")
    if not a.apply:
        print("\n[dry-run] 加 --apply 写入")
        con.close()
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    bak = os.path.join(OUT, f"qfq_repair_{stamp}.json")
    json.dump(dict(rollback), open(bak, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"  回滚清单 → {bak}")

    by_year = defaultdict(list)
    for yr, code, d, no, nh, nl, nc in updated:
        by_year[yr].append((no, nh, nl, nc, code, d))
    for yr, rows in sorted(by_year.items()):
        c.executemany(f"UPDATE kline_{yr} SET open=?,high=?,low=?,close=? WHERE code=? AND date=?", rows)
        con.commit()
        print(f"  kline_{yr}: 修复 {len(rows):,} 行")
    con.execute("ANALYZE")
    con.commit()
    con.close()
    print("完成。建议重建派生表：derive_limit_events.py（2026）+ market_daily。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
