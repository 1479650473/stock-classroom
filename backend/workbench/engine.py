# -*- coding: utf-8 -*-
"""统一账户执行引擎（协议 v0）—— 唯一允许产出"账户收益"的实现。

原则：
  · 策略只给目标权重；引擎决定"能成交什么"。
  · T 收盘出信号 → T+1 开盘成交 → T+1 收盘估值。
  · 每笔成交/拒绝都落账；日终校验账户恒等式。
  · 纯函数：不读库、不联网。输入是已冻结的 panel/calendar/schedule。

对应文档：`docs/workbench/P0_PROTOCOL_v0.md` §2/§4/§5/§6/§8。
"""
from __future__ import annotations

from collections import defaultdict

from . import protocol as P
from .models import Bar, Fill, LedgerRow, Reject, RunResult, TargetPortfolio


class EngineError(ValueError):
    """引擎级错误（输入非法或口径被违反）。"""


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class MarketData:
    """引擎的只读市场视图：按 code 索引的 bar + 前收 + 可交易性集合。"""

    def __init__(self, bars: list[Bar], calendar: list[int],
                 universe: list | None = None,
                 suspended: set | None = None,
                 is_st: set | None = None,
                 bad_days: set | None = None,
                 listed_date: dict | None = None):
        self.calendar = [int(d) for d in sorted(calendar)]
        self.cal_set = set(self.calendar)
        self._cal_idx = {d: i for i, d in enumerate(self.calendar)}
        self.by_code: dict[str, dict[int, Bar]] = defaultdict(dict)
        for b in bars:
            code = P.norm_code(b.code)
            b.code = code
            self.by_code[code][int(b.date)] = b
        self.codes = sorted(self.by_code)
        self.universe = set(P.norm_code(c) for c in (universe or self.codes))
        self.suspended = {(P.norm_code(c), int(d)) for c, d in (suspended or set())}
        self.is_st = {(P.norm_code(c), int(d)) for c, d in (is_st or set())}
        self.bad_days = set(int(d) for d in (bad_days or set()))
        self.listed_date = {P.norm_code(k): int(v) for k, v in (listed_date or {}).items() if v}
        self._dates_by_code = {c: sorted(m) for c, m in self.by_code.items()}
        self._prev_close: dict[tuple[str, int], float] = {}
        for code, ds in self._dates_by_code.items():
            prev = None
            for d in ds:
                if prev is not None:
                    self._prev_close[(code, d)] = prev
                prev = self.by_code[code][d].close
        self.diag = {"missing_prev_close": 0, "mtm_stale_close": 0,
                     "listed_date_unknown": 0, "bad_trade_day_hits": 0,
                     "unsupported_corporate_action": 0, "price_out_of_range": 0}

    # ── 查询 ──
    def bar(self, code: str, date: int) -> Bar | None:
        return self.by_code.get(P.norm_code(code), {}).get(int(date))

    def prev_close(self, code: str, date: int):
        """该日之前最近一个有 bar 日的 close（停牌期间沿用，符合 A 股实践）。"""
        code = P.norm_code(code)
        v = self._prev_close.get((code, int(date)))
        if v is not None:
            return v
        return self.last_close(code, int(date) - 1)

    def last_close(self, code: str, date: int):
        """≤date 的最近 close（盯市用）；无则 None。"""
        code = P.norm_code(code)
        ds = self._dates_by_code.get(code, [])
        lo, hi, ans = 0, len(ds) - 1, None
        target = int(date)
        while lo <= hi:
            mid = (lo + hi) // 2
            if ds[mid] <= target:
                ans = ds[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        return self.by_code[code][ans].close if ans is not None else None

    def reset_diag(self):
        """每次 run 开始前重置诊断计数（保证同一个 MarketData 可复用、结果可复现）。"""
        for k in self.diag:
            self.diag[k] = 0
        return self

    def is_suspended(self, code: str, date: int) -> bool:
        return (P.norm_code(code), int(date)) in self.suspended

    def st(self, code: str, date: int) -> bool:
        return (P.norm_code(code), int(date)) in self.is_st

    def calendar_gap(self, d0: int, d1: int) -> int:
        """交易日间隔：日历内 index 差；任一日不在日历内则按 bisect 估计。"""
        import bisect
        i0 = self._cal_idx.get(int(d0))
        if i0 is None:
            i0 = max(0, bisect.bisect_right(self.calendar, int(d0)) - 1)
        i1 = self._cal_idx.get(int(d1))
        if i1 is None:
            i1 = max(0, bisect.bisect_right(self.calendar, int(d1)) - 1)
        return i1 - i0


class Account:
    """现金 + 持仓（持仓含总成本，用于已实现/未实现拆分与恒等式校验）。"""

    def __init__(self, cash: float):
        self.cash = float(cash)
        self.positions: dict[str, dict] = {}
        self.realized = 0.0
        self.fees = {"commission": 0.0, "transfer": 0.0, "stamp": 0.0}
        self.slippage = 0.0
        self.dividends = 0.0
        self.traded_notional = 0.0

    def qty(self, code: str) -> int:
        return int(self.positions.get(code, {}).get("qty", 0))

    def avg_cost(self, code: str) -> float:
        p = self.positions.get(code)
        if not p or p["qty"] <= 0:
            return 0.0
        return p["total_cost"] / p["qty"]

    def add_buy(self, code: str, qty: int, notional: float):
        p = self.positions.setdefault(code, {"qty": 0, "total_cost": 0.0})
        p["qty"] += qty
        p["total_cost"] += notional

    def remove_sell(self, code: str, qty: int, price: float) -> float:
        p = self.positions.get(code)
        if not p or p["qty"] < qty:
            raise EngineError(f"卖出超过持仓：{code} qty={qty} "
                              f"hold={p['qty'] if p else 0}")
        ac = p["total_cost"] / p["qty"]
        realized = (price - ac) * qty
        p["qty"] -= qty
        p["total_cost"] -= ac * qty
        if p["qty"] == 0:
            self.positions.pop(code, None)
        self.realized += realized
        return realized

    def bonus(self, code: str, ratio: float):
        """送转：股数按比例增加，总成本不变（均价下降）。"""
        p = self.positions.get(code)
        if not p or ratio <= 0:
            return
        add = int(p["qty"] * ratio)
        if add > 0:
            p["qty"] += add


def _check_fillable(md: MarketData, code: str, date: int, side: str):
    """返回 (ok, reason, context)。协议 §4.1 的唯一实现。"""
    code = P.norm_code(code)
    ctx = {"date": date, "side": side}
    if code not in md.universe:
        return False, "not_in_universe", ctx
    if date in md.bad_days:
        md.diag["bad_trade_day_hits"] += 1
        return False, "bad_trade_day", ctx
    if md.is_suspended(code, date):
        return False, "suspended", ctx
    bar = md.bar(code, date)
    if bar is None:
        return False, "no_bar", ctx
    prev = md.prev_close(code, date)
    if prev is None or prev <= 0:
        md.diag["missing_prev_close"] += 1
        return False, "no_prev_close", ctx
    pct = P.limit_pct(code, date, md.st(code, date))
    down, up = P.limit_prices(prev, pct)
    ctx.update({"prev_close": prev, "limit_up": up, "limit_down": down,
                "limit_pct": pct, "open": bar.open, "high": bar.high,
                "low": bar.low, "close": bar.close})
    ld = md.listed_date.get(code)
    if ld is None:
        md.diag["listed_date_unknown"] += 1
    elif date >= ld and md.calendar_gap(ld, date) < 5:
        return False, "new_listing_unsupported", ctx
    if P.is_one_word(bar.high, bar.low, prev):
        return False, "one_word_board", ctx
    if side == "buy" and bar.open >= up - P.LIMIT_EPS:
        return False, "limit_up_open", ctx
    if side == "sell" and bar.open <= down + P.LIMIT_EPS:
        return False, "limit_down_open", ctx
    return True, "", ctx


def run(md: MarketData, schedule: list[TargetPortfolio], start_date: int,
        end_date: int, initial_cash: float = P.INITIAL_CASH,
        slippage_bps: float = P.SLIPPAGE_BPS_CORE,
        corporate_actions: list | None = None,
        run_id: str = "") -> RunResult:
    """执行回测。schedule 的信号日必须在日历内；权重之和须 ≤ 1。"""
    sched = {int(t.signal_date): t for t in schedule}
    for d in sched:
        if d not in md.cal_set:
            raise EngineError(f"信号日 {d} 不在交易日历内")
        s = sum(float(v) for v in (sched[d].weights or {}).values())
        if s > 1.0 + 1e-6:
            raise EngineError(f"信号日 {d} 权重之和 {s:.6f} > 1")
    md.reset_diag()
    acct = Account(initial_cash)
    fills: list[Fill] = []
    rejects: list[Reject] = []
    ledger: list[LedgerRow] = []
    actions_on = defaultdict(list)
    for ev in (corporate_actions or []):
        actions_on[int(ev["ex_date"])].append(ev)

    trading_days = [d for d in md.calendar if start_date <= d <= end_date]
    if not trading_days:
        raise EngineError("区间内无交易日")

    pending: TargetPortfolio | None = None
    day = {"notional": defaultdict(float), "slip": defaultdict(float),
           "fees": defaultdict(lambda: {"commission": 0.0, "transfer": 0.0, "stamp": 0.0}),
           "n_fills": defaultdict(int), "n_rejects": defaultdict(int)}

    for d in trading_days:
        # A) 公司行动（除权日，开盘前生效）
        for ev in actions_on.get(d, []):
            code = P.norm_code(ev["code"])
            if code not in acct.positions:
                continue
            if float(ev.get("allotment_ratio") or 0) > 0:
                md.diag["unsupported_corporate_action"] += 1
                continue
            dps = float(ev.get("dividend_per_share") or 0)
            psb = float(ev.get("per_share_bonus") or 0)
            if dps > 5 or psb > 5:            # 单位异常防御（DECISIONS D1）
                md.diag["unsupported_corporate_action"] += 1
                continue
            if dps > 0:
                cash_div = acct.qty(code) * dps
                acct.cash += cash_div
                acct.dividends += cash_div
            if psb > 0:
                acct.bonus(code, psb)

        # B) 执行上一交易日收盘产生的计划
        if pending is not None:
            _execute_plan(md, acct, pending, d, slippage_bps, fills, rejects, day)
            pending = None

        # C) 收盘盯市
        mv = 0.0
        for code, p in list(acct.positions.items()):
            px = md.last_close(code, d)
            if px is None:
                md.diag["mtm_stale_close"] += 1
                px = acct.avg_cost(code)
            mv += p["qty"] * px
        nav = acct.cash + mv
        if acct.cash < -P.ACCOUNT_TOL:
            raise EngineError(f"{d} 现金为负：{acct.cash:.6f}")
        f = day["fees"][d]
        ledger.append(LedgerRow(
            date=d, cash=round(acct.cash, 6), market_value=round(mv, 6),
            nav=round(nav, 6), n_positions=len(acct.positions),
            commission=round(f["commission"], 6), transfer=round(f["transfer"], 6),
            stamp=round(f["stamp"], 6), slippage=round(day["slip"][d], 6),
            turnover=round(day["notional"][d] / nav, 8) if nav else 0.0,
            n_fills=day["n_fills"][d], n_rejects=day["n_rejects"][d]))

        # D) 收盘后生成本期计划（次日开盘执行）
        if d in sched:
            pending = sched[d]

    if pending is not None:
        for code in (pending.weights or {}):
            rejects.append(Reject(fill_date=trading_days[-1],
                                  signal_date=pending.signal_date,
                                  code=P.norm_code(code), side="buy", want_qty=0,
                                  reason="plan_not_executed",
                                  context={"detail": "区间结束，计划未顺延（协议 §5）"}))
            day["n_rejects"][trading_days[-1]] += 1

    result = RunResult(
        run_id=run_id, protocol_version=P.PROTOCOL_VERSION,
        engine_version=P.ENGINE_VERSION, start_date=int(start_date),
        end_date=int(end_date), universe=sorted(md.universe),
        initial_cash=float(initial_cash), fills=fills, rejects=rejects,
        ledger=ledger,
        final_positions={c: int(p["qty"]) for c, p in acct.positions.items()},
        final_cash=round(acct.cash, 6))
    result.metrics = compute_metrics(result, initial_cash)
    result.diagnostics = dict(md.diag)
    result.invariants = check_invariants(result, acct, initial_cash, md)
    return result


def _execute_plan(md: MarketData, acct: Account, plan: TargetPortfolio, fill_date: int,
                  slippage_bps: float, fills: list, rejects: list, day: dict):
    """在 fill_date 开盘执行 plan。先卖后买（卖出释放现金）。"""
    signal_date = int(plan.signal_date)
    eq = acct.cash
    for code, p in acct.positions.items():
        px = md.last_close(code, signal_date) or acct.avg_cost(code)
        eq += p["qty"] * px
    if eq <= 0:
        return
    weights = {P.norm_code(k): float(v) for k, v in (plan.weights or {}).items()}
    fday = day["fees"][fill_date]

    def _reject(code, side, want, reason, ctx):
        rejects.append(Reject(fill_date, signal_date, code, side, want, reason, ctx))
        day["n_rejects"][fill_date] += 1

    def _px_range_ok(bar, px) -> bool:
        if bar is None:
            return False
        lo, hi = float(bar.low), float(bar.high)
        return lo - P.LIMIT_EPS <= px <= hi + P.LIMIT_EPS

    # ── 1) 卖：降到目标数量（目标 0 = 清仓，允许零股）──
    for code in list(acct.positions):
        cur = acct.qty(code)
        ok, reason, ctx = _check_fillable(md, code, fill_date, "sell")
        if not ok:
            _reject(code, "sell", cur, reason, ctx)
            continue
        bar = md.bar(code, fill_date)
        ref_px = float(ctx["open"])
        tgt_notional = weights.get(code, 0.0) * eq
        tgt_qty = int(tgt_notional // (ref_px * P.LOT)) * P.LOT if tgt_notional > 0 else 0
        if tgt_qty >= cur:
            continue
        sell_qty = cur if tgt_qty == 0 else ((cur - tgt_qty) // P.LOT) * P.LOT
        if sell_qty <= 0:
            continue
        px = P.round_price(ref_px)
        if not _px_range_ok(bar, px):
            md.diag["price_out_of_range"] += 1
            _reject(code, "sell", sell_qty, "price_out_of_range", ctx)
            continue
        notional = sell_qty * px
        fee = P.fee_components(notional, "sell")
        slip = P.slippage_cash(notional, slippage_bps)
        acct.cash += notional - fee["commission"] - fee["transfer"] - fee["stamp"] - slip
        for k in ("commission", "transfer", "stamp"):
            acct.fees[k] += fee[k]
            fday[k] += fee[k]
        acct.slippage += slip
        acct.remove_sell(code, sell_qty, px)
        acct.traded_notional += notional
        day["notional"][fill_date] += notional
        day["slip"][fill_date] += slip
        day["n_fills"][fill_date] += 1
        fills.append(Fill(fill_date, signal_date, code, "sell", sell_qty, px,
                          round(notional, 6), fee["commission"], fee["transfer"],
                          fee["stamp"], round(slip, 10), round(acct.cash, 6),
                          reason="rebalance" if tgt_qty > 0 else "exit_to_zero"))

    # ── 2) 买：补到目标数量 ──
    for code, w in sorted(weights.items()):
        if w <= 0:
            continue
        ok, reason, ctx = _check_fillable(md, code, fill_date, "buy")
        if not ok:
            _reject(code, "buy", 0, reason, ctx)
            continue
        bar = md.bar(code, fill_date)
        ref_px = float(ctx["open"])
        tgt_qty = int((w * eq) // (ref_px * P.LOT)) * P.LOT
        delta = tgt_qty - acct.qty(code)
        if delta <= 0:
            continue
        px = P.round_price(ref_px)
        if not _px_range_ok(bar, px):
            md.diag["price_out_of_range"] += 1
            _reject(code, "buy", delta, "price_out_of_range", ctx)
            continue
        cap = P.max_affordable_qty(acct.cash, px, slippage_bps)
        qty = min(delta, cap)
        qty = (qty // P.LOT) * P.LOT
        if qty <= 0:
            _reject(code, "buy", delta,
                    "insufficient_cash" if cap == 0 else "lot_rounding_to_zero", ctx)
            continue
        notional = qty * px
        fee = P.fee_components(notional, "buy")
        slip = P.slippage_cash(notional, slippage_bps)
        acct.cash -= notional + fee["commission"] + fee["transfer"] + slip
        for k in ("commission", "transfer", "stamp"):
            acct.fees[k] += fee[k]
            fday[k] += fee[k]
        acct.slippage += slip
        acct.add_buy(code, qty, notional)
        acct.traded_notional += notional
        day["notional"][fill_date] += notional
        day["slip"][fill_date] += slip
        day["n_fills"][fill_date] += 1
        fills.append(Fill(fill_date, signal_date, code, "buy", qty, px,
                          round(notional, 6), fee["commission"], fee["transfer"],
                          0.0, round(slip, 10), round(acct.cash, 6),
                          reason="rebalance"))


def compute_metrics(result: RunResult, initial_cash: float) -> dict:
    """协议 §8 的唯一指标实现。所有定义写进 definitions，禁止报告层重算。"""
    import math
    navs = [r.nav for r in result.ledger]
    out = {"definitions": {
        "nav": "逐日 close 盯市：cash + Σqty×close",
        "annualized": "(nav_end/nav_start)^(252/n_trading_days) - 1",
        "mdd": "逐日 nav 上 min(nav/cummax(nav)-1)",
        "turnover": "单边成交额 / 当日 nav；报告取均值",
        "excess": "策略年化 - 基准年化（bench_definition=equal_weight_rebalance）",
        "metric_definition_version": "wb-metrics-v0",
    }}
    if len(navs) < 2:
        out.update({"total_return": 0.0, "annualized": 0.0, "mdd": 0.0,
                    "n_days": len(navs),
                    "final_nav": navs[-1] if navs else initial_cash})
        return out
    nav0, nav1, n = navs[0], navs[-1], len(navs)
    total = nav1 / nav0 - 1.0
    ann = (nav1 / nav0) ** (252.0 / n) - 1.0
    peak, mdd = navs[0], 0.0
    for v in navs:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, n)]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    std = math.sqrt(var)
    sharpe = (mean / std * math.sqrt(252.0)) if std > 0 else 0.0
    fees = sum(r.commission + r.transfer + r.stamp for r in result.ledger)
    slip = sum(r.slippage for r in result.ledger)
    out.update({
        "total_return": round(total, 8), "annualized": round(ann, 8),
        "mdd": round(mdd, 8), "sharpe": round(sharpe, 6), "n_days": n,
        "final_nav": round(nav1, 6), "initial_cash": round(initial_cash, 6),
        "mean_turnover": round(sum(r.turnover for r in result.ledger) / n, 8),
        "fees_total": round(fees, 6), "slippage_total": round(slip, 6),
        "n_fills": len(result.fills), "n_rejects": len(result.rejects),
    })
    return out


def check_invariants(result: RunResult, acct: Account, initial_cash: float,
                     md: MarketData) -> dict:
    """账户恒等式与一致性断言（协议 §5）。"""
    nav_last = result.ledger[-1].nav if result.ledger else initial_cash
    mv = nav_last - acct.cash
    unrealized = mv - sum(p["total_cost"] for p in acct.positions.values())
    costs = sum(acct.fees.values()) + acct.slippage
    lhs = nav_last - initial_cash
    rhs = acct.realized + unrealized - costs + acct.dividends
    price_ok = True
    for f in result.fills:
        bar = md.bar(f.code, f.fill_date)
        if bar is None:
            price_ok = False
            break
        if not (float(bar.low) - P.LIMIT_EPS <= f.price <= float(bar.high) + P.LIMIT_EPS):
            price_ok = False
            break
    inv = {
        "nav_identity": {"lhs": round(lhs, 8), "rhs": round(rhs, 8),
                         "diff": round(lhs - rhs, 8),
                         "ok": abs(lhs - rhs) <= 1e-6 * max(1.0, abs(lhs))},
        "cash_non_negative": {"final_cash": round(acct.cash, 8),
                              "ok": acct.cash >= -P.ACCOUNT_TOL},
        "positions_non_negative": {"ok": all(p["qty"] >= 0
                                             for p in acct.positions.values())},
        "fills_positive_qty": {"ok": all(f.qty > 0 for f in result.fills)},
        "fill_price_in_range": {"ok": price_ok},
        "rejects_known_reason": {"ok": all(r.reason in P.REJECT_REASONS
                                           for r in result.rejects)},
        "realized": round(acct.realized, 6),
        "unrealized": round(unrealized, 6),
        "fees_and_slip": round(costs, 6),
        "dividends": round(acct.dividends, 6),
    }
    inv["all_ok"] = all(v.get("ok", True) for v in inv.values()
                        if isinstance(v, dict))
    return inv
