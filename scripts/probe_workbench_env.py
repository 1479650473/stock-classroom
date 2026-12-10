# -*- coding: utf-8 -*-
"""只读探测：kline.db 表结构、pytest 可用性、依赖版本。

用法：.update-venv/Scripts/python.exe scripts/probe_workbench_env.py
"""
import os
import sqlite3
import sys

sys.stdout.reconfigure(encoding="utf-8")

DB = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
TABLES = ["kline_unadj", "stock_list", "adj_event_best", "limit_event",
          "st_history", "suspend_history", "trade_day", "kline_daily"]

print("=== 依赖 ===")
for m in ("pandas", "numpy", "pytest", "pytest_cov"):
    try:
        mod = __import__(m)
        print(f"  {m}: {getattr(mod, '__version__', 'n/a')}")
    except Exception as e:  # noqa: BLE001
        print(f"  {m}: 缺失 ({type(e).__name__})")

print("\n=== DB 存在性 ===")
print(f"  {DB}: {'存在' if os.path.exists(DB) else '缺失'} "
      f"({os.path.getsize(DB)/2**30:.2f} GB)" if os.path.exists(DB) else "")

if not os.path.exists(DB):
    raise SystemExit(2)

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
print("\n=== 表结构 ===")
for t in TABLES:
    try:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        print(f"  {t}: {cols}")
    except Exception as e:  # noqa: BLE001
        print(f"  {t}: 读取失败 {e}")

print("\n=== kline_2024 表结构（年度分表样例）===")
for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                     "AND name LIKE 'kline_20%' ORDER BY name"):
    print("  ", r[0])
con.close()
