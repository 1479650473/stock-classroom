# -*- coding: utf-8 -*-
"""数据库盘点：结构 + 行数 + 日期覆盖。**只读**，绝不修改任何库。

用法:
    python scripts/db_maintenance/db_inventory.py DB1 [DB2 ...] [--json out.json] [--tables]

设计原则:
  1. 全部以 uri 只读模式打开 (mode=ro)，不产生 -wal/-shm 副作用。
  2. 大表取日期覆盖优先走索引；无索引时退化为 rowid 尾行采样（标注 approx），
     绝不为了一个 MAX() 去全表扫 1376 万行。
  3. 任何单表失败只记录不中断 —— 盘点脚本必须能跑完。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

DATE_COLS = (
    "date", "trade_date", "dt", "day", "datetime", "time", "ts",
    "end_date", "stat_date", "report_date", "ann_date", "publish_date",
    "trade_time", "update_date",
)

# 已知的忙表：无索引且巨大，直接走 rowid 采样
ROWID_SAMPLE_OK = True


def _ro_uri(path: str) -> str:
    p = os.path.abspath(path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file:" + p + "?mode=ro"


def _has_dbstat(cur) -> bool:
    try:
        cur.execute("SELECT count(*) FROM dbstat LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False


def _table_sizes(cur, has_dbstat: bool) -> dict:
    if not has_dbstat:
        return {}
    try:
        rows = cur.execute(
            "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"
        ).fetchall()
        return {n: sz for n, sz in rows if n}
    except sqlite3.OperationalError:
        return {}


def _cols(cur, table: str):
    return [(r[1], (r[2] or "").upper()) for r in cur.execute(f'PRAGMA table_info("{table}")')]


def _indexed_leading_cols(cur, table: str) -> set:
    out = set()
    for r in cur.execute(f'PRAGMA index_list("{table}")'):
        idx_name = r[1]
        try:
            for c in cur.execute(f'PRAGMA index_info("{idx_name}")'):
                # seqno 0 才是前导列
                if c[0] == 0 and c[2]:
                    out.add(c[2])
        except sqlite3.OperationalError:
            pass
    return out


def profile_db(path: str) -> dict:
    info = {
        "path": path,
        "exists": os.path.exists(path),
        "size_bytes": os.path.getsize(path) if os.path.exists(path) else 0,
        "mtime": None,
        "tables": {},
        "views": [],
        "error": None,
    }
    if not os.path.exists(path):
        info["error"] = "not found"
        return info
    info["mtime"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(path)))

    try:
        con = sqlite3.connect(_ro_uri(path), uri=True, timeout=20)
        cur = con.cursor()
        cur.execute("PRAGMA query_only=1")
        has_dbstat = _has_dbstat(cur)
        sizes = _table_sizes(cur, has_dbstat)
        info["has_dbstat"] = has_dbstat

        info["pragma"] = {}
        for k in ("page_size", "page_count", "freelist_count", "journal_mode", "encoding"):
            try:
                info["pragma"][k] = cur.execute(f"PRAGMA {k}").fetchone()[0]
            except sqlite3.OperationalError:
                pass

        objs = cur.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        info["views"] = [n for t, n, _ in objs if t == "view"]

        for typ, name, _sql in objs:
            if typ != "table":
                continue
            t0 = time.time()
            rec = {"size_mb": round(sizes.get(name, 0) / 1048576.0, 1), "rows": None,
                   "date_col": None, "dmin": None, "dmax": None, "date_exact": None,
                   "err": None}
            try:
                rec["rows"] = cur.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            except sqlite3.OperationalError as e:
                rec["err"] = f"count: {e}"
            cols = _cols(cur, name)
            rec["ncols"] = len(cols)
            # 选日期列：优先精确匹配，其次包含
            cand = None
            names = [c for c, _ in cols]
            for dc in DATE_COLS:
                if dc in names:
                    cand = dc
                    break
            if cand is None:
                for c in names:
                    if any(dc in c.lower() for dc in DATE_COLS):
                        cand = c
                        break
            if cand:
                rec["date_col"] = cand
                idx_cols = _indexed_leading_cols(cur, name)
                try:
                    if cand in idx_cols:
                        r = cur.execute(
                            f'SELECT MIN("{cand}"), MAX("{cand}") FROM "{name}"'
                        ).fetchone()
                        rec["dmin"], rec["dmax"] = r[0], r[1]
                        rec["date_exact"] = True
                    elif (rec["rows"] or 0) <= 200000:
                        r = cur.execute(
                            f'SELECT MIN("{cand}"), MAX("{cand}") FROM "{name}"'
                        ).fetchone()
                        rec["dmin"], rec["dmax"] = r[0], r[1]
                        rec["date_exact"] = True
                    elif ROWID_SAMPLE_OK:
                        # 无索引大表：取首尾 rowid 的日期作为近似覆盖
                        r = cur.execute(
                            f'SELECT (SELECT "{cand}" FROM "{name}" WHERE rowid=(SELECT MIN(rowid) FROM "{name}")),'
                            f'       (SELECT "{cand}" FROM "{name}" WHERE rowid=(SELECT MAX(rowid) FROM "{name}"))'
                        ).fetchone()
                        rec["dmin"], rec["dmax"] = r[0], r[1]
                        rec["date_exact"] = False
                    else:
                        rec["date_exact"] = None
                except sqlite3.OperationalError as e:
                    rec["err"] = (rec["err"] or "") + f" | date: {e}"
            rec["secs"] = round(time.time() - t0, 2)
            info["tables"][name] = rec
        con.close()
    except Exception as e:  # noqa: BLE001
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def print_report(infos) -> None:
    for info in infos:
        print("=" * 100)
        print(f"DB  {info['path']}")
        print(f"    {info['size_bytes']/1048576:.1f} MB | mtime {info['mtime']} | err={info['error']}")
        if info.get("pragma"):
            p = info["pragma"]
            print(f"    page={p.get('page_size')} x {p.get('page_count')} "
                  f"free={p.get('freelist_count')} journal={p.get('journal_mode')} enc={p.get('encoding')}")
        if info["views"]:
            print(f"    views({len(info['views'])}): {', '.join(info['views'])}")
        tabs = info["tables"]
        print(f"    tables({len(tabs)}):")
        print(f"    {'table':<38}{'MB':>9}{'rows':>12}  {'date_col':<16}{'min':>12}{'max':>12}  {'~':<2}")
        for name, r in sorted(tabs.items(), key=lambda kv: -kv[1]["size_mb"]):
            approx = "" if r["date_exact"] else ("~" if r["date_exact"] is False else "?")
            print(f"    {name:<38}{r['size_mb']:>9.1f}{(r['rows'] if r['rows'] is not None else -1):>12}"
                  f"  {(r['date_col'] or '-'):<16}{str(r['dmin'] or '-'):>12}{str(r['dmax'] or '-'):>12}  {approx:<2}")
            if r["err"]:
                print(f"      ! {r['err']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dbs", nargs="+")
    ap.add_argument("--json", default=None)
    ap.add_argument("--tables", action="store_true", help="同时打印每个库的建表 SQL（略）")
    a = ap.parse_args()
    infos = []
    for db in a.dbs:
        infos.append(profile_db(db))
    print_report(infos)
    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(infos, f, ensure_ascii=False, indent=1, default=str)
        print(f"\n[json] -> {a.json}")
    bad = [i for i in infos if i["error"]]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
