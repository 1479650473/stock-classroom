# -*- coding: utf-8 -*-
"""P2 跨入口验收案例：3 只证券 × 12 个交易日，含全部关键约束。

手工核算覆盖：
  · 买不到：000002 在 20240103 开盘涨停 → limit_up_open
  · 买不到：300003 在 20240103 一字板（high==low，+9.89%）→ one_word_board
  · 买不到：000002 在 20240110 停牌（无 bar）→ suspended
  · 卖不掉：600001 在 20240116 开盘跌停 → limit_down_open（期末仍持有）
  · 最低佣金：600001 买入 30,000 元，佣金 4.80 < 5 → 实收 5.00
  · 整手约束：所有买入为 100 股整数倍
  · 现金约束：第二次调仓时按可用现金缩量
  · 滑点单列：每笔 notional×5bp，买入卖出各收一次，**不进成交价**
  · 账户恒等式：nav - 初始 = 已实现 + 未实现 - 费用 - 滑点 + 分红

期望值全部来自**逐步手算**（见 docs/workbench/P2_ACCEPTANCE.md），
由本模块以字面量固化；引擎输出必须逐项相等。
"""
from __future__ import annotations

import os

from . import adapters, engine, panel, protocol as P, runner, util
from .engine import MarketData
from .models import Bar, TargetPortfolio

A, B, C = "600001", "000002", "300003"
CAL = [20240102, 20240103, 20240104, 20240105, 20240108, 20240109,
       20240110, 20240111, 20240112, 20240115, 20240116, 20240117]

# (code, date) -> (open, high, low, close)；缺口 = 停牌/无数据
_FIXTURE_BARS = {
    (A, 20240102): (10.00, 10.10, 9.90, 10.00),
    (A, 20240103): (10.00, 10.20, 9.95, 10.10),
    (A, 20240104): (10.10, 10.25, 10.05, 10.20),
    (A, 20240105): (10.20, 10.30, 10.10, 10.25),
    (A, 20240108): (10.25, 10.35, 10.15, 10.30),
    (A, 20240109): (10.30, 10.40, 10.20, 10.35),
    (A, 20240110): (10.40, 10.50, 10.30, 10.45),
    (A, 20240111): (10.45, 10.55, 10.35, 10.50),
    (A, 20240112): (10.50, 10.60, 10.40, 10.55),
    (A, 20240115): (10.55, 10.65, 10.45, 10.60),
    (A, 20240116): (9.54, 9.80, 9.54, 9.60),      # 开盘跌停（前收 10.60 × 0.9）
    (A, 20240117): (9.65, 9.75, 9.55, 9.70),

    (B, 20240102): (10.90, 11.00, 10.80, 10.90),
    (B, 20240103): (11.99, 11.99, 11.50, 11.60),  # 开盘涨停（前收 10.90 × 1.1）
    (B, 20240104): (11.60, 11.70, 11.50, 11.65),
    (B, 20240105): (11.65, 11.75, 11.55, 11.70),
    (B, 20240108): (11.70, 11.80, 11.60, 11.75),
    (B, 20240109): (11.75, 11.85, 11.65, 11.80),
    # 20240110 停牌（无 bar）
    (B, 20240111): (11.80, 11.90, 11.70, 11.85),
    (B, 20240112): (11.85, 11.95, 11.75, 11.90),
    (B, 20240115): (11.90, 12.00, 11.80, 11.95),
    (B, 20240116): (10.76, 11.00, 10.76, 10.85),  # 开盘跌停
    (B, 20240117): (10.76, 10.90, 10.70, 10.85),

    (C, 20240102): (18.20, 18.40, 18.00, 18.20),
    (C, 20240103): (20.00, 20.00, 20.00, 20.00),  # 一字板（+9.89%）
    (C, 20240104): (20.00, 20.50, 19.50, 20.20),
    (C, 20240105): (20.20, 20.60, 20.00, 20.40),
    (C, 20240108): (20.40, 20.80, 20.20, 20.60),
    (C, 20240109): (20.60, 21.00, 20.40, 20.80),
    (C, 20240110): (20.80, 21.20, 20.60, 21.00),
    (C, 20240111): (21.00, 21.40, 20.80, 21.20),
    (C, 20240112): (21.20, 21.60, 21.00, 21.40),
    (C, 20240115): (21.40, 21.80, 21.20, 21.60),
    (C, 20240116): (21.60, 22.00, 21.40, 21.80),
    (C, 20240117): (21.80, 22.20, 21.60, 22.00),
}

