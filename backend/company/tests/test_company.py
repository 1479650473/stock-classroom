# -*- coding: utf-8 -*-
"""backend.company 的 unittest（纯标准库，临时目录，不碰仓库 data/）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_company -v
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from backend.company import (
    AccountNotFoundError,
    AuditLog,
    BookNotPaperError,
    CompanyDB,
    CompanyInbox,
    EvidenceConflictError,
    EvidenceIncompleteError,
    EvidenceStore,
    InboxError,
    InsufficientCashError,
    InsufficientPositionError,
    IntentNotPendingError,
    MissingPriceError,
    PaperAccount,
    RiskEngine,
    RiskLimitError,
    SCHEMA_VERSION,
    UnknownBookError,
    UnknownEvidenceError,
    UnknownIntentError,
    ValidationError,
)
from backend.company.money import fen_to_money, q, to_decimal, to_fen
from backend.workbench import protocol

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = sys.executable

BUY_AT = "2026-11-03T09:35:00+08:00"
HIGH_LIMITS = {
    "maxExposure": "10",
    "maxSingleWeight": "10",
    "maxDailyTurnover": "10",
}


class CompanyTestCase(unittest.TestCase):
    """每个用例一个临时 DB + inbox；结束先关连接再删目录。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)
        self.paper = PaperAccount(self.db)
        self.risk = RiskEngine(self.db, paper=self.paper)
        self.evidence = EvidenceStore(self.db)
        package_logger = logging.getLogger("backend.company")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)
        # P1：发件失败会发告警（真实写 data/notifications.json）。本套件验证账本/inbox
        # 语义，统一静音；告警行为由 tests/test_p1.py 断言。
        alerts_patcher = mock.patch("backend.company.alerts.emit",
                                    return_value={"ok": True})
        alerts_patcher.start()
        self.addCleanup(alerts_patcher.stop)

    # ── 小工具 ──
    def open_book(self, book: str = "alpha", capital: str = "100000", **kwargs):
        return self.paper.open_account(book, capital, **kwargs)

    def submit_buy(
        self,
        book: str = "alpha",
        code: str = "600000",
        qty: int = 1000,
        price: str = "10.00",
        key: str = "k-1",
        at: str = BUY_AT,
    ):
        intent = self.paper.submit_intent(book, code, "buy", qty, price, key, "tester")
        return self.paper.execute_intent(intent.intent_id, price, "tester", at=at)

    def make_evidence(self, hypothesis: str = "h-1", **overrides) -> dict:
        entry = {
            "hypothesis": hypothesis,
            "strategy": "mom-v1",
            "run_id": "wb-20261103-000000-deadbeef",
            "state": "accepted",
            "summary": "20 日动量在中证 500 上有效",
            "protocol_version": "wb-proto-v0",
            "metric_definition_version": "wb-metrics-v0",
            "manifest_hash": "a" * 64,
            "limitations": "未覆盖 2024 年后",
            "actor": "researcher",
        }
        entry.update(overrides)
        return entry


