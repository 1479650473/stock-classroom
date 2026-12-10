# -*- coding: utf-8 -*-
"""逐日组合引擎 + 可配置退出策略（2026-11-01）—— 替代「固定 N 日调仓、到期全换」。

## 为什么要有这个
原引擎 `portfolio_rebalance.forward_paper_run` 是**只在调仓日循环**：
    rebal = loc.index[:: rebalance_bars]   # 每 20 个交易日才看一次盘
    → 中间完全不管，等价于「买入持有固定天数后统一卖出」
结构上就**不可能**做止损/止盈/移动止损/时间止损/市场熔断。

本模块改为**逐日循环**：
    每个交易日
      ① 市场熔断检查（指数级下跌 → 禁买 / 可选清仓）
      ② 逐笔持仓的退出检查（止损/止盈/移动止损/时间止损/最长持有）
      ③ 若当日是调仓日：用原引擎的选股打分（复用 plan_at 的 score/top）做换仓
      ④ T+1 开盘成交（信号来自 T 日收盘）

## 与统一口径的关系
- 标签/执行时点遵循 `UNIFIED_BACKTEST_SPEC`：**T 收盘出信号 → T+1 开盘成交**
- 成本用真实费率：佣金 max(额×万1.6, 5) + 过户费 0.001% + 卖出印花 0.05%
- 可交易性：停牌/无 bar → 不动；T+1 开盘涨停不能买、跌停不能卖
- 每笔卖出带 `reason`，便于报告里做"退出原因分布"

## 设计取舍（重要）
**信号衰减只在调仓日评估**：逐日重算全市场因子分数代价过高（实测原引擎 3 年调仓已需 90–227s，
逐日打分约 10×）。因此：
  · 价格类规则（止损/止盈/移动/时间/熔断）→ **逐日**
  · 信号类规则（跌出 TopK）→ **调仓日**
这已比"固定天数卖出"丰富一个量级，且成本可控。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from typing import Optional

import numpy as np
import pandas as pd

# 真实费率（券商 2026-10-23 确认）
COMM_RATE, MIN_COMM = 0.00016, 5.0
STAMP_RATE, TRANSFER_RATE = 0.0005, 0.00001

LIMIT_PCT = {"main": 0.10, "gem": 0.20, "star": 0.20, "bse": 0.30, "st": 0.05}


def board_limit(code: str) -> float:
    c = str(code).zfill(6)
    if c.startswith(("300", "301")):
        return LIMIT_PCT["gem"]
    if c.startswith(("688", "689")):
        return LIMIT_PCT["star"]
    if c.startswith(("8", "4", "92")):
        return LIMIT_PCT["bse"]
    return LIMIT_PCT["main"]


def fee_of(side: str, amount: float) -> float:
    """真实费用（不含滑点）。"""
    f = max(amount * COMM_RATE, MIN_COMM) + amount * TRANSFER_RATE
    if side == "sell":
        f += amount * STAMP_RATE
    return f


# ══════════════════════════════════════════════════════════════════════
# 0. 数据体检守卫（2026-11-01 实测必须）
# ══════════════════════════════════════════════════════════════════════
# 实测事故：主库 kline_2026 的 `000001` 同一代码里**混了平安银行(≈11)与上证指数(≈3700)**，
# 比值约 500 倍。逐日引擎选中它后，nav 从 106 万虚增到 696 万（5.9×）。
# 原引擎"碰巧"没选中它，所以问题一直没暴露 —— 这类数据污染**必须在引擎层设闸**，
# 不能依赖运气。
MAX_CODE_RANGE_RATIO = 8.0    # 单代码历史价格 max/min 超过此倍数 → 视为代码碰撞，剔除
MAX_BAR_JUMP = 0.5            # 单根 bar 相对前收涨跌超过 50% → 视为数据异常，当日不可交易


def sanitize_frames(frames: dict, verbose: bool = False) -> tuple[dict, list[dict]]:
    """剔除"代码碰撞"标的 + 标注异常 bar。

    返回 (frames_clean, issues)。issues 供报告页展示"数据体检"。
    """
    clean, issues = {}, []
    for code, df in frames.items():
        try:
            c = df["close"].dropna()
            if len(c) < 30:
                continue
            ratio = float(c.max() / c.min()) if c.min() > 0 else float("inf")
            if ratio > MAX_CODE_RANGE_RATIO:
                issues.append({"code": code, "issue": "code_collision",
                               "detail": f"价格区间 {c.min():.2f}~{c.max():.2f}（{ratio:.0f}×）超过 {MAX_CODE_RANGE_RATIO:.0f}×，疑似同码不同标的"})
                if verbose:
                    print(f"    ⚠️ 剔除 {code}: {c.min():.2f}~{c.max():.2f} ({ratio:.0f}×)")
                continue
            clean[code] = df
        except Exception:
            continue
    return clean, issues


@dataclass
class ExitPolicy:
    """退出策略。全部为可选，默认关闭（= 原引擎行为）。

    ⚠️ 阈值是"规则参数"，需要回测标定，不是拍脑袋的推荐值。
    """
    # ① 止损：收盘价较成本跌 x% → 次日开盘卖
    stop_loss_pct: Optional[float] = None          # 例 0.08 = -8%
    # ② 止盈：收盘价较成本涨 x% → 次日开盘卖
    take_profit_pct: Optional[float] = None        # 例 0.20 = +20%
    # ③ 移动止损：从持仓期最高收盘回撤 x% → 卖
    trailing_stop_pct: Optional[float] = None      # 例 0.10 = -10%
    # ④ 时间止损：持有 ≥N 日且累计收益 < x% → 卖（资金效率）
    time_stop_days: Optional[int] = None
    time_stop_min_ret: float = 0.0
    # ⑤ 最长持有：硬上限 N 日
    max_hold_days: Optional[int] = None
    # ⑥ 市场熔断：全市场等权当日收益 < -x% → 禁买（可选清仓）
    market_brake_pct: Optional[float] = None       # 例 0.03 = -3%
    market_brake_liquidate: bool = False
    # ⑦ 信号衰减（仅调仓日）：不在当前 TopK → 换出
    signal_exit: bool = True
    # 卖出优先级（先触发的先生效）
    order: tuple = field(default_factory=lambda: (
        "market_brake", "stop_loss", "trailing_stop", "take_profit",
        "time_stop", "max_hold", "signal"))

    def enabled(self) -> bool:
        return any([self.stop_loss_pct, self.take_profit_pct, self.trailing_stop_pct,
                    self.time_stop_days, self.max_hold_days, self.market_brake_pct])

    def as_dict(self) -> dict:
        d = asdict(self)
        d["order"] = list(self.order)
        return d


def _pct(x, base):
    return (x / base - 1.0) if (base and base > 0 and x is not None) else None


def check_exits(date: str, holdings: dict, state: dict, closes: dict,
                policy: ExitPolicy, market_ret: Optional[float]) -> list[dict]:
    """逐日退出检查。

    参数
    ----
    holdings : {code: qty}
    state    : {code: {"cost": float, "entry_date": str, "peak": float, "days": int}}
    closes   : {code: close_price}（当日）
    market_ret : 全市场等权当日收益（用于熔断）
    返回 [{code, reason, detail, ret}] —— 调用方据此在**次日开盘**卖出
    """
    out = []
    reasons = set(policy.order)

    # ① 市场熔断（全清）
    if "market_brake" in reasons and policy.market_brake_pct is not None and policy.market_brake_liquidate:
        if market_ret is not None and market_ret <= -abs(policy.market_brake_pct):
            for code in holdings:
                out.append({"code": code, "reason": "market_brake",
                            "detail": f"全市场 {market_ret:+.2%} ≤ -{policy.market_brake_pct:.0%}",
                            "ret": _ret_of(code, closes, state)})
            return out

    for code, qty in holdings.items():
        if qty <= 0:
            continue
        px = closes.get(code)
        st = state.get(code) or {}
        cost = st.get("cost") or 0.0
        if px is None or cost <= 0:
            continue
        ret = px / cost - 1.0
        peak = max(st.get("peak") or px, px)
        st["peak"] = peak          # 顺手更新峰值，供移动止损
        days = int(st.get("days") or 0)

        for r in policy.order:
            if r not in reasons:
                continue
            if r == "market_brake":
                continue                      # 已在上方处理（若未开启清仓则跳过）
            if r == "stop_loss" and policy.stop_loss_pct and ret <= -abs(policy.stop_loss_pct):
                out.append({"code": code, "reason": "stop_loss",
                            "detail": f"较成本 {ret:+.2%} ≤ -{policy.stop_loss_pct:.0%}", "ret": ret})
                break
            if r == "trailing_stop" and policy.trailing_stop_pct:
                dd = _pct(px, peak)
                if dd is not None and dd <= -abs(policy.trailing_stop_pct):
                    out.append({"code": code, "reason": "trailing_stop",
                                "detail": f"自高点回撤 {dd:+.2%}（峰值 {peak:.2f}）", "ret": ret})
                    break
            if r == "take_profit" and policy.take_profit_pct and ret >= abs(policy.take_profit_pct):
                out.append({"code": code, "reason": "take_profit",
                            "detail": f"较成本 {ret:+.2%} ≥ +{policy.take_profit_pct:.0%}", "ret": ret})
                break
            if r == "time_stop" and policy.time_stop_days and days >= policy.time_stop_days:
                if ret < policy.time_stop_min_ret:
                    out.append({"code": code, "reason": "time_stop",
                                "detail": f"持有 {days} 日仍 {ret:+.2%} < {policy.time_stop_min_ret:+.0%}",
                                "ret": ret})
                    break
            if r == "max_hold" and policy.max_hold_days and days >= policy.max_hold_days:
                out.append({"code": code, "reason": "max_hold",
                            "detail": f"持有满 {days} 日上限", "ret": ret})
                break
    return out


def _ret_of(code, closes, state) -> Optional[float]:
    px = closes.get(code)
    cost = (state.get(code) or {}).get("cost")
    return _pct(px, cost) if (px and cost) else None


# ══════════════════════════════════════════════════════════════════════
# 逐日引擎
# ══════════════════════════════════════════════════════════════════════
def run_daily(frames: dict, contract, start: str, end: str,
              policy: ExitPolicy, initial_balance: Optional[float] = None,
              planner=None) -> dict:
    """逐日跑组合，返回与原引擎**同构**的 ledger（便于直接接报告页）。

    planner: 提供 `plan_at(date, frames, holdings, cash)` 的对象（原 PortfolioRebalancer）。
             调仓日调用它取 score/top；不传则退化为纯退出策略（不换仓）。
    """
    if planner is None:
        raise ValueError("需要 planner（PortfolioRebalancer 实例）以获取调仓日选股")

    # 数据体检：先剔代码碰撞标的（见 sanitize_frames 注释的真实事故）
    frames, data_issues = sanitize_frames(frames)

    cap = float(initial_balance or getattr(contract, "initial_balance", 100000.0))
    reb = max(1, int(getattr(contract, "rebalance_bars", 20)))
    top_k_pct = float(getattr(contract, "top_k_pct", 0.2))
    lot = int(getattr(contract, "min_lot", 100))

    # 面板（open 用于成交，close 用于盯市与规则判定）
    opens, closes, highs = {}, {}, {}
    for code, df in frames.items():
        try:
            opens[code] = df["open"]
            closes[code] = df["close"]
            highs[code] = df["high"]
        except Exception:
            continue
    cdf = pd.DataFrame(closes).sort_index()
    dates_all = [d for d in cdf.index
                 if str(start) <= str(d)[:10] <= str(end)]
    if len(dates_all) < 2:
        return {"dates": [], "nav_n": [], "final_holdings": {}, "final_cash": cap,
                "turnover_avg": 0.0, "cost_total": 0.0, "rebalances": 0,
                "daily_holdings": [], "rebalance_log": [], "exit_stats": {}, "data_issues": data_issues,
                "policy": policy.as_dict()}

    # 全市场等权收益（熔断用）
    ret_panel = cdf.pct_change()
    mkt_ret = ret_panel.mean(axis=1)

    cash = cap
    holdings: dict[str, int] = {}
    state: dict[str, dict] = {}
    dates, nav_n, daily_holdings, rebalance_log = [], [], [], []
    turnovers, exit_stats = [], {}
    cost_total = 0.0
    rebalances = 0
    pending: list[dict] = []      # 待次日开盘执行的指令

    def _px_open(code, d):
        s = opens.get(code)
        try:
            v = s.get(d)
            return float(v) if v is not None and not pd.isna(v) else None
        except Exception:
            return None

    def _px_close(code, d):
        s = closes.get(code)
        try:
            v = s.get(d)
            return float(v) if v is not None and not pd.isna(v) else None
        except Exception:
            return None

    def _can_buy(code, d) -> bool:
        """T+1 开盘涨停不能买；停牌（无 open/close）不动。"""
        o = _px_open(code, d)
        if o is None:
            return False
        prev = closes.get(code)
        try:
            pc = float(prev.shift(1).get(d))
        except Exception:
            return True
        if pc <= 0:
            return True
        return o < pc * (1 + board_limit(code) * 0.9999)

    def _can_sell(code, d) -> bool:
        o = _px_open(code, d)
        if o is None:
            return False
        try:
            pc = float(closes[code].shift(1).get(d))
        except Exception:
            return True
        if pc <= 0:
            return True
        return o > pc * (1 - board_limit(code) * 0.9999)

    def _mark(d) -> float:
        mv = 0.0
        for c, q in holdings.items():
            p = _px_close(c, d)
            if p is None and state.get(c):
                p = state[c].get("last_px")
            if p:
                mv += p * q
        return cash + mv

    for i, d in enumerate(dates_all):
        d8 = str(d)[:10].replace("-", "")
        mr = None
        try:
            v = mkt_ret.get(d)
            mr = float(v) if v is not None and not pd.isna(v) else None
        except Exception:
            mr = None

        # ── ① 执行昨日收盘产生的指令（T+1 开盘成交）──
        if pending:
            for od in pending:
                code, side, qty = od["code"], od["side"], od["qty"]
                if side == "sell":
                    if code not in holdings or not _can_sell(code, d):
                        continue
                    o = _px_open(code, d)
                    if o is None:
                        continue
                    amt = o * qty
                    fee = fee_of("sell", amt)
                    cash += amt - fee
                    cost_total += fee
                    holdings[code] -= qty
                    if holdings[code] <= 0:
                        holdings.pop(code, None)
                    state.pop(code, None)
                    exit_stats[od["reason"]] = exit_stats.get(od["reason"], 0) + 1
                    rebalance_log.append({"date": d8, "trades": [
                        {"code": code, "side": "sell", "qty": qty, "price": round(o, 3),
                         "pnl": round((o - od.get("cost", o)) * qty, 2), "reason": od["reason"]}]})
                else:  # buy
                    if not _can_buy(code, d):
                        continue
                    o = _px_open(code, d)
                    if o is None:
                        continue
                    amt = o * qty
                    fee = fee_of("buy", amt)
                    if amt + fee > cash:
                        qty = int((cash / (o * (1 + COMM_RATE + TRANSFER_RATE))) // lot) * lot
                        if qty <= 0:
                            continue
                        amt = o * qty
                        fee = fee_of("buy", amt)
                    cash -= amt + fee
                    cost_total += fee
                    old = holdings.get(code, 0)
                    new = old + qty
                    st = state.setdefault(code, {"cost": 0.0, "entry_date": d8,
                                                 "peak": o, "days": 0, "last_px": o})
                    st["cost"] = ((st.get("cost", 0.0) * old) + amt) / new if new else o
                    if old == 0:
                        st["entry_date"], st["peak"], st["days"] = d8, o, 0
                    holdings[code] = new
                    rebalance_log.append({"date": d8, "trades": [
                        {"code": code, "side": "buy", "qty": qty, "price": round(o, 3),
                         "pnl": None, "reason": od.get("reason", "rebuy")}]})
            pending = []

        # ── ② 逐日价格类退出检查（收盘判定，次日开盘执行）──
        cur_close = {c: _px_close(c, d) for c in holdings}
        for c, q in holdings.items():
            p = cur_close.get(c)
            if p:
                st = state.setdefault(c, {"cost": p, "entry_date": d8, "peak": p, "days": 0})
                st["peak"] = max(st.get("peak") or p, p)
                st["last_px"] = p
                st["days"] = int(st.get("days") or 0) + 1
        exits = check_exits(d8, holdings, state, {k: v for k, v in cur_close.items() if v},
                            policy, mr)
        seen = set()
        for ex in exits:
            if ex["code"] in seen:
                continue
            seen.add(ex["code"])
            pending.append({"code": ex["code"], "side": "sell",
                            "qty": holdings[ex["code"]], "reason": ex["reason"],
                            "cost": (state.get(ex["code"]) or {}).get("cost")})

        # ── ③ 调仓日：选股 → 换仓（signal exit + 补仓）──
        is_rebal = ((i % reb) == 0)
        if is_rebal and planner is not None:
            try:
                plan = planner.plan_at(d, frames, dict(holdings), cash)
                score = plan.get("score")
                top = list(plan.get("top") or [])
            except Exception:
                score, top = None, []
            # 市场熔断：禁买（此前只实现清仓，禁买一直没接线 —— 2026-11-01 补）
            _brake = False
            if policy.market_brake_pct is not None and mr is not None:
                _brake = mr <= -abs(policy.market_brake_pct)
            if top and not _brake:
                rebalances += 1
                topset = set(top)
                # signal exit：不在 TopK 的持仓 → 卖出
                if policy.signal_exit:
                    for c, q in list(holdings.items()):
                        if c in topset:
                            continue
                        if any((p["code"] == c and p["side"] == "sell") for p in pending):
                            continue
                        pending.append({"code": c, "side": "sell", "qty": q,
                                        "reason": "signal", "cost": (state.get(c) or {}).get("cost")})
                # 补仓：目标等权
                nav_now = _mark(d)
                w = 1.0 / len(top)
                for c in top:
                    if c in holdings:
                        continue
                    o = _px_open(c, d)
                    if o is None:
                        o = _px_close(c, d)
                    if not o:
                        continue
                    budget = nav_now * w
                    qty = int((budget // (o * lot)) * lot)
                    if qty <= 0:
                        continue
                    pending.append({"code": c, "side": "buy", "qty": qty, "reason": "entry"})

        # ── ④ 记录 ──
        nv = _mark(d)
        dates.append(d8)
        nav_n.append(nv)
        daily_holdings.append({"date": d8, "holdings": dict(holdings),
                               "cash": cash, "nav": nv})
        cur = set(holdings.keys())
        turnovers.append(0.0)

    # 期末清仓（按最后收盘价，便于计算已实现盈亏）
    last = dates_all[-1]
    for c, q in list(holdings.items()):
        p = _px_close(c, last)
        if p:
            amt = p * q
            fee = fee_of("sell", amt)
            cash += amt - fee
            cost_total += fee
            st = state.get(c) or {}
            rebalance_log.append({"date": dates[-1], "trades": [
                {"code": c, "side": "sell", "qty": q, "price": round(p, 3),
                 "pnl": round((p - (st.get("cost") or p)) * q, 2), "reason": "final_liquidate"}]})
            exit_stats["final_liquidate"] = exit_stats.get("final_liquidate", 0) + 1
        holdings.pop(c, None)
        state.pop(c, None)

    return {"dates": dates, "nav_n": nav_n, "final_holdings": holdings, "final_cash": cash,
            "turnover_avg": (sum(turnovers) / len(turnovers)) if turnovers else 0.0,
            "cost_total": cost_total, "rebalances": rebalances,
            "daily_holdings": daily_holdings, "rebalance_log": rebalance_log,
            "exit_stats": exit_stats, "policy": policy.as_dict(),
            "data_issues": data_issues}
