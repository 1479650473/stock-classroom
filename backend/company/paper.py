# -*- coding: utf-8 -*-
"""纸面账户：订单意向 → 纸面成交 → 持仓/现金 → 日终重估。

**安全边界（红线）**：

- 本模块**没有下单能力**。它只接受 ``order intent``，在本地 SQLite 里
  记账；不存在券商客户端、不存在网络调用、不读任何凭据。
- 研究簿（``state='research'``）与退役簿不能产生订单意向；只有
  ``paper`` / ``shadow`` 两种状态可以。
- 金额一律整数分（DB）/ Decimal 元（API），费用与滑点从
  :mod:`backend.workbench.protocol` 导入，不复制数字。

费用口径（与协议 v0 一致，单笔）：

- 佣金 ``max(成交额 × 0.00016, 5.00)``，买卖都收；
- 过户费 ``成交额 × 0.00001``，买卖都收；
- 印花税 ``成交额 × 0.0005``，仅卖出；
- 滑点 ``成交额 × 5bp``（``SLIPPAGE_BPS_CORE``），买卖各收一次。

协议里滑点是“逐笔不取整”的 float；本账本为了保持整数分不变量，把每笔
滑点量化到分（ROUND_HALF_UP，单笔误差 ≤ 0.005 元）。这是**已知且写明**
的偏差，佣金/过户费/印花税与协议逐分一致。
"""
from __future__ import annotations

import logging
import math
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

from backend.workbench import protocol

from . import util
from .audit import AuditLog
from .db import PAPER_BOOK_STATES, CompanyDB, normalize_book
from .errors import (
    AccountNotFoundError,
    BookNotPaperError,
    CompanyError,
    InsufficientCashError,
    InsufficientPositionError,
    IntentNotPendingError,
    MissingPriceError,
    UnknownIntentError,
    ValidationError,
)
from .inbox import CompanyInbox
from .models import Account, BookState, EODReport, Fill, OrderIntent, Position
from .money import ZERO, fen_to_money, q, to_decimal, to_fen

LOGGER = logging.getLogger(__name__)

SIDES = ("buy", "sell")
LOT = protocol.LOT  # 100 股/手，不复制数字
FEE_SLIPPAGE_BPS = protocol.SLIPPAGE_BPS_CORE


def normalize_code(code: object) -> str:
    """A 股代码归一为 6 位数字字符串（复用协议 ``norm_code``）。"""
    text = protocol.norm_code(code)
    if len(text) != 6 or not text.isdigit():
        raise ValidationError(
            f"非法股票代码: {code!r}（应为 6 位数字）", detail={"field": "code"}
        )
    return text