class MoneyTest(CompanyTestCase):
    def test_decimal_semantics_no_float_drift(self) -> None:
        self.assertEqual(Decimal("0.1") + Decimal("0.2"), Decimal("0.3"))
        self.assertEqual(to_fen("0.1") + to_fen("0.2"), to_fen("0.3"))
        # float 入参经 str 再 Decimal，0.1+0.2 的二进制尾巴不会进账本
        self.assertEqual(to_fen(0.1 + 0.2), 30)
        self.assertEqual(to_fen(0.1), 10)
        self.assertEqual(fen_to_money(30), Decimal("0.30"))
        self.assertEqual(fen_to_money(1001), Decimal("10.01"))
        # 四舍五入到分（ROUND_HALF_UP）
        self.assertEqual(to_fen("10.005"), 1001)
        self.assertEqual(q("0.009899", "0.00000001"), Decimal("0.00989900"))

    def test_money_rejects_bad_input(self) -> None:
        for bad in (True, False, float("nan"), float("inf"), "", "abc", None, [1]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    to_fen(bad)
        with self.assertRaises(ValidationError):
            to_decimal("NaN")
        with self.assertRaises(ValidationError):
            to_decimal("Infinity")

    def test_db_money_columns_are_integers(self) -> None:
        self.open_book()
        self.submit_buy()
        cash_type = self.db.scalar(
            "SELECT typeof(cash_fen) FROM account WHERE book = 'alpha'"
        )
        self.assertEqual(cash_type, "integer")
        cost_type = self.db.scalar(
            "SELECT typeof(cost_fen) FROM position WHERE book = 'alpha'"
        )
        self.assertEqual(cost_type, "integer")
        cash_fen = self.db.scalar("SELECT cash_fen FROM account WHERE book = 'alpha'")
        self.assertEqual(fen_to_money(int(cash_fen)), Decimal("89989.90"))


class SchemaTest(CompanyTestCase):
    def test_schema_version_and_tables(self) -> None:
        # P3 迁移后版本号 bump 到 company-db-v5（Q3/Q4/P0-1/P1 库会被自动升级，
        # 见 test_q4/test_scheduler/test_p1/test_p3）。
        self.assertEqual(self.db.schema_version(), SCHEMA_VERSION)
        self.assertEqual(self.db.schema_version(), "company-db-v5")
        tables = {
            row["name"]
            for row in self.db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        for expected in (
            "account",
            "position",
            "order_intent",
            "fill",
            "evidence",
            "audit",
            "counters",
            "book",
            "account_day",
            "risk_state",
            "schedule_run",
            "outbox",
            "model_metric_cursor",
        ):
            self.assertIn(expected, tables)

    def test_book_registry_states(self) -> None:
        info = self.db.register_book("research-1", state="research", actor="tester")
        self.assertEqual(info["state"], "research")
        self.assertEqual(self.db.require_book("research-1")["state"], "research")
        with self.assertRaises(ValidationError):
            # 'live' 是 Q4 合法状态（实盘簿，只接人审 live 意向）；非法值仍然拒绝。
            self.db.register_book("bad-1", state="bogus")
        with self.assertRaises(UnknownBookError):
            self.db.require_book("nope")
        actions = [entry.action for entry in self.audit.list(50)]
        self.assertIn("book_registered", actions)


class PaperTest(CompanyTestCase):
    def test_open_account_idempotent(self) -> None:
        first = self.open_book()
        second = self.open_book()
        self.assertEqual(first.book, second.book)
        self.assertEqual(second.cash, Decimal("100000.00"))
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM account"), 1)
        self.assertEqual(self.audit.count(action="account_opened"), 1)

    def test_submit_intent_idempotency_key(self) -> None:
        self.open_book()
        first = self.paper.submit_intent("alpha", "600000", "buy", 100, "10.00", "key-1", "pm")
        second = self.paper.submit_intent("alpha", "600000", "buy", 100, "10.00", "key-1", "pm")
        self.assertEqual(first.intent_id, second.intent_id)
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM order_intent WHERE book = 'alpha'"), 1
        )
        self.assertEqual(self.audit.count(action="intent_submitted"), 1)

    def test_invalid_side_qty_price(self) -> None:
        self.open_book()
        cases = [
            {"side": "short", "qty": 100, "price": "10.00", "field": "side"},
            {"side": "buy", "qty": 0, "price": "10.00", "field": "qty"},
            {"side": "buy", "qty": -100, "price": "10.00", "field": "qty"},
            {"side": "buy", "qty": 150, "price": "10.00", "field": "qty"},
            {"side": "buy", "qty": 100.5, "price": "10.00", "field": "qty"},
            {"side": "buy", "qty": 100, "price": 0, "field": "price"},
            {"side": "buy", "qty": 100, "price": "-1", "field": "price"},
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ValidationError) as ctx:
                    self.paper.submit_intent(
                        "alpha", "600000", case["side"], case["qty"], case["price"], "k", "pm"
                    )
                self.assertEqual(ctx.exception.detail.get("field"), case["field"])
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM order_intent"), 0)

    def test_unregistered_book_rejected(self) -> None:
        with self.assertRaises(UnknownBookError) as ctx:
            self.paper.submit_intent("ghost", "600000", "buy", 100, "10.00", "k", "pm")
        self.assertEqual(ctx.exception.code, "book_not_registered")

    def test_research_book_rejected(self) -> None:
        self.db.register_book("research-1", state="research", actor="tester")
        with self.assertRaises(BookNotPaperError) as ctx:
            self.paper.submit_intent(
                "research-1", "600000", "buy", 100, "10.00", "k", "pm"
            )
        self.assertEqual(ctx.exception.code, "book_not_paper")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM order_intent"), 0)

    def test_shadow_book_allowed(self) -> None:
        self.open_book("shadow-1", state="shadow")
        intent = self.paper.submit_intent(
            "shadow-1", "600000", "buy", 100, "10.00", "k", "pm"
        )
        self.assertEqual(intent.status, "pending")
        fill = self.paper.execute_intent(
            intent.intent_id, "10.00", "broker", at=BUY_AT
        )
        self.assertEqual(fill.qty, 100)

    def test_execute_requires_account(self) -> None:
        self.db.register_book("no-account", state="paper", actor="tester")
        intent = self.paper.submit_intent(
            "no-account", "600000", "buy", 100, "10.00", "k", "pm"
        )
        with self.assertRaises(AccountNotFoundError):
            self.paper.execute_intent(intent.intent_id, "10.00", "broker", at=BUY_AT)

    def test_execute_updates_cash_and_position(self) -> None:
        self.open_book()
        fill = self.submit_buy()
        self.assertEqual(fill.notional, Decimal("10000.00"))
        self.assertEqual(fill.commission, Decimal("5.00"))
        self.assertEqual(fill.transfer, Decimal("0.10"))
        self.assertEqual(fill.stamp, Decimal("0.00"))
        self.assertEqual(fill.slippage, Decimal("5.00"))
        self.assertEqual(fill.cash_delta, Decimal("-10010.10"))
        account = self.paper.get_account("alpha")
        self.assertEqual(account.cash, Decimal("89989.90"))
        position = self.paper.positions("alpha")[0]
        self.assertEqual(position.qty, 1000)
        self.assertEqual(position.cost, Decimal("10010.10"))
        self.assertEqual(position.last_price, Decimal("10.00"))
        intent = self.paper.get_intent(fill.intent_id)
        self.assertEqual(intent.status, "filled")
        self.assertEqual(intent.fill_id, fill.fill_id)

    def test_duplicate_execution_rejected(self) -> None:
        self.open_book()
        fill = self.submit_buy()
        with self.assertRaises(IntentNotPendingError) as ctx:
            self.paper.execute_intent(fill.intent_id, "10.50", "broker", at=BUY_AT)
        self.assertEqual(ctx.exception.detail.get("fill_id"), fill.fill_id)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 1)
        self.assertEqual(self.paper.get_account("alpha").cash, Decimal("89989.90"))
        self.assertEqual(self.paper.positions("alpha")[0].qty, 1000)
        self.assertEqual(self.audit.count(action="intent_filled"), 1)

    def test_unknown_intent_rejected(self) -> None:
        with self.assertRaises(UnknownIntentError):
            self.paper.execute_intent("oi-nope", "10.00", "broker", at=BUY_AT)

    def test_fees_match_protocol_constants(self) -> None:
        self.open_book()
        buy = self.submit_buy(qty=1000, price="10.00")
        components = protocol.fee_components(10000.0, "buy")
        self.assertEqual(buy.commission, Decimal(str(components["commission"])))
        self.assertEqual(buy.transfer, Decimal(str(components["transfer"])))
        self.assertEqual(buy.stamp, Decimal(str(components["stamp"])))
        self.assertEqual(
            buy.slippage,
            Decimal(str(protocol.slippage_cash(10000.0, protocol.SLIPPAGE_BPS_CORE))).quantize(
                Decimal("0.01")
            ),
        )
        sell_intent = self.paper.submit_intent(
            "alpha", "600000", "sell", 500, "12.00", "sell-1", "pm"
        )
        sell = self.paper.execute_intent(sell_intent.intent_id, "12.00", "broker", at=BUY_AT)
        sell_components = protocol.fee_components(6000.0, "sell")
        self.assertEqual(sell.commission, Decimal(str(sell_components["commission"])))
        self.assertEqual(sell.transfer, Decimal(str(sell_components["transfer"])))
        self.assertEqual(sell.stamp, Decimal(str(sell_components["stamp"])))
        self.assertEqual(
            sell.slippage,
            Decimal(str(protocol.slippage_cash(6000.0, protocol.SLIPPAGE_BPS_CORE))).quantize(
                Decimal("0.01")
            ),
        )

    def test_estimate_fees_matches_fill(self) -> None:
        self.open_book()
        estimate = self.paper.estimate_fees("buy", 1000, "10.00")
        fill = self.submit_buy()
        self.assertEqual(estimate["commission"], fill.commission)
        self.assertEqual(estimate["transfer"], fill.transfer)
        self.assertEqual(estimate["slippage"], fill.slippage)
        self.assertEqual(estimate["fees"], fill.fees)
        self.assertEqual(estimate["notional"], fill.notional)

    def test_insufficient_cash(self) -> None:
        self.open_book(capital="1000")
        intent = self.paper.submit_intent(
            "alpha", "600000", "buy", 1000, "10.00", "k", "pm"
        )
        with self.assertRaises(InsufficientCashError) as ctx:
            self.paper.execute_intent(intent.intent_id, "10.00", "broker", at=BUY_AT)
        self.assertEqual(ctx.exception.detail["required_fen"], 1001010)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_insufficient_position(self) -> None:
        self.open_book()
        intent = self.paper.submit_intent(
            "alpha", "600000", "sell", 100, "10.00", "k", "pm"
        )
        with self.assertRaises(InsufficientPositionError):
            self.paper.execute_intent(intent.intent_id, "10.00", "broker", at=BUY_AT)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_sell_realizes_pnl(self) -> None:
        self.open_book()
        self.submit_buy(qty=1000, price="10.00", key="buy-1")
        sell_intent = self.paper.submit_intent(
            "alpha", "600000", "sell", 500, "12.00", "sell-1", "pm"
        )
        fill = self.paper.execute_intent(
            sell_intent.intent_id, "12.00", "broker", at=BUY_AT
        )
        self.assertEqual(fill.notional, Decimal("6000.00"))
        self.assertEqual(fill.commission, Decimal("5.00"))
        self.assertEqual(fill.transfer, Decimal("0.06"))
        self.assertEqual(fill.stamp, Decimal("3.00"))
        self.assertEqual(fill.slippage, Decimal("3.00"))
        self.assertEqual(fill.cash_delta, Decimal("5988.94"))
        self.assertEqual(fill.realized_pnl, Decimal("983.89"))
        account = self.paper.get_account("alpha")
        self.assertEqual(account.cash, Decimal("95978.84"))
        self.assertEqual(account.realized_pnl, Decimal("983.89"))
        position = self.paper.positions("alpha")[0]
        self.assertEqual(position.qty, 500)
        self.assertEqual(position.cost, Decimal("5005.05"))
        self.assertEqual(position.last_price, Decimal("12.00"))

    def test_snapshot_shape_and_nav(self) -> None:
        self.open_book()
        self.submit_buy()
        snapshot = self.paper.snapshot("alpha")
        self.assertEqual(snapshot.cash, Decimal("89989.90"))
        self.assertEqual(snapshot.nav, Decimal("99989.90"))
        self.assertEqual(snapshot.market_value, Decimal("10000.00"))
        self.assertEqual(snapshot.high_water_mark, Decimal("100000.00"))
        self.assertEqual(len(snapshot.positions), 1)
        # 兼容 dict 式访问
        self.assertEqual(snapshot["nav"], 99989.9)
        self.assertEqual(snapshot["cash"], 89989.9)
        with self.assertRaises(AccountNotFoundError):
            self.paper.snapshot("ghost")


