# -*- coding: utf-8 -*-
"""同花顺 Market Dumps 下载器（只下载 + 校验，不动主库）。

三个 dump：
  daily-k            全市场 10 年「未复权」日K     ~945 万行
  daily-k-10d        最近 10 交易日日K            ~25 万行
  adjustment-factors 全历史复权事件（分红/送股/配股）~5.2 万行

为什么要它：主库现在只有 qfq（基准随除权漂移）；拿到「未复权价 + 复权事件」后
可以自算任意复权口径，并对现有 qfq 做量化对账。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_dump.py --download all
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_dump.py --inspect
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_dump.py --download daily-k --inspect
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]

DUMP_DIR = os.path.join(os.path.dirname(ROOT), "_hithink_dumps")
NAMES = {"daily-k": "a_share_daily_k_10y.parquet",
         "daily-k-10d": "a_share_daily_k_10d.parquet",
         "adjustment-factors": "a_share_adjustment_factors.parquet"}


def download(kind: str) -> str:
    from hithink_source import dump_presigned_url
    os.makedirs(DUMP_DIR, exist_ok=True)
    dst = os.path.join(DUMP_DIR, NAMES[kind])
    tmp = dst + ".part"
    t0 = time.time()
    # 预签名 URL 约 5 分钟有效：签完立刻下
    url = dump_presigned_url(kind)
    print(f"  [{kind}] 已签名 → 开始下载…", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        last = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total and got - last > 20 * 1048576:
                last = got
                print(f"    … {got/1048576:.0f}/{total/1048576:.0f} MB", flush=True)
    os.replace(tmp, dst)
    mb = os.path.getsize(dst) / 1048576
    print(f"  [{kind}] 完成 {mb:.1f} MB，{time.time()-t0:.1f}s → {dst}", flush=True)
    return dst


def inspect(path: str) -> dict:
    try:
        import pyarrow.parquet as pq
    except Exception as e:  # noqa: BLE001
        print(f"  !! 缺 pyarrow: {e}")
        return {}
    pf = pq.ParquetFile(path)
    md = pf.metadata
    names = [pf.schema_arrow.field(i).name for i in range(len(pf.schema_arrow))]
    print(f"  文件 {os.path.basename(path)}  {os.path.getsize(path)/1048576:.1f} MB")
    print(f"  行数 {md.num_rows:,} | 行组 {md.num_row_groups} | 列 {names}")
    tbl = pf.read_row_group(0) if md.num_row_groups else pf.read()
    import pyarrow.compute as pc
    for c in names[:4]:
        try:
            col = tbl.column(c)
            print(f"    示例 {c}: {col[0].as_py() if len(col) else None}")
        except Exception:
            pass
    return {"rows": md.num_rows, "cols": names}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", default=None, help="all 或单个 kind")
    ap.add_argument("--inspect", action="store_true")
    a = ap.parse_args()
    if a.download:
        kinds = list(NAMES) if a.download == "all" else [a.download]
        for k in kinds:
            try:
                p = download(k)
                if a.inspect:
                    inspect(p)
            except Exception as e:  # noqa: BLE001
                print(f"  [{k}] FAIL {type(e).__name__}: {str(e)[:200]}")
    elif a.inspect:
        for k, fn in NAMES.items():
            p = os.path.join(DUMP_DIR, fn)
            if os.path.exists(p):
                inspect(p)
            else:
                print(f"  缺 {fn}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
