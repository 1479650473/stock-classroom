# -*- coding: utf-8 -*-
"""两库差异分析（只读）：找出 stock-ml 库相对 stock-classroom 主库的"非并集"数据。

用 ATTACH + EXCEPT 做集合差，避免把 1.3 亿行读进 Python。

用法:
    python scripts/db_maintenance/db_diff.py --master PATH_CLS --side PATH_ML [--year-tables] [--json out.json]

判定口径:
  * ml_only > 0  → 需要合并进主库（"非并集"）
  * cls_only > 0 → 主库更全，无需动作，仅记录
  * 同键不同值 → 需要人工定口径（qfq 基准差异等），只统计不算合并
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

# 已知主键（表名 -> 键列）。未列出的走启发式。
KNOWN_KEYS = {
    "kline_weekly": ["code", "date"],
    "kline_monthly": ["code", "date"],
    "fund_flow_daily": ["code", "date"],
    "etf_daily": ["code", "date"],
    "etf_list": ["code"],
    "stock_list": ["code"],
    "stock_sector": ["code"],
    "margin_daily": ["code", "date"],
    "chip_distribution": ["code", "date"],
    "board_daily": ["code", "date"],
    "board_list": ["code"],
    "lhb_daily": ["code", "trade_date"],
    "lhb_stock": ["code"],
    "limit_up": ["code", "date"],
    "market_daily": ["date"],
    "north_flow": ["date"],
    "high_low": ["date"],
    "sector_board": ["code"],
    "sector_data": ["code"],
    "industry_pe": ["date"],
    "data_update_log": ["update_date"],
}


def ro(path: str) -> str:
    p = os.path.abspath(path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file:" + p + "?mode=ro"


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_cols(cur, db: str, table: str):
    try:
        return [r[1] for r in cur.execute(f"PRAGMA {db}.table_info({q(table)})")]
    except sqlite3.OperationalError:
        return []


def pick_key(table: str, common: list, master_cols: list):
    if table in KNOWN_KEYS:
        k = KNOWN_KEYS[table]
        if all(c in common for c in k):
            return k
        return None
    if "code" in common and "date" in common:
        return ["code", "date"]
    if "date" in common:
        return ["date"]
    if "code" in common:
        return ["code"]
    if "trade_date" in common and "code" in common:
        return ["code", "trade_date"]
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--master", required=True)
    ap.add_argument("--side", required=True)
    ap.add_argument("--json", default=None)
    ap.add_argument("--max-sample", type=int, default=15)
    a = ap.parse_args()

    con = sqlite3.connect(ro(a.master), uri=True, timeout=30)
    con.execute(f"ATTACH DATABASE ? AS side", (ro(a.side),))
    cur = con.cursor()
    cur.execute("PRAGMA query_only=1")

    def names(db):
        return [r[0] for r in cur.execute(
            f"SELECT name FROM {db}.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]

    m_tabs, s_tabs = names("main"), names("side")
    report = {"master": a.master, "side": a.side, "tables": {}, "summary": {}}

    print(f"master tables: {len(m_tabs)} | side tables: {len(s_tabs)}")
    side_only = [t for t in s_tabs if t not in m_tabs]
    print(f"side-only tables ({len(side_only)}): {side_only}")
    report["side_only_tables"] = side_only
    report["master_only_tables"] = [t for t in m_tabs if t not in s_tabs]

    for t in s_tabs:
        rec = {"in_master": t in m_tabs}
        if t in m_tabs:
            mc, sc = table_cols(cur, "main", t), table_cols(cur, "side", t)
            common = [c for c in mc if c in sc]
            rec["cols_master"], rec["cols_side"] = len(mc), len(sc)
            rec["cols_only_side"] = [c for c in sc if c not in mc]
            rec["cols_only_master"] = [c for c in mc if c not in sc]
            try:
                rec["rows_master"] = cur.execute(f"SELECT COUNT(*) FROM main.{q(t)}").fetchone()[0]
            except sqlite3.OperationalError as e:
                rec["rows_master"] = None
                rec["err"] = str(e)
            try:
                rec["rows_side"] = cur.execute(f"SELECT COUNT(*) FROM side.{q(t)}").fetchone()[0]
            except sqlite3.OperationalError as e:
                rec["rows_side"] = None
                rec["err"] = str(e)
            key = pick_key(t, common, mc)
            rec["key"] = key
            t0 = time.time()
            if key and rec.get("rows_side") is not None and rec.get("rows_master") is not None:
                kexpr = ", ".join(q(c) for c in key)
                try:
                    rec["ml_only"] = cur.execute(
                        f"SELECT COUNT(*) FROM (SELECT DISTINCT {kexpr} FROM side.{q(t)} "
                        f"EXCEPT SELECT {kexpr} FROM main.{q(t)})").fetchone()[0]
                    rec["cls_only"] = cur.execute(
                        f"SELECT COUNT(*) FROM (SELECT DISTINCT {kexpr} FROM main.{q(t)} "
                        f"EXCEPT SELECT {kexpr} FROM side.{q(t)})").fetchone()[0]
                except sqlite3.OperationalError as e:
                    rec["err"] = (rec.get("err") or "") + f" | diff: {e}"
                if rec.get("ml_only"):
                    try:
                        rec["ml_sample"] = cur.execute(
                            f"SELECT {kexpr} FROM (SELECT DISTINCT {kexpr} FROM side.{q(t)} "
                            f"EXCEPT SELECT {kexpr} FROM main.{q(t)}) LIMIT {a.max_sample}").fetchall()
                    except sqlite3.OperationalError:
                        pass
            rec["secs"] = round(time.time() - t0, 2)
        else:
            try:
                rec["rows_side"] = cur.execute(f"SELECT COUNT(*) FROM side.{q(t)}").fetchone()[0]
            except sqlite3.OperationalError as e:
                rec["err"] = str(e)
            rec["cols_side"] = table_cols(cur, "side", t)
        report["tables"][t] = rec

    need = {t: r for t, r in report["tables"].items() if (r.get("ml_only") or 0) > 0 or not r["in_master"]}
    report["summary"] = {
        "tables_needing_merge": len(need),
        "rows_needing_merge": sum((r.get("ml_only") or 0) for r in need.values()) if need else 0,
    }

    print("\n=== 需要合并的表（side 独有 或 有 side-only 行） ===")
    print(f"{'table':<30}{'rows_master':>13}{'rows_side':>12}{'ml_only':>10}{'cls_only':>10}  key")
    for t, r in sorted(need.items(), key=lambda kv: -(kv[1].get("ml_only") or 0)):
        print(f"{t:<30}{str(r.get('rows_master','-')):>13}{str(r.get('rows_side','-')):>12}"
              f"{str(r.get('ml_only','-')):>10}{str(r.get('cls_only','')):>10}  {r.get('key')}")
        if r.get("cols_only_side"):
            print(f"    !! side 多出列: {r['cols_only_side']}")
        if r.get("ml_sample"):
            print(f"    sample: {r['ml_sample'][:8]}")

    print("\n=== 主库更全的表（无需动作，仅记录） ===")
    fuller = {t: r for t, r in report["tables"].items()
              if r["in_master"] and (r.get("cls_only") or 0) > 0}
    for t, r in sorted(fuller.items(), key=lambda kv: -(kv[1].get("cls_only") or 0))[:20]:
        print(f"{t:<30} cls_only={r['cls_only']:>10}  ml_only={r.get('ml_only') or 0:>8}")

    print("\n=== 结构差异（同表不同列） ===")
    for t, r in report["tables"].items():
        if r.get("cols_only_side") or r.get("cols_only_master"):
            print(f"{t}: side多={r.get('cols_only_side')} master多={r.get('cols_only_master')}")

    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1, default=str)
        print(f"\n[json] -> {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
