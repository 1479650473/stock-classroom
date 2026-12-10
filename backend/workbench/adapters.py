# -*- coding: utf-8 -*-
"""三种最小适配器 + 等权基准计划生成器。

契约（协议 §10）：适配器只决定"想做什么"，输出统一为
`{signal_date: {code: weight}}`；不得撮合、不得扣现金、不得读未来价。

三种适配器：
  A. 固定分数因子     —— 用因子值当分数
  B. 预存模型分数     —— 读已冻结的模型预测（必须带 as_of/weight_version）
  C. 规则策略         —— 纯规则（如等权持有 / 动量 N 日）

验收要求：三种适配器在**相同输入**下必须产出**完全相同**的目标组合。
"""
from __future__ import annotations

from . import protocol as P
from .engine import MarketData
from .models import TargetPortfolio


class AdapterError(ValueError):
    pass


def _topk_weights(scores: dict, total_weight: float = 1.0,
                  top_k: int | None = None) -> dict:
    """按分数取前 K，等权分配 total_weight。返回 {code: weight}。"""
    items = [(P.norm_code(c), float(s)) for c, s in scores.items()
             if s is not None and _finite(s)]
    if not items:
        return {}
    items.sort(key=lambda x: (-x[1], x[0]))     # 分数降序、代码升序（确定性）
    if top_k is not None:
        items = items[:max(0, int(top_k))]
    n = len(items)
    if n == 0:
        return {}
    w = total_weight / n
    return {c: round(w, 10) for c, _ in items}


def _finite(x) -> bool:
    try:
        return float(x) == float(x) and abs(float(x)) != float("inf")
    except (TypeError, ValueError):
        return False


# ── A. 固定分数因子 ──
def factor_adapter(factor_values: dict[int, dict], top_k: int | None = None,
                   total_weight: float = 1.0) -> list[TargetPortfolio]:
    """factor_values: {signal_date: {code: score}} → 目标组合。"""
    out = []
    for d in sorted(factor_values):
        out.append(TargetPortfolio(int(d), _topk_weights(factor_values[d], total_weight, top_k),
                                   note="adapter:factor"))
    return out


# ── B. 预存模型分数 ──
def stored_model_adapter(predictions: dict, top_k: int | None = None,
                         total_weight: float = 1.0) -> list[TargetPortfolio]:
    """predictions 形如：
        {"weight_version": "...", "feature_version": "...", "as_of": 20240131,
         "scores": {signal_date: {code: score}}}
    `as_of` 是预测可得时点，必须 ≤ 信号日（否则拒绝，防前视）。
    """
    as_of = int(predictions.get("as_of") or 0)
    scores = predictions.get("scores") or {}
    if not scores:
        raise AdapterError("模型分数为空")
    for d in scores:
        if as_of and int(d) < as_of:
            raise AdapterError(f"预测 as_of={as_of} 晚于信号日 {d} → 前视，拒绝")
    out = []
    for d in sorted(scores):
        out.append(TargetPortfolio(int(d), _topk_weights(scores[d], total_weight, top_k),
                                   note=f"adapter:stored_model:{predictions.get('weight_version','')}"))
    return out


# ── C. 规则策略 ──
def rule_adapter(panel_bars: dict, signal_dates: list, universe: list,
                 rule: str = "equal_weight", top_k: int | None = None,
                 total_weight: float = 1.0) -> list[TargetPortfolio]:
    """纯规则：
      - equal_weight：池内每只等权
      - momentum：按近 20 日收益排序取前 K
    """
    uni = [P.norm_code(c) for c in universe]
    out = []
    if rule == "equal_weight":
        w = total_weight / len(uni) if uni else 0.0
        weights = {c: round(w, 10) for c in sorted(uni)}
        for d in signal_dates:
            out.append(TargetPortfolio(int(d), dict(weights), note="adapter:rule:equal_weight"))
        return out
    if rule == "momentum":
        for d in signal_dates:
            scores = {}
            for c in uni:
                m = panel_bars.get(c, {})
                ds = [x for x in sorted(m) if x <= int(d)][-21:]
                if len(ds) < 21:
                    continue
                px0, px1 = m[ds[0]].close, m[ds[-1]].close
                if px0 and px0 > 0:
                    scores[c] = px1 / px0 - 1.0
            out.append(TargetPortfolio(int(d), _topk_weights(scores, total_weight, top_k),
                                       note="adapter:rule:momentum"))
        return out
    raise AdapterError(f"未知规则 {rule}")


# ── 基准：每期全池等权再平衡 ──
def equal_weight_benchmark_schedule(md: MarketData, signal_dates: list,
                                    universe: list | None = None,
                                    total_weight: float = 1.0) -> list[TargetPortfolio]:
    """协议 §7 基准：同一调仓日、全部**可交易**股票等权。

    可交易 = 该信号日的下一交易日在池内、有 bar、非停牌、非一字板、开盘非涨停。
    （与策略共用同一套判定，只是不受策略打分/覆盖率过滤。）
    """
    uni = sorted(P.norm_code(c) for c in (universe or md.universe))
    out = []
    for d in sorted(int(x) for x in signal_dates):
        nxt = _next_trading_day(md, d)
        if nxt is None:
            continue
        eligible = []
        for c in uni:
            bar = md.bar(c, nxt)
            if bar is None or md.is_suspended(c, nxt):
                continue
            prev = md.prev_close(c, nxt)
            if prev is None or prev <= 0:
                continue
            if P.is_one_word(bar.high, bar.low, prev):
                continue
            pct = P.limit_pct(c, nxt, md.st(c, nxt))
            _, up = P.limit_prices(prev, pct)
            if bar.open >= up - P.LIMIT_EPS:
                continue
            eligible.append(c)
        if not eligible:
            continue
        w = total_weight / len(eligible)
        out.append(TargetPortfolio(d, {c: round(w, 10) for c in eligible},
                                   note="benchmark:equal_weight"))
    return out


def _next_trading_day(md: MarketData, d: int):
    for x in md.calendar:
        if x > int(d):
            return x
    return None
