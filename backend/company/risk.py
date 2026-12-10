# -*- coding: utf-8 -*-
"""风控引擎：回撤 / 暴露 / 集中度 / 换手，四类限额与四级读数。

口径（全部用 Decimal，避免 float 比例漂移）：

- 回撤 ``drawdown = (high_water_mark - nav) / high_water_mark``；
  历史峰值持久化在 ``account.high_water_mark_fen``；
- 暴露 ``exposure = Σ持仓市值 / nav``；
- 集中度 ``concentration = max(单票市值) / nav``；
- 换手 ``turnover = 当日成交额(买入+卖出名义额) / nav``，按 ``fill.trade_date`` 聚合。

分级（``ratio = value / limit``）：

- ``ratio < 0.9``            → 不报
- ``0.9 ≤ ratio < 1.0``      → ``watch``
- ``1.0 ≤ ratio < 1.2``      → ``breach``
- ``ratio ≥ 1.2``            → ``critical``

去重：同一 ``(book, kind, level)`` 在 ``dedup_seconds``（默认 3600 秒）内
只产生一次事件；窗口记录在 ``risk_state``，即使进程重启也不会重复报警。
升级（watch → breach）算不同 level，会立即再报一次。
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Mapping

from . import alerts, util
from .audit import AuditLog
from .db import LIMIT_KEYS, CompanyDB, limits_to_json, normalize_book
from .errors import CompanyError, RiskLimitError, ValidationError
from .inbox import CompanyInbox
from .models import BookState, RiskEvent
from .money import ZERO, q, to_decimal
from .paper import PaperAccount

LOGGER = logging.getLogger(__name__)

DEFAULT_LIMITS: dict[str, Decimal] = {
    "maxDrawdown": Decimal("0.20"),
    "maxExposure": Decimal("0.90"),
    "maxSingleWeight": Decimal("0.30"),
    "maxDailyTurnover": Decimal("2.00"),
}

WATCH_RATIO = Decimal("0.9")
BREACH_RATIO = Decimal("1.0")
CRITICAL_RATIO = Decimal("1.2")

LEVELS = ("watch", "breach", "critical")

_LABELS = {
    "maxDrawdown": "回撤",
    "maxExposure": "总暴露",
    "maxSingleWeight": "单票集中度",
    "maxDailyTurnover": "当日换手",
}


def level_of(ratio: Decimal) -> str | None:
    """比例 → 等级（None 表示未触发）。"""
    if ratio >= CRITICAL_RATIO:
        return "critical"
    if ratio >= BREACH_RATIO:
        return "breach"
    if ratio >= WATCH_RATIO:
        return "watch"
    return None


class RiskEngine:
    """按 book 计算并落库风控事件。"""

    def __init__(
        self,
        db: CompanyDB,
        *,
        paper: PaperAccount | None = None,
        inbox: CompanyInbox | None = None,
        dedup_seconds: int = 3600,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.paper = paper if paper is not None else PaperAccount(db, emit_events=False)
        self.audit = AuditLog(db)
        self._inbox = inbox
        if isinstance(dedup_seconds, bool) or int(dedup_seconds) <= 0:
            raise ValidationError(
                "dedup_seconds 必须是正整数", detail={"field": "dedup_seconds"}
            )
        self.dedup_window = timedelta(seconds=int(dedup_seconds))
        self._clock = clock

    @property
    def inbox(self) -> CompanyInbox:
        if self._inbox is None:
            self._inbox = CompanyInbox(self.db)
        return self._inbox

    # ── 限额 ──
    def limits_of(self, book: object) -> dict[str, Decimal]:
        """返回该 book 的生效限额（未配置项用默认值补齐）。"""
        book_id = normalize_book(book)
        info = self.db.require_book(book_id)
        merged = dict(DEFAULT_LIMITS)
        merged.update(info["limits"])
        return {key: merged[key] for key in LIMIT_KEYS}

    def set_book_limits(
        self, book: object, limits: Mapping[str, object], *, actor: str = "system"
    ) -> dict[str, Decimal]:
        """合并写入限额（只覆盖传入的键），并写 ``book_limits_set`` 审计。"""
        book_id = normalize_book(book)
        self.db.require_book(book_id)
        if not isinstance(limits, Mapping):
            raise ValidationError("limits 必须是 dict", detail={"field": "limits"})
        parsed: dict[str, Decimal] = {}
        for key, value in dict(limits).items():
            if key not in LIMIT_KEYS:
                raise RiskLimitError(
                    f"未知限额键: {key}（允许: {', '.join(LIMIT_KEYS)}）",
                    detail={"book": book_id, "key": str(key)},
                )
            number = to_decimal(value, key)
            if number <= 0:
                raise RiskLimitError(
                    f"限额 {key} 必须大于 0",
                    detail={"book": book_id, "key": key, "value": str(value)},
                )
            if key == "maxDrawdown" and number > 1:
                raise RiskLimitError(
                    "maxDrawdown 不能大于 1（100%）",
                    detail={"book": book_id, "value": str(value)},
                )
            parsed[key] = number
        current = self.limits_of(book_id)
        if not parsed:
            return current
        merged = {**current, **parsed}
        with self.db.transaction():
            self.db.execute(
                "UPDATE book SET limits_json = ?, updated_at = ? WHERE book = ?",
                (limits_to_json(merged), util.now_iso(), book_id),
            )
            self.audit.append(
                actor,
                "book_limits_set",
                "book",
                book_id,
                {
                    "book": book_id,
                    "limits": {key: format(value, "f") for key, value in merged.items()},
                    "changed": sorted(parsed),
                },
            )
        return merged

    # ── 读数 ──
    def _now(self) -> datetime:
        if self._clock is not None:
            return util.to_datetime(self._clock())
        return util.to_datetime(None)

    def metrics(self, book: object, *, as_of: object = None) -> dict[str, Decimal]:
        """当前四项读数（不落库、不去重，供面板/MCP 直接展示）。"""
        book_id = normalize_book(book)
        state = self.paper.snapshot(book_id)
        moment = util.to_datetime(as_of) if as_of is not None else self._now()
        return self._metrics(state, moment.isoformat(timespec="seconds")[:10])

    def _metrics(self, state: BookState, trade_date: str) -> dict[str, Decimal]:
        nav = state.nav
        if nav <= 0:
            # 净值归零/为负：风险视为最大，避免除零。
            return {
                "maxDrawdown": Decimal("1"),
                "maxExposure": Decimal("1"),
                "maxSingleWeight": Decimal("1"),
                "maxDailyTurnover": ZERO,
            }
        high_water_mark = state.high_water_mark
        drawdown = (high_water_mark - nav) / high_water_mark if high_water_mark > 0 else ZERO
        if drawdown < 0:
            drawdown = ZERO
        gross_fen = int(
            self.db.scalar(
                "SELECT COALESCE(SUM(notional_fen), 0) FROM fill "
                "WHERE book = ? AND trade_date = ?",
                (state.book, trade_date),
                0,
            )
        )
        turnover = (Decimal(gross_fen) / Decimal(100)) / nav
        return {
            "maxDrawdown": drawdown,
            "maxExposure": state.market_value / nav,
            "maxSingleWeight": state.max_weight,
            "maxDailyTurnover": turnover,
        }

    def report(self, book: object, *, as_of: object = None) -> dict[str, Any]:
        """给 MCP/面板的风控报告（含读数与等级，不写库）。"""
        book_id = normalize_book(book)
        limits = self.limits_of(book_id)
        values = self.metrics(book_id, as_of=as_of)
        moment = util.to_datetime(as_of) if as_of is not None else self._now()
        levels: dict[str, str] = {}
        checks: list[dict[str, Any]] = []
        for key in LIMIT_KEYS:
            limit = limits[key]
            value = values[key]
            ratio_value = value / limit if limit > 0 else ZERO
            level = level_of(ratio_value) or "ok"
            levels[key] = level
            checks.append(
                {
                    "kind": key,
                    "label": _LABELS[key],
                    "value": float(value),
                    "limit": float(limit),
                    "ratio": float(ratio_value),
                    "level": level,
                }
            )
        state = self.paper.snapshot(book_id)
        return {
            "book": book_id,
            "at": moment.isoformat(timespec="seconds"),
            "nav": float(state.nav),
            "cash": float(state.cash),
            "market_value": float(state.market_value),
            "high_water_mark": float(state.high_water_mark),
            "limits": {key: float(value) for key, value in limits.items()},
            "metrics": {key: float(value) for key, value in values.items()},
            "levels": levels,
            "checks": checks,
        }

    # ── 评估 ──
    def evaluate(
        self,
        book: object,
        *,
        as_of: object = None,
        persist: bool = True,
        actor: str = "system",
    ) -> list[RiskEvent]:
        """计算并（默认）落库需要上报的事件；1 小时内同 level 去重。"""
        book_id = normalize_book(book)
        moment = util.to_datetime(as_of) if as_of is not None else self._now()
        as_of_iso = moment.isoformat(timespec="seconds")
        limits = self.limits_of(book_id)
        state = self.paper.snapshot(book_id)
        values = self._metrics(state, as_of_iso[:10])
        events: list[RiskEvent] = []
        for kind in LIMIT_KEYS:
            limit = limits[kind]
            value = values[kind]
            if limit <= 0:  # 理论上 set_book_limits 已拒绝，这里防御
                continue
            ratio_value = value / limit
            level = level_of(ratio_value)
            if level is None:
                continue
            dedup_key = f"{book_id}:{kind}:{level}"
            if persist and self._suppressed(book_id, kind, level, moment):
                continue
            message = (
                f"{_LABELS[kind]} {_pct(value)} / 限额 {_pct(limit)}"
                f" = {_ratio_text(ratio_value)}× → {level}"
            )
            event = RiskEvent(
                book=book_id,
                kind=kind,
                level=level,
                value=q(value, "0.00000001"),
                limit=limit,
                ratio=q(ratio_value, "0.000001"),
                message=message,
                at=as_of_iso,
                dedup_key=dedup_key,
            )
            if persist:
                event = self._persist_event(event, moment, actor)
            events.append(event)
        return events

    def evaluate_and_emit(
        self, book: object, *, as_of: object = None, actor: str = "system"
    ) -> list[tuple[RiskEvent, int | None]]:
        """评估并把新事件写进 ``risk-monitor.jsonl``（返回事件与 seq）。

        P1 失败语义：单条发件失败**只影响这一条**（``seq`` 为 ``None``），
        事件信封已由 ``inbox`` 放进 ``outbox`` 等待补发，同时发 ``RISK_EMIT_FAILED``
        告警；其它事件与其它 book 继续（调度器逐簿调用、逐簿捕获）。
        """
        events = self.evaluate(book, as_of=as_of, actor=actor)
        results: list[tuple[RiskEvent, int | None]] = []
        for event in events:
            seq: int | None = None
            try:
                seqs = self.inbox.emit_risk_events(book, [event], actor=actor, at=event.at)
                seq = seqs[0] if seqs else None
            except (CompanyError, OSError) as exc:
                LOGGER.error("risk 事件写入失败 book=%s kind=%s: %s", book, event.kind, exc)
                alerts.emit(
                    "error",
                    alerts.RISK_EMIT_FAILED,
                    f"风控事件发件失败（{book} / {event.kind}）",
                    f"{type(exc).__name__}: {exc}；事件已进 outbox，等待调度器补发",
                    key=f"{book}:{event.kind}",
                    extra={
                        "book": str(book),
                        "risk_kind": event.kind,
                        "risk_level": event.level,
                        "risk_event_id": event.event_id,
                    },
                )
            if seq is not None and event.event_id is not None:
                with self.db.transaction():
                    self.db.execute(
                        "UPDATE risk_event SET inbox_seq = ? WHERE event_id = ?",
                        (seq, event.event_id),
                    )
            results.append((event, seq))
        return results

    # ── 历史 / 去重 ──
    def recent_events(
        self, book: object | None = None, *, limit: int = 50
    ) -> list[RiskEvent]:
        clauses: list[str] = []
        args: list[Any] = []
        if book is not None:
            clauses.append("book = ?")
            args.append(normalize_book(book))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM risk_event{where} ORDER BY event_id DESC LIMIT ?",
            tuple(args),
        )
        return [_event_from_row(row) for row in rows]

    def _suppressed(self, book: str, kind: str, level: str, moment: datetime) -> bool:
        row = self.db.query_one(
            "SELECT last_at FROM risk_state WHERE book = ? AND kind = ? AND level = ?",
            (book, kind, level),
        )
        if row is None:
            return False
        try:
            last = util.to_datetime(row["last_at"])
        except CompanyError:  # pragma: no cover - 脏数据兜底
            return False
        return (moment - last) < self.dedup_window

    def _persist_event(self, event: RiskEvent, moment: datetime, actor: str) -> RiskEvent:
        with self.db.transaction():
            cursor = self.db.execute(
                "INSERT INTO risk_event(book, kind, level, value, limit_value, ratio, "
                "message, at, dedup_key) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    event.book,
                    event.kind,
                    event.level,
                    format(event.value, "f"),
                    format(event.limit, "f"),
                    format(event.ratio, "f"),
                    event.message,
                    event.at,
                    event.dedup_key,
                ),
            )
            event_id = int(cursor.lastrowid)
            self.db.execute(
                "INSERT INTO risk_state(book, kind, level, last_at, value) "
                "VALUES(?,?,?,?,?) ON CONFLICT(book, kind, level) DO UPDATE SET "
                "last_at = excluded.last_at, value = excluded.value",
                (
                    event.book,
                    event.kind,
                    event.level,
                    event.at,
                    format(event.value, "f"),
                ),
            )
            self.audit.append(
                actor,
                "risk_event",
                "risk_event",
                str(event_id),
                {
                    "risk_event_id": event_id,
                    "book": event.book,
                    "kind": event.kind,
                    "level": event.level,
                    "value": format(event.value, "f"),
                    "limit": format(event.limit, "f"),
                    "ratio": format(event.ratio, "f"),
                    "dedup_key": event.dedup_key,
                },
            )
        return replace(event, event_id=event_id)


def _pct(value: Decimal) -> str:
    return f"{value * 100:.2f}%"


def _ratio_text(value: Decimal) -> str:
    return f"{value:.2f}"


def _event_from_row(row) -> RiskEvent:
    return RiskEvent(
        book=row["book"],
        kind=row["kind"],
        level=row["level"],
        value=Decimal(str(row["value"])),
        limit=Decimal(str(row["limit_value"])),
        ratio=Decimal(str(row["ratio"])),
        message=row["message"],
        at=row["at"],
        dedup_key=row["dedup_key"],
        event_id=int(row["event_id"]),
    )


__all__ = [
    "BREACH_RATIO",
    "CRITICAL_RATIO",
    "DEFAULT_LIMITS",
    "LEVELS",
    "WATCH_RATIO",
    "RiskEngine",
    "level_of",
]
