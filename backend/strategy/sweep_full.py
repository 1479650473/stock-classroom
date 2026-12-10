# -*- coding: utf-8 -*-
"""全历史退出策略标定（2020-06 ~ 2026-10，聚焦 10 组）

单组 342s，24 组全网格需 2.3 小时 → 聚焦到「2026 年扫描里出现方向性」的规则。
每组跑完立即落盘（可中途读取），末尾补 bootstrap CI。
"""
import json, os, sys, time
import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(BASE))
OUT = os.path.join(os.path.dirname(BASE), "output", "sim", "sweep_full.json")


def block_ci(rets, block=20, n=1500, seed=7):
    r = np.asarray([x for x in rets if np.isfinite(x)], float)
    if len(r) < 3 * block: return None
    rng = np.random.default_rng(seed)
    starts = np.arange(0, len(r) - block + 1)
    means = np.empty(n); nb = int(np.ceil(len(r) / block))
    for i in range(n):
        pick = rng.choice(starts, size=nb, replace=True)
        means[i] = np.concatenate([r[s:s + block] for s in pick])[:len(r)].mean()
    lo, hi = np.quantile(means, [0.025, 0.975])
    return {"mean": float(r.mean()), "ci_low": float(lo), "ci_high": float(hi)}


def save(payload):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


GRID = [
    ("baseline", {}),
    ("max_hold_40d", {"max_hold_days": 40}),
    ("max_hold_60d", {"max_hold_days": 60}),
    ("time_stop_40d", {"time_stop_days": 40, "time_stop_min_ret": 0.0}),
    ("take_profit_25", {"take_profit_pct": 0.25}),
    ("stop_loss_8", {"stop_loss_pct": 0.08}),
    ("trailing_15", {"trailing_stop_pct": 0.15}),
    ("brake_3", {"market_brake_pct": 0.03}),
    ("combo_A", {"max_hold_days": 40, "take_profit_pct": 0.25, "market_brake_pct": 0.03}),
    ("combo_B", {"max_hold_days": 40, "stop_loss_pct": 0.08, "time_stop_days": 40,
                 "market_brake_pct": 0.03}),
]

def main():
    from backend.api.blueprints.research_v2 import _ctx, _contract_from
    from backend.strategy.portfolio_rebalance import RebalancePlanner
    from backend.strategy.daily_engine import ExitPolicy, run_daily
    from backend.strategy.metrics import compute_full_metrics
    START, END = "2020-06-01", "2026-10-30"
    frames, cfn = _ctx()
    c, name = _contract_from({"id": "F价值Tilt"}, cfn)
    planner = RebalancePlanner(c)
    payload = {"strategy": name, "start": START, "end": END,
               "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "status": "running", "results": []}
    save(payload)
    print("  策略 %s | %s ~ %s | 共 %d 组" % (name, START, END, len(GRID)), flush=True)
    base = None
    for i, (tag, kw) in enumerate(GRID, 1):
        t0 = time.time()
        led = run_daily(frames, c, START, END, ExitPolicy(**kw), planner=planner)
        nav = np.array(led["nav_n"], float)
        if len(nav) < 3: continue
        m = compute_full_metrics(list(nav), dates=led["dates"], freq_bars=1)
        rets = np.diff(nav) / nav[:-1]
        row = {"tag": tag, "params": kw,
               "total_return": round(float(nav[-1] / nav[0] - 1), 6),
               "max_drawdown": round(float(m.get("max_drawdown") or 0), 6),
               "sharpe": round(float(m.get("sharpe") or 0), 4),
               "annual_return": round(float(m.get("annual_return") or 0), 6),
               "n_trades": sum(len(e.get("trades") or []) for e in led["rebalance_log"]),
               "exit_stats": led.get("exit_stats") or {},
               "daily_ret_ci": block_ci(rets),
               "seconds": round(time.time() - t0, 1)}
        if tag == "baseline":
            base = row
            payload["baseline"] = row
        elif base:
            row["d_return_vs_base"] = round(row["total_return"] - base["total_return"], 6)
            row["d_mdd_vs_base"] = round(row["max_drawdown"] - base["max_drawdown"], 6)
            row["d_sharpe_vs_base"] = round(row["sharpe"] - base["sharpe"], 4)
        payload["results"].append(row)
        payload["done"] = i
        save(payload)
        print("  [%2d/%d] %-16s 收益=%+8.1f%% 回撤=%+7.2f%% 夏普=%5.2f  %3.0fs" % (
            i, len(GRID), tag, row["total_return"]*100,
            row["max_drawdown"]*100, row["sharpe"], row["seconds"]), flush=True)
    payload["status"] = "done"
    save(payload)
    print("\n  ✅ 完成 → %s" % OUT, flush=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())
