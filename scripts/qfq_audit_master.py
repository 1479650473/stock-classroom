# -*- coding: utf-8 -*-
"""主库 qfq 质量审计：用「未复权价 + 事件(仲裁后)」重算，找出主库 qfq 明显错误的行。

背景（2026-10-30）：
  * 全市场对账显示中位误差 0.0000%（63% 的票 p95<0.002%），说明复算口径正确；
  * 但存在**个别股票的主库 qfq 严重错误**，例如 605117 德业股份（2021-04-20 上市）：
        2021-04-20 主库 qfq=5.97 → 04-21 变成 0.37 → 04-22 1.13 → 04-23 1.95 … 在 0.1~2 之间乱跳，
        而未复权价是正常的 51.87 / 57.06 / 62.77。
    即**主库前复权在上市初期算错了**（典型：除权因子锚点用了上市前的空值）。
  * 这类脏行会直接污染回测（收益率出现 ±90% 的假跳变）。

判定（保守，只挑"明显不可能"的）：
  A. 主库 qfq <= 0                        → 必错
  B. |主库/复算 − 1| > 5%                  → 高度可疑
  C. 主库单日 |涨跌幅| > 25% 而同日未复权 |涨跌幅| < 10%（假跳变）
输出 output/db_maintenance/qfq_audit.json + 控制台汇总（按错误行数排序的 code 清单）。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_audit_master.py
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_audit_master.py --top 40
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
OUT = os.path.join(ROOT, "output", "db_maintenance")


def ro(p=KLINE):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def rhu(x):
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def load_events(con, code):
    ev = con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                     "allotment_price FROM adj_event_best WHERE code=? ORDER BY ex_date",
                     (code,)).fetchall()
    if ev:
        return ev
    return con.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                       "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)).fetchall()


def qfq_factors(rows, ev):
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
        out[d] = prod
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--tol", type=float, default=0.05)
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    con = sqlite3.connect(ro(), uri=True, timeout=180)
    con.execute("PRAGMA query_only=1")
    codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM kline_unadj ORDER BY code")]
    print(f"审计 {len(codes)} 只")

    # 主库 qfq 一次性载入（按年表）
    master = {}
    for y in range(2016, 2027):
        try:
            for code, d, c, o in con.execute(f"SELECT code,date,close,open FROM kline_{y}"):
                if d >= "20161031":
                    master.setdefault(code, {})[d] = (c, o)
        except sqlite3.OperationalError:
            pass
    print(f"  主库载入 {len(master):,} 只 / {sum(len(v) for v in master.values()):,} 行")

    summary = []
    total_bad = 0
    for i, code in enumerate(codes, 1):
        rows = con.execute("SELECT date,open,high,low,close FROM kline_unadj "
                           "WHERE code=? AND close>0 ORDER BY date", (code,)).fetchall()
        mq = master.get(code)
        if len(rows) < 20 or not mq:
            continue
        F = qfq_factors(rows, load_events(con, code))
        bad_rel, bad_nonpos, fake_jump = [], [], []
        prev_m = prev_r = None
        for d, o, h, l, c in rows:
            m = mq.get(d)
            if not m:
                continue
            mc = m[0]
            pred = rhu(c * F[d])
            if mc is None or mc <= 0:
                bad_nonpos.append(d)
            elif pred > 0 and abs(mc / pred - 1) > a.tol:
                bad_rel.append((d, c, pred, mc))
            if prev_m and prev_m[1] and mc and c and prev_r and prev_r[1]:
                mret = mc / prev_m[1] - 1
                rret = c / prev_r[1] - 1
                if abs(mret) > 0.25 and abs(rret) < 0.10:
                    fake_jump.append((d, round(mret * 100, 2), round(rret * 100, 2)))
            prev_m, prev_r = (d, mc), (d, c)
        nb = len(bad_rel) + len(bad_nonpos) + len(fake_jump)
        if nb:
            total_bad += nb
            summary.append({"code": code, "rows": len(rows), "bad": nb,
                            "nonpos": len(bad_nonpos), "rel": len(bad_rel),
                            "fake_jump": len(fake_jump),
                            "samples": [(x[0], x[1], x[2], x[3]) for x in bad_rel[:3]] + \
                                       [("nonpos", d) for d in bad_nonpos[:2]] + \
                                       [("jump", x[0], x[1], x[2]) for x in fake_jump[:2]]})
        if i % 1000 == 0:
            print(f"  {i}/{len(codes)} … 已发现 {len(summary)} 只有问题", flush=True)

    summary.sort(key=lambda x: -x["bad"])
    print(f"\n=== 审计结果 ===")
    print(f"  有问题的股票: {len(summary)} / {len(codes)} = {len(summary)/len(codes)*100:.1f}%")
    print(f"  问题行合计: {total_bad:,}")
    print(f"  其中 非正数 {sum(x['nonpos'] for x in summary):,} | 相对差>{a.tol*100:.0f}% {sum(x['rel'] for x in summary):,} | 假跳变 {sum(x['fake_jump'] for x in summary):,}")
    print(f"\n  最严重 {a.top} 只:")
    for x in summary[:a.top]:
        print(f"    {x['code']}: 坏行 {x['bad']:>5}/{x['rows']:<5} 非正={x['nonpos']:<3} "
              f"相对差={x['rel']:<5} 假跳变={x['fake_jump']:<4} 样例={x['samples'][:2]}")
    p = os.path.join(OUT, "qfq_audit.json")
    json.dump({"generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
               "codes_scanned": len(codes), "codes_bad": len(summary), "bad_rows": total_bad,
               "detail": summary}, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  明细 → {p}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