UNIVERSE = [A, B, C]
SUSPENDED = [(B, 20240110)]
SCHEDULE = [
    TargetPortfolio(20240102, {A: 0.30, B: 0.30, C: 0.40}, note="build"),
    TargetPortfolio(20240109, {A: 0.20, B: 0.30, C: 0.50}, note="rebalance"),
    TargetPortfolio(20240115, {}, note="exit_all"),
]
INITIAL_CASH = 100_000.0
SLIPPAGE_BPS = 5.0

# ── 手工核算的期望值（逐笔）──
EXPECTED_FILLS = [
    {"fill_date": 20240103, "signal_date": 20240102, "code": A, "side": "buy",
     "qty": 3000, "price": 10.00, "notional": 30000.00,
     "commission": 5.00, "transfer": 0.30, "stamp": 0.00, "slippage": 15.00},
    {"fill_date": 20240110, "signal_date": 20240109, "code": A, "side": "sell",
     "qty": 1100, "price": 10.40, "notional": 11440.00,
     "commission": 5.00, "transfer": 0.11, "stamp": 5.72, "slippage": 5.72},
    {"fill_date": 20240110, "signal_date": 20240109, "code": C, "side": "buy",
     "qty": 2400, "price": 20.80, "notional": 49920.00,
     "commission": 7.99, "transfer": 0.50, "stamp": 0.00, "slippage": 24.96},
    {"fill_date": 20240116, "signal_date": 20240115, "code": C, "side": "sell",
     "qty": 2400, "price": 21.60, "notional": 51840.00,
     "commission": 8.29, "transfer": 0.52, "stamp": 25.92, "slippage": 25.92},
]

EXPECTED_REJECTS = [
    {"fill_date": 20240103, "code": B, "side": "buy", "reason": "limit_up_open"},
    {"fill_date": 20240103, "code": C, "side": "buy", "reason": "one_word_board"},
    {"fill_date": 20240110, "code": B, "side": "buy", "reason": "suspended"},
    {"fill_date": 20240116, "code": A, "side": "sell", "reason": "limit_down_open"},
]

# 逐日净值（手算；见 docs/workbench/P2_ACCEPTANCE.md 的算术过程）
EXPECTED_NAV = {
    20240102: 100_000.00,
    20240103: 100_279.70,
    20240104: 100_579.70,
    20240105: 100_729.70,
    20240108: 100_879.70,
    20240109: 101_029.70,
    20240110: 101_704.70,
    20240111: 102_279.70,
    20240112: 102_854.70,
    20240115: 103_429.70,
    20240116: 101_469.05,
    20240117: 101_659.05,
}
EXPECTED_FINAL = {"cash": 83_229.05, "positions": {A: 1900},
                  "nav": 101_659.05}


def build_inputs() -> panel.PanelInputs:
    bars = [Bar(code=c, date=d, open=o, high=h, low=l, close=cl)
            for (c, d), (o, h, l, cl) in sorted(_FIXTURE_BARS.items())]
    return panel.PanelInputs(
        bars=bars, calendar=list(CAL), universe=list(UNIVERSE),
        suspended=list(SUSPENDED), is_st=[], bad_days=[], listed_date={},
        corporate_actions=[], schedule=[TargetPortfolio(t.signal_date, dict(t.weights), t.note)
                                       for t in SCHEDULE],
        source={"mode": "fixture", "fixture": "acceptance-v1"})


