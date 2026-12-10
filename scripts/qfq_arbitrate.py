# -*- coding: utf-8 -*-
"""复权事件仲裁：hithink(同花顺) vs tdx(通达信) 两套除权除息事件，谁更能复现主库 qfq 用谁。

方法（对每只票）：
  1. 用 hithink 事件按比例模型算 qfq → 与主库 qfq 比，得 err_h
  2. 用 tdx 事件算 qfq → err_t
  3. 事件并集（两边都有的取 hithink，tdx 独有补上）→ err_u
  4. 交集（只保留两边一致认同的日期）→ err_i
  取 p95 最小的那套作为该票的**仲裁结果**，写入 adj_event_best 并记录来源。

产出：
  adj_event_best(code, ex_date, dividend_per_share, per_share_bonus, allotment_ratio,
                 allotment_price, src)   src ∈ {hithink, tdx, union, inter}
  output/db_maintenance/qfq_arbitration.json  每只票的 4 个误差与胜出者

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_arbitrate.py --all
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_arbitrate.py --all --write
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


def rhu(x: float) -> float:
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def qfq_series(rows, ev):
    """比例模型：返回 [(date, qfq_close)]。ev 已按 ex_date 过滤（<= 最新交易日）。"""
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


def err_stats(series, mq):
    rel = sorted(abs(q / mq[d] - 1) for d, q in series.items()
                 if d in mq and mq[d] > 0 and q > 0)
    if not rel:
        return None
    return {"n": len(rel), "bad1": sum(1 for x in rel if x > 0.01),
            "median": rel[len(rel) // 2],
            "p95": rel[int(len(rel) * 0.95)], "max": rel[-1]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--codes", default=None, help="逗号分隔，只跑这些")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    con = sqlite3.connect(ro(), uri=True, timeout=180)
    con.execute("PRAGMA query_only=1")
    if a.codes:
        codes = [x.strip() for x in a.codes.split(",") if x.strip()]
    elif a.sample:
        codes = [r[0] for r in con.execute(
            "SELECT code, COUNT(*) n FROM kline_unadj GROUP BY code ORDER BY n DESC LIMIT ?",
            (a.sample,))]
    else:
        codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM kline_unadj ORDER BY code")]
    print(f"仲裁 {len(codes)} 只")

    res = {}
    per = []
    for i, code in enumerate(codes, 1):
        rows = con.execute("SELECT date,open,high,low,close FROM kline_unadj "
                           "WHERE code=? AND close>0 ORDER BY date", (code,)).fetchall()
        if len(rows) < 100:
            continue
        mq = {}
        for y in range(2016, 2027):
            try:
                for d, c in con.execute(
                        f"SELECT date, close FROM kline_{y} WHERE code=? AND close>0", (code,)):
                    if d >= "20161031":
                        mq[d] = c
            except sqlite3.OperationalError:
                pass
        if not mq:
            continue
        he = {r[0]: tuple(r[1:]) for r in con.execute(
            "SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
            "allotment_price FROM adj_event WHERE code=?", (code,))}
        te = {r[0]: tuple(r[1:]) for r in con.execute(
            "SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
            "allotment_price FROM adj_event_tdx WHERE code=?", (code,))}
        variants = {
            "hithink": [(k,) + v for k, v in he.items()],
            "tdx": [(k,) + v for k, v in te.items()],
            "union": [(k,) + (he[k] if k in he else te[k]) for k in sorted(set(he) | set(te))],
            "inter": [(k,) + he[k] for k in sorted(set(he) & set(te))],
        }
        best, best_key, best_p95 = None, None, 9e9
        best_bad1 = 10 ** 9
        stats = {}
        for name, ev in variants.items():
            s = err_stats(qfq_series(rows, ev), mq)
            if s:
                stats[name] = s
                # 先用「偏差>1% 的行数」再比 p95：避免 p95 都为 0 时选中错的那个
                if (s["bad1"], s["p95"]) < (best_bad1, best_p95):
                    best, best_key, best_p95, best_bad1 = ev, name, s["p95"], s["bad1"]
        if not stats:
            continue
        per.append({"code": code, "best": best_key,
                    **{f"{k}_p95": round(v["p95"] * 100, 4) for k, v in stats.items()},
                    "hithink_p95": round(stats["hithink"]["p95"] * 100, 4),
                    "best_p95": round(best_p95 * 100, 4)})
        if best_key:
            res[code] = (best_key, best)
        if i % 500 == 0:
            print(f"  {i}/{len(codes)} …", flush=True)

    print(f"\n处理 {len(per)} 只")
    from collections import Counter
    cnt = Counter(p["best"] for p in per)
    print("  仲裁胜出:", dict(cnt))
    base = [p["hithink_p95"] for p in per]
    new = [p["best_p95"] for p in per]
    base.sort()
    new.sort()
    n = len(base)
    print(f"  原(hithink) p95 中位 {base[n//2]:.4f}%  p90 {base[int(n*.9)]:.4f}%  max {max(base):.4f}%")
    print(f"  仲裁后     p95 中位 {new[n//2]:.4f}%  p90 {new[int(n*.9)]:.4f}%  max {max(new):.4f}%")
    for th in (0.0002, 0.002, 0.01):
        b = sum(1 for x in base if x < th * 100)
        a2 = sum(1 for x in new if x < th * 100)
        print(f"  p95<{th*100:.4f}%: {b} → {a2}  (+{a2-b})")
    improved = sum(1 for p in per if p["best_p95"] < p["hithink_p95"] - 1e-9)
    print(f"  有改善的票: {improved}/{len(per)} = {improved/len(per)*100:.1f}%")

    p = os.path.join(OUT, "qfq_arbitration.json")
    json.dump(per, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  明细 → {p}")

    if a.write:
        con.close()
        w = sqlite3.connect(KLINE, timeout=900)
        w.execute("""CREATE TABLE IF NOT EXISTS adj_event_best (
            code TEXT, ex_date TEXT, dividend_per_share REAL, per_share_bonus REAL,
            allotment_ratio REAL, allotment_price REAL, src TEXT,
            PRIMARY KEY (code, ex_date))""")
        w.execute("DELETE FROM adj_event_best")
        rows = [(c, e[0], e[1] if e[1] is not None else 0.0,
                 e[2] if e[2] is not None else 0.0, e[3] if e[3] is not None else 0.0,
                 e[4] if e[4] is not None else 0.0, r[0])
                for c, r in res.items() for e in r[1]]
        w.executemany("INSERT OR REPLACE INTO adj_event_best VALUES (?,?,?,?,?,?,?)", rows)
        w.commit()
        print(f"  adj_event_best 写入 {len(rows):,} 行 / {len(res):,} 只")
        w.close()
    else:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
