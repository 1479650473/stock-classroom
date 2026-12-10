# -*- coding: utf-8 -*-
"""细查单只：为什么复算因子与主库因子差一个常数比例。

对每个事件，打印：ex_date、事件参数、未复权前一日收盘、单事件比率 r、累计 F。
再按主库 qfq 反推"隐含比率"，与我们的 r 对比，定位是哪个事件口径不同。
"""
import os
import sqlite3
import sys

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=60)

code = sys.argv[1] if len(sys.argv) > 1 else "600219"
rows = con.execute("SELECT date, close FROM kline_unadj WHERE code=? AND close>0 ORDER BY date",
                   (code,)).fetchall()
raw = dict(rows)
dates = [r[0] for r in rows]
print(f"{code}: unadj {len(rows)} 行 {dates[0]}~{dates[-1]}")

mq = {}
for y in range(2016, 2027):
    try:
        for d, c in con.execute(f"SELECT date, close FROM kline_{y} WHERE code=? AND close>0", (code,)):
            if d >= "20161031":
                mq[d] = c
    except sqlite3.OperationalError:
        pass

for src, tbl in (("hithink", "adj_event"), ("tdx", "adj_event_tdx"), ("best", "adj_event_best")):
    ev = con.execute(f"SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     f"allotment_price FROM {tbl} WHERE code=? ORDER BY ex_date", (code,)).fetchall()
    print(f"\n--- {src}: {len(ev)} 条事件")
    if not ev:
        continue
    for e in ev:
        ex = e[0]
        if ex < "20160101":
            continue
        prev = None
        for d in reversed(dates):
            if d < ex:
                prev = raw[d]
                break
        m = 1.0 + (e[2] or 0) + (e[3] or 0)
        c = (e[1] or 0) - (e[3] or 0) * (e[4] or 0)
        r = (prev - c) / (prev * m) if prev else None
        rs = f"{r:.6f}" if r is not None else "N/A(无前收盘)"
        ps = f"{prev:<8}" if prev is not None else "None    "
        print(f"    {ex} div={e[1]:<9} bonus={e[2]:<8} ar={e[3]} px={e[4]:<6} "
              f"prev={ps} m={m:.6f} c={c:.4f} r={rs}")

# 用主库反推隐含累计因子（首日）
if mq:
    first = min(mq)
    if first in raw and raw[first] > 0:
        print(f"\n主库隐含因子 @{first}: {mq[first]/raw[first]:.6f}")
        # 逐日比较
        gaps = []
        for d in sorted(mq):
            if d in raw and raw[d] > 0:
                gaps.append((d, mq[d] / raw[d]))
        print(f"  主库因子范围: {min(g[1] for g in gaps):.6f} ~ {max(g[1] for g in gaps):.6f}")
        # 因子变化点（主库隐含的除权日）
        chg = []
        for i in range(1, len(gaps)):
            if abs(gaps[i][1] / gaps[i - 1][1] - 1) > 1e-5:
                chg.append((gaps[i][0], gaps[i - 1][1], gaps[i][1], gaps[i][1] / gaps[i - 1][1]))
        print(f"  主库隐含因子变化 {len(chg)} 处:")
        for c0, f0, f1, r in chg[-12:]:
            print(f"    {c0}: {f0:.6f} → {f1:.6f}  (r={r:.6f})")
con.close()
