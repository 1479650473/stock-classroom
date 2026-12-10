# -*- coding: utf-8 -*-
"""用 hithink「未复权价 + 复权事件」修补主库所有单日缺口。

思路：
  对每个缺口 (code, date)：
    1. 该 code 在主库已有若干 qfq 日；用 unadj 同日的 close 反推该日因子 f = qfq/unadj；
    2. 因子只在除权日变化 → 取**最近一个有 qfq 的日期**的 f；
    3. 若 d 与该日期之间存在除权事件 → 放弃（不猜）；
    4. 补入 qfq = unadj(d) × f；volume/amount 原样（成交量/成交额不复权）。

用法：
  C:\\Python314\\python.exe scripts\\hithink_fill_gap.py --all-gaps            # 只报告
  C:\\Python314\\python.exe scripts\\hithink_fill_gap.py --all-gaps --apply    # 写入
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
OUTDIR = os.path.join(ROOT, "output", "db_maintenance")


def year_tables(c):
    rows = c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                     "AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'").fetchall()
    return sorted(r[0] for r in rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all-gaps", action="store_true")
    ap.add_argument("--date", default=None)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    con = sqlite3.connect(KLINE, timeout=900)
    c = con.cursor()
    c.execute("PRAGMA journal_mode=WAL")
    tabs = year_tables(c)

    # 1) 缺口清单
    where = "u.date=?" if a.date else "1=1"
    args = (a.date,) if a.date else ()
    all_gaps = {}
    for t in tabs:
        q = f"""
        SELECT u.code, u.date, u.open, u.high, u.low, u.close, u.volume, u.amount
        FROM kline_unadj u
        WHERE {where} AND NOT EXISTS (
            SELECT 1 FROM {t} k WHERE k.code=u.code AND k.date=u.date)"""
        for r in c.execute(q, args):
            if r[1][:4] == t[-4:]:
                all_gaps[(r[0], r[1])] = r
    print(f"缺口总数: {len(all_gaps):,}")
    by_date = defaultdict(int)
    for (code, d) in all_gaps:
        by_date[d] += 1
    print("  按日期 top10:", sorted(by_date.items(), key=lambda x: -x[1])[:10])

    # 2) 逐 code 计算因子并补
    codes = sorted({k[0] for k in all_gaps})
    filled, skipped = [], []
    for code in codes:
        # 主库已有 qfq 日→close 映射（按年表扫）
        qfq = {}
        for t in tabs:
            for d, cl in c.execute(f"SELECT date, close FROM {t} WHERE code=?", (code,)):
                if cl and cl > 0:
                    qfq[d] = cl
        unadj = dict(c.execute(
            "SELECT date, close FROM kline_unadj WHERE code=? AND close>0", (code,)))
        if not qfq or not unadj:
            skipped.extend([(code, d, "无qfq或无unadj") for (cc, d) in all_gaps if cc == code])
            continue
        events = [r[0] for r in c.execute(
            "SELECT ex_date FROM adj_event WHERE code=? ORDER BY ex_date", (code,))]
        # 每个已知 qfq 日的因子
        fmap = {d: qfq[d] / unadj[d] for d in qfq if d in unadj}
        if not fmap:
            skipped.extend([(code, d, "无重叠日") for (cc, d) in all_gaps if cc == code])
            continue
        fdates = sorted(fmap)
        for (cc, d), rec in list(all_gaps.items()):
            if cc != code:
                continue
            # 最近因子日
            near = min(fdates, key=lambda x: abs(int(x) - int(d)))
            lo, hi = min(near, d), max(near, d)
            if any(lo < e <= hi for e in events):
                skipped.append((cc, d, f"跨除权日({lo}~{hi})"))
                continue
            f = fmap[near]
            o, h, l2, cl, v, amt = rec[2], rec[3], rec[4], rec[5], rec[6], rec[7]
            filled.append((cc, d, o * f, h * f, l2 * f, cl * f, v, amt))
    print(f"可补: {len(filled):,} | 放弃: {len(skipped):,}")
    if skipped:
        print("  放弃样例:", skipped[:6])
    if not a.apply or not filled:
        print("\n[dry-run]" if not a.apply else "\n无可补")
        con.close()
        return 0

    os.makedirs(OUTDIR, exist_ok=True)
    bak = os.path.join(OUTDIR, f"filled_gaps_{a.date or 'all'}.json")
    json.dump([(r[0], r[1]) for r in filled], open(bak, "w", encoding="utf-8"),
              ensure_ascii=False)
    print(f"  回滚清单 → {bak}")
    by_tab = defaultdict(list)
    for row in filled:
        by_tab[row[1][:4]].append(row)
    for y, rows in by_tab.items():
        t = f"kline_{y}"
        c.executemany(
            f"INSERT OR REPLACE INTO {t} (code,date,open,high,low,close,volume,amount,turnover) "
            f"VALUES (?,?,?,?,?,?,?,?,0)", rows)
        con.commit()
        print(f"  {t}: 写入 {len(rows):,}")
    con.close()
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
