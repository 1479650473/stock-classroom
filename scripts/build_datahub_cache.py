# -*- coding: utf-8 -*-
"""预生成 DataHub 数据资产缓存（供前端秒开）。

做的事：
  1. 扫一遍所有库 → 表清单 / 体积 / 日期区间 / 新鲜度（走索引，秒级）
  2. 对没有 sqlite_stat1 也不是缓存命中的表，逐个精确 COUNT(*) 写进 row_counts.json
     （最慢的是 minute.db kline_min5 8,700 万行 ≈ 95s；其余都在 30s 内）
  3. 再扫一遍 → 把精确行数写进 inventory.json

用法：
  .\\.update-venv\\Scripts\\python.exe scripts/build_datahub_cache.py
  .\\.update-venv\\Scripts\\python.exe scripts/build_datahub_cache.py --skip-minute   # 跳过最慢的那张
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path[:0] = [os.path.join(ROOT, "backend")]

from backend.api.blueprints import datahub  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-minute", action="store_true", help="跳过 minute.db 的大表 COUNT")
    ap.add_argument("--force", action="store_true", help="无视缓存有效期全部重算")
    a = ap.parse_args()

    t0 = time.time()
    print("[1/3] 扫描库结构 …", flush=True)
    data, pending = datahub._build_inventory()
    print(f"      {len(data['databases'])} 库 / {len(data['tables'])} 表 / "
          f"耗时 {time.time()-t0:.1f}s / 待精确统计 {len(pending)} 张", flush=True)

    cache = datahub._load_row_cache()
    todo = []
    for db, table in pending:
        key = f"{db}::{table}"
        hit = cache.get(key)
        if hit and hit.get("rows") is not None and not a.force:
            age = 10 ** 9
            if hit.get("at"):
                try:
                    age = time.time() - datetime.fromisoformat(hit["at"]).timestamp()
                except Exception:  # noqa: BLE001
                    pass
            if age < datahub.ROW_TTL:
                continue
        if a.skip_minute and db == "minute.db":
            continue
        todo.append((db, table))

    print(f"[2/3] 精确 COUNT（{len(todo)} 张）…", flush=True)
    # 先小后大：先把快的清掉，慢的放最后
    sizes = {}
    for db, table in todo:
        try:
            con = datahub._connect(os.path.join(datahub.DATA_DIR, db))
            r = con.execute(f'SELECT MAX(rowid) FROM "{table}"').fetchone()
            sizes[(db, table)] = int(r[0] or 0) if r else 0
            con.close()
        except Exception:  # noqa: BLE001
            sizes[(db, table)] = 0
    todo.sort(key=lambda x: sizes[x])

    for i, (db, table) in enumerate(todo, 1):
        path = os.path.join(datahub.DATA_DIR, db)
        try:
            con = datahub._connect(path)
            t1 = time.time()
            n = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            con.close()
            ms = int((time.time() - t1) * 1000)
            cache[f"{db}::{table}"] = {"rows": n, "approx": False, "ms": ms,
                                       "at": datetime.now().isoformat(timespec="seconds")}
            print(f"      [{i}/{len(todo)}] {db}:{table} = {n:,}  ({ms} ms)", flush=True)
        except Exception as e:  # noqa: BLE001
            cache[f"{db}::{table}"] = {"rows": None, "error": str(e)[:120],
                                       "at": datetime.now().isoformat(timespec="seconds")}
            print(f"      [{i}/{len(todo)}] {db}:{table} 失败 {str(e)[:80]}", flush=True)
        datahub._save_row_cache(cache)

    print("[3/3] 重建 inventory …", flush=True)
    data, pending2 = datahub._build_inventory()
    datahub._write_cache(data)
    s = data["summary"]
    print(f"      完成：{s['db_count']} 库 / {s['table_count']} 表 / "
          f"合计 {s['size_mb']:,.1f} MB / {s['total_rows']:,} 行 / "
          f"待统计 {s['rows_pending']} / 落后 {s['stale_count']}", flush=True)
    print(f"      总耗时 {time.time()-t0:.1f}s", flush=True)
    print(f"      inventory → {datahub.INV_CACHE}")
    print(f"      row cache → {datahub.ROW_CACHE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
