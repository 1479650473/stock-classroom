# -*- coding: utf-8 -*-
"""验证假设：主库 qfq 对这 60 只票「少施加了最近一次除权事件」。

做法：对每只票计算三种因子：
  F_all       —— 全部事件（我们的标准复算）
  F_drop_last —— 去掉**最近一次**事件
  F_drop_2nd  —— 去掉最近两次事件
分别与主库隐含因子比，看哪种的相对偏差更接近 1。
同时打印最近一次事件的日期/内容，判断是不是"最近 N 天内刚除权"。
"""
import json
import os
import sqlite3

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=120)

bad = json.load(open(os.path.join(ROOT, "output", "db_maintenance", "qfq_audit.json"),
                     encoding="utf-8"))["detail"]
print(f"审计命中 {len(bad)} 只，逐只验证假设\n")
print(f"{'code':<8}{'最近事件':<11}{'div':>8} {'主库/我们':>10} {'去末尾1':>10} {'去末尾2':>10}  判定")
res = []
for row in bad:
    code = row["code"]
    rows = con.execute("SELECT date, close FROM kline_unadj WHERE code=? AND close>0 ORDER BY date",
                       (code,)).fetchall()
    if len(rows) < 20:
        continue
    raw = dict(rows)
    dates = [r[0] for r in rows]
    last = dates[-1]
    ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     "allotment_price FROM adj_event_best WHERE code=? ORDER BY ex_date",
                     (code,)).fetchall()
    if not ev:
        ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                         "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()
    ratios = []
    for ex, dv, bn, ar, apx in ev:
        if ex > last:
            continue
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
            ratios.append((ex, r, dv, bn, ar, apx))
    if not ratios:
        continue
    # 主库因子：取中段某日（避开锚点与首日）
    mq = {}
    for y in range(2016, 2027):
        try:
            for d, c in con.execute(f"SELECT date, close FROM kline_{y} WHERE code=? AND close>0", (code,)):
                if d >= "20161031":
                    mq[d] = c
        except sqlite3.OperationalError:
            pass
    common = [d for d in dates if d in mq and raw[d] > 0]
    if not common:
        continue
    probe = common[len(common) // 3]
    fm = mq[probe] / raw[probe]

    def F(skip_last):
        prod = 1.0
        for i, (ex, r, *_) in enumerate(ratios):
            if ex > probe and i < len(ratios) - skip_last:
                prod *= r
        return prod

    f0, f1, f2 = F(0), F(1), F(2)

    def rel(x):
        return (fm / x) if x else 0
    r0, r1, r2 = rel(f0), rel(f1), rel(f2)
    pick = min((abs(r0 - 1), "全部"), (abs(r1 - 1), "去末尾1"), (abs(r2 - 1), "去末尾2"))[1]
    ex, r, dv, bn, ar, apx = ratios[-1]
    print(f"{code:<8}{ex:<11}{dv:>8.3f} {r0:>10.6f} {r1:>10.6f} {r2:>10.6f}  {pick}")
    res.append({"code": code, "probe": probe, "r0": round(r0, 6), "r1": round(r1, 6),
                "r2": round(r2, 6), "pick": pick, "last_event": ex,
                "last_div": float(dv or 0)})
    con.close() if False else None

from collections import Counter
c = Counter(x["pick"] for x in res)
print(f"\n判定汇总: {dict(c)}")
print(f"\n{'-'*100}")
print("若大量为『去末尾1/去末尾2』→ 主库 qfq 少施加了最近事件（可能是数据未刷新或抓取时机早于除权日）")
con.close()