class EodTest(CompanyTestCase):
    def test_eod_revaluation_and_return(self) -> None:
        self.open_book()
        self.submit_buy()
        report = self.paper.end_of_day(
            "alpha", "2026-11-03", {"600000": "11.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.assertEqual(report.nav, Decimal("100989.90"))
        self.assertEqual(report.cash, Decimal("89989.90"))
        self.assertEqual(report.market_value, Decimal("11000.00"))
        self.assertEqual(report.prev_nav, Decimal("100000.00"))
        self.assertEqual(report.pnl, Decimal("989.90"))
        self.assertEqual(report.ret, Decimal("0.009899"))
        self.assertEqual(report.high_water_mark, Decimal("100989.90"))
        self.assertTrue(report.emitted)
        self.assertIsInstance(report.event_seq, int)
        rows = self.inbox.read("account")
        eod_rows = [row for row in rows if row["type"] == "account.eod"]
        self.assertEqual(len(eod_rows), 1)
        self.assertEqual(eod_rows[0]["thread"], "account:alpha:2026-11-03")
        self.assertEqual(eod_rows[0]["nav_fen"], 10098990)
        day = self.db.query_one(
            "SELECT * FROM account_day WHERE book='alpha' AND trade_date='2026-11-03'"
        )
        self.assertEqual(int(day["nav_fen"]), 10098990)
        self.assertEqual(int(day["event_seq"]), report.event_seq)

    def test_eod_second_run_is_idempotent(self) -> None:
        self.open_book()
        self.submit_buy()
        first = self.paper.end_of_day(
            "alpha", "2026-11-03", {"600000": "11.00"}, at="2026-11-03T15:00:00+08:00"
        )
        second = self.paper.end_of_day(
            "alpha", "2026-11-03", {"600000": "11.00"}, at="2026-11-03T15:05:00+08:00"
        )
        self.assertTrue(first.emitted)
        self.assertFalse(second.emitted)
        self.assertEqual(second.event_seq, first.event_seq)
        self.assertEqual(second.nav, first.nav)
        eod_rows = [row for row in self.inbox.read("account") if row["type"] == "account.eod"]
        self.assertEqual(len(eod_rows), 1)

    def test_eod_missing_price_rejected(self) -> None:
        self.open_book()
        self.submit_buy()
        with self.assertRaises(MissingPriceError) as ctx:
            self.paper.end_of_day("alpha", "2026-11-03", {})
        self.assertEqual(ctx.exception.code, "missing_price")
        self.assertIn("600000", ctx.exception.detail["missing"])

    def test_eod_retry_after_inbox_failure(self) -> None:
        """事件写入失败不回滚账本；同价重跑会补发（而不是永远 emitted=False）。"""
        self.open_book()
        self.submit_buy()

        class FailingInbox:
            def emit_account_event(self, *args, **kwargs):
                raise InboxError("模拟文件系统故障")

        self.paper._inbox = FailingInbox()
        first = self.paper.end_of_day(
            "alpha", "2026-11-03", {"600000": "11.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.assertFalse(first.emitted)
        self.assertIsNone(first.event_seq)
        self.assertEqual(first.nav, Decimal("100989.90"))  # 账本已提交
        self.paper._inbox = CompanyInbox(self.db)
        second = self.paper.end_of_day(
            "alpha", "2026-11-03", {"600000": "11.00"}, at="2026-11-03T15:01:00+08:00"
        )
        self.assertTrue(second.emitted)
        self.assertIsInstance(second.event_seq, int)
        eod_rows = [row for row in self.inbox.read("account") if row["type"] == "account.eod"]
        self.assertEqual(len(eod_rows), 1)

    def test_eod_rejects_bad_date(self) -> None:
        self.open_book()
        with self.assertRaises(ValidationError):
            self.paper.end_of_day("alpha", "2026-13-40", {"600000": "10.00"})


class RiskTest(CompanyTestCase):
    def _drawdown_events(self, book: str, limit: str):
        self.open_book(book)
        self.submit_buy(book=book, key=f"{book}-buy")
        self.paper.end_of_day(
            book,
            "2026-11-03",
            {"600000": "8.00"},
            at="2026-11-03T15:00:00+08:00",
        )
        self.risk.set_book_limits(book, {"maxDrawdown": limit, **HIGH_LIMITS})
        events = self.risk.evaluate(book, as_of="2026-11-03T15:05:00+08:00")
        return [event for event in events if event.kind == "maxDrawdown"]

    def test_drawdown_levels(self) -> None:
        cases = [
            ("0.05", None),
            ("0.021", "watch"),
            ("0.020", "breach"),
            ("0.0167", "critical"),
        ]
        for index, (limit, expected) in enumerate(cases):
            with self.subTest(limit=limit):
                events = self._drawdown_events(f"dd-{index}", limit)
                if expected is None:
                    self.assertEqual(events, [])
                else:
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0].level, expected)

    def _single_metric_events(self, book: str, kind: str, limit: str, as_of: str):
        self.open_book(book)
        self.submit_buy(book=book, key=f"{book}-buy")
        limits = {"maxDrawdown": "1", **HIGH_LIMITS}
        limits[kind] = limit
        self.risk.set_book_limits(book, limits)
        events = self.risk.evaluate(book, as_of=as_of)
        return [event for event in events if event.kind == kind]

    def test_exposure_levels(self) -> None:
        cases = [("0.50", None), ("0.11", "watch"), ("0.10", "breach"), ("0.08", "critical")]
        for index, (limit, expected) in enumerate(cases):
            with self.subTest(limit=limit):
                events = self._single_metric_events(
                    f"exp-{index}", "maxExposure", limit, "2026-11-03T10:00:00+08:00"
                )
                self.assertEqual(len(events), 1 if expected else 0)
                if expected:
                    self.assertEqual(events[0].level, expected)

    def test_concentration_levels(self) -> None:
        cases = [("0.50", None), ("0.11", "watch"), ("0.10", "breach"), ("0.08", "critical")]
        for index, (limit, expected) in enumerate(cases):
            with self.subTest(limit=limit):
                events = self._single_metric_events(
                    f"con-{index}", "maxSingleWeight", limit, "2026-11-03T10:00:00+08:00"
                )
                self.assertEqual(len(events), 1 if expected else 0)
                if expected:
                    self.assertEqual(events[0].level, expected)

    def test_turnover_levels(self) -> None:
        cases = [("0.50", None), ("0.11", "watch"), ("0.10", "breach"), ("0.08", "critical")]
        for index, (limit, expected) in enumerate(cases):
            with self.subTest(limit=limit):
                events = self._single_metric_events(
                    f"turn-{index}", "maxDailyTurnover", limit, "2026-11-03T10:00:00+08:00"
                )
                self.assertEqual(len(events), 1 if expected else 0)
                if expected:
                    self.assertEqual(events[0].level, expected)

    def test_limits_default_and_override(self) -> None:
        self.open_book("limits-book")
        defaults = self.risk.limits_of("limits-book")
        self.assertEqual(defaults["maxDrawdown"], Decimal("0.20"))
        self.assertEqual(defaults["maxExposure"], Decimal("0.90"))
        merged = self.risk.set_book_limits(
            "limits-book", {"maxDrawdown": "0.1"}, actor="risk-officer"
        )
        self.assertEqual(merged["maxDrawdown"], Decimal("0.1"))
        self.assertEqual(merged["maxExposure"], Decimal("0.90"))
        self.assertEqual(self.risk.limits_of("limits-book")["maxDrawdown"], Decimal("0.1"))
        self.assertEqual(self.audit.count(action="book_limits_set"), 1)

    def test_invalid_limits(self) -> None:
        self.open_book("limits-bad")
        for bad in (
            {"maxLeverage": "2"},
            {"maxDrawdown": "-0.1"},
            {"maxDrawdown": "1.5"},
            {"maxExposure": "0"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(RiskLimitError):
                    self.risk.set_book_limits("limits-bad", bad)

    def test_dedup_within_hour_and_after_window(self) -> None:
        self.open_book("dedup")
        self.submit_buy(book="dedup", key="dedup-buy")
        self.paper.end_of_day(
            "dedup", "2026-11-03", {"600000": "8.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.risk.set_book_limits("dedup", {"maxDrawdown": "0.02", **HIGH_LIMITS})
        first = self.risk.evaluate("dedup", as_of="2026-11-03T15:05:00+08:00")
        self.assertEqual([event.kind for event in first], ["maxDrawdown"])
        suppressed = self.risk.evaluate("dedup", as_of="2026-11-03T15:35:00+08:00")
        self.assertEqual(suppressed, [])
        repeated = self.risk.evaluate("dedup", as_of="2026-11-03T16:06:00+08:00")
        self.assertEqual([event.kind for event in repeated], ["maxDrawdown"])
        self.assertEqual(len(self.risk.recent_events("dedup")), 2)

    def test_evaluate_and_emit_writes_inbox(self) -> None:
        self.open_book("riskemit")
        self.submit_buy(book="riskemit", key="riskemit-buy")
        self.paper.end_of_day(
            "riskemit", "2026-11-03", {"600000": "8.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.risk.set_book_limits("riskemit", {"maxDrawdown": "0.02", **HIGH_LIMITS})
        results = self.risk.evaluate_and_emit(
            "riskemit", as_of="2026-11-03T15:05:00+08:00"
        )
        self.assertEqual(len(results), 1)
        event, seq = results[0]
        self.assertIsInstance(seq, int)
        rows = self.inbox.read("risk")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "drawdown")
        self.assertEqual(rows[0]["type"], "risk.drawdown")
        self.assertEqual(rows[0]["thread"], "risk:riskemit:drawdown")
        self.assertEqual(rows[0]["level"], "breach")
        self.assertEqual(rows[0]["metric"], "maxDrawdown")
        self.assertAlmostEqual(rows[0]["value"], 0.020101, places=6)
        self.assertEqual(rows[0]["seq"], seq)
        stored = self.db.scalar(
            "SELECT inbox_seq FROM risk_event WHERE book = 'riskemit'"
        )
        self.assertEqual(stored, seq)
        self.assertEqual(event.event_id, 1)

    def test_metrics_report(self) -> None:
        self.open_book("metrics")
        self.submit_buy(book="metrics", key="metrics-buy")
        report = self.risk.report("metrics", as_of="2026-11-03T10:00:00+08:00")
        self.assertEqual(report["book"], "metrics")
        self.assertGreater(report["metrics"]["maxExposure"], 0.09)
        self.assertLess(report["metrics"]["maxExposure"], 0.11)
        self.assertEqual(report["levels"]["maxDrawdown"], "ok")
        self.assertEqual(len(report["checks"]), 4)


class EvidenceTest(CompanyTestCase):
    def test_missing_required_fields(self) -> None:
        for field in ("run_id", "manifest_hash", "protocol_version"):
            entry = self.make_evidence()
            entry.pop(field)
            with self.subTest(field=field):
                with self.assertRaises(EvidenceIncompleteError) as ctx:
                    self.evidence.record(entry)
                self.assertEqual(ctx.exception.code, "evidence_incomplete")
                self.assertEqual(ctx.exception.detail["missing"], [field])
        self.assertEqual(self.evidence.count(), 0)

    def test_record_and_get(self) -> None:
        saved = self.evidence.record(self.make_evidence())
        self.assertEqual(saved.version, 1)
        self.assertEqual(saved.state, "accepted")
        fetched = self.evidence.get("h-1")
        self.assertEqual(fetched.evidence_id, saved.evidence_id)
        self.assertEqual(fetched.manifest_hash, "a" * 64)
        self.assertEqual(self.audit.count(action="evidence_recorded"), 1)

    def test_record_same_content_is_idempotent(self) -> None:
        first = self.evidence.record(self.make_evidence())
        second = self.evidence.record(self.make_evidence())
        self.assertEqual(first.evidence_id, second.evidence_id)
        self.assertEqual(self.evidence.count(), 1)

    def test_new_version_requires_retract(self) -> None:
        self.evidence.record(self.make_evidence())
        with self.assertRaises(EvidenceConflictError):
            self.evidence.record(self.make_evidence(summary="改口：结论不成立"))
        retracted = self.evidence.retract("h-1", "发现前视偏差", "auditor")
        self.assertEqual(retracted.state, "retracted")
        second = self.evidence.record(self.make_evidence(summary="修正后的结论"))
        self.assertEqual(second.version, 2)
        self.assertEqual(self.evidence.get("h-1").summary, "修正后的结论")
        history = self.evidence.history("h-1")
        self.assertEqual([entry.version for entry in history], [1, 2])
        self.assertEqual(history[0].state, "retracted")
        self.assertEqual(history[0].summary, "20 日动量在中证 500 上有效")

    def test_retract_idempotent_and_keeps_row(self) -> None:
        saved = self.evidence.record(self.make_evidence())
        first = self.evidence.retract("h-1", "样本外失效", "auditor")
        second = self.evidence.retract("h-1", "样本外失效", "auditor")
        self.assertEqual(first.evidence_id, saved.evidence_id)
        self.assertEqual(second.evidence_id, saved.evidence_id)
        self.assertEqual(second.version, 1)
        self.assertEqual(self.evidence.count(), 1)
        self.assertEqual(self.audit.count(action="evidence_retracted"), 1)
        stored = self.evidence.get("h-1")
        self.assertEqual(stored.state, "retracted")
        self.assertEqual(stored.retract_reason, "样本外失效")
        self.assertEqual(stored.run_id, saved.run_id)
        self.assertEqual(stored.summary, saved.summary)
        with self.assertRaises(UnknownEvidenceError):
            self.evidence.retract("h-missing", "reason", "auditor")

    def test_list_filters(self) -> None:
        self.evidence.record(self.make_evidence("h-1", strategy="mom-v1", state="accepted"))
        self.evidence.record(
            self.make_evidence(
                "h-2", strategy="rev-v1", state="rejected", summary="反转不成立"
            )
        )
        self.assertEqual(len(self.evidence.list()), 2)
        self.assertEqual(
            [entry.hypothesis for entry in self.evidence.list(state="accepted")], ["h-1"]
        )
        self.assertEqual(
            [entry.hypothesis for entry in self.evidence.list(strategy="rev-v1")], ["h-2"]
        )
        self.assertEqual(
            [entry.hypothesis for entry in self.evidence.list(hypothesis="h-2")], ["h-2"]
        )
        self.assertEqual(len(self.evidence.list(latest_only=True)), 2)
        with self.assertRaises(ValidationError):
            self.evidence.list(state="maybe")


class AuditTest(CompanyTestCase):
    def test_every_write_is_audited(self) -> None:
        self.open_book()
        self.submit_buy()
        self.evidence.record(self.make_evidence())
        self.evidence.retract("h-1", "复核不通过", "auditor")
        self.inbox.emit_model_event(
            "alpha",
            "breach",
            {"strategy": "S-1", "metric": "ic", "value": 0.01, "threshold": 0.02},
        )
        actions = {entry.action for entry in self.audit.list(1000)}
        for expected in (
            "book_registered",
            "account_opened",
            "intent_submitted",
            "intent_filled",
            "event_emitted",
            "evidence_recorded",
            "evidence_retracted",
        ):
            self.assertIn(expected, actions)

    def test_payload_stores_digest_only(self) -> None:
        self.open_book()
        secret = "TOP-SECRET-NOTE-42"
        intent = self.paper.submit_intent(
            "alpha", "600000", "buy", 100, "10.00", "audit-key", "pm", note=secret
        )
        self.assertEqual(intent.note, secret)  # 业务字段保留原文
        rows = self.audit.list(100, action="intent_submitted")
        self.assertEqual(len(rows), 1)
        entry = rows[0]
        self.assertEqual(len(entry.payload_sha256), 64)
        self.assertGreater(entry.payload_bytes, 0)
        dumped = json.dumps(entry.to_dict(), ensure_ascii=False)
        self.assertNotIn(secret, dumped)
        self.assertNotIn(secret, str(entry.payload_sha256))
        # 摘要确实对应“不含原文摘要”的结构化 payload 之外，无法反推原文
        self.assertNotIn(secret, self.db.scalar("SELECT GROUP_CONCAT(payload_sha256) FROM audit") or "")

    def test_audit_is_append_only(self) -> None:
        self.open_book()
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute("UPDATE audit SET actor = 'hacker' WHERE audit_id = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute("DELETE FROM audit WHERE audit_id = 1")
        self.assertEqual(self.audit.count(action="account_opened"), 1)

    def test_chain_verify(self) -> None:
        self.open_book()
        self.submit_buy()
        ok, error = self.audit.verify_chain()
        self.assertTrue(ok, msg=str(error))
        entries = list(reversed(self.audit.list(1000)))
        previous = "0" * 64
        for entry in entries:
            self.assertEqual(entry.prev_hash, previous)
            previous = entry.entry_hash
        self.assertGreaterEqual(len(entries), 3)


class InboxTest(CompanyTestCase):
    def test_seq_ids_and_filenames(self) -> None:
        seq_risk = self.inbox.emit_risk_events(
            "alpha",
            [
                {
                    "book": "alpha",
                    "kind": "maxDrawdown",
                    "level": "breach",
                    "value": "0.11",
                    "limit": "0.10",
                    "ratio": "1.1",
                    "message": "回撤 11% / 限额 10%",
                    "at": "2026-11-03T10:00:00+08:00",
                }
            ],
        )[0]
        seq_account = self.inbox.emit_account_event(
            "alpha",
            "fill",
            {
                "date": "2026-11-03",
                "order_id": "oi-1",
                "code": "600000",
                "side": "buy",
                "qty": 100,
                "price": "10.00",
                "nav": 100000.0,
            },
            at="2026-11-03T10:01:00+08:00",
        )
        seq_model = self.inbox.emit_model_event(
            "alpha",
            "breach",
            {
                "strategy": "S-REV",
                "metric": "ic",
                "value": 0.008,
                "threshold": 0.02,
                "detail": "IC 跌破阈值",
            },
            at="2026-11-03T10:02:00+08:00",
        )
        self.assertEqual([seq_risk, seq_account, seq_model], [1, 2, 3])
        self.assertEqual(self.inbox.path_for("risk").name, "risk-monitor.jsonl")
        self.assertEqual(self.inbox.path_for("account").name, "account-paper.jsonl")
        self.assertEqual(self.inbox.path_for("model").name, "model-monitor.jsonl")

        risk_row = self.inbox.read("risk")[0]
        self.assertEqual(risk_row["id"], "risk-1")
        self.assertEqual(risk_row["seq"], 1)
        self.assertEqual(risk_row["schema"], "company-inbox-v1")
        self.assertEqual(risk_row["protocol_version"], protocol.PROTOCOL_VERSION)
        self.assertEqual(risk_row["inbox_kind"], "risk")
        self.assertEqual(risk_row["kind"], "drawdown")
        self.assertEqual(risk_row["level"], "breach")
        self.assertEqual(risk_row["metric"], "maxDrawdown")
        self.assertEqual(risk_row["value"], 0.11)
        self.assertEqual(risk_row["limit"], 0.1)
        self.assertEqual(risk_row["thread"], "risk:alpha:drawdown")

        account_row = self.inbox.read("account")[0]
        self.assertEqual(account_row["event"], "fill")
        self.assertEqual(account_row["date"], "2026-11-03")
        self.assertEqual(account_row["order_id"], "oi-1")
        self.assertEqual(account_row["side"], "buy")
        self.assertEqual(account_row["qty"], 100)
        self.assertEqual(account_row["price"], 10.0)

        model_row = self.inbox.read("model")[0]
        self.assertEqual(model_row["state"], "breach")
        self.assertEqual(model_row["strategy"], "S-REV")
        self.assertEqual(model_row["metric"], "ic")
        self.assertEqual(model_row["threshold"], 0.02)

        raw = (self.root / "inbox" / "risk-monitor.jsonl").read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(len(self.inbox.read("account")), 1)
        self.assertEqual(len(self.inbox.read("model")), 1)
        self.assertEqual(self.inbox.last_event("model")["id"], "model-3")

    def test_unknown_kind_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            self.inbox.emit("alpha", "nope", {})
        with self.assertRaises(ValidationError):
            self.inbox.path_for("nope")
        with self.assertRaises(ValidationError):
            self.inbox.emit("alpha", "risk", "not-a-dict")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            self.inbox.emit_account_event("alpha", "bogus", {"nav": 1.0})
        with self.assertRaises(ValidationError):
            self.inbox.emit_account_event("alpha", "fill", {"code": "600000"})
        with self.assertRaises(ValidationError):
            self.inbox.emit_model_event(
                "alpha", "breach", {"strategy": "S", "metric": "bogus", "value": 1, "threshold": 2}
            )
        with self.assertRaises(ValidationError):
            self.inbox.emit_model_event(
                "alpha", "bogus", {"strategy": "S", "metric": "ic", "value": 1, "threshold": 2}
            )

    def test_emit_writes_audit(self) -> None:
        self.inbox.emit_account_event(
            "alpha", "eod", {"nav": 100000.0}, actor="tester", at="2026-11-03T15:00:00+08:00"
        )
        entries = self.audit.list(10, action="event_emitted")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].object_id, "account-1")

    def test_risk_events_helper(self) -> None:
        self.open_book("helper")
        self.submit_buy(book="helper", key="helper-buy")
        self.paper.end_of_day(
            "helper", "2026-11-03", {"600000": "8.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.risk.set_book_limits("helper", {"maxDrawdown": "0.02", **HIGH_LIMITS})
        events = self.risk.evaluate("helper", as_of="2026-11-03T15:05:00+08:00")
        seqs = self.inbox.emit_risk_events("helper", events)
        self.assertEqual(len(seqs), 1)
        rows = self.inbox.read("risk")
        self.assertEqual(rows[0]["kind"], "drawdown")
        self.assertEqual(rows[0]["metric"], "maxDrawdown")
        self.assertEqual(rows[0]["level"], "breach")

    def test_two_processes_unique_seq(self) -> None:
        root = self.root / "concurrent"
        db_path = root / "company.db"
        inbox_dir = root / "inbox"
        script = (
            "import sys\n"
            "from backend.company import CompanyDB, CompanyInbox\n"
            "db = CompanyDB(sys.argv[1], inbox_dir=sys.argv[2])\n"
            "inbox = CompanyInbox(db, sys.argv[2])\n"
            "for i in range(100):\n"
            "    inbox.emit_account_event('alpha', 'fill', {'date': '2026-11-03',\n"
            "        'order_id': f'oi-{i}', 'code': '600000', 'side': 'buy',\n"
            "        'qty': 100, 'price': '10.00', 'nav': 100000.0}, actor='proc')\n"
            "db.close()\n"
        )
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        for key in ("SC_COMPANY_DB", "SC_COMPANY_INBOX"):
            env.pop(key, None)
        processes = [
            subprocess.Popen(
                [PYTHON, "-c", script, str(db_path), str(inbox_dir)],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=180)
            self.assertEqual(
                process.returncode, 0, msg=f"stdout={stdout}\nstderr={stderr}"
            )
        lines = (inbox_dir / "account-paper.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 200)
        rows = [json.loads(line) for line in lines]
        seqs = [row["seq"] for row in rows]
        ids = [row["id"] for row in rows]
        self.assertEqual(len(set(seqs)), 200)
        self.assertEqual(set(seqs), set(range(1, 201)))
        self.assertEqual(len(set(ids)), 200)
        self.assertTrue(all(row["inbox_kind"] == "account" for row in rows))
        self.assertTrue(all(row["event"] == "fill" for row in rows))
        self.assertEqual(len(self.inbox.read("account")), 0)  # 本用例用独立目录
        # 跨进程写入后审计链仍然连续
        check_db = CompanyDB(db_path, inbox_dir=inbox_dir)
        try:
            checker = AuditLog(check_db)
            ok, error = checker.verify_chain()
            self.assertTrue(ok, msg=str(error))
            self.assertEqual(checker.count(action="event_emitted"), 200)
        finally:
            check_db.close()


class InboxErrorTest(CompanyTestCase):
    def test_read_missing_file_is_empty(self) -> None:
        self.assertEqual(self.inbox.read("risk"), [])
        self.assertEqual(self.inbox.count("risk"), 0)

    def test_inbox_write_failure_is_reported(self) -> None:
        bad = CompanyInbox(self.db, inbox_dir=self.root / "company.db")
        with self.assertRaises(InboxError):
            bad.emit("alpha", "risk", {"kind": "drawdown"})
        self.assertGreaterEqual(self.audit.count(action="event_emitted"), 1)


if __name__ == "__main__":
    unittest.main()