def market_data() -> MarketData:
    return build_inputs().market_data()


def run_fixture() -> object:
    md = market_data()
    return engine.run(md, build_inputs().schedule, CAL[0], CAL[-1],
                      initial_cash=INITIAL_CASH, slippage_bps=SLIPPAGE_BPS,
                      corporate_actions=[], run_id="acceptance-direct")


# ══════════════════════════════════════════════════════════════════
# 校验
# ══════════════════════════════════════════════════════════════════
def check_hand_computed(result) -> dict:
    out = {"fills": {"ok": True, "diffs": []},
           "rejects": {"ok": True, "diffs": []},
           "nav": {"ok": True, "diffs": []},
           "final": {"ok": True, "diffs": []},
           "invariants": {"ok": bool(result.invariants.get("all_ok")),
                          "detail": result.invariants}}
    got_fills = [runner._fill_dict(f) for f in result.fills]
    if len(got_fills) != len(EXPECTED_FILLS):
        out["fills"]["ok"] = False
        out["fills"]["diffs"].append(f"笔数 {len(got_fills)} != {len(EXPECTED_FILLS)}")
    for i, exp in enumerate(EXPECTED_FILLS):
        if i >= len(got_fills):
            break
        got = got_fills[i]
        for k, v in exp.items():
            if isinstance(v, float):
                if abs(float(got[k]) - v) > 1e-6:
                    out["fills"]["ok"] = False
                    out["fills"]["diffs"].append(f"[{i}] {k}: got {got[k]} exp {v}")
            elif got[k] != v:
                out["fills"]["ok"] = False
                out["fills"]["diffs"].append(f"[{i}] {k}: got {got[k]} exp {v}")
    got_rej = [{"fill_date": r.fill_date, "code": r.code, "side": r.side, "reason": r.reason}
               for r in result.rejects]
    if got_rej != EXPECTED_REJECTS:
        out["rejects"]["ok"] = False
        out["rejects"]["diffs"].append(f"got {got_rej} exp {EXPECTED_REJECTS}")
    nav = {r.date: r.nav for r in result.ledger}
    for d, exp in EXPECTED_NAV.items():
        got = nav.get(d)
        if got is None or abs(float(got) - exp) > 1e-6:
            out["nav"]["ok"] = False
            out["nav"]["diffs"].append(f"{d}: got {got} exp {exp}")
    fin = {"cash": result.final_cash,
           "positions": {k: v for k, v in result.final_positions.items() if v > 0},
           "nav": nav.get(CAL[-1])}
    for k, exp in EXPECTED_FINAL.items():
        got = fin[k]
        if isinstance(exp, float):
            if abs(float(got) - exp) > 1e-6:
                out["final"]["ok"] = False
                out["final"]["diffs"].append(f"{k}: got {got} exp {exp}")
        elif got != exp:
            out["final"]["ok"] = False
            out["final"]["diffs"].append(f"{k}: got {got} exp {exp}")
    out["all_ok"] = all(v["ok"] for k, v in out.items() if k != "invariants") \
        and out["invariants"]["ok"]
    return out


def check_adapter_parity() -> dict:
    """三种适配器在相同分数下必须产出相同目标组合与相同账本。"""
    md = market_data()
    codes = [A, B, C]
    dates = [20240102, 20240109, 20240115]
    scores = {d: {c: 1.0 for c in codes} for d in dates}
    sched_a = adapters.factor_adapter(scores, top_k=3)
    sched_b = adapters.stored_model_adapter(
        {"weight_version": "fixture-m1", "feature_version": "fixture-f1",
         "as_of": 20240102, "scores": scores}, top_k=3)
    sched_c = adapters.rule_adapter({}, dates, codes, rule="equal_weight")
    digs = [util.digest_obj([(t.signal_date, sorted(t.weights.items()))
                             for t in s]) for s in (sched_a, sched_b, sched_c)]
    res = []
    for s in (sched_a, sched_b, sched_c):
        r = engine.run(md, s, CAL[0], CAL[-1], initial_cash=INITIAL_CASH,
                       slippage_bps=SLIPPAGE_BPS, run_id="adapter-parity")
        res.append(runner.result_digest(r))
    return {"schedules_equal": len(set(digs)) == 1, "schedule_digests": digs,
            "results_equal": len(set(res)) == 1, "result_digests": res,
            "all_ok": len(set(digs)) == 1 and len(set(res)) == 1}


