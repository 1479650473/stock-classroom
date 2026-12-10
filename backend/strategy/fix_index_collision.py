# -*- coding: utf-8 -*-
"""修复主库「指数代码被当成股票代码」的数据污染（2026-11-01）

## 事故
引擎实测发现：主库 `kline_2026` 的 `000001` 同一代码里**混了平安银行(≈11)与上证指数(≈3700)**，
比值 503×。逐日引擎选中它后 nav 虚增 5.9 倍。
根因：A 股里 `000001` 既可以是**深市股票**（平安银行），也可能是**上证指数**（sh000001），
抓取时丢了市场前缀，两套序列写进了同一个 code。

## 判定方法（不靠猜）
库里同时存在**带前缀的指数序列**（`sh000001` / `sz399001` / `sh000300` …）。
对每个裸 6 位代码 c：
1. 若存在 `sh{c}` 或 `sz{c}` 序列
2. 且同一天 c 的 close 与 `sh{c}`/`sz{c}` 的 close **非常接近**（相对差 < 0.1%）
→ 该行就是指数行，属于污染。

## 安全
- 默认 **dry-run**（只报告，不改）
- `--apply` 才删除，且先把**前镜像**写到 JSON（可回滚）
- 删除在单个事务内完成，失败回滚
- 只删"确认与指数序列重合"的行，不动任何真实股票行

用法
    python backend/strategy/fix_index_collision.py            # 只报告
    python backend/strategy/fix_index_collision.py --apply     # 执行删除
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

DB = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
OUTDIR = r"D:\小光工作区\shared_workspace\reports"
TOL = 0.001          # 相对差容忍 0.1%


def tables(con):
    import re
    return [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kline_%'").fetchall()
        if re.fullmatch(r"kline_\d{4}", r[0])]


def find_collisions(con, tabs):
    """返回 {table: {raw_code: prefixed_code}} —— 同时存在裸码与前缀码的。"""
    out = {}
    for t in tabs:
        try:
            codes = {r[0] for r in con.execute(
                f"SELECT DISTINCT code FROM {t} WHERE code IS NOT NULL").fetchall()}
        except Exception:
            continue
        h = {}
        for c in codes:
            if not (isinstance(c, str) and len(c) == 6 and c.isdigit()):
                continue
            for pref in ("sh", "sz"):
                pc = pref + c
                if pc in codes:
                    h[c] = pc
                    break
        if h:
            out[t] = h
    return out


def scan_rows(con, table, raw, pref):
    """找出 raw 与 pref 值高度重合的行（判定为指数污染）。"""
    q = f"""SELECT a.date, a.close, b.close
            FROM {table} a JOIN {table} b
              ON a.date=b.date AND b.code=? AND a.code=?"""
    bad = []
    for d, ca, cb in con.execute(q, (pref, raw)):
        try:
            ca, cb = float(ca), float(cb)
        except Exception:
            continue
        if cb <= 0 or ca <= 0:
            continue
        if abs(ca - cb) / max(abs(cb), 1e-9) <= TOL:
            bad.append({"date": d, "close": ca, "index_close": cb})
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    if not os.path.isfile(DB):
        print(f"❌ 主库不存在: {DB}")
        return 2
    con = sqlite3.connect(DB, timeout=60)
    tabs = tables(con)
    print(f"  主库: {DB}")
    print(f"  年度表: {len(tabs)} 个")

    coll = find_collisions(con, tabs)
    print(f"\n=== 同时存在裸码与前缀指数码的表: {len(coll)} 个 ===")
    plan = []
    total_bad = 0
    for t, h in coll.items():
        for raw, pref in sorted(h.items()):
            bad = scan_rows(con, t, raw, pref)
            if not bad:
                continue
            total_bad += len(bad)
            plan.append({"table": t, "raw_code": raw, "index_code": pref,
                         "rows": len(bad),
                         "date_range": [bad[0]["date"], bad[-1]["date"]],
                         "sample": bad[:3]})
            print(f"  {t}  {raw} ← {pref}: 污染 {len(bad):5d} 行  "
                  f"({bad[0]['date']}~{bad[-1]['date']})  例 close={bad[0]['close']:.2f} vs {bad[0]['index_close']:.2f}")

    print(f"\n  合计确认污染: {total_bad} 行，涉及 {len(plan)} 个 (表,代码) 组合")
    if not plan:
        print("  ✅ 未发现指数代码污染")
        con.close()
        return 0

    if not a.apply:
        print("\n  这是 dry-run（未改动）。确认无误后加 --apply 执行删除。")
        con.close()
        return 0

    # ── 前镜像 ──
    os.makedirs(OUTDIR, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = os.path.join(OUTDIR, f"index_collision_before_{stamp}.json")
    mirror = []
    for p in plan:
        rows = con.execute(
            f"SELECT * FROM {p['table']} WHERE code=? AND date BETWEEN ? AND ?",
            (p["raw_code"], p["date_range"][0], p["date_range"][1])).fetchall()
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({p['table']})")]
        for r in rows:
            mirror.append(dict(zip(cols, r)))
    json.dump(mirror, open(snap, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  ✅ 前镜像: {snap}（{len(mirror)} 行，可据此回滚）")

    # ── 删除 ──
    deleted = 0
    try:
        for p in plan:
            dates = [x["date"] for x in scan_rows(con, p["table"], p["raw_code"], p["index_code"])]
            for d in dates:
                cur = con.execute(
                    f"DELETE FROM {p['table']} WHERE code=? AND date=?",
                    (p["raw_code"], d))
                deleted += cur.rowcount
        con.commit()
        print(f"  ✅ 已删除 {deleted} 行污染数据（事务提交）")
    except Exception as e:
        con.rollback()
        print(f"  ❌ 删除失败已回滚: {type(e).__name__}: {e}")
        con.close()
        return 1

    # ── 复核 ──
    left = 0
    for p in plan:
        left += len(scan_rows(con, p["table"], p["raw_code"], p["index_code"]))
    print(f"  ✅ 复核：残留污染 {left} 行")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
