# -*- coding: utf-8 -*-
"""K 线历史补齐之后的**重建链**（顺序固定，勿颠倒）。

日K 被大幅补写（新增 1990s~2009 历史、修正 10-26 残日）后，所有"由日K派生"的表都必须重建：
  1. 周K / 月K         —— rebuild_period_kline(recent_days=0) 全量
  2. 大盘情绪 market_daily —— scripts/rebuild_market_daily.py --days 20000
  3. 涨跌停事件 limit_event   —— derive_limit_events.py 全量（2016+，依赖 st_history）
  4. 停牌区间 / 交易日完整性   —— derive_suspend_history.py
（st_history 来自公告与日K无关，无需重建）

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\rebuild_after_backfill.py
  .\\.update-venv\\Scripts\\python.exe scripts\\rebuild_after_backfill.py --skip-period   # 跳过最慢的周月K
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]

KLINE = os.path.join(ROOT, "data", "kline.db")
PY = sys.executable


def _ro(p):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def counts() -> dict:
    con = sqlite3.connect(_ro(KLINE), uri=True, timeout=60)
    out = {}
    try:
        for t in ("kline_weekly", "kline_monthly", "market_daily", "limit_event",
                  "suspend_history", "trade_day"):
            try:
                out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                out[t] = None
        for y in (1995, 2000, 2005, 2010, 2016):
            try:
                out[f"kline_{y}"] = con.execute(f"SELECT COUNT(*) FROM kline_{y}").fetchone()[0]
            except sqlite3.OperationalError:
                pass
        out["kline_20261026"] = con.execute(
            "SELECT COUNT(*) FROM kline_2026 WHERE date='20261026'").fetchone()[0]
    finally:
        con.close()
    return out


def run(step: str, cmd: list, timeout: int = 7200) -> bool:
    print(f"\n=== {step} ===")
    print("  $", " ".join(cmd))
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=ROOT, timeout=timeout)
        ok = p.returncode == 0
        print(f"  -> rc={p.returncode} ({time.time()-t0:.0f}s)")
        return ok
    except subprocess.TimeoutExpired:
        print(f"  -> TIMEOUT ({timeout}s)")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-period", action="store_true", help="跳过周/月K全量重建（最慢）")
    ap.add_argument("--skip-market", action="store_true")
    a = ap.parse_args()
    print("=== 重建前 ===")
    before = counts()
    for k, v in before.items():
        print(f"  {k:<16} {v:,}" if isinstance(v, int) else f"  {k}: {v}")

    ok_all = True
    if not a.skip_period:
        from data_manager import rebuild_period_kline  # noqa: E402
        t0 = time.time()
        print(f"\n=== 1. 周K/月K 全量重建（{len([])}）===")
        try:
            r = rebuild_period_kline(recent_days=0)
            print(f"  -> {r} ({time.time()-t0:.0f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"  -> FAIL {type(e).__name__}: {str(e)[:150]}")
            ok_all = False

    if not a.skip_market:
        ok_all &= run("2. 大盘情绪 market_daily 全量重建",
                      [PY, os.path.join("scripts", "rebuild_market_daily.py"), "--days", "20000"])

    ok_all &= run("3. 涨跌停事件 limit_event 全量重建",
                  [PY, os.path.join("scripts", "derive_limit_events.py"),
                   "--start", "2016", "--end", "2099"], timeout=3600)
    ok_all &= run("4. 停牌区间 + 交易日完整性重建",
                  [PY, os.path.join("scripts", "derive_suspend_history.py"), "--apply"],
                  timeout=3600)

    print("\n=== 重建后 ===")
    after = counts()
    for k, v in after.items():
        old = before.get(k)
        delta = "" if not isinstance(old, int) or not isinstance(v, int) else f"  (Δ {v-old:+,})"
        print(f"  {k:<16} {v:,}{delta}" if isinstance(v, int) else f"  {k}: {v}")
    print(f"\n结论: {'OK' if ok_all else '有步骤失败，看上面输出'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
