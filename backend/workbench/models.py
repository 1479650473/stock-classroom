# -*- coding: utf-8 -*-
"""工作台数据模型（纯数据结构，无 IO）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Bar:
    code: str
    date: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    prev_close: Optional[float] = None


@dataclass
class TargetPortfolio:
    """调仓日（信号日，T 收盘后）产生的目标权重。"""
    signal_date: int
    weights: dict            # code -> weight（0~1），空 dict 表示清仓
    note: str = ""


@dataclass
class Fill:
    fill_date: int
    signal_date: int
    code: str
    side: str                # buy / sell
    qty: int
    price: float             # 成交价（= T+1 open，已按 tick 取整）
    notional: float
    commission: float
    transfer: float
    stamp: float
    slippage: float
    cash_after: float
    reason: str = ""         # 卖出原因（rebalance / exit_all / ...）


@dataclass
class Reject:
    fill_date: int
    signal_date: int
    code: str
    side: str
    want_qty: int
    reason: str              # 必须是 protocol.REJECT_REASONS 之一
    context: dict = field(default_factory=dict)


@dataclass
class LedgerRow:
    date: int
    cash: float
    market_value: float
    nav: float
    n_positions: int
    commission: float
    transfer: float
    stamp: float
    slippage: float
    turnover: float          # 当日成交额 / nav（单边口径声明见 metrics）
    n_fills: int
    n_rejects: int


@dataclass
class RunResult:
    run_id: str
    protocol_version: str
    engine_version: str
    start_date: int
    end_date: int
    universe: list
    initial_cash: float
    fills: list = field(default_factory=list)
    rejects: list = field(default_factory=list)
    ledger: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict)
    final_positions: dict = field(default_factory=dict)
    final_cash: float = 0.0
    invariants: dict = field(default_factory=dict)


@dataclass
class RunRequest:
    """统一请求结构：UI / CLI / Agent 三个入口都必须先归一成它。"""
    kind: str                        # backtest / signal_eval / paper ...
    strategy_version: str            # 策略/模型/因子版本（必须可定位到不可变产物）
    start_date: int
    end_date: int
    universe: list                   # 显式代码列表（D2-A）
    pool_id: str = "explicit"        # explicit / wide287
    schedule: list = field(default_factory=list)   # [(signal_date, {code: weight})]
    protocol_version: str = "wb-proto-v0"
    slippage_bps: float = 5.0
    initial_cash: float = 100_000.0
    params: dict = field(default_factory=dict)
    force: bool = False
    submitted_by: str = "unknown"    # ui / cli / agent
    extra: dict = field(default_factory=dict)

    def identity(self) -> dict:
        """幂等键的组成（不含 submitted_by / force）。"""
        sched = []
        for item in self.schedule:
            if hasattr(item, "signal_date"):
                d, w = item.signal_date, item.weights
            else:
                d, w = item[0], item[1]
            sched.append([int(d), {str(k): round(float(v), 8)
                                   for k, v in sorted((w or {}).items())}])
        return {
            "kind": self.kind,
            "strategy_version": self.strategy_version,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "universe": sorted(str(c) for c in self.universe),
            "pool_id": self.pool_id,
            "protocol_version": self.protocol_version,
            "slippage_bps": float(self.slippage_bps),
            "initial_cash": float(self.initial_cash),
            "params": self.params,
            "schedule": sched,
        }
