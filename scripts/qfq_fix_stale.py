# -*- coding: utf-8 -*-
"""把审计命中的票分类：是「主库陈旧」还是「我们的复算不对」，并修复前者。

判别法（对每只票）：
  fresh = 现在重新从行情源拉的 qfq（sina→腾讯→东财 fallback，与每日管线同源）
  repl  = 用未复权价 + 除权事件复算的 qfq
  master= 主库现有 qfq
  * rel(fresh, master) 大 且 rel(fresh, repl) 小  → **主库陈旧**（重新抓就能修）
  * rel(fresh, master) 小                          → **主库是对的**，是我们的复算/事件不对
  * 两者都大                                        → 都需要查

对「主库陈旧」的票：用 fresh 覆盖主库对应日期的 OHLC（qfq），可回滚。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_fix_stale.py
  .\\.update-venv\\Scripts\\python.exe scripts\\qfq_fix_stale.py --apply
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


def rhu(x):
    return int(x * 100 + (0.5 if x >= 0 else -0.5)) / 100.0


def med_rel(a: dict, b: dict) -> float:
    rel = sorted(abs(a[d] / b[d] - 1) for d in (set(a) & set(b)) if a[d] and b[d])
    return rel[len(rel) // 2] if rel else 9.9


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--threshold", type=float, default=0.02)
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    audit = json.load(open(os.path.join(OUT, "qfq_audit.json"), encoding="utf-8"))
    codes = [x["code"] for x in audit["detail"]]
    print(f"审计命中 {len(codes)} 只，逐只重新拉取比对…")

    from akshare_source import ak_fetch_kline

    con = sqlite3.connect(KLINE, timeout=900)
    c = con.cursor()
    c.execute("PRAGMA journal_mode=WAL")

    from diag_events_choice import qfq  # 复用复算函数（同目录脚本）

    verdicts = []
    for i, code in enumerate(codes, 1):
        try:
            rows_out = ak_fetch_kline(code, days=5000)
        except Exception as e:  # noqa: BLE001
            print(f"  {code}: 拉取失败 {type(e).__name__}: {str(e)[:80]}")
            continue
        if not rows_out:
            print(f"  {code}: 空")
            continue
        fresh = {r[1][:8]: float(r[5]) for r in rows_out if r[1] and r[5]}
        unadj = c.execute("SELECT date,open,high,low,close FROM kline_unadj WHERE code=? AND close>0 "
                          "ORDER BY date", (code,)).fetchall()
        ev = c.execute("SELECT ex_date,dividend_per_share,per_share_bonus,allotment_ratio,"
                       "allotment_price FROM adj_event_best WHERE code=? ORDER BY ex_date",
                       (code,)).fetchall()
        repl = qfq(unadj, ev) if unadj else {}
        years = sorted({d[:4] for d in fresh})
        master = {}
        for y in years:
            try:
                for d, cl in c.execute(f"SELECT date,close FROM kline_{y} WHERE code=?", (code,)):
                    master[d] = cl
            except sqlite3.OperationalError:
                pass
        r_fm = med_rel(fresh, master)
        r_fr = med_rel(fresh, repl)
        if r_fm > a.threshold and r_fr <= a.threshold:
            verdict = "主库陈旧"
        elif r_fm <= a.threshold:
            verdict = "主库正常(复算有问题)"
        else:
            verdict = "两边都偏离"
        verdicts.append({"code": code, "rel_fresh_master": round(r_fm * 100, 3),
                         "rel_fresh_repl": round(r_fr * 100, 3), "verdict": verdict,
                         "n_fresh": len(fresh), "n_master": len(master)})
        print(f"  [{i}/{len(codes)}] {code}: fresh-vs-master {r_fm*100:>7.2f}%  "
              f"fresh-vs-repl {r_fr*100:>7.2f}%  → {verdict}")

    from collections import Counter
    cnt = Counter(v["verdict"] for v in verdicts)
    print(f"\n=== 分类结果 ===\n  {dict(cnt)}")
    p = os.path.join(OUT, "qfq_stale_verdict.json")
    json.dump(verdicts, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  明细 → {p}")

    stale = [v["code"] for v in verdicts if v["verdict"] == "主库陈旧"]
    if not a.apply or not stale:
        print("\n[dry-run]" if not a.apply else "\n无需要修复的票")
        con.close()
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    bak_path = os.path.join(OUT, f"qfq_stale_backup_{stamp}.json")
    backup = defaultdict(list)
    updated = 0
    for code in stale:
        rows_out = ak_fetch_kline(code, days=5000)
        fresh = {r[1][:8]: (float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                 for r in rows_out if r[1]}
        by_year = defaultdict(list)
        for d, oh in fresh.items():
            yr = d[:4]
            old = c.execute(f"SELECT open,high,low,close FROM kline_{yr} WHERE code=? AND date=?",
                            (code, d)).fetchone()
            if old is None:
                continue
            if any(x is not None and abs((o or 0) - (oo or 0)) / max(abs(o or 1), 1e-9) > 1e-4
                   for o, oo in zip(oh, old)):
                backup[code].append([d, *old])
                by_year[yr].append((*oh, code, d))
        for yr, rs in by_year.items():
            c.executemany(f"UPDATE kline_{yr} SET open=?,high=?,low=?,close=? WHERE code=? AND date=?", rs)
            updated += len(rs)
        con.commit()
        print(f"  修复 {code}: {sum(len(v) for v in by_year.values())} 行")
    json.dump(dict(backup), open(bak_path, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"\n共修复 {len(stale)} 只 / {updated:,} 行")
    print(f"  回滚清单 → {bak_path}")
    con.execute("ANALYZE")
    con.commit()
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