def check_entry_parity(workdir: str) -> dict:
    """页面 / 命令行 / Agent 三入口 → 同一规范化成交与账本。"""
    fixture_dir = os.path.join(workdir, "fixture")
    os.makedirs(fixture_dir, exist_ok=True)
    panel.to_archive(build_inputs(), fixture_dir)
    payload = {
        "kind": "backtest", "strategy_version": "fixture-equal-weight-v1",
        "start_date": CAL[0], "end_date": CAL[-1], "universe": list(UNIVERSE),
        "pool_id": "explicit",
        "schedule": [{"signal_date": t.signal_date,
                      "weights": {k: v for k, v in t.weights.items()},
                      "note": t.note} for t in SCHEDULE],
        "slippage_bps": SLIPPAGE_BPS, "initial_cash": INITIAL_CASH,
        "params": {"case": "acceptance-v1"}, "force": True,
        "inputs": {"mode": "archive", "archive_dir": fixture_dir},
    }
    kw = {"db_path": os.path.join(workdir, "wb.db"),
          "runs_root": os.path.join(workdir, "runs")}
    outs = {
        "ui": runner.submit_from_http(dict(payload), **kw),
        "cli": runner.submit_from_cli(dict(payload), **kw),
        "agent": runner.submit_from_agent(dict(payload), **kw),
    }
    digs = {k: v.get("result_digest") for k, v in outs.items()}
    arch = {k: v.get("archive_sha256") for k, v in outs.items()}
    snaps = {k: v.get("snapshot_id") for k, v in outs.items()}
    replay = {}
    for k, v in outs.items():
        replay[k] = runner.replay_run(v["run_dir"])
    return {
        "run_ids": {k: v["run_id"] for k, v in outs.items()},
        "result_digests": digs, "archive_digests": arch, "snapshot_ids": snaps,
        "results_equal": len(set(digs.values())) == 1,
        "archives_equal": len(set(arch.values())) == 1,
        "snapshots_equal": len(set(snaps.values())) == 1,
        "replay_all_equal": all(r.get("all_equal") for r in replay.values()),
        "replay": replay,
        "run_dirs": {k: v["run_dir"] for k, v in outs.items()},
        "all_ok": (len(set(digs.values())) == 1 and len(set(arch.values())) == 1
                   and len(set(snaps.values())) == 1
                   and all(r.get("all_equal") for r in replay.values())),
    }


def run_all(workdir: str) -> dict:
    result = run_fixture()
    hand = check_hand_computed(result)
    adapter_parity = check_adapter_parity()
    entry_parity = check_entry_parity(workdir)
    report = {
        "case": "P2 cross-entry acceptance v1",
        "protocol_version": P.PROTOCOL_VERSION,
        "engine_version": P.ENGINE_VERSION,
        "fixture": {"universe": UNIVERSE, "calendar": CAL,
                    "initial_cash": INITIAL_CASH, "slippage_bps": SLIPPAGE_BPS,
                    "n_bars": len(_FIXTURE_BARS)},
        "hand_computed": hand,
        "adapter_parity": adapter_parity,
        "entry_parity": entry_parity,
        "all_ok": hand["all_ok"] and adapter_parity["all_ok"] and entry_parity["all_ok"],
    }
    return report