class PaperAccount:
    """纸面账户服务（一个实例可服务多个 book）。"""

    def __init__(
        self,
        db: CompanyDB,
        *,
        inbox: CompanyInbox | None = None,
        slippage_bps: float | None = None,
        emit_events: bool = True,
    ) -> None:
        self.db = db
        self.audit = AuditLog(db)
        self._inbox = inbox
        bps = FEE_SLIPPAGE_BPS if slippage_bps is None else float(slippage_bps)
        if not math.isfinite(bps) or bps < 0:
            raise ValidationError("slippage_bps 必须是非负有限数", detail={"field": "slippage_bps"})
        self.slippage_bps = bps
        self.emit_events = bool(emit_events)

    @property
    def inbox(self) -> CompanyInbox:
        if self._inbox is None:
            self._inbox = CompanyInbox(self.db)
        return self._inbox

    # ── 账户 ──
    def open_account(
        self,
        book: object,
        capital: object,
        *,
        state: str = "paper",
        name: str = "",
        actor: str = "system",
        strategy_ids: Sequence[str] | str = (),
    ) -> Account:
        """开纸面账户；同一 book 已存在时直接返回现状（幂等）。"""
        book_id = normalize_book(book)
        capital_fen = to_fen(capital, "capital")
        if capital_fen < 0:
            raise ValidationError("capital 不能为负", detail={"field": "capital"})

        with self.db.transaction():
            existing = self.db.query_one(
                "SELECT * FROM account WHERE book = ?", (book_id,)
            )
            if existing is not None:
                return _account_from_row(existing)
            self.db.register_book(
                book_id,
                state=state,
                name=name,
                capital=capital,
                strategy_ids=strategy_ids,
                actor=actor,
            )
            now = util.now_iso()
            self.db.execute(
                "INSERT INTO account(book, cash_fen, initial_capital_fen, "
                "high_water_mark_fen, realized_pnl_fen, opened_at, updated_at) "
                "VALUES(?,?,?,?,0,?,?)",
                (book_id, capital_fen, capital_fen, capital_fen, now, now),
            )
            self.audit.append(
                actor,
                "account_opened",
                "account",
                book_id,
                {
                    "book": book_id,
                    "capital_fen": capital_fen,
                    "state": str(state),
                },
            )
        return self.require_account(book_id)

    def get_account(self, book: object) -> Account | None:
        book_id = normalize_book(book)
        row = self.db.query_one("SELECT * FROM account WHERE book = ?", (book_id,))
        return None if row is None else _account_from_row(row)

    def require_account(self, book: object) -> Account:
        account = self.get_account(book)
        if account is None:
            raise AccountNotFoundError(
                f"book 还没有纸面账户: {book}", detail={"book": str(book)}
            )
        return account

    # ── 订单意向 ──
    def submit_intent(
        self,
        book: object,
        code: object,
        side: str,
        qty: object,
        price: object,
        idempotency_key: object,
        actor: object,
        note: str = "",
    ) -> OrderIntent:
        """提交纸面订单意向。

        - 幂等键（book 内唯一）重复时返回既有 intent，不重复建；
        - 只允许 paper/shadow book；研究簿直接 ``book_not_paper``；
        - 只写 ``intent_submitted`` 审计，**不产生任何成交**。
        """
        book_id = normalize_book(book)
        code_id = normalize_code(code)
        side_text = str(side or "").strip().lower()
        if side_text not in SIDES:
            raise ValidationError(
                "side 必须是 buy/sell", detail={"field": "side", "side": str(side)}
            )
        qty_value = util.require_int(qty, "qty")
        if qty_value <= 0:
            raise ValidationError("qty 必须大于 0", detail={"field": "qty"})
        if qty_value % LOT:
            raise ValidationError(
                f"qty 必须是 {LOT} 的整数倍", detail={"field": "qty", "qty": qty_value}
            )
        price_decimal = to_decimal(price, "price")
        if price_decimal <= 0:
            raise ValidationError("price 必须大于 0", detail={"field": "price"})
        price_fen = to_fen(price_decimal, "price")
        if price_fen <= 0:
            raise ValidationError("price 按 0.01 元量化后必须大于 0", detail={"field": "price"})
        key = util.require_text(idempotency_key, "idempotency_key", max_len=200)
        actor_text = util.require_text(actor, "actor", max_len=200)
        note_text = "" if note is None else str(note)

        book_info = self.db.require_book(book_id)
        if book_info["state"] not in PAPER_BOOK_STATES:
            raise BookNotPaperError(
                f"book {book_id} 状态为 {book_info['state']}，只有 paper/shadow 能提交订单意向",
                detail={"book": book_id, "state": book_info["state"]},
            )

        with self.db.transaction():
            existing = self.db.query_one(
                "SELECT * FROM order_intent WHERE book = ? AND idempotency_key = ?",
                (book_id, key),
            )
            if existing is not None:
                if (
                    existing["code"] != code_id
                    or existing["side"] != side_text
                    or int(existing["qty"]) != qty_value
                    or int(existing["price_fen"]) != price_fen
                ):
                    LOGGER.warning(
                        "幂等键 %s 在 book %s 上重复且载荷不同；按幂等语义返回既有 intent %s",
                        key,
                        book_id,
                        existing["intent_id"],
                    )
                return _intent_from_row(existing)

            intent_id = f"oi-{uuid.uuid4().hex[:16]}"
            now = util.now_iso()
            notional_fen = qty_value * price_fen
            self.db.execute(
                "INSERT INTO order_intent(intent_id, book, code, side, qty, "
                "price_fen, idempotency_key, actor, note, status, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'pending',?)",
                (
                    intent_id,
                    book_id,
                    code_id,
                    side_text,
                    qty_value,
                    price_fen,
                    key,
                    actor_text,
                    note_text,
                    now,
                ),
            )
            self.audit.append(
                actor_text,
                "intent_submitted",
                "order_intent",
                intent_id,
                {
                    "intent_id": intent_id,
                    "book": book_id,
                    "code": code_id,
                    "side": side_text,
                    "qty": qty_value,
                    "price_fen": price_fen,
                    "notional_fen": notional_fen,
                    "idempotency_key_sha256": util.sha256_text(key),
                    "note_sha256": util.sha256_text(note_text),
                },
            )
        return self.get_intent(intent_id)

    def get_intent(self, intent_id: object) -> OrderIntent | None:
        text = util.require_text(intent_id, "intent_id", max_len=100)
        row = self.db.query_one(
            "SELECT * FROM order_intent WHERE intent_id = ?", (text,)
        )
        return None if row is None else _intent_from_row(row)

    def list_intents(
        self,
        book: object | None = None,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[OrderIntent]:
        clauses: list[str] = []
        args: list[Any] = []
        if book is not None:
            clauses.append("book = ?")
            args.append(normalize_book(book))
        if status is not None:
            clauses.append("status = ?")
            args.append(str(status))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM order_intent{where} ORDER BY created_at DESC, intent_id DESC LIMIT ?",
            tuple(args),
        )
        return [_intent_from_row(row) for row in rows]

    # ── 费用（可单独预览）──
    def estimate_fees(
        self, side: str, qty: object, price: object
    ) -> dict[str, Any]:
        """预览一笔成交的费用（与成交实现同一函数）。"""
        side_text = str(side or "").strip().lower()
        if side_text not in SIDES:
            raise ValidationError("side 必须是 buy/sell", detail={"field": "side"})
        qty_value = util.require_int(qty, "qty")
        if qty_value <= 0:
            raise ValidationError("qty 必须大于 0", detail={"field": "qty"})
        price_fen = to_fen(to_decimal(price, "price"), "price")
        if price_fen <= 0:
            raise ValidationError("price 必须大于 0", detail={"field": "price"})
        notional_fen = qty_value * price_fen
        fens = self._fee_fens(side_text, notional_fen)
        return {
            "side": side_text,
            "qty": qty_value,
            "price": fen_to_money(price_fen),
            "notional": fen_to_money(notional_fen),
            "commission": fen_to_money(fens["commission_fen"]),
            "transfer": fen_to_money(fens["transfer_fen"]),
            "stamp": fen_to_money(fens["stamp_fen"]),
            "slippage": fen_to_money(fens["slippage_fen"]),
            "fees": fen_to_money(fens["total_fen"]),
        }

    def _fee_fens(self, side: str, notional_fen: int) -> dict[str, int]:
        """协议口径的费用（分）。滑点按分量化，见模块 docstring。"""
        notional_yuan = fen_to_money(int(notional_fen))
        components = protocol.fee_components(float(notional_yuan), side)
        commission_fen = to_fen(Decimal(str(components["commission"])), "commission")
        transfer_fen = to_fen(Decimal(str(components["transfer"])), "transfer")
        stamp_fen = to_fen(Decimal(str(components["stamp"])), "stamp")
        slippage_yuan = Decimal(
            str(protocol.slippage_cash(float(notional_yuan), self.slippage_bps))
        )
        slippage_fen = to_fen(slippage_yuan, "slippage")
        total = commission_fen + transfer_fen + stamp_fen + slippage_fen
        return {
            "commission_fen": commission_fen,
            "transfer_fen": transfer_fen,
            "stamp_fen": stamp_fen,
            "slippage_fen": slippage_fen,
            "total_fen": total,
        }

    # ── 成交 ──
    def execute_intent(
        self,
        intent_id: object,
        fill_price: object,
        actor: object = "system",
        at: object = None,
    ) -> Fill:
        """执行 pending 的意向（唯一一次）；重复执行直接拒绝（不重复记账）。"""
        intent_text = util.require_text(intent_id, "intent_id", max_len=100)
        actor_text = util.require_text(actor, "actor", max_len=200)
        price_fen = to_fen(to_decimal(fill_price, "fill_price"), "fill_price")
        if price_fen <= 0:
            raise ValidationError("fill_price 必须大于 0", detail={"field": "fill_price"})
        at_iso = util.to_iso(at)
        trade_date = at_iso[:10]

        intent = self.get_intent(intent_text)
        if intent is None:
            raise UnknownIntentError(
                f"订单意向不存在: {intent_text}", detail={"intent_id": intent_text}
            )
        if intent.status != "pending":
            raise IntentNotPendingError(
                f"intent {intent_text} 状态为 {intent.status}，不可再次成交",
                detail={
                    "intent_id": intent_text,
                    "status": intent.status,
                    "fill_id": intent.fill_id,
                },
            )

        with self.db.transaction():
            current = self.db.query_one(
                "SELECT * FROM order_intent WHERE intent_id = ?", (intent_text,)
            )
            if current is None:  # pragma: no cover - 上面刚查过
                raise UnknownIntentError(
                    f"订单意向不存在: {intent_text}", detail={"intent_id": intent_text}
                )
            if current["status"] != "pending":
                raise IntentNotPendingError(
                    f"intent {intent_text} 状态为 {current['status']}，不可再次成交",
                    detail={
                        "intent_id": intent_text,
                        "status": current["status"],
                        "fill_id": current["fill_id"],
                    },
                )
            book_id = current["book"]
            book_info = self.db.require_book(book_id)
            if book_info["state"] not in PAPER_BOOK_STATES:
                raise BookNotPaperError(
                    f"book {book_id} 状态为 {book_info['state']}，不能成交",
                    detail={"book": book_id, "state": book_info["state"]},
                )
            account_row = self.db.query_one(
                "SELECT * FROM account WHERE book = ?", (book_id,)
            )
            if account_row is None:
                raise AccountNotFoundError(
                    f"book 还没有纸面账户: {book_id}", detail={"book": book_id}
                )

            code = current["code"]
            side = current["side"]
            qty = int(current["qty"])
            notional_fen = qty * price_fen
            fees = self._fee_fens(side, notional_fen)
            commission_fen = fees["commission_fen"]
            transfer_fen = fees["transfer_fen"]
            stamp_fen = fees["stamp_fen"]
            slippage_fen = fees["slippage_fen"]
            position_row = self.db.query_one(
                "SELECT * FROM position WHERE book = ? AND code = ?", (book_id, code)
            )
            old_qty = int(position_row["qty"]) if position_row is not None else 0
            old_cost = int(position_row["cost_fen"]) if position_row is not None else 0
            cash_before = int(account_row["cash_fen"])
            realized_fen = 0

            if side == "buy":
                cash_delta = -(
                    notional_fen + commission_fen + transfer_fen + slippage_fen
                )
                required = -cash_delta
                if cash_before < required:
                    raise InsufficientCashError(
                        "现金不足（含费用与滑点）",
                        detail={
                            "book": book_id,
                            "required_fen": required,
                            "cash_fen": cash_before,
                        },
                    )
                new_qty = old_qty + qty
                new_cost = old_cost + required
            else:
                if old_qty < qty:
                    raise InsufficientPositionError(
                        "卖出数量超过持仓",
                        detail={"book": book_id, "code": code, "qty": qty, "held": old_qty},
                    )
                cash_delta = notional_fen - commission_fen - transfer_fen - stamp_fen - slippage_fen
                cost_removed = int(
                    (Decimal(old_cost) * Decimal(qty) / Decimal(old_qty)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                realized_fen = cash_delta - cost_removed
                new_qty = old_qty - qty
                new_cost = 0 if new_qty == 0 else old_cost - cost_removed

            cash_after = cash_before + cash_delta
            now = util.now_iso()
            self.db.execute(
                "INSERT INTO position(book, code, qty, cost_fen, last_price_fen, updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(book, code) DO UPDATE SET "
                "qty = excluded.qty, cost_fen = excluded.cost_fen, "
                "last_price_fen = excluded.last_price_fen, updated_at = excluded.updated_at",
                (book_id, code, new_qty, new_cost, price_fen, now),
            )
            market_fen = int(
                self.db.scalar(
                    "SELECT COALESCE(SUM(qty * last_price_fen), 0) FROM position "
                    "WHERE book = ? AND qty > 0",
                    (book_id,),
                    0,
                )
            )
            nav_fen = cash_after + market_fen
            high_water_mark_fen = max(int(account_row["high_water_mark_fen"]), nav_fen)
            realized_total_fen = int(account_row["realized_pnl_fen"]) + realized_fen
            self.db.execute(
                "UPDATE account SET cash_fen = ?, high_water_mark_fen = ?, "
                "realized_pnl_fen = ?, updated_at = ? WHERE book = ?",
                (cash_after, high_water_mark_fen, realized_total_fen, now, book_id),
            )

            fill_id = f"fl-{uuid.uuid4().hex[:16]}"
            self.db.execute(
                "INSERT INTO fill(fill_id, intent_id, book, code, side, qty, price_fen, "
                "notional_fen, commission_fen, transfer_fen, stamp_fen, slippage_fen, "
                "cash_delta_fen, realized_pnl_fen, at, trade_date, actor, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fill_id,
                    intent_text,
                    book_id,
                    code,
                    side,
                    qty,
                    price_fen,
                    notional_fen,
                    commission_fen,
                    transfer_fen,
                    stamp_fen,
                    slippage_fen,
                    cash_delta,
                    realized_fen,
                    at_iso,
                    trade_date,
                    actor_text,
                    now,
                ),
            )
            self.db.execute(
                "UPDATE order_intent SET status = 'filled', filled_at = ?, fill_id = ? "
                "WHERE intent_id = ? AND status = 'pending'",
                (at_iso, fill_id, intent_text),
            )
            self.audit.append(
                actor_text,
                "intent_filled",
                "fill",
                fill_id,
                {
                    "fill_id": fill_id,
                    "intent_id": intent_text,
                    "book": book_id,
                    "code": code,
                    "side": side,
                    "qty": qty,
                    "price_fen": price_fen,
                    "notional_fen": notional_fen,
                    "commission_fen": commission_fen,
                    "transfer_fen": transfer_fen,
                    "stamp_fen": stamp_fen,
                    "slippage_fen": slippage_fen,
                    "cash_delta_fen": cash_delta,
                    "realized_pnl_fen": realized_fen,
                    "cash_after_fen": cash_after,
                    "nav_fen": nav_fen,
                },
            )

        fill = Fill(
            fill_id=fill_id,
            intent_id=intent_text,
            book=book_id,
            code=code,
            side=side,
            qty=qty,
            price=fen_to_money(price_fen),
            notional=fen_to_money(notional_fen),
            commission=fen_to_money(commission_fen),
            transfer=fen_to_money(transfer_fen),
            stamp=fen_to_money(stamp_fen),
            slippage=fen_to_money(slippage_fen),
            cash_delta=fen_to_money(cash_delta),
            realized_pnl=fen_to_money(realized_fen),
            at=at_iso,
            trade_date=trade_date,
            actor=actor_text,
            created_at=now,
        )
        self._emit_safely(
            book_id,
            "fill",
            {
                "event": "fill",
                "date": fill.trade_date,
                "order_id": fill.intent_id,
                "fill_id": fill.fill_id,
                "code": fill.code,
                "side": fill.side,
                "qty": fill.qty,
                "price": float(fill.price),
                "notional": float(fill.notional),
                "commission": float(fill.commission),
                "transfer": float(fill.transfer),
                "stamp": float(fill.stamp),
                "slippage": float(fill.slippage),
                "fees": float(fill.fees),
                "realized_pnl": float(fill.realized_pnl),
                "cash": float(fen_to_money(cash_after)),
                "cash_fen": cash_after,
                "nav": float(fen_to_money(nav_fen)),
                "nav_fen": nav_fen,
                "at": at_iso,
            },
            at=at_iso,
        )
        return fill

    def get_fill_for_intent(self, intent_id: object) -> Fill | None:
        text = util.require_text(intent_id, "intent_id", max_len=100)
        row = self.db.query_one("SELECT * FROM fill WHERE intent_id = ?", (text,))
        return None if row is None else _fill_from_row(row)

    def list_fills(
        self,
        book: object | None = None,
        *,
        trade_date: object | None = None,
        limit: int = 50,
    ) -> list[Fill]:
        clauses: list[str] = []
        args: list[Any] = []
        if book is not None:
            clauses.append("book = ?")
            args.append(normalize_book(book))
        if trade_date is not None:
            clauses.append("trade_date = ?")
            args.append(util.to_date(trade_date))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM fill{where} ORDER BY at DESC, fill_id DESC LIMIT ?",
            tuple(args),
        )
        return [_fill_from_row(row) for row in rows]

    # ── 快照 / 持仓 ──
    def positions(self, book: object, *, include_closed: bool = False) -> list[Position]:
        book_id = normalize_book(book)
        self.require_account(book_id)
        clause = "" if include_closed else " AND qty > 0"
        rows = self.db.query(
            f"SELECT * FROM position WHERE book = ?{clause} ORDER BY code", (book_id,)
        )
        return [_position_from_row(row) for row in rows]

    def snapshot(self, book: object) -> BookState:
        """账户快照：``{cash, positions[], nav, updated_at}``（dataclass 同名字段）。"""
        book_id = normalize_book(book)
        account = self.require_account(book_id)
        positions = tuple(self.positions(book_id))
        market_value = sum((p.market_value for p in positions), ZERO)
        return BookState(
            book=book_id,
            cash=account.cash,
            positions=positions,
            nav=account.cash + market_value,
            updated_at=account.updated_at,
            high_water_mark=account.high_water_mark,
        )

    # ── 日终 ──
    def end_of_day(
        self,
        book: object,
        date: object,
        prices: Mapping[object, object],
        *,
        actor: str = "system",
        at: object = None,
    ) -> EODReport:
        """按收盘价重估、计算当日收益并写 ``account-paper`` 事件。

        - ``date`` 支持 ``YYYY-MM-DD`` / ``YYYYMMDD``；
        - ``prices`` 必须覆盖所有持仓（缺价直接拒绝，不做静默兜底）；
        - 同一天、同价格、同现金的重复调用是幂等的：不重复发事件。
        """
        book_id = normalize_book(book)
        trade_date = util.to_date(date)
        at_iso = util.to_iso(at)
        if not isinstance(prices, Mapping):
            raise ValidationError("prices 必须是 dict[code, close]", detail={"field": "prices"})

        normalized: dict[str, int] = {}
        for raw_code, raw_price in prices.items():
            code = normalize_code(raw_code)
            price_fen = to_fen(to_decimal(raw_price, "price"), "price")
            if price_fen <= 0:
                raise ValidationError(
                    f"收盘价必须大于 0: {code}", detail={"field": "prices", "code": code}
                )
            if code in normalized and normalized[code] != price_fen:
                raise ValidationError(
                    f"同一代码给出多个收盘价: {code}", detail={"field": "prices", "code": code}
                )
            normalized[code] = price_fen

        account = self.require_account(book_id)
        position_rows = self.db.query(
            "SELECT * FROM position WHERE book = ? AND qty > 0 ORDER BY code", (book_id,)
        )
        missing = [
            row["code"] for row in position_rows if str(row["code"]) not in normalized
        ]
        if missing:
            raise MissingPriceError(
                f"日终重估缺少收盘价: {', '.join(missing)}",
                detail={"book": book_id, "trade_date": trade_date, "missing": missing},
            )

        existing_day = self.db.query_one(
            "SELECT * FROM account_day WHERE book = ? AND trade_date = ?",
            (book_id, trade_date),
        )
        prices_unchanged = all(
            int(row["last_price_fen"]) == normalized[str(row["code"])]
            for row in position_rows
        )
        if (
            existing_day is not None
            and prices_unchanged
            and int(existing_day["cash_fen"]) == account.cash_fen
            and existing_day["event_seq"] is not None
        ):
            positions = tuple(_position_from_row(row) for row in position_rows)
            return EODReport(
                book=book_id,
                trade_date=trade_date,
                nav=fen_to_money(int(existing_day["nav_fen"])),
                cash=fen_to_money(int(existing_day["cash_fen"])),
                market_value=fen_to_money(int(existing_day["market_value_fen"])),
                prev_nav=fen_to_money(int(existing_day["prev_nav_fen"] or 0)),
                pnl=fen_to_money(int(existing_day["pnl_fen"])),
                ret=Decimal(str(existing_day["ret"])),
                positions=positions,
                emitted=False,
                event_seq=(
                    None if existing_day["event_seq"] is None else int(existing_day["event_seq"])
                ),
                at=existing_day["computed_at"],
                high_water_mark=account.high_water_mark,
            )

        with self.db.transaction():
            account_row = self.db.query_one(
                "SELECT * FROM account WHERE book = ?", (book_id,)
            )
            if account_row is None:  # pragma: no cover - 上面已 require
                raise AccountNotFoundError(
                    f"book 还没有纸面账户: {book_id}", detail={"book": book_id}
                )
            now = util.now_iso()
            for row in position_rows:
                code = str(row["code"])
                self.db.execute(
                    "UPDATE position SET last_price_fen = ?, updated_at = ? "
                    "WHERE book = ? AND code = ?",
                    (normalized[code], now, book_id, code),
                )
            cash_fen = int(account_row["cash_fen"])
            market_value_fen = sum(
                int(row["qty"]) * normalized[str(row["code"])] for row in position_rows
            )
            nav_fen = cash_fen + market_value_fen
            prev_row = self.db.query_one(
                "SELECT nav_fen FROM account_day WHERE book = ? AND trade_date < ? "
                "ORDER BY trade_date DESC LIMIT 1",
                (book_id, trade_date),
            )
            prev_nav_fen = (
                int(prev_row["nav_fen"])
                if prev_row is not None
                else int(account_row["initial_capital_fen"])
            )
            pnl_fen = nav_fen - prev_nav_fen
            ret = q(
                (Decimal(pnl_fen) / Decimal(prev_nav_fen)) if prev_nav_fen > 0 else ZERO,
                "0.00000001",
            )
            high_water_mark_fen = max(int(account_row["high_water_mark_fen"]), nav_fen)
            self.db.execute(
                "INSERT INTO account_day(book, trade_date, nav_fen, cash_fen, "
                "market_value_fen, prev_nav_fen, pnl_fen, ret, positions_count, "
                "computed_at, event_seq) VALUES(?,?,?,?,?,?,?,?,?,?,NULL) "
                "ON CONFLICT(book, trade_date) DO UPDATE SET "
                "nav_fen = excluded.nav_fen, cash_fen = excluded.cash_fen, "
                "market_value_fen = excluded.market_value_fen, "
                "prev_nav_fen = excluded.prev_nav_fen, pnl_fen = excluded.pnl_fen, "
                "ret = excluded.ret, positions_count = excluded.positions_count, "
                "computed_at = excluded.computed_at, event_seq = NULL",
                (
                    book_id,
                    trade_date,
                    nav_fen,
                    cash_fen,
                    market_value_fen,
                    prev_nav_fen,
                    pnl_fen,
                    format(ret, "f"),
                    len(position_rows),
                    now,
                ),
            )
            self.db.execute(
                "UPDATE account SET high_water_mark_fen = ?, last_eod_date = ?, "
                "last_eod_nav_fen = ?, updated_at = ? WHERE book = ?",
                (high_water_mark_fen, trade_date, nav_fen, now, book_id),
            )
            self.audit.append(
                actor,
                "account_eod",
                "account",
                book_id,
                {
                    "book": book_id,
                    "trade_date": trade_date,
                    "nav_fen": nav_fen,
                    "cash_fen": cash_fen,
                    "market_value_fen": market_value_fen,
                    "prev_nav_fen": prev_nav_fen,
                    "pnl_fen": pnl_fen,
                    "ret": format(ret, "f"),
                    "positions_count": len(position_rows),
                },
            )

        positions = tuple(
            Position(
                book=book_id,
                code=str(row["code"]),
                qty=int(row["qty"]),
                cost=fen_to_money(int(row["cost_fen"])),
                last_price=fen_to_money(normalized[str(row["code"])]),
                updated_at=now,
            )
            for row in position_rows
        )
        event_seq = self._emit_safely(
            book_id,
            "eod",
            {
                "event": "eod",
                "date": trade_date,
                "nav": float(fen_to_money(nav_fen)),
                "nav_fen": nav_fen,
                "cash": float(fen_to_money(cash_fen)),
                "cash_fen": cash_fen,
                "market_value": float(fen_to_money(market_value_fen)),
                "prev_nav": float(fen_to_money(prev_nav_fen)),
                "pnl": float(fen_to_money(pnl_fen)),
                "pnl_fen": pnl_fen,
                "ret": float(ret),
                "positions_count": len(positions),
                "positions": [
                    {
                        "code": p.code,
                        "qty": p.qty,
                        "last_price": float(p.last_price),
                        "market_value": float(p.market_value),
                    }
                    for p in positions[:200]
                ],
                "positions_truncated": len(positions) > 200,
                "high_water_mark": float(fen_to_money(high_water_mark_fen)),
                "at": at_iso,
            },
            at=at_iso,
        )
        if event_seq is not None:
            with self.db.transaction():
                self.db.execute(
                    "UPDATE account_day SET event_seq = ? WHERE book = ? AND trade_date = ?",
                    (event_seq, book_id, trade_date),
                )
        return EODReport(
            book=book_id,
            trade_date=trade_date,
            nav=fen_to_money(nav_fen),
            cash=fen_to_money(cash_fen),
            market_value=fen_to_money(market_value_fen),
            prev_nav=fen_to_money(prev_nav_fen),
            pnl=fen_to_money(pnl_fen),
            ret=ret,
            positions=positions,
            emitted=event_seq is not None,
            event_seq=event_seq,
            at=at_iso,
            high_water_mark=fen_to_money(high_water_mark_fen),
        )

    # ── 内部 ──
    def _emit_safely(self, book: str, event_type: str, payload: Mapping[str, Any], *, at: str) -> int | None:
        """发事件（通知层）：失败只记日志，不影响已提交的账本。"""
        if not self.emit_events:
            return None
        try:
            return self.inbox.emit_account_event(book, event_type, payload, at=at)
        except CompanyError as exc:
            LOGGER.error("account-paper 事件写入失败 book=%s type=%s: %s", book, event_type, exc)
            return None
        except OSError as exc:  # pragma: no cover - 文件系统异常
            LOGGER.error("account-paper 事件文件写入失败 book=%s type=%s: %s", book, event_type, exc)
            return None


