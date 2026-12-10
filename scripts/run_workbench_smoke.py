# -*- coding: utf-8 -*-
"""工作台真实数据冒烟：用主库 3 只票跑一次完整运行并做离线重放。

用法：.update-venv/Scripts/python.exe scripts/run_workbench_smoke.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.api.paths import DATA_DIR, KLINE_DB
from backend.workbench import protocol as P, runner, storage, util
from backend.workbench.adapters import rule_adapter
from backend.workbench.panel import connect_ro, load_bars, load_calendar

sys.stdout.reconfigure(encoding="utf-8")

CODES = ["600000", "600519", "000001"]
START, END = 20230701, 20231229
N_SIGNALS = 6


def pick_signal_dates(cal: list, n: int) -> list:
    """在日历上均匀取 n 个信号日（留出最后 25 个交易日给持有期）。"""
    usable = cal[:-25]
    if len(usable) <= n:
        return usable
    step = len(usable) // (n + 1)
    return [usable[i * step] for i in range(1, n + 1)]


def main() -> int:
    print(f"主库：{KLINE_DB}")
    con = connect_ro(KLINE_DB)
    try:
        cal, bad = load_calendar(con, START, END)
        bars = load_bars(con, CODES, START, END)
        print(f"交易日 {len(cal)}（残日 {len(bad)}）；bar 数 {len(bars)}")
        if len(cal) < 30 or not bars:
            print("数据不足，退出")
            return 2
        have = sorted({b.code for b in bars})
        print(f"有行情的代码：{have}")
        sig = pick_signal_dates(cal, N_SIGNALS)
        print(f"信号日：{sig}")
        by_code = {}
        for b in bars:
            by_code.setdefault(b.code, {})[b.date] = b
        sched = rule_adapter(by_code, sig, have, rule="equal_weight")
    finally:
        con.close()

    tmp = tempfile.mkdtemp(prefix="wb_smoke_")
    payload = {
        "kind": "backtest", "strategy_version": "smoke-equal-weight-3",
        "start_date": START, "end_date": END, "universe": have,
        "pool_id": "explicit-3",
        "schedule": [{"signal_date": t.signal_date, "weights": t.weights}
                     for t in sched],
        "slippage_bps": P.SLIPPAGE_BPS_CORE, "initial_cash": P.INITIAL_CASH,
        "params": {"case": "smoke"}, "with_benchmark": True,
        "force": True,
        "inputs": {"mode": "db"},
    }
    kw = {"db_path": os.path.join(tmp, "wb.db"),
          "runs_root": os.path.join(tmp, "runs"), "data_db": KLINE_DB}
    out = runner.submit_from_cli(payload, **kw)
    print("\n=== 运行结果 ===")
    m = (out["metrics"] or {}).get("strategy") or {}
    for k in ("total_return", "annualized", "mdd", "sharpe", "n_days",
              "final_nav", "mean_turnover", "fees_total", "slippage_total",
              "n_fills", "n_rejects"):
        if k in m:
            print(f"  {k}: {m[k]}")
    print(f"  snapshot: {out['snapshot_id']}")
    print(f"  run_id  : {out['run_id']}")
    print(f"  invariants.all_ok: {out['invariants']['all_ok']}")
    print(f"  diagnostics: {json.dumps(out['diagnostics'], ensure_ascii=False)}")

    rep = runner.replay_run(out["run_dir"])
    print(f"\n=== 离线重放 ===\n  all_equal: {rep['all_equal']}")
    if not rep["all_equal"]:
        for k, v in rep["files"].items():
            if not v["equal"]:
                print(f"  不一致: {k}: {v}")
        print(f"  archive_digest_equal: {rep['archive_digest_equal']}")

    con2 = storage.connect(kw["db_path"])
    try:
        storage.ensure_schema(con2)
        row = storage.get_run(con2, out["run_id"])
        print(f"\n=== 存储 ===\n  status={row['status']}  inputs={len(row['inputs'])}"
              f"  artifacts={len(row['artifacts'])}  metrics={len(row['metrics'])}"
              f"  events={len(row['events'])}")
    finally:
        con2.close()
    print(f"\n临时目录（可人工检查产物）：{tmp}")
    ok = out["invariants"]["all_ok"] and rep["all_equal"]
    print("\n冒烟结果：", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
