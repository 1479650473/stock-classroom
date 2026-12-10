# -*- coding: utf-8 -*-
"""用「未复权价 + 复权事件」重算前复权，与主库 qfq 全量对账（确定正确复权口径）。

三种模型实测结论（2026-10-30，见 docs/HITHINK_SOURCE.md §9）：
  模型 A **比例**（东财/akshare 口径，也是主库的口径）：
        r_E = (P_prev − c) / (P_prev · m)；qfq(t) = raw(t) · ∏_{E>t} r_E
        → 600519 中位 0.0051% / 000858 0.0000% / 000338 0.0766% / 000651 0.48%
  模型 B **仿射**（`injoyai/tdx` 文档声称的通达信口径 A·raw+B）：
        → 中位 1.9~7%，**与主库(东财)不自洽**
结论：**主库是比例口径，必须用模型 A 复现**；跨厂商 qfq 混用会引入 1~7% 系统偏差。

其中 m = 1 + 每股送转 + 每股配股；c = 每股分红 − 每股配股 × 配股价。
两个必须遵守的细节（来自通达信文档的实证，两家口径都适用）：
  ① gbbq 常含**未来 ex-day（已公告未除权）** → 必须丢弃 ex_date > 最新交易日 的事件，
     否则整条历史被平移一个"还没发生"的分红额；
  ② 同一停牌缺口里可能落多个 ex-day → 必须**全部**依次复合，不能只施加上一个。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_verify.py --all
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_verify.py --sample 300 --model affine
"""
from __future__ import annotations

import argparse
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")


def ro(p=KLINE):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def rhu(x: float) -> float:
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def factors_ratio(rows, ev, last_day):
    """模型 A：返回 {date: 累计比例因子 F}，qfq = raw × F。"""
    dates = [r[0] for r in rows]
    raw = {r[0]: r[4] for r in rows}
    ratios = []
    for ex, dv, bn, ar, apx in sorted(e for e in ev if e[0] <= last_day):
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
    out, prod, ri = {}, 1.0, len(ratios) - 1
    for d in reversed(dates):
        while ri >= 0 and ratios[ri][0] > d:
            prod *= ratios[ri][1]
            ri -= 1
        out[d] = prod
    return out


def factors_affine(rows, ev, last_day):
    """模型 B：通达信文档的仿射写法，返回 {date: (A, B)}。"""
    dates = [r[0] for r in rows]
    evs = sorted(e for e in ev if e[0] <= last_day)
    A, B, ei, out = 1.0, 0.0, len(evs) - 1, {}
    for d in reversed(dates):
        while ei >= 0 and evs[ei][0] > d:
            _, dv, bn, ar, apx = evs[ei]
            m = 1.0 + (bn or 0) + (ar or 0)
            c = (dv or 0) - (ar or 0) * (apx or 0)
            if m > 0:
                A = A / m
                B = B - A * c
            ei -= 1
        out[d] = (A, B)
    return out


def master_qfq(con, code):
    out = {}
    for y in range(2016, 2027):
        try:
            for d, c in con.execute(
                    f"SELECT date, close FROM kline_{y} WHERE code=? AND close>0", (code,)):
                if d >= "20161031":
                    out[d] = c
        except sqlite3.OperationalError:
            pass
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=300)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--model", choices=("ratio", "affine"), default="ratio")
    ap.add_argument("--show-worst", type=int, default=8)
    a = ap.parse_args()
    con = sqlite3.connect(ro(), uri=True, timeout=180)
    con.execute("PRAGMA query_only=1")
    if a.all:
        codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM kline_unadj ORDER BY code")]
    else:
        codes = [r[0] for r in con.execute(
            "SELECT code, COUNT(*) n FROM kline_unadj GROUP BY code ORDER BY n DESC LIMIT ?",
            (a.sample,))]
    print(f"模型={a.model} | 处理 {len(codes)} 只")
    per = []
    for i, code in enumerate(codes, 1):
        rows = con.execute("SELECT date,open,high,low,close FROM kline_unadj "
                           "WHERE code=? AND close>0 ORDER BY date", (code,)).fetchall()
        if len(rows) < 100:
            continue
        ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                         "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date",
                         (code,)).fetchall()
        last_day = rows[-1][0]
        mq = master_qfq(con, code)
        if a.model == "ratio":
            fac = factors_ratio(rows, ev, last_day)
            gen = ((r[0], rhu(r[4] * fac[r[0]])) for r in rows)
        else:
            fac = factors_affine(rows, ev, last_day)
            gen = ((r[0], rhu(fac[r[0]][0] * r[4] + fac[r[0]][1])) for r in rows)
        rel = sorted(abs(q / mq[d] - 1) for d, q in gen if d in mq and mq[d] > 0 and q > 0)
        if not rel:
            continue
        per.append({"code": code, "n": len(rel),
                    "events": len([e for e in ev if e[0] <= last_day]),
                    "median": rel[len(rel) // 2], "p95": rel[int(len(rel) * 0.95)], "max": rel[-1]})
        if i % 500 == 0:
            print(f"  {i}/{len(codes)} …", flush=True)

    if not per:
        print("无有效样本")
        return 1
    med = sorted(x["median"] for x in per)
    p95 = sorted(x["p95"] for x in per)
    mx = sorted(x["max"] for x in per)
    n = len(per)
    print(f"\n=== 对账 {n} 只 / {sum(x['n'] for x in per):,} 个交易日 ===")
    print(f"  单只中位误差 : 中位 {med[n//2]*100:.4f}%  p90 {med[int(n*.9)]*100:.4f}%  最大 {max(med)*100:.4f}%")
    print(f"  单只 p95 误差: 中位 {p95[n//2]*100:.4f}%  p90 {p95[int(n*.9)]*100:.4f}%  最大 {max(p95)*100:.4f}%")
    print(f"  单只最大误差 : 中位 {mx[n//2]*100:.4f}%  全局 {max(mx)*100:.4f}%")
    for th in (0.00002, 0.0002, 0.002, 0.01):
        k = sum(1 for x in per if x["p95"] < th)
        print(f"  p95 < {th*100:>7.4f}% 占比: {k}/{n} = {k/n*100:.1f}%")
    worst = sorted(per, key=lambda x: -x["p95"])[:a.show_worst]
    print(f"\n  最差 {len(worst)} 只（p95）:")
    for w in worst:
        print(f"    {w['code']}: n={w['n']} events={w['events']} "
              f"median={w['median']*100:.4f}% p95={w['p95']*100:.4f}% max={w['max']*100:.4f}%")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
