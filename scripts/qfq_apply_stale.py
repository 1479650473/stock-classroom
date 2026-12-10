# -*- coding: utf-8 -*-
"""按 qfq_stale_verdict.json 里判定的「主库陈旧」票，重新抓 qfq 并覆盖主库（可回滚）。

判定来自 scripts/qfq_fix_stale.py（fresh vs master 偏离大、fresh vs 复算 一致）。
本脚本只做修复：逐只重拉 → 逐行 UPDATE 主库 OHLC，并写回滚清单。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_apply_stale.py
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_apply_stale.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
OUT = os.path.join(ROOT, "output", "db_maintenance")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    vp = os.path.join(OUT, "qfq_stale_verdict.json")
    if not os.path.exists(vp):
        print("缺 qfq_stale_verdict.json，先跑 scripts/qfq_fix_stale.py")
        return 1
    verdicts = json.load(open(vp, encoding="utf-8"))
    stale = [v for v in verdicts if v["verdict"] == "主库陈旧"]
    print(f"判定「主库陈旧」{len(stale)} 只: {[v['code'] for v in stale]}")
    if not a.apply:
        print("[dry-run] 加 --apply 执行")
        return 0

    from akshare_source import ak_fetch_kline
    con = sqlite3.connect(KLINE, timeout=900)
    c = con.cursor()
    c.execute("PRAGMA journal_mode=WAL")
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    bak_path = os.path.join(OUT, f"qfq_stale_backup_{stamp}.json")
    backup = defaultdict(list)
    total_upd = 0
    for v in stale:
        code = v["code"]
        rows_out = ak_fetch_kline(code, days=5000)
        if not rows_out:
            print(f"  {code}: 拉取为空，跳过")
            continue
        fresh = {}
        for r in rows_out:
            if r[1] and r[5]:
                fresh[r[1][:8]] = (float(r[2]), float(r[3]), float(r[4]), float(r[5]))
        by_year = defaultdict(list)
        n_chg = 0
        for d, oh in fresh.items():
            yr = d[:4]
            try:
                old = c.execute(f"SELECT open,high,low,close FROM kline_{yr} WHERE code=? AND date=?",
                                (code, d)).fetchone()
            except sqlite3.OperationalError:
                continue
            if old is None:
                continue
            if all(abs((x or 0) - (y or 0)) <= 0.011 for x, y in zip(oh, old)):
                continue
            backup[code].append([d, *old])
            by_year[yr].append((*oh, code, d))
            n_chg += 1
        for yr, rs in by_year.items():
            c.executemany(f"UPDATE kline_{yr} SET open=?,high=?,low=?,close=? WHERE code=? AND date=?", rs)
        con.commit()
        total_upd += n_chg
        print(f"  {code}: 更新 {n_chg} 行")
    json.dump(dict(backup), open(bak_path, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"\n合计更新 {total_upd:,} 行 / {len(stale)} 只")
    print(f"回滚清单 → {bak_path}")
    con.execute("ANALYZE")
    con.commit()
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
