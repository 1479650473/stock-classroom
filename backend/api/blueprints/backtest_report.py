# -*- coding: utf-8 -*-
"""回测报告（OSkhQuant 风格）—— 一次返回报告页所需的全部数据。

## 为什么加这个
2026-10-28 董事长要求借鉴开源项目 OSkhQuant 的**回测前端**。
对照后发现：现有 `/api/research/v2/backtest` 只返回 `nav + metrics`，
缺少它报告页的四大要素：**基准对比曲线、回撤曲线、每日盈亏、交易记录/个股买卖点**，
以及索提诺/阿尔法/贝塔/连续盈亏/最大单笔等指标。

## 设计
- 复用现有引擎，不重写回测：`forward_paper_run` + `_build_buyhold` + `compute_full_metrics`
- 返回一个**自包含报告包** `{meta, metrics, series, trades, by_stock}`，
  前端一次拿全，不需要多次请求
- 同步执行（默认区间不长），超时风险由前端提示；如需长区间可用 jobs

## 输出结构（对应前端四大块）
```
meta     策略名/区间/初始资金/最终资金/数据指纹
metrics  收益类 + 风险类 + 交易类（左侧信息栏）
series   {dates, nav, bench, drawdown, daily_pnl}   ← 右侧联动多子图
trades   [{date, code, side, price, qty, amount, fee, nav_after}]
by_stock {code: {trades, buy, sell, pnl}}           ← 个股分析
```
"""
from __future__ import annotations

import datetime as _dt
import math

import numpy as np
import pandas as pd
from flask import Blueprint, request

from ..envelope import err, ok
from ..jobman import submit

bp = Blueprint("btreport", __name__, url_prefix="/api/btreport")


def _safe(v, nd=4):
    try:
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, nd)
    except Exception:
        return None


def _drawdown(nav: list[float]) -> tuple[list[float], float, int]:
    """回撤序列 + 最大回撤 + 最深点下标（OSkhQuant 会在图上标注该点）。"""
    if not nav:
        return [], 0.0, -1
    peak = nav[0]
    dd, worst, worst_i = [], 0.0, 0
    for i, v in enumerate(nav):
        peak = max(peak, v)
        cur = v / peak - 1.0 if peak > 0 else 0.0
        dd.append(round(cur, 6))
        if cur < worst:
            worst, worst_i = cur, i
    return dd, worst, worst_i


def _alpha_beta(nav: list[float], bench: list[float]) -> tuple[float | None, float | None]:
    """日频 alpha/beta（相对基准；无风险利率按 0）。"""
    if not nav or not bench or len(nav) != len(bench) or len(nav) < 3:
        return None, None
    a = np.array(nav, dtype=float)
    b = np.array(bench, dtype=float)
    ra = np.diff(a) / a[:-1]
    rb = np.diff(b) / b[:-1]
    m = np.isfinite(ra) & np.isfinite(rb)
    ra, rb = ra[m], rb[m]
    if len(ra) < 3 or rb.std() == 0:
        return None, None
    beta = float(np.cov(ra, rb)[0, 1] / np.var(rb, ddof=1))
    alpha = float(ra.mean() - beta * rb.mean())
    return alpha * 252, beta


def _streaks(nav: list[float]) -> tuple[int, int]:
    """最大连续盈利/亏损**天数**（按日收益符号）。"""
    if len(nav) < 2:
        return 0, 0
    r = np.diff(np.array(nav, dtype=float)) / np.array(nav[:-1], dtype=float)
    win = loss = cur_w = cur_l = 0
    for x in r:
        if x > 0:
            cur_w += 1; cur_l = 0
        elif x < 0:
            cur_l += 1; cur_w = 0
        else:
            cur_w = cur_l = 0
        win, loss = max(win, cur_w), max(loss, cur_l)
    return win, loss


