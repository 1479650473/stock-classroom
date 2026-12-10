# -*- coding: utf-8 -*-
"""按年对比「主库隐含因子」与「我们复算因子」，定位从哪一年开始分叉。

用法: .\\.update-venv\\Scripts\\python.exe scripts\\diag_factor_year.py 600219 [tdx|hithink]
"""
import os
import sqlite3
import sys

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=60)

code = sys.argv[1] if len(sys.argv) > 1 else "600219"
tbl = sys.argv[2] if len(sys.argv) > 2 else "adj_event_best"
rows = con.execute("SELECT date, close FROM kline_unadj WHERE code=? AND close>0 ORDER BY date",
                   (code,)).fetchall()
raw = dict(rows)
dates = [r[0] for r in rows]
last = dates[-1]
ev = con.execute(f"SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                 f"allotment_price FROM {tbl} WHERE code=? ORDER BY ex_date", (code,)).fetchall()
if not ev:
    ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()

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
    c = (dv or 0) - (ar or 0) * (apx or 0)
    r = (prev - c) / (prev * m)
    if 0.01 < r < 20:
        ratios.append((ex, r, dv, bn, ar, apx, prev))
ratios.sort()

mq = {}
for y in range(2016, 2027):
    try:
        for d, c in con.execute(f"SELECT date, close FROM kline_{y} WHERE code=? AND close>0", (code,)):
            if d >= "20161031":
                mq[d] = c
    except sqlite3.OperationalError:
        pass


def factor_at(d):
    prod = 1.0
    for ex, r, *_ in ratios:
        if ex > d:
            prod *= r
    return prod


pts = []
for y in range(2016, 2027):
    ds = [d for d in dates if d.startswith(str(y))]
    if ds:
        pts.append(ds[0])
        pts.append(ds[-1])
print(f"{code}  事件 {len(ratios)}（{tbl}）  区间 {dates[0]}~{last}")
print(f"{'日期':<10} {'原始':>9} {'主库qfq':>9} {'复算':>9} {'主库因子':>10} {'我们因子':>10} {'差异':>9}")
prev_diff = None
for d in pts:
    if d not in mq or raw[d] <= 0:
        continue
    F = factor_at(d)
    pred = raw[d] * F
    fm = mq[d] / raw[d]
    diff = fm / F if F else 0
    mark = ""
    if prev_diff is not None and abs(diff / prev_diff - 1) > 0.005:
        mark = f"  ← 分叉 {prev_diff:.6f}→{diff:.6f}"
    print(f"{d:<10} {raw[d]:>9.2f} {mq[d]:>9.2f} {pred:>9.2f} {fm:>10.6f} {F:>10.6f} {diff:>9.6f}{mark}")
    prev_diff = diff

print("\n事件明细（含单事件比率）:")
for ex, r, dv, bn, ar, apx, prev in ratios:
    print(f"  {ex}  div={dv:<8} bonus={bn:<6} ar={ar:<6} px={apx:<7} prev={prev:<8} r={r:.6f}")
con.close()
