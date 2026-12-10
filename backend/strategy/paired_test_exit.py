# -*- coding: utf-8 -*-
"""配对显著性检验：baseline vs take_profit_25%（2026-11-01）

## 为什么必须做
全历史扫描里 `take_profit=25%` 看起来最好：收益 +16.4pp、回撤 +1.12pp、夏普 +0.104。
但"看起来最好"可能是**选择偏差**（我们在 10 组里挑最好的那组）。
上一版扫描的显著性列也标错了（用的是各规则自身收益 CI，不是**配对差** CI）。
本脚本做正确的检验：**逐日收益差的配对时间区块 bootstrap**。

## 检验设计
- 两组同一数据、同一策略、同一调仓周期，仅退出规则不同 → **配对**天然成立
- 差值序列 d_t = r_rule(t) − r_base(t)
- **时间区块**重抽（block=20）：相邻日收益相关，iid 重抽会低估方差
- 统计量：mean(d) 的 95% CI；同时算"d 的区间收益差"作为经济意义
- 判定：
    · CI 不跨 0 且中心 > 0 → **规则显著优于基准**
    · CI 跨 0 → 只能说"无证据"，不能宣称有效
- 额外做**分段稳定**：按年切分，看差值是否稳定为正（单年全正才更可信）

用法
    python backend/strategy/paired_test_exit.py
输出
    output/sim/paired_test_exit.json
"""
from __future__ import annotations

import json
import os
import sys
import time

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(BASE))
OUT = os.path.join(os.path.dirname(BASE), "output", "sim", "paired_test_exit.json")

START, END = "2020-06-01", "2026-10-30"
N_BOOT, BLOCK = 3000, 20


def block_bootstrap_diff(d, block=BLOCK, n=N_BOOT, seed=20261101):
    """配对差序列的时间区块 bootstrap（固定块长、有放回抽块）。"""
    d = np.asarray(d, float)
    d = d[np.isfinite(d)]
    T = len(d)
    if T < 3 * block:
        return None
    rng = np.random.default_rng(seed)
    starts = np.arange(0, T - block + 1)
    nb = int(np.ceil(T / block))
    means = np.empty(n)
    for i in range(n):
        pick = rng.choice(starts, size=nb, replace=True)
        means[i] = np.concatenate([d[s:s + block] for s in pick])[:T].mean()
    lo, hi = np.quantile(means, [0.025, 0.975])
    # 单侧：P(mean <= 0)
    p_le0 = float((means <= 0).mean())
    return {"mean_daily": float(d.mean()), "ci_low": float(lo), "ci_high": float(hi),
            "p_mean_le_0": p_le0, "n_days": int(T), "block": block, "n_boot": n,
            "annualized_diff": float(d.mean() * 252)}


def main():
    from backend.api.blueprints.research_v2 import _ctx, _contract_from
    from backend.strategy.portfolio_rebalance import RebalancePlanner
    from backend.strategy.daily_engine import ExitPolicy, run_daily
    from backend.strategy.metrics import compute_full_metrics

    frames, cfn = _ctx()
    c, name = _contract_from({"id": "F价值Tilt"}, cfn)
    planner = RebalancePlanner(c)
    cfgs = [("baseline", {}), ("take_profit_25", {"take_profit_pct": 0.25})]

    runs = {}
    for tag, kw in cfgs:
        t0 = time.time()
        led = run_daily(frames, c, START, END, ExitPolicy(**kw), planner=planner)
        nav = np.array(led["nav_n"], float)
        dates = led["dates"]
        rets = np.diff(nav) / nav[:-1]
        m = compute_full_metrics(list(nav), dates=dates, freq_bars=1)
        runs[tag] = {"dates": dates[1:], "rets": rets, "nav": nav,
                     "metrics": {"total_return": float(nav[-1] / nav[0] - 1),
                                 "max_drawdown": float(m.get("max_drawdown") or 0),
                                 "sharpe": float(m.get("sharpe") or 0)},
                     "seconds": round(time.time() - t0, 1)}
        print(f"  [{tag}] {runs[tag]['seconds']}s 收益={runs[tag]['metrics']['total_return']:+.2%} "
              f"回撤={runs[tag]['metrics']['max_drawdown']:+.2%} "
              f"夏普={runs[tag]['metrics']['sharpe']:.3f}", flush=True)

    b, r = runs["baseline"], runs["take_profit_25"]
    # 对齐日期（两组同数据同调仓，应完全对齐；仍做安全对齐）
    db = {d: i for i, d in enumerate(b["dates"])}
    common = [d for d in r["dates"] if d in db]
    rb = np.array([b["rets"][db[d]] for d in common], float)
    rr = np.array([r["rets"][[i for i, x in enumerate(r["dates"]) if x == d][0]] for d in common], float)
    d = rr - rb

    ci = block_bootstrap_diff(d)
    # 按年分段
    by_year = {}
    for i, dt in enumerate(common):
        y = str(dt)[:4]
        by_year.setdefault(y, []).append(d[i])
    seg = {y: {"n": len(v), "sum": float(np.nansum(v)),
               "mean": float(np.nanmean(v)) if v else None}
           for y, v in by_year.items()}

    verdict = "unknown"
    if ci:
        if ci["ci_low"] > 0:
            verdict = "rule_significantly_better"
        elif ci["ci_high"] < 0:
            verdict = "rule_significantly_worse"
        else:
            verdict = "no_evidence"

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "strategy": name, "start": START, "end": END,
        "runs": {k: {"metrics": v["metrics"], "seconds": v["seconds"]} for k, v in runs.items()},
        "paired_diff": ci,
        "by_year_diff": seg,
        "verdict": verdict,
        "note": ("配对差 = 规则日收益 − 基准日收益；时间区块 bootstrap(block=20, n=3000)。"
                 "CI 跨 0 即无证据，不能宣称有效。"),
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("\n  === 配对检验 ===")
    if ci:
        print(f"  日收益差均值 {ci['mean_daily']:+.6f}（年化 {ci['annualized_diff']:+.2%}）")
        print(f"  95% CI [{ci['ci_low']:+.6f}, {ci['ci_high']:+.6f}]  P(diff≤0)={ci['p_mean_le_0']:.4f}")
        print(f"  样本 {ci['n_days']} 天")
    print("  分年差值合计:")
    for y, v in sorted(seg.items()):
        print(f"    {y}: {v['sum']:+.4f}  ({v['n']} 天)")
    print(f"\n  裁决: {verdict}")
    print(f"  输出: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