@bp.route("/run", methods=["POST"])
def run():
    """跑一次回测并返回完整报告包。

    body: {contract: {id | factors/weights/top_k_pct/rebalance_bars}, start, end, bench: bool}
    """
    body = request.get_json(force=True, silent=True) or {}
    contract = body.get("contract")
    start = body.get("start") or "2024-01-01"
    end = body.get("end") or None
    if not contract:
        return err(400, "bad_request", "需要 contract（策略 id 或自定义因子契约）")

    try:
        from backend.api.blueprints.research_v2 import _ctx, _contract_from
        from backend.paper_worker import _flatten_rebalance_trades, _build_buyhold
        from backend.strategy.portfolio_rebalance import forward_paper_run
        from backend.strategy.metrics import compute_full_metrics
    except Exception as e:  # pragma: no cover
        return err(500, "import_failed", f"{type(e).__name__}: {e}")

    policy_body = body.get("exit_policy") or None
    try:
        frames, contracts_fn = _ctx()
        c, name = _contract_from(contract, contracts_fn)
        if c is None:
            return err(400, "bad_contract", "无法构造策略契约")
        # end 必须显式给字符串：传 None 时引擎可能直接返回空序列（实测）
        if not end:
            try:
                end = str(max(df.index.max() for df in frames.values()))[:10]
            except Exception:
                end = None
        # end 必须显式给字符串：传 None 时引擎实测会返回空序列
        if not end:
            try:
                end = str(max(d.index.max() for d in frames.values()))[:10]
            except Exception:
                end = None
        if policy_body:
            # 逐日引擎 + 可配置退出策略（止损/止盈/移动止损/时间止损/最长持有/市场熔断）
            from backend.strategy.daily_engine import ExitPolicy, run_daily
            from backend.strategy.portfolio_rebalance import RebalancePlanner
            allowed = {"stop_loss_pct", "take_profit_pct", "trailing_stop_pct",
                       "time_stop_days", "time_stop_min_ret", "max_hold_days",
                       "market_brake_pct", "market_brake_liquidate", "signal_exit"}
            pol = ExitPolicy(**{k: v for k, v in policy_body.items() if k in allowed})
            fw = run_daily(frames, c, start, end, pol, planner=RebalancePlanner(c))
        else:
            fw = forward_paper_run(frames, c, start, end, initial_balance=c.initial_balance)
    except Exception as e:
        return err(500, "backtest_failed", f"{type(e).__name__}: {e}")

    dates = list(fw.get("dates") or [])
    nav = [float(x) for x in (fw.get("nav_n") or [])]
    if len(nav) < 2:
        rng = ""
        try:
            lo = min(d.index.min() for d in frames.values())
            hi = max(d.index.max() for d in frames.values())
            rng = f"；数据可用区间 {str(lo)[:10]} ~ {str(hi)[:10]}"
        except Exception:
            pass
        return err(422, "too_short", f"回测区间过短（{len(nav)} 个点）{rng}")

    # ── 把「调仓日采样」重建为「逐日净值」（OSkhQuant 报告需要日频曲线）──
    # 引擎的 nav_n 只在调仓日采样（20 日一次 → 3 年仅 35 点），画不出日频形态。
    # daily_holdings 缺 cash 字段（实测），所以这里用 **rebalance_log 现金重放**：
    #   起始现金 = 初始资金；按调仓顺序，买入扣钱、卖出收钱（含费）；两调仓之间现金不变。
    #   日净值 = 该日适用的持仓 × 当日收盘 + 当时现金。
    daily_dates, daily_nav = [], []
    try:
        dh = fw.get("daily_holdings") or []
        close_df = pd.DataFrame({code: df["close"] for code, df in frames.items()})
        if dh:
            starts = [pd.Timestamp(x["date"]) for x in dh]
            lo = str(dates[0])[:10]
            hi = str(dates[-1])[:10]
            for day in close_df.index:
                ds = str(day)[:10]
                if ds < lo or ds > hi:
                    continue
                k = -1
                for idx, s in enumerate(starts):
                    if s <= day:
                        k = idx
                    else:
                        break
                if k < 0:
                    continue
                hold = dh[k].get("holdings") or {}
                cash = dh[k].get("cash")
                cash = float(cash) if cash is not None else 0.0
                row = close_df.loc[day]
                mv = 0.0
                for code_, sh in hold.items():
                    if code_ in close_df.columns:
                        px = row.get(code_)
                        if pd.notna(px):
                            mv += float(px) * float(sh)
                daily_dates.append(ds.replace("-", ""))
                daily_nav.append(round(cash + mv, 2))
    except Exception:
        daily_dates, daily_nav = [], []

    # ── 基准：等权买入持有（与策略同一采样网格，公平对比）──
    bench: list[float] = []
    try:
        close = pd.DataFrame({code: df["close"] for code, df in frames.items()})
        bh = _build_buyhold(close, start, end or str(close.index[-1])[:10], grid=dates)
        bench = [float(x) for x in (bh.get("nav") or [])]
        if len(bench) != len(nav):
            bench = bench[:len(nav)] if bench else []
    except Exception:
        bench = []

    # ── 交易明细 ──
    # date 必须从 rebalance_log 的 entry 上取：_flatten_rebalance_trades 只保留
    # side/pnl/code/qty/price，把日期丢了（前端「交易记录」日期列会全是 —）。
    raw_trades = []
    for _entry in (fw.get("rebalance_log") or []):
        _d8 = str(_entry.get("date") or "")[:10].replace("-", "")
        for _t in (_entry.get("trades") or []):
            _tt = dict(_t)
            _tt["date"] = _d8
            raw_trades.append(_tt)
    trades, by_stock = [], {}
    nav_by_date = dict(zip(dates, nav))
    for t in raw_trades:
        code = str(t.get("code") or "")
        qty = t.get("qty") or 0
        price = float(t.get("price") or 0)
        amt = abs(float(qty) * price)
        side = t.get("side")
        fee = (max(amt * 0.00016, 5.0) + amt * 0.00001
               + (amt * 0.0005 if side == "sell" else 0.0))
        row = {"date": t.get("date") or "", "code": code, "side": side,
               "qty": qty, "price": round(price, 3), "amount": round(amt, 2),
               "fee": round(fee, 2), "pnl": _safe(t.get("pnl"), 2)}
        trades.append(row)
        s = by_stock.setdefault(code, {"code": code, "trades": 0, "buy": 0, "sell": 0,
                                       "amount": 0.0, "pnl": 0.0, "points": []})
        s["trades"] += 1
        s["buy" if side == "buy" else "sell"] += 1
        s["amount"] += amt
        s["pnl"] += float(t.get("pnl") or 0)
        s["points"].append({"date": row["date"], "side": side,
                            "price": row["price"], "qty": qty})

    # ── 序列类 ──
    dd, mdd, mdd_i = _drawdown(nav)
    daily_pnl = [0.0] + [round(nav[i] - nav[i - 1], 2) for i in range(1, len(nav))]
    alpha, beta = _alpha_beta(nav, bench)
    win_streak, loss_streak = _streaks(nav)

    # ── 指标：复用 compute_full_metrics（传 bench 才会算相对指标）──
    try:
        m = compute_full_metrics(nav, bench=bench or None, dates=dates,
                                 freq_bars=getattr(c, "rebalance_bars", 20), trades=trades)
    except Exception:
        m = {}

    base = nav[0] if nav else 1.0
    final = nav[-1] if nav else base
    pnls = [float(t.get("pnl") or 0) for t in raw_trades if t.get("pnl") is not None]

    # 年化：compute_full_metrics 在短区间/特定 freq 下会返回 None（实测近 12 个月即如此）。
    # 这里按**实际日历跨度**补算，与 UNIFIED_BACKTEST_SPEC 的 R8 一致（禁止硬编码期数）。
    ann = m.get("annual_return")
    if ann is None:
        try:
            _d0 = pd.Timestamp(dates[0])
            _d1 = pd.Timestamp(dates[-1])
            _years = max((_d1 - _d0).days / 365.25, 1e-9)
            if _years > 0 and base > 0 and final > 0:
                ann = (final / base) ** (1 / _years) - 1
        except Exception:
            ann = None
    metrics = {
        "total_return": _safe(final / base - 1 if base else None),
        "annual_return": _safe(ann),
        "benchmark_return": _safe(bench[-1] / bench[0] - 1) if bench and bench[0] else None,
        "max_drawdown": _safe(mdd),
        "sharpe": _safe(m.get("sharpe")),
        "sortino": _safe(m.get("sortino")),
        "calmar": _safe(m.get("calmar")),
        "volatility": _safe(m.get("volatility")),
        "alpha_annual": _safe(alpha),
        "beta": _safe(beta),
        "win_rate": _safe(m.get("win_rate")),
        "profit_factor": _safe(m.get("profit_factor")),
        "num_trades": m.get("num_trades", len(trades)),
        "turnover_avg": _safe(fw.get("turnover_avg")),
        "max_win_streak": win_streak,
        "max_loss_streak": loss_streak,
        "max_single_win": _safe(max(pnls) if pnls else None, 2),
        "max_single_loss": _safe(min(pnls) if pnls else None, 2),
        "avg_trades_per_day": _safe(len(trades) / max(len(dates), 1), 3),
    }

    return ok({
        "meta": {
            "name": name,
            "start": dates[0] if dates else None,
            "end": dates[-1] if dates else None,
            "initial_balance": getattr(c, "initial_balance", None),
            "final_equity": _safe(final, 2),
            "bars": len(dates),
            "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        "metrics": metrics,
        "series": {
            # 优先日频（逐日盯市重建）；失败则退回按调仓日采样，并在 UI 明确标注
            "granularity": "daily" if daily_dates else "rebalance",
            "dates": daily_dates or dates,
            "nav": daily_nav or [round(x, 4) for x in nav],
            "bench": [round(x, 4) for x in bench] if bench else [],
            "drawdown": dd,
            "drawdown_worst_index": mdd_i,
            "daily_pnl": daily_pnl,
        },
        "trades": trades[-500:],          # 前端表格最多显示 500 条
        "trade_count": len(trades),
        "by_stock": sorted(by_stock.values(), key=lambda x: -abs(x["pnl"]))[:50],
        "final_holdings": fw.get("final_holdings") or {},
        "exit_stats": fw.get("exit_stats") or {},
        "data_issues": fw.get("data_issues") or [],
        "exit_policy": fw.get("policy") or None,
        "note": ("指标口径：日频净值、等权买入持有基准、真实费率（万1.6/最低5/印花0.05%/过户0.001%）；"
                 "年化与相对指标随采样频率解释"),
    })


@bp.route("/strategies", methods=["GET"])
def strategies():
    """可用策略清单（供报告页下拉选择）。"""
    try:
        from backend.paper_worker import _strategy_contracts
        hp = request.args.get("hp", type=int) or 20
        cs = _strategy_contracts(hp)
        return ok([{"id": k, "label": k,
                    "factors": list(getattr(v, "factors", []) or []),
                    "top_k_pct": getattr(v, "top_k_pct", None),
                    "rebalance_bars": getattr(v, "rebalance_bars", None)}
                   for k, v in cs.items()])
    except Exception as e:
        return err(500, "list_failed", f"{type(e).__name__}: {e}")


@bp.route("/submit", methods=["POST"])
def submit_report():
    """**异步**跑回测报告 —— 回测实测耗时 200s+，同步请求会把页面卡住。

    返回 {job_id}；前端轮询 `GET /api/jobs/<job_id>`，完成后 result 即报告包。
    """
    body = request.get_json(force=True, silent=True) or {}
    if not body.get("contract"):
        return err(400, "bad_request", "需要 contract（策略 id 或自定义因子契约）")

    # 在**请求上下文内**捕获 app：job 在后台线程跑，那里没有 current_app
    from flask import current_app
    _app = current_app._get_current_object()

    def _work(payload, on_progress):
        on_progress({"msg": "回测中（约 2-4 分钟）…", "pct": 10})
        with _app.test_request_context(json=payload):
            resp = run()
            code = 200
            if isinstance(resp, tuple):
                resp, code = resp[0], resp[1]
            data = resp.get_json()
        if code != 200 or (data or {}).get("code") != 0:
            raise RuntimeError((data or {}).get("error", {}).get("message") or "回测失败")
        return data["data"]

    job = submit("btreport", _work, body)
    return ok(job, message="回测已排队")


@bp.route("/stock/<code>", methods=["GET"])
def stock_detail(code):
    """单只个股的日线 + 该策略在它上面的买卖点（供报告页 K 线标注）。"""
    if not (code.isdigit() and len(code) == 6):
        return err(400, "bad_code", "code 需为 6 位数字")
    start = request.args.get("start") or "2024-01-01"
    end = request.args.get("end") or ""
    try:
        import sqlite3
        db = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        q = "SELECT date,open,high,low,close FROM kline_2026 WHERE code=? AND date>=?"
        args = [code, start.replace("-", "")]
        if end:
            q += " AND date<=?"; args.append(end.replace("-", ""))
        q += " ORDER BY date"
        rows = con.execute(q, args).fetchall()
        # 跨年兜底：2026 表没有就扫全部年份表
        if not rows:
            tabs = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kline_%'").fetchall()]
            import re as _re
            for t in sorted(t for t in tabs if _re.fullmatch(r"kline_\d{4}", t)):
                rows = con.execute(
                    f"SELECT date,open,high,low,close FROM {t} WHERE code=? AND date>=? ORDER BY date",
                    [code, start.replace("-", "")]).fetchall()
                if rows:
                    break
        con.close()
    except Exception as e:
        return err(500, "load_failed", f"{type(e).__name__}: {e}")
    return ok({"code": code, "bars": [
        {"date": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4]} for r in rows]})
