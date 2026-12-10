# -*- coding: utf-8 -*-
"""检查同花顺 dump 的 Parquet 内容（只读，不动主库）。用系统 Python（有 pyarrow）。

用法: C:\\Python314\\python.exe scripts\\hithink_inspect.py
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pyarrow.parquet as pq
import pyarrow.compute as pc

DUMP_DIR = r"D:\小光工作区\projects\_hithink_dumps"
FILES = {
    "daily-k": "a_share_daily_k_10y.parquet",
    "daily-k-10d": "a_share_daily_k_10d.parquet",
    "adjustment-factors": "a_share_adjustment_factors.parquet",
}
CST = timezone(timedelta(hours=8))


def ms2d(ms):
    return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d")


for name, fn in FILES.items():
    p = os.path.join(DUMP_DIR, fn)
    print("=" * 90)
    if not os.path.exists(p):
        print(f"{name}: 文件缺失 {p}")
        continue
    pf = pq.ParquetFile(p)
    md = pf.metadata
    cols = pf.schema_arrow.names
    print(f"# {name}｜{os.path.getsize(p)/1048576:.1f} MB｜{md.num_rows:,} 行｜{md.num_row_groups} 行组")
    print(f"  列: {cols}")

    tbl = pf.read(columns=cols)
    # 日期范围
    tcol = "date_ms" if "date_ms" in cols else ("ex_date_ms" if "ex_date_ms" in cols else None)
    if tcol:
        mn = pc.min(tbl[tcol]).as_py()
        mx = pc.max(tbl[tcol]).as_py()
        print(f"  {tcol}: {ms2d(mn)} ~ {ms2d(mx)}")

    # 标的数
    if "thscode" in cols:
        codes = tbl["thscode"]
        print(f"  thscode 去重: {pc.count_distinct(codes).as_py():,}")

    # 主键重复
    if tcol and "thscode" in cols:
        keys = list(zip(tbl["thscode"].to_pylist(), tbl[tcol].to_pylist()))
        print(f"  (thscode,{tcol}) 唯一性: {len(set(keys)):,} / {len(keys):,}"
              f" → {'OK' if len(set(keys)) == len(keys) else '有重复'}")

    # 年度分布
    if tcol:
        days = [ms2d(x) for x in tbl[tcol].to_pylist()]
        from collections import Counter
        by = Counter(d[:4] for d in days)
        print("  年度行数:", dict(sorted(by.items())))

    # 抽样
    n = min(3, md.num_rows)
    print("  样本:")
    for i in range(n):
        row = {c: tbl[c][i].as_py() for c in cols}
        if tcol:
            row["_date"] = ms2d(row[tcol])
        print("   ", row)

    # 空值
    for c in cols:
        try:
            nn = pc.count(tbl[c]).as_py()
            nulls = md.num_rows - nn
            if nulls:
                print(f"  !! {c} 空值 {nulls:,}")
        except Exception:
            pass
    print()
