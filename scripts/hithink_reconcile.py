# -*- coding: utf-8 -*-
"""对账：用「hithink 未复权价 + 复权事件」重算前复权，与主库现有 qfq 比对。

数学：
  除权除息价 = (前收盘 - 每股现金分红 + 配股比例×配股价) / (1 + 送股比例 + 配股比例)
  事件比率   r_E = 除权除息价 / 前收盘
  前复权因子 F(t) = ∏_{E: ex_date > t} r_E          （基准 = 最新）
  对账：用 t0（重叠首日）的 qfq/unadj 标定 F(t0)，
        之后 F(t) = F(t0) / ∏_{E: t0 < ex_date <= t} r_E
        qfq_pred(t) = unadj(t) × F(t)

若 qfq_pred ≈ qfq_actual，说明「原始价 + 事件」与厂商 qfq 自洽，
以后可以完全用这两层事实自己复权（不再依赖单一厂商的 qfq 结果）。

用法: C:\\Python314\\python.exe scripts\\hithink_reconcile.py [--limit 200]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")


def ro(p=KLINE):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def year_table(con, y):
    t = f"kline_{y}"
    try:
        con.execute(f"SELECT 1 FROM {t} LIMIT 1")
        return t
    except sqlite3.OperationalError:
        return None


def load_series(con, code):
    """返回 (unadj{date:close}, qfq{date:close})，仅 2016-10-31 之后。"""
    un = dict(con.execute(
        "SELECT date, close FROM kline_unadj WHERE code=? AND close>0 ORDER BY date", (code,)))
    qf = {}
    for y in range(2016, 2027):
        t = year_table(con, y)
        if not t:
            continue
        for d, c in con.execute(
                f"SELECT date, close FROM {t} WHERE code=? AND close>0", (code,)):
            if d >= "20161031":
                qf[d] = c
    return un, qf


def load_events(con, code):
    return con.execute(
        "SELECT ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price "
        "FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()


def event_ratio(prev_close, d, b, allot_ratio, allot_price):
    if prev_close <= 0:
        return None
    adj = prev_close - d + allot_ratio * allot_price
    den = 1.0 + b + allot_ratio
    if den <= 0:
        return None
    r = adj / (prev_close * den)
    return r if 0.01 < r < 20 else None


def reconcile_code(con, code):
    un, qf = load_series(con, code)
    if not un or not qf:
        return None
    common = sorted(set(un) & set(qf))
    if len(common) < 200:
        return None
    t0, tlast = common[0], common[-1]
    f0 = qf[t0] / un[t0]
    if not (0.0001 < f0 < 10000):
        return None
    dates = sorted(un)
    idx = {d: i for i, d in enumerate(dates)}
    events = load_events(con, code)
    # 只处理 t0 之后的事件（之前的已含在 f0 里）
    ratios = []
    for ex, dv, bn, ar, ap in events:
        if ex <= t0 or ex > tlast:
            continue
        # 前收盘 = ex_date 之前最近一个有 unadj 的交易日
        prev = None
        for d in reversed(dates):
            if d < ex:
                prev = un[d]
                break
        if prev is None:
            continue
        r = event_ratio(prev, dv or 0, bn or 0, ar or 0, ap or 0)
        if r is not None:
            ratios.append((ex, r))
    ratios.sort()

    # 逐日推算
    errs = []
    prod = 1.0
    ri = 0
    for d in common:
        while ri < len(ratios) and ratios[ri][0] <= d:
            prod *= ratios[ri][1]
            ri += 1
        pred = un[d] * f0 / prod
        act = qf[d]
        if act:
            errs.append(abs(pred / act - 1))
    if not errs:
        return None
    errs.sort()
    return {"code": code, "n": len(errs), "events": len(ratios),
            "median_rel": errs[len(errs) // 2], "p95_rel": errs[int(len(errs) * 0.95)],
            "max_rel": errs[-1], "f0": f0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300)
    a = ap.parse_args()
    con = sqlite3.connect(ro(), uri=True, timeout=60)
    con.execute("PRAGMA query_only=1")
    codes = [r[0] for r in con.execute(
        "SELECT code, COUNT(*) n FROM kline_unadj GROUP BY code ORDER BY n DESC LIMIT ?",
        (a.limit,))]
    print(f"对账样本 {len(codes)} 只（unadj 行数最多的前 {a.limit}）")
    res = []
    for c in codes:
        try:
            r = reconcile_code(con, c)
        except Exception as e:  # noqa: BLE001
            print(f"  {c}: ERR {type(e).__name__}: {str(e)[:80]}")
            continue
        if r:
            res.append(r)
    con.close()
    if not res:
        print("无有效样本")
        return 1
    med = sorted(r["median_rel"] for r in res)
    p95 = sorted(r["p95_rel"] for r in res)
    mx = sorted(r["max_rel"] for r in res)
    print(f"\n有效对账 {len(res)} 只")
    print(f"  中位相对误差  中位={med[len(med)//2]*100:.4f}%  最大={max(med)*100:.4f}%")
    print(f"  p95 相对误差  中位={p95[len(p95)//2]*100:.4f}%  最大={max(p95)*100:.4f}%")
    print(f"  单只最大误差  中位={mx[len(mx)//2]*100:.4f}%  全局最大={max(mx)*100:.4f}%")
    worst = sorted(res, key=lambda x: -x["p95_rel"])[:5]
    print("\n  最差 5 只（按 p95）:")
    for w in worst:
        print(f"    {w['code']}: n={w['n']} events={w['events']} "
              f"median={w['median_rel']*100:.3f}% p95={w['p95_rel']*100:.3f}% max={w['max_rel']*100:.3f}%")
    ok = sum(1 for r in res if r["p95_rel"] < 0.002)
    print(f"\n  p95 < 0.2% 的占比: {ok}/{len(res)} = {ok/len(res)*100:.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
