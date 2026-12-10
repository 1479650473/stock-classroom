# -*- coding: utf-8 -*-
"""退出策略参数标定 —— 单参数扫描 + 时间区块 bootstrap（2026-11-01）

## 为什么不是全网格
5 个参数 × 4 档 ≈ 500+ 组合，每组 ~37s → 5 小时以上，不现实。
先做**单参数扫描**（一次只改一个参数，其余关闭），回答"这个参数往哪个方向有效、是否超出噪音"；
确定方向后再做小规模组合网格（第二步）。

## 显著性
每组都算**时间区块 bootstrap** 的 95% CI（block=20）。判断标准：
  · 收益差异的 CI 不跨 0 才算"方向可信"
  · 否则只能说"在噪声范围内"
同时报最大回撤与夏普，因为退出规则的主要价值通常是**降回撤**而非提收益。

## 输出
`output/sim/exit_policy_sweep.json` + 控制台表格
"""
import json
import os
import sys
import time

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "scripts"))
sys.path.insert(0, os.path.dirname(BASE))  # 项目根（含 backend/）

OUT = os.path.join(BASE, "output", "sim", "exit_policy_sweep.json")


def block_ci(rets, block=20, n=1500, seed=7):
    r = np.asarray([x for x in rets if np.isfinite(x)], float)
    if len(r) < 3 * block:
        return None
    rng = np.random.default_rng(seed)
    starts = np.arange(0, len(r) - block + 1)
    means = np.empty(n)
    nb = int(np.ceil(len(r) / block))
    for i in range(n):
        pick = rng.choice(starts, size=nb, replace=True)
        means[i] = np.concatenate([r[s:s + block] for s in pick])[:len(r)].mean()
    lo, hi = np.quantile(means, [0.025, 0.975])
    return {"mean": float(r.mean()), "ci_low": float(lo), "ci_high": float(hi)}


def main():
    from backend.api.blueprints.research_v2 import _ctx, _contract_from
    from backend.strategy.portfolio_rebalance import RebalancePlanner
    from backend.strategy.daily_engine import ExitPolicy, run_daily
    from backend.strategy.metrics import compute_full_metrics

    START, END = "2026-01-01", "2026-10-28"
    frames, cfn = _ctx()
    c, name = _contract_from({"id": "F价值Tilt"}, cfn)
    planner = RebalancePlanner(c)
    print(f"  策略 {name} | {START} ~ {END} | 调仓 {c.rebalance_bars} 日", flush=True)

    # 单参数扫描表（0/None = 关闭）
    grid = []
    for v in (None, 0.05, 0.08, 0.12, 0.15):
        grid.append((f"stop_loss={v}", {"stop_loss_pct": v}))
    for v in (None, 0.08, 0.10, 0.15):
        grid.append((f"trailing={v}", {"trailing_stop_pct": v}))
    for v in (None, 0.15, 0.25, 0.40):
        grid.append((f"take_profit={v}", {"take_profit_pct": v}))
    for v in (None, 10, 20, 40):
        grid.append((f"time_stop={v}d", {"time_stop_days": v, "time_stop_min_ret": 0.0}))
    for v in (None, 40, 60):
        grid.append((f"max_hold={v}d", {"max_hold_days": v}))
    for v in (None, 0.02, 0.03, 0.05):
        grid.append((f"market_brake={v}", {"market_brake_pct": v}))

    results = []
    for tag, kw in grid:
        t0 = time.time()
        pol = ExitPolicy(**kw)
        led = run_daily(frames, c, START, END, pol, planner=planner)
        nav = np.array(led["nav_n"], float)
        if len(nav) < 3:
            continue
        m = compute_full_metrics(list(nav), dates=led["dates"], freq_bars=1)
        rets = np.diff(nav) / nav[:-1]
        ci = block_ci(rets)
        row = {
            "tag": tag, "params": kw,
            "total_return": round(float(nav[-1] / nav[0] - 1), 6),
            "max_drawdown": round(float(m.get("max_drawdown") or 0), 6),
            "sharpe": round(float(m.get("sharpe") or 0), 4),
            "n_trades": sum(len(e.get("trades") or []) for e in led["rebalance_log"]),
            "exit_stats": led.get("exit_stats") or {},
            "daily_ret_ci": ci,
            "seconds": round(time.time() - t0, 1),
        }
        results.append(row)
        print("  %-22s 收益=%+7.2f%% 回撤=%+7.2f%% 夏普=%5.2f 成交=%4d  %.0fs" % (
            tag, row["total_return"] * 100, row["max_drawdown"] * 100,
            row["sharpe"], row["n_trades"], row["seconds"]), flush=True)

    # 基准 = 无规则（第一组 stop_loss=None 即全关）
    base = next((r for r in results if r["tag"] == "stop_loss=None"), None)
    if base:
        for r in results:
            r["d_return_vs_base"] = round(r["total_return"] - base["total_return"], 6)
            r["d_mdd_vs_base"] = round(r["max_drawdown"] - base["max_drawdown"], 6)
    payload = {"strategy": name, "start": START, "end": END,
               "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "baseline": base, "results": results,
               "note": "单参数扫描（一次只改一个，其余关闭）；CI 为日收益的时间区块 bootstrap"}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  ✅ 已写 {OUT}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
