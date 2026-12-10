# -*- coding: utf-8 -*-
"""整段重建「主库完全没有」的股票的前复权 K 线（用未复权价 + 复权事件）。

这些票在主库 kline_YYYY 里一行都没有（新上市 / 北交所），所以没有现成 qfq 可标定因子，
只能从事件从头算：
    除权除息价 = (前收盘 - 每股分红 + 配股比例×配股价) / (1 + 送股比例 + 配股比例)
    r_E = 除权除息价 / 前收盘
    F(t) = ∏_{E: ex_date > t} r_E       （前复权，基准=最新 → 最新日 F=1）
    qfq(t) = unadj(t) × F(t)
volume/amount 不复权，原样；turnover 置 0（与其它补录行一致）。

用法: C:\\Python314\\python.exe scripts\\hithink_rebuild_missing.py [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    con = sqlite3.connect(KLINE, timeout=900)
    c = con.cursor()
    c.execute("PRAGMA journal_mode=WAL")

    have = {r[0] for r in c.execute("SELECT DISTINCT code FROM kline_daily")}
    un = {r[0] for r in c.execute("SELECT DISTINCT code FROM kline_unadj")}
    missing = sorted(un - have)
    print(f"主库已有 {len(have):,} 只 | unadj 有 {len(un):,} 只 | **完全缺失 {len(missing)} 只**")
    print("  缺失代码:", missing[:40])
    if not missing:
        return 0

    out_by_year = {}
    done, skipped = [], []
    for code in missing:
        rows = c.execute("SELECT date,open,high,low,close,volume,amount FROM kline_unadj "
                         "WHERE code=? AND close>0 ORDER BY date", (code,)).fetchall()
        if len(rows) < 5:
            skipped.append((code, f"unadj 行数 {len(rows)} 太少"))
            continue
        dates = [r[0] for r in rows]
        dmap = {r[0]: r for r in rows}
        ev = []
        for ex, dv, bn, ar, ap in c.execute(
                "SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                "allotment_price FROM adj_event WHERE code=? ORDER BY ex_date", (code,)):
            prev = None
            for i in range(len(dates) - 1, -1, -1):
                if dates[i] < ex:
                    prev = dmap[dates[i]][4]
                    break
            if prev is None or prev <= 0:
                continue
            den = 1.0 + (bn or 0) + (ar or 0)
            num = prev - (dv or 0) + (ar or 0) * (ap or 0)
            if den > 0 and num > 0:
                r = num / (prev * den)
                if 0.01 < r < 20:
                    ev.append((ex, r))
        ev.sort()
        prod, ei = 1.0, len(ev) - 1
        for i in range(len(dates) - 1, -1, -1):
            t = dates[i]
            while ei >= 0 and ev[ei][0] > t:
                prod *= ev[ei][1]
                ei -= 1
            _, o, h, l, cl, v, amt = dmap[t]
            out_by_year.setdefault(t[:4], []).append(
                (code, t, o * prod, h * prod, l * prod, cl * prod, v, amt))
        done.append((code, len(rows), len(ev)))

    total = sum(len(v) for v in out_by_year.values())
    print(f"\n可重建 {len(done)} 只 / {total:,} 行；跳过 {len(skipped)}")
    for d in done[:10]:
        print(f"  {d[0]}: {d[1]:,} 行, {d[2]} 次除权")
    if skipped:
        print("  跳过:", skipped[:6])
    if not a.apply:
        print("\n[dry-run] 加 --apply 写入")
        con.close()
        return 0

    os.makedirs(os.path.join(ROOT, "output", "db_maintenance"), exist_ok=True)
    bak = os.path.join(ROOT, "output", "db_maintenance", "rebuilt_missing_codes.json")
    json.dump([d[0] for d in done], open(bak, "w", encoding="utf-8"), ensure_ascii=False)
    for y, rows in sorted(out_by_year.items()):
        t = f"kline_{y}"
        try:
            c.executemany(
                f"INSERT OR REPLACE INTO {t} "
                f"(code,date,open,high,low,close,volume,amount,turnover) VALUES (?,?,?,?,?,?,?,?,0)",
                rows)
        except sqlite3.OperationalError:
            c.execute(f"""CREATE TABLE IF NOT EXISTS {t} (code TEXT, date TEXT, open REAL,
                high REAL, low REAL, close REAL, volume INTEGER, amount REAL,
                turnover REAL DEFAULT 0, PRIMARY KEY (code,date))""")
            c.executemany(
                f"INSERT OR REPLACE INTO {t} "
                f"(code,date,open,high,low,close,volume,amount,turnover) VALUES (?,?,?,?,?,?,?,?,0)",
                rows)
        con.commit()
        print(f"  {t}: +{len(rows):,}")
    n_after = c.execute("SELECT COUNT(DISTINCT code) FROM kline_daily").fetchone()[0]
    print(f"\n完成。主库 code 数 {len(have):,} → {n_after:,}")
    print(f"回滚清单 → {bak}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