def _account_from_row(row) -> Account:
    return Account(
        book=row["book"],
        cash=fen_to_money(int(row["cash_fen"])),
        initial_capital=fen_to_money(int(row["initial_capital_fen"])),
        high_water_mark=fen_to_money(int(row["high_water_mark_fen"])),
        realized_pnl=fen_to_money(int(row["realized_pnl_fen"])),
        opened_at=row["opened_at"],
        updated_at=row["updated_at"],
        last_eod_date=row["last_eod_date"],
    )


def _position_from_row(row) -> Position:
    return Position(
        book=row["book"],
        code=row["code"],
        qty=int(row["qty"]),
        cost=fen_to_money(int(row["cost_fen"])),
        last_price=fen_to_money(int(row["last_price_fen"])),
        updated_at=row["updated_at"],
    )


def _intent_from_row(row) -> OrderIntent:
    return OrderIntent(
        intent_id=row["intent_id"],
        book=row["book"],
        code=row["code"],
        side=row["side"],
        qty=int(row["qty"]),
        price=fen_to_money(int(row["price_fen"])),
        idempotency_key=row["idempotency_key"],
        actor=row["actor"],
        note=row["note"],
        status=row["status"],
        created_at=row["created_at"],
        filled_at=row["filled_at"],
        fill_id=row["fill_id"],
    )


def _fill_from_row(row) -> Fill:
    return Fill(
        fill_id=row["fill_id"],
        intent_id=row["intent_id"],
        book=row["book"],
        code=row["code"],
        side=row["side"],
        qty=int(row["qty"]),
        price=fen_to_money(int(row["price_fen"])),
        notional=fen_to_money(int(row["notional_fen"])),
        commission=fen_to_money(int(row["commission_fen"])),
        transfer=fen_to_money(int(row["transfer_fen"])),
        stamp=fen_to_money(int(row["stamp_fen"])),
        slippage=fen_to_money(int(row["slippage_fen"])),
        cash_delta=fen_to_money(int(row["cash_delta_fen"])),
        realized_pnl=fen_to_money(int(row["realized_pnl_fen"])),
        at=row["at"],
        trade_date=row["trade_date"],
        actor=row["actor"],
        created_at=row["created_at"],
    )


__all__ = ["LOT", "PaperAccount", "SIDES", "normalize_code"]
