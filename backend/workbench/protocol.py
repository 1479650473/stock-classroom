# -*- coding: utf-8 -*-
"""工作台协议 v0 —— 冻结常量与口径函数（唯一权威实现）。

对应文档：`docs/workbench/P0_PROTOCOL_v0.md`、`docs/workbench/DECISIONS.md`

设计约束：
  1. 本模块**不读数据库、不做 IO**，纯函数，便于单测与复现。
  2. 任何口径变更必须先改文档（升版本），再改这里；禁止在引擎里就地写常数。
  3. 日期一律用 int YYYYMMDD。
"""
from __future__ import annotations

import math

PROTOCOL_VERSION = "wb-proto-v0"
ENGINE_VERSION = "wb-engine-v0"

# ── 账户 ──
LOT = 100                      # 买入最小单位（股）
INITIAL_CASH = 100_000.0       # 研究默认本金（元）
TICK = 0.01                    # A 股最小报价单位

# ── 费用（券商口径）──
COMM_RATE = 0.00016            # 佣金 万1.6
MIN_COMM = 5.0                 # 最低佣金 5 元
STAMP_RATE = 0.0005            # 印花税 0.05%（仅卖出）
TRANSFER_RATE = 0.00001        # 过户费 0.001%（双边）
SLIPPAGE_BPS_CORE = 5.0        # 核心滑点 5bp（notional 现金成本，双边各收一次）
SLIPPAGE_BPS_GRID = (0.0, 2.0, 5.0, 10.0)

# ── 成交判定 ──
ONE_WORD_PCT = 0.045           # 一字板保守阈值：|涨跌幅| ≥ 4.5% 且 high==low
LIMIT_EPS = 1e-6               # 价格比较容差
ACCOUNT_TOL = 1e-6             # 账户恒等式容差（元）

# ── 板块涨跌幅（board × date）──
GEM_20PCT_FROM = 20200824      # 创业板注册制 20%
ST_10PCT_FROM = 20230410       # 主板 ST 5% → 10%
BSE_30PCT_FROM = 20211115      # 北交所 30%
SELECT_30PCT_FROM = 20200727   # 精选层连续竞价 30%
SELECT_30PCT_TO = 20211114


def norm_code(code) -> str:
    """统一成 6 位字符串。"""
    return str(code).strip().zfill(6)


def board_of(code) -> str:
    """板块判定（代码前缀）。注意：本仓历史数据把北交所历史重映射为 92xxxx。"""
    c = norm_code(code)
    if c.startswith(("300", "301")):
        return "gem"
    if c.startswith(("688", "689")):
        return "star"
    if c.startswith(("8", "4", "92")):
        return "bse"
    return "main"


def limit_pct(code, date: int, is_st: bool = False) -> float:
    """涨跌停幅度（按 board × date）。这是协议 §4.2 的唯一实现。"""
    d = int(date)
    board = board_of(code)
    if board == "gem":
        return 0.20 if d >= GEM_20PCT_FROM else 0.10
    if board == "star":
        return 0.20
    if board == "bse":
        if d >= BSE_30PCT_FROM:
            return 0.30
        if SELECT_30PCT_FROM <= d <= SELECT_30PCT_TO and norm_code(code).startswith("92"):
            return 0.30
        return 0.10
    # 主板
    if is_st:
        return 0.10 if d >= ST_10PCT_FROM else 0.05
    return 0.10


def round_price(p) -> float:
    """按最小报价单位取整（0.01 元）。四舍五入，带浮点容差。"""
    return math.floor(float(p) * 100.0 + 0.5 + 1e-9) / 100.0


def limit_prices(prev_close: float, pct: float) -> tuple[float, float]:
    """返回 (跌停价, 涨停价)，按 tick 四舍五入。"""
    up = round_price(float(prev_close) * (1.0 + pct))
    down = round_price(float(prev_close) * (1.0 - pct))
    return down, up


def is_one_word(high: float, low: float, prev_close: float) -> bool:
    """一字板：high==low 且 |涨跌幅| ≥ 4.5%（协议保守规则，优先于 pct 判定）。"""
    if not all(_finite(x) for x in (high, low, prev_close)) or prev_close <= 0:
        return False
    if abs(float(high) - float(low)) > LIMIT_EPS:
        return False
    return abs(float(high) / float(prev_close) - 1.0) >= ONE_WORD_PCT


def _finite(x) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


# ── 费用 ──
def fee_components(notional: float, side: str) -> dict:
    """费用分项（逐笔四舍五入到 0.01 元）。side ∈ {"buy","sell"}。"""
    amt = float(notional)
    comm = round(max(amt * COMM_RATE, MIN_COMM), 2)
    transfer = round(amt * TRANSFER_RATE, 2)
    stamp = round(amt * STAMP_RATE, 2) if side == "sell" else 0.0
    return {"commission": comm, "transfer": transfer, "stamp": stamp}


def slippage_cash(notional: float, bps: float = SLIPPAGE_BPS_CORE) -> float:
    """滑点现金成本（**逐笔不取整**，见 DECISIONS.md D1.1）。买入卖出各收一次。"""
    return float(notional) * float(bps) / 10000.0


def fee_total(side: str, notional: float, bps: float = SLIPPAGE_BPS_CORE) -> float:
    """含滑点的总成本（用于可负担性判断）。"""
    f = fee_components(notional, side)
    return f["commission"] + f["transfer"] + f["stamp"] + slippage_cash(notional, bps)


def transfer_round_lot(qty: float) -> int:
    """整手向下取整。"""
    return int(qty // LOT) * LOT


def max_affordable_qty(cash: float, price: float, bps: float = SLIPPAGE_BPS_CORE) -> int:
    """现金可负担的最大整手数量（含费用与滑点）。"""
    if price <= 0 or cash <= 0:
        return 0
    qty = transfer_round_lot(cash / price)
    while qty > 0:
        notional = qty * price
        if notional + fee_total("buy", notional, bps) <= cash + 1e-9:
            return qty
        qty -= LOT
    return 0


# ── 判定拒绝原因（枚举，禁止自由文本）──
REJECT_REASONS = (
    "no_bar",                       # 当日无行情（停牌或数据缺失）
    "no_prev_close",                # 无前收，无法算涨跌停
    "suspended",                    # 停牌区间命中
    "limit_up_open",                # 开盘触及涨停，买不进
    "limit_down_open",              # 开盘触及跌停，卖不出
    "one_word_board",               # 一字板（买卖都禁）
    "insufficient_cash",            # 现金不足（缩量到 0）
    "lot_rounding_to_zero",         # 目标金额不足一手
    "unsupported_corporate_action",
    "bad_trade_day",                # 残日/非交易日
    "not_in_universe",
    "new_listing_unsupported",      # 上市首 5 日：v0 不支持
    "price_out_of_range",           # 成交价越出 [low, high]（数据错误）
    "plan_not_executed",            # 区间结束，计划不顺延
)
