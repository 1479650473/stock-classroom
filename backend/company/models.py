# -*- coding: utf-8 -*-
"""公司后端的领域模型（只读 dataclass，金额字段是 Decimal 元）。

约定：

- 数据库存整数分，dataclass 暴露 ``Decimal`` 元；``*_fen`` 只出现在
  ``to_dict()`` 这类展示/事件输出里；
- 模型不可变（``frozen=True``），状态变化一律由服务层写库后重新构造；
- ``to_dict()`` 是**展示/事件**视图：金额转 float，比例转 float；
  精确值以属性与数据库为准。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping

from .money import ZERO, fen_to_money, money_str


def _f(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


@dataclass(frozen=True, slots=True)
class Account:
    """纸面账户（一个 book 一个账户）。"""

    book: str
    cash: Decimal
    initial_capital: Decimal
    high_water_mark: Decimal
    realized_pnl: Decimal
    opened_at: str
    updated_at: str
    last_eod_date: str | None = None

    @property
    def cash_fen(self) -> int:
        return int(self.cash * 100)

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "cash": _f(self.cash),
            "cash_fen": self.cash_fen,
            "initial_capital": _f(self.initial_capital),
            "high_water_mark": _f(self.high_water_mark),
            "realized_pnl": _f(self.realized_pnl),
            "opened_at": self.opened_at,
            "updated_at": self.updated_at,
            "last_eod_date": self.last_eod_date,
        }


@dataclass(frozen=True, slots=True)
class Position:
    """持仓（cost 含买入费用与滑点，是现金口径的成本）。"""

    book: str
    code: str
    qty: int
    cost: Decimal
    last_price: Decimal
    updated_at: str

    @property
    def avg_cost(self) -> Decimal | None:
        if self.qty <= 0:
            return None
        return (self.cost / Decimal(self.qty)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )

    @property
    def market_value(self) -> Decimal:
        return self.last_price * Decimal(self.qty)

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "code": self.code,
            "qty": self.qty,
            "cost": _f(self.cost),
            "avg_cost": _f(self.avg_cost),
            "last_price": _f(self.last_price),
            "market_value": _f(self.market_value),
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class BookState:
    """某 book 的账户快照（``PaperAccount.snapshot`` 的返回值）。"""

    book: str
    cash: Decimal
    positions: tuple[Position, ...] = field(default_factory=tuple)
    nav: Decimal = ZERO
    updated_at: str = ""
    high_water_mark: Decimal = ZERO

    @property
    def market_value(self) -> Decimal:
        return sum((p.market_value for p in self.positions), ZERO)

    @property
    def exposure(self) -> Decimal:
        if self.nav <= 0:
            return Decimal("1")
        return self.market_value / self.nav

    @property
    def max_weight(self) -> Decimal:
        if self.nav <= 0:
            return Decimal("1") if self.positions else ZERO
        biggest = max((p.market_value for p in self.positions), default=ZERO)
        return biggest / self.nav

    def position_of(self, code: str) -> Position | None:
        for position in self.positions:
            if position.code == code:
                return position
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "cash": _f(self.cash),
            "cash_fen": int(self.cash * 100),
            "positions": [p.to_dict() for p in self.positions],
            "market_value": _f(self.market_value),
            "nav": _f(self.nav),
            "nav_fen": int(self.nav * 100),
            "high_water_mark": _f(self.high_water_mark),
            "updated_at": self.updated_at,
        }

    def __getitem__(self, key: str) -> Any:
        """兼容 ``snapshot(book)["cash"]`` 的 dict 式访问。"""
        return self.to_dict()[key]


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """订单意向（**不是订单，更不能下单**）。"""

    intent_id: str
    book: str
    code: str
    side: str
    qty: int
    price: Decimal
    idempotency_key: str
    actor: str
    note: str
    status: str
    created_at: str
    filled_at: str | None = None
    fill_id: str | None = None

    @property
    def notional(self) -> Decimal:
        return self.price * Decimal(self.qty)

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "book": self.book,
            "code": self.code,
            "side": self.side,
            "qty": self.qty,
            "price": _f(self.price),
            "notional": _f(self.notional),
            "idempotency_key": self.idempotency_key,
            "actor": self.actor,
            "note": self.note,
            "status": self.status,
            "created_at": self.created_at,
            "filled_at": self.filled_at,
            "fill_id": self.fill_id,
        }


@dataclass(frozen=True, slots=True)
class Fill:
    """纸面成交（唯一一次；费用分项与协议常量一致）。"""

    fill_id: str
    intent_id: str
    book: str
    code: str
    side: str
    qty: int
    price: Decimal
    notional: Decimal
    commission: Decimal
    transfer: Decimal
    stamp: Decimal
    slippage: Decimal
    cash_delta: Decimal
    realized_pnl: Decimal
    at: str
    trade_date: str
    actor: str
    created_at: str

    @property
    def fees(self) -> Decimal:
        return self.commission + self.transfer + self.stamp + self.slippage

    def to_dict(self) -> dict[str, Any]:
        return {
            "fill_id": self.fill_id,
            "intent_id": self.intent_id,
            "book": self.book,
            "code": self.code,
            "side": self.side,
            "qty": self.qty,
            "price": _f(self.price),
            "notional": _f(self.notional),
            "commission": _f(self.commission),
            "transfer": _f(self.transfer),
            "stamp": _f(self.stamp),
            "slippage": _f(self.slippage),
            "fees": _f(self.fees),
            "cash_delta": _f(self.cash_delta),
            "realized_pnl": _f(self.realized_pnl),
            "at": self.at,
            "trade_date": self.trade_date,
            "actor": self.actor,
        }


@dataclass(frozen=True, slots=True)
class RiskEvent:
    """一次风控读数；只有达到 watch/breach/critical 才会产生。"""

    book: str
    kind: str
    level: str
    value: Decimal
    limit: Decimal
    ratio: Decimal
    message: str
    at: str
    dedup_key: str
    event_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "kind": self.kind,
            "level": self.level,
            "value": _f(self.value),
            "limit": _f(self.limit),
            "ratio": _f(self.ratio),
            "message": self.message,
            "at": self.at,
            "dedup_key": self.dedup_key,
            "risk_event_id": self.event_id,
        }


@dataclass(frozen=True, slots=True)
class EODReport:
    """日终重估报告。``ret`` 是相对上一交易日（或初始本金）的简单收益。"""

    book: str
    trade_date: str
    nav: Decimal
    cash: Decimal
    market_value: Decimal
    prev_nav: Decimal
    pnl: Decimal
    ret: Decimal
    positions: tuple[Position, ...]
    emitted: bool
    event_seq: int | None
    at: str
    high_water_mark: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "trade_date": self.trade_date,
            "nav": _f(self.nav),
            "nav_fen": int(self.nav * 100),
            "cash": _f(self.cash),
            "market_value": _f(self.market_value),
            "prev_nav": _f(self.prev_nav),
            "pnl": _f(self.pnl),
            "pnl_fen": int(self.pnl * 100),
            "ret": _f(self.ret),
            "positions": [p.to_dict() for p in self.positions],
            "high_water_mark": _f(self.high_water_mark),
            "emitted": self.emitted,
            "event_seq": self.event_seq,
            "at": self.at,
        }


@dataclass(frozen=True, slots=True)
class EvidenceEntry:
    """证据库条目（每个 hypothesis 可有多个版本，撤回复用同一行）。"""

    evidence_id: str
    hypothesis: str
    version: int
    strategy: str
    run_id: str
    state: str
    summary: str
    protocol_version: str
    metric_definition_version: str
    manifest_hash: str
    limitations: str
    actor: str
    created_at: str
    updated_at: str
    retracted_at: str | None = None
    retract_reason: str | None = None
    retracted_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "hypothesis": self.hypothesis,
            "version": self.version,
            "strategy": self.strategy,
            "run_id": self.run_id,
            "state": self.state,
            "summary": self.summary,
            "protocol_version": self.protocol_version,
            "metric_definition_version": self.metric_definition_version,
            "manifest_hash": self.manifest_hash,
            "limitations": self.limitations,
            "actor": self.actor,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "retracted_at": self.retracted_at,
            "retract_reason": self.retract_reason,
            "retracted_by": self.retracted_by,
        }


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """审计条目（append-only + 哈希链）。"""

    audit_id: int
    ts: str
    actor: str
    action: str
    object_type: str
    object_id: str
    payload_sha256: str
    payload_bytes: int
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "ts": self.ts,
            "actor": self.actor,
            "action": self.action,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "payload_sha256": self.payload_sha256,
            "payload_bytes": self.payload_bytes,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }


# ── Q4: live 订单意向 ──
#: live intent 状态（SQLite CHECK + 触发器双重约束）。
LIVE_INTENT_STATUSES = (
    "pending",
    "approved",
    "rejected",
    "expired",
    "recorded_executed",
)


@dataclass(frozen=True, slots=True)
class LiveIntent:
    """实盘订单**意向**（不是订单；本包没有下单能力）。

    ``status`` 只能由 :class:`backend.company.live.LiveIntentBook` 的三个决定方法
    推进；数据库触发器保证 ``recorded_executed`` 一定有 ``human`` 批准记录。
    """

    intent_id: str
    book: str
    code: str
    side: str
    qty: int
    price: Decimal
    reason: str
    evidence_refs: tuple[str, ...]
    status: str
    requested_by: str
    requested_at: str
    decided_by: str | None = None
    decided_by_kind: str | None = None
    decided_at: str | None = None
    decision_note: str = ""
    approved_order_ref: str | None = None
    idempotency_key: str = ""

    @property
    def notional(self) -> Decimal:
        return self.price * Decimal(self.qty)

    @property
    def price_fen(self) -> int:
        return int(self.price * 100)

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"

    @property
    def is_approved(self) -> bool:
        return self.status == "approved"

    @property
    def executed(self) -> bool:
        return self.status == "recorded_executed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "book": self.book,
            "code": self.code,
            "side": self.side,
            "qty": self.qty,
            "price": _f(self.price),
            "price_fen": self.price_fen,
            "notional": _f(self.notional),
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "status": self.status,
            "requested_by": self.requested_by,
            "requested_at": self.requested_at,
            "decided_by": self.decided_by,
            "decided_by_kind": self.decided_by_kind,
            "decided_at": self.decided_at,
            "decision_note": self.decision_note,
            "approved_order_ref": self.approved_order_ref,
            "idempotency_key": self.idempotency_key,
        }


# ── Q4: 投委会 ──
@dataclass(frozen=True, slots=True)
class CommitteeMember:
    """投委会成员（member_id 唯一；role/model 用于留痕）。"""

    member_id: str
    role: str = ""
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"member_id": self.member_id, "role": self.role, "model": self.model}


@dataclass(frozen=True, slots=True)
class CommitteeVote:
    """一张票（一票定终身；重复投票直接拒绝）。"""

    decision_id: str
    member_id: str
    role: str
    model: str
    vote: str
    rationale: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "member_id": self.member_id,
            "role": self.role,
            "model": self.model,
            "vote": self.vote,
            "rationale": self.rationale,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class DissentEntry:
    """分歧留痕：反对票与弃权（含理由），落 ``committee_decision.dissent_json``。"""

    member_id: str
    vote: str
    rationale: str
    role: str = ""
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "vote": self.vote,
            "rationale": self.rationale,
            "role": self.role,
            "model": self.model,
        }


@dataclass(frozen=True, slots=True)
class CommitteeDecision:
    """一次投委会决策（open → decided；结果 approve/reject/no_quorum）。"""

    decision_id: str
    topic: str
    book: str
    rule: str
    members: tuple[CommitteeMember, ...]
    status: str
    result: str | None
    dissent: tuple[DissentEntry, ...]
    created_by: str
    created_at: str
    decided_at: str | None = None
    chair_actor: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status == "open"

    @property
    def is_approved(self) -> bool:
        return self.status == "decided" and self.result == "approve"

    def member_ids(self) -> tuple[str, ...]:
        return tuple(m.member_id for m in self.members)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "topic": self.topic,
            "book": self.book,
            "rule": self.rule,
            "members": [m.to_dict() for m in self.members],
            "status": self.status,
            "result": self.result,
            "dissent": [d.to_dict() for d in self.dissent],
            "created_by": self.created_by,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "chair_actor": self.chair_actor,
        }


# ── Q4: 影子实盘 ──
@dataclass(frozen=True, slots=True)
class ShadowRun:
    """影子实盘某一天的运行结果（``shadow_run`` 行 + 当日成交/跳过列表）。"""

    book: str
    trade_date: str
    status: str
    nav: Decimal | None = None
    ret: Decimal | None = None
    prices: Mapping[str, Decimal] = field(default_factory=dict)
    fills_count: int = 0
    error: str = ""
    created_at: str = ""
    fills: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "trade_date": self.trade_date,
            "status": self.status,
            "nav": _f(self.nav),
            "nav_fen": None if self.nav is None else int(self.nav * 100),
            "ret": _f(self.ret),
            "prices": {code: _f(price) for code, price in self.prices.items()},
            "fills_count": self.fills_count,
            "error": self.error,
            "created_at": self.created_at,
            "fills": list(self.fills),
            "skipped": list(self.skipped),
        }


@dataclass(frozen=True, slots=True)
class ShadowRange:
    """区间影子实盘结果：``list(result)`` 即 NAV 序列 ``[(date, nav), ...]``。"""

    book: str
    runs: tuple[ShadowRun, ...]
    nav_series: tuple[tuple[str, Decimal], ...] = ()
    stop_on_error: bool = False

    @property
    def dates(self) -> tuple[str, ...]:
        return tuple(run.trade_date for run in self.runs)

    @property
    def failed_dates(self) -> tuple[str, ...]:
        return tuple(run.trade_date for run in self.runs if not run.ok)

    @property
    def ok_count(self) -> int:
        return sum(1 for run in self.runs if run.ok)

    @property
    def failed_count(self) -> int:
        return sum(1 for run in self.runs if not run.ok)

    def get(self, trade_date: str) -> ShadowRun | None:
        for run in self.runs:
            if run.trade_date == trade_date:
                return run
        return None

    def __iter__(self):
        return iter(self.nav_series)

    def __len__(self) -> int:
        return len(self.nav_series)

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "runs": [run.to_dict() for run in self.runs],
            "nav_series": [
                {"trade_date": date, "nav": _f(nav)} for date, nav in self.nav_series
            ],
            "ok_count": self.ok_count,
            "failed_count": self.failed_count,
            "failed_dates": list(self.failed_dates),
            "stop_on_error": self.stop_on_error,
        }


@dataclass(frozen=True, slots=True)
class InboxEvent:
    """成功写入 JSONL 的一条事件（``CompanyInbox.emit`` 的完整视图）。"""

    seq: int
    event_id: str
    kind: str
    type: str
    book: str
    thread: str
    at: str
    path: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "id": self.event_id,
            "kind": self.kind,
            "type": self.type,
            "book": self.book,
            "thread": self.thread,
            "at": self.at,
            "path": self.path,
            "payload": self.payload,
        }


def money_display(value: Decimal | int | str) -> str:
    """给消息/日志用的金额字符串（两位小数）。"""
    return money_str(value)


__all__ = [
    "Account",
    "AuditEntry",
    "BookState",
    "CommitteeDecision",
    "CommitteeMember",
    "CommitteeVote",
    "DissentEntry",
    "EODReport",
    "EvidenceEntry",
    "Fill",
    "InboxEvent",
    "LIVE_INTENT_STATUSES",
    "LiveIntent",
    "OrderIntent",
    "Position",
    "RiskEvent",
    "ShadowRange",
    "ShadowRun",
    "fen_to_money",
    "money_display",
]
