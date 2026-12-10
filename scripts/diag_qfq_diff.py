# -*- coding: utf-8 -*-
"""定位主库 qfq 与「未复权+事件」复算结果出现大偏差的具体日期，判断是主库问题还是事件问题。

用法: .\\.update-venv\\Scripts\\python.exe scripts\\diag_qfq_diff.py 000564 605117
"""
import os
import sqlite3
import sys

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=60)


def rhu(x):
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def series(code):
    rows = con.execute("SELECT date,open,high,low,close FROM kline_unadj WHERE code=? AND close>0 "
                       "ORDER BY date", (code,)).fetchall()
    ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     "allotment_price FROM adj_event_best WHERE code=? ORDER BY ex_date", (code,)).fetchall()
    if not ev:
        ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                         "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()
    mq = {}
    for y in range(2016, 2027):
        try:
            for d, c, o in con.execute(f"SELECT date,close,open FROM kline_{y} WHERE code=?", (code,)):
                if d >= "20161031":
                    mq[d] = (c, o)
        except sqlite3.OperationalError:
            pass
    return rows, ev, mq


def factors(rows, ev):
    dates = [r[0] for r in rows]
    raw = {r[0]: r[4] for r in rows}
    ratios = []
    for ex, dv, bn, ar, apx in sorted(e for e in ev if e[0] <= dates[-1]):
        prev = None
        for d in reversed(dates):
            if d < ex:
                prev = raw[d]
                break
        if not prev or prev <= 0:
            continue
        m = 1.0 + (bn or 0) + (ar or 0)
        c = (dv or 0) - (ar or 0) * (apx or 0)
        r = (prev - c) / (prev * m)
        if 0.01 < r < 20:
            ratios.append((ex, r, c, m))
    ratios.sort()
    prod, ri, out = 1.0, len(ratios) - 1, {}
    for d in reversed(dates):
        while ri >= 0 and ratios[ri][0] > d:
            prod *= ratios[ri][1]
            ri -= 1
        out[d] = prod
    return dates, raw, ratios, out


for code in sys.argv[1:]:
    rows, ev, mq = series(code)
    if not rows:
        print(f"{code}: 无 unadj")
        continue
    dates, raw, ratios, F = factors(rows, ev)
    print(f"\n{'='*80}\n{code}  unadj {len(rows)} 行 {dates[0]}~{dates[-1]}  事件 {len(ev)}  主库 qfq {len(mq)} 日")
    bad = []
    for d in dates:
        if d not in mq or not mq[d][0]:
            continue
        pred = rhu(raw[d] * F[d])
        act = mq[d][0]
        if act > 0:
            rel = abs(pred / act - 1)
            if rel > 0.02:
                bad.append((d, raw[d], pred, act, rel, F[d]))
    print(f"  偏差>2% 的日期: {len(bad)} / {len(dates)}")
    for d, rw, pr, ac, rel, f in bad[:10]:
        print(f"    {d} raw={rw:<10} 复算={pr:<10} 主库={ac:<10} 相对差={rel*100:>8.2f}%  F={f:.6f}")
    print("  事件（最近 8 条）:", [(e[0], round((e[1] or 0), 3), round((e[2] or 0), 4),
                                   round((e[3] or 0), 4)) for e in ev[-8:]])
    # 主库相邻日跳变检测（排除真实涨跌停）
    jumps = []
    prev = None
    for d in dates:
        if d not in mq or not mq[d][0]:
            continue
        if prev:
            r = mq[d][0] / prev[1] - 1
            if abs(r) > 0.25:
                jumps.append((d, prev[0], prev[1], mq[d][0], r))
        prev = (d, mq[d][0])
    if jumps:
        print(f"  主库相邻日跳变 >25%: {len(jumps)} 处")
        for j in jumps[:6]:
            print(f"    {j[1]} {j[2]} → {j[0]} {j[3]}  ({j[4]*100:+.1f}%)")
con.close()
