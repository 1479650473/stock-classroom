# -*- coding: utf-8 -*-
"""检查单只票在不同事件源下的 qfq 拟合，并说明仲裁是否选对。"""
import os
import sqlite3

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=60)


def rhu(x):
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def ev_of(tbl, code):
    return con.execute(f"SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                       f"allotment_price FROM {tbl} WHERE code=? ORDER BY ex_date", (code,)).fetchall()


def qfq(rows, ev):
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
        c = (dv or 0) - (ar or 0) * (apx or 0)
        r = (prev - c) / (prev * m)
        if 0.01 < r < 20:
            ratios.append((ex, r))
    ratios.sort()
    prod, ri, out = 1.0, len(ratios) - 1, {}
    for d in reversed(dates):
        while ri >= 0 and ratios[ri][0] > d:
            prod *= ratios[ri][1]
            ri -= 1
        out[d] = rhu(raw[d] * prod)
    return out


for code in ("600734", "605117", "603565", "600733"):
    rows = con.execute("SELECT date,open,high,low,close FROM kline_unadj WHERE code=? AND close>0 "
                       "ORDER BY date", (code,)).fetchall()
    mq = {}
    for y in range(2016, 2027):
        try:
            for d, c in con.execute(f"SELECT date,close FROM kline_{y} WHERE code=? AND close>0", (code,)):
                if d >= "20161031":
                    mq[d] = c
        except sqlite3.OperationalError:
            pass
    print(f"\n{'='*70}\n{code}: unadj {len(rows)} 行, 主库 {len(mq)} 日")
    for name, tbl in (("hithink", "adj_event"), ("tdx", "adj_event_tdx"), ("best", "adj_event_best")):
        ev = ev_of(tbl, code)
        if not ev:
            print(f"  {name}: 无事件")
            continue
        q = qfq(rows, ev)
        rel = sorted(abs(q[d] / mq[d] - 1) for d in q if d in mq and mq[d] > 0 and q[d] > 0)
        if not rel:
            print(f"  {name}: 无可比日期")
            continue
        print(f"  {name:<8} 事件 {len(ev):>2}  median {rel[len(rel)//2]*100:>7.3f}%  "
              f"p95 {rel[int(len(rel)*.95)]*100:>8.3f}%  max {rel[-1]*100:>9.3f}%")
    # 事件差异
    h = {e[0]: e[1:] for e in ev_of("adj_event", code)}
    t = {e[0]: e[1:] for e in ev_of("adj_event_tdx", code)}
    print(f"  只在 hithink: {sorted(set(h)-set(t))}")
    print(f"  只在 tdx    : {sorted(set(t)-set(h))}")
    for k in sorted(set(h) & set(t)):
        if abs((h[k][0] or 0) - (t[k][0] or 0)) > 1e-6 or abs((h[k][1] or 0) - (t[k][1] or 0)) > 1e-6:
            print(f"  值不同 {k}: hithink={h[k]} tdx={t[k]}")
con.close()
