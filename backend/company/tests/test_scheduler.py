# -*- coding: utf-8 -*-
"""P0-1 交易日历 + 经营调度器的 unittest（纯标准库，临时库 + 假行情源）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_scheduler -v

约定：

- 公司库一律临时目录（**绝不**打开仓库 ``data/company.db``）；
- 交易日历一律注入只有 ``close_prices(codes, trade_date)`` 的假行情源；
- CLI 冒烟把 ``SC_KLINE_DB`` 指向临时 tiny kline 库，因此不读真实 7GB 行情库；
- 唯一可能读真实行情库的是 ``RealCalendarTest``（``skipUnless``，只读一天）。
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from backend.company import (
    AuditLog,
    CompanyDB,
    CompanyInbox,
    PaperAccount,
    PriceSourceError,
    RiskEngine,
    SCHEMA_VERSION,
    Scheduler,
    SchemaVersionError,
    TradingCalendar,
    ValidationError,
)
from backend.company.scheduler import (
    DEFAULT_CADENCE,
    PHASES,
    CadenceProvider,
    main,
    scheduler_thread_alive,
    start_background,
    stop_background,
)
from backend.company.shadow import DEFAULT_KLINE_DB, RealPrices

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = sys.executable

#: 夹具交易日（2026-11：11-01 周日，11-07 周六）。
D1, D2, D3, D4, D5 = "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"
HOLIDAY = "2026-11-11"  # 周三，夹具里没有行情 → 按“非交易日”处理
MONTH_END = "2026-11-30"  # 11 月最后一个自然日（周一）
FUTURE = "2027-01-04"
SATURDAY = "2026-11-07"

#: 假行情：(code, date) → close。600999 只在买入日有价，用于制造 EOD 缺价。
PRICES: dict[tuple[str, str], str] = {
    ("600000", D1): "10.00",
    ("600000", D2): "9.50",
    ("600000", D3): "9.50",
    ("600000", D4): "9.50",
    ("600000", D5): "8.00",
    ("600000", MONTH_END): "8.50",
    ("600000", FUTURE): "9.00",  # 未来即使有数据也必须 False
    ("000001", D1): "11.00",
    ("000001", D5): "11.00",
    ("000001", MONTH_END): "11.00",
    ("000002", D1): "3.20",
    ("000002", D5): "3.20",
    ("600999", D1): "5.00",
}


class FakePrices:
    """只有 ``close_prices(codes, trade_date)`` 的假行情源（与 RealPrices 同签名）。"""

    def __init__(self, rows: dict[tuple[str, str], str] | None = None) -> None:
        self.rows = dict(PRICES if rows is None else rows)
        self.calls = 0
        self.requested: list[tuple[tuple[str, ...], str]] = []

    def close_prices(self, codes, trade_date):
        self.calls += 1
        date_text = str(trade_date)
        self.requested.append((tuple(str(code) for code in codes), date_text))
        found: dict[str, Decimal] = {}
        for code in codes:
            value = self.rows.get((str(code), date_text))
            if value is not None:
                found[str(code)] = Decimal(str(value))
        return found


class BrokenPrices:
    """永远打不开的行情源（模拟 kline.db 缺失/损坏）。"""

    def close_prices(self, codes, trade_date):
        raise PriceSourceError("kline missing", detail={"path": "nope.db"})


class FlakyPrices(FakePrices):
    """对指定 code 抛错，用于制造“门控通过但 EOD 失败”。"""

    def __init__(self, rows=None, *, bad_codes=()) -> None:
        super().__init__(rows)
        self.bad_codes = {str(code) for code in bad_codes}
        self.fail = True

    def close_prices(self, codes, trade_date):
        if self.fail and any(str(code) in self.bad_codes for code in codes):
            raise PriceSourceError("kline unreadable", detail={"date": str(trade_date)})
        return super().close_prices(codes, trade_date)


def boom(*_args, **_kwargs):
    raise OSError("runtime unavailable")


def make_cadence(payload=None, *, cache_seconds: float = 0, empty_falls_back: bool = True):
    """注入 fetcher 的 CadenceProvider（默认 payload 为空 → UX 默认表）。"""
    return CadenceProvider(
        fetcher=(lambda: ({} if payload is None else payload)),
        cache_seconds=cache_seconds,
        empty_falls_back=empty_falls_back,
    )


# ══════════════════════════════════════════════════════════════════
# 交易日历
# ══════════════════════════════════════════════════════════════════
class TradingCalendarTest(unittest.TestCase):
    def setUp(self) -> None:
        self.prices = FakePrices()
        self.calendar = TradingCalendar(self.prices, today="2026-12-31")
        self.addCleanup(self.calendar.close)
        package_logger = logging.getLogger("backend.company")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)

    def test_weekend_is_never_a_trading_day(self) -> None:
        self.assertFalse(self.calendar.is_trading_day(SATURDAY))
        self.assertFalse(self.calendar.is_trading_day("2026-11-08"))
        # 假源里塞进周六数据也必须 False：先判工作日，再看行情
        self.prices.rows[("600000", SATURDAY)] = "9.00"
        self.calendar.clear_cache()
        self.assertFalse(self.calendar.is_trading_day(SATURDAY))

    def test_weekday_without_quotes_is_not_a_trading_day(self) -> None:
        self.assertEqual(date.fromisoformat(HOLIDAY).weekday(), 2)
        self.assertFalse(self.calendar.is_trading_day(HOLIDAY))
        self.assertFalse(self.calendar.is_trading_day("20261111"))

    def test_normal_trading_day_is_true(self) -> None:
        self.assertTrue(self.calendar.is_trading_day(D1))
        self.assertTrue(self.calendar.is_trading_day(date(2026, 11, 2)))
        self.assertTrue(self.calendar.is_trading_day("20261102"))

    def test_future_date_is_false_even_with_quotes(self) -> None:
        self.assertIn(("600000", FUTURE), self.prices.rows)
        self.assertFalse(self.calendar.is_trading_day(FUTURE))
        self.assertFalse(self.calendar.is_trading_day("2027-01-05"))
        self.assertFalse(self.calendar.is_trading_day("2026-12-31"))  # 注入的“今天”之后

    def test_previous_and_next_trading_day(self) -> None:
        self.assertEqual(self.calendar.previous_trading_day(D2), date(2026, 11, 2))
        self.assertEqual(self.calendar.next_trading_day(D2), date(2026, 11, 4))
        # 夹具第一个交易日之前 15 天没有任何行情 → None
        self.assertIsNone(self.calendar.previous_trading_day(D1))
        # 夹具最后一根之后 15 天没有任何行情 → None
        self.assertIsNone(self.calendar.next_trading_day(D5))

    def test_last_trading_day_of_month(self) -> None:
        self.assertTrue(self.calendar.is_last_trading_day_of_month(MONTH_END))
        self.assertFalse(self.calendar.is_last_trading_day_of_month(D5))
        self.assertFalse(self.calendar.is_last_trading_day_of_month(SATURDAY))
        # 月末最后一天是周六：周五 10-30 才是本月最后一个交易日
        self.prices.rows[("600000", "2026-10-30")] = "9.10"
        calendar = TradingCalendar(self.prices, today="2026-12-31")
        self.addCleanup(calendar.close)
        self.assertTrue(calendar.is_last_trading_day_of_month("2026-10-30"))
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-10-29"))

    def test_trading_days_range(self) -> None:
        days = self.calendar.trading_days("2026-11-01", D5)
        self.assertEqual([day.isoformat() for day in days], [D1, D2, D3, D4, D5])
        self.assertEqual(self.calendar.trading_days(D5, "2026-11-01"), [])
        self.assertEqual(self.calendar.trading_days(SATURDAY, "2026-11-08"), [])

    def test_past_results_are_cached_but_today_false_is_not(self) -> None:
        self.prices.calls = 0
        self.assertTrue(self.calendar.is_trading_day(D1))
        self.assertTrue(self.calendar.is_trading_day(D1))
        self.assertEqual(self.prices.calls, 1, "历史日期的结果应缓存")
        # 节假日（历史）也缓存 False
        self.prices.calls = 0
        self.assertFalse(self.calendar.is_trading_day(HOLIDAY))
        self.assertFalse(self.calendar.is_trading_day(HOLIDAY))
        self.assertEqual(self.prices.calls, 1)
        # 今天的 False 不缓存：行情落库后应立刻变成 True
        today_calendar = TradingCalendar(self.prices, today=HOLIDAY)
        self.addCleanup(today_calendar.close)
        self.prices.calls = 0
        self.assertFalse(today_calendar.is_trading_day(HOLIDAY))
        self.assertFalse(today_calendar.is_trading_day(HOLIDAY))
        self.assertEqual(self.prices.calls, 2, "今天的 False 不能缓存（行情可能稍后才落库）")
        self.prices.rows[("600000", HOLIDAY)] = "9.30"
        self.assertTrue(today_calendar.is_trading_day(HOLIDAY))

    def test_broken_price_source_fails_closed(self) -> None:
        calendar = TradingCalendar(BrokenPrices(), today="2026-12-31")
        self.addCleanup(calendar.close)
        self.assertFalse(calendar.is_trading_day(D1))
        self.assertIn("kline missing", calendar.price_source_error or "")
        self.assertEqual(calendar.trading_days(D1, D5), [])

    def test_rejects_invalid_dates(self) -> None:
        with self.assertRaises(ValidationError):
            self.calendar.is_trading_day("2026-13-40")
        with self.assertRaises(ValidationError):
            self.calendar.is_trading_day("not-a-date")

    def test_close_prices_uses_same_source(self) -> None:
        self.assertEqual(
            self.calendar.close_prices(["600000", "600999"], D1),
            {"600000": Decimal("10.00"), "600999": Decimal("5.00")},
        )
        self.assertEqual(self.calendar.close_prices([], D1), {})


@unittest.skipUnless(DEFAULT_KLINE_DB.exists(), "仓库里没有 data/kline.db")
class RealCalendarTest(unittest.TestCase):
    """真实行情库只读抽查（日历必须复用 RealPrices，不另写连接）。"""

    def test_lazy_source_is_readonly_realprices(self) -> None:
        calendar = TradingCalendar()
        try:
            source = calendar.price_source
            self.assertIsInstance(source, RealPrices)
            # 2026-11-02 在真实库有 5334 行，必含探针代码
            self.assertTrue(calendar.is_trading_day("2026-11-02"))
            self.assertFalse(calendar.is_trading_day(SATURDAY))
        finally:
            calendar.close()
        self.assertIsNone(calendar.price_source_error)


# ══════════════════════════════════════════════════════════════════
# cadence 读取
# ══════════════════════════════════════════════════════════════════
class CadenceProviderTest(unittest.TestCase):
    def test_default_fallback_matches_ux_table(self) -> None:
        provider = CadenceProvider(fetcher=boom, cache_seconds=0)
        entries = provider.entries()
        self.assertEqual(
            {phase: list(times) for phase, times in entries.items()},
            {phase: list(times) for phase, times in DEFAULT_CADENCE.items()},
        )
        self.assertEqual(entries["pre_open"], ("08:30",))
        self.assertEqual(entries["close"], ("15:05",))
        self.assertEqual(entries["weekly"], ("15:30",))
        self.assertEqual(entries["monthly"], ("15:30",))
        self.assertNotIn("open", entries, "默认表不排 open 任务")
        self.assertTrue(provider.source.startswith("default"))
        self.assertIn("runtime unavailable", provider.last_error or "")

    def test_reads_enabled_entries_from_runtime(self) -> None:
        payload = {
            "blocks": {
                "company": {
                    "value": {
                        "cadence": [
                            {"id": "pre-open", "phase": "pre_open", "at": "08:45",
                             "rule": "r", "enabled": True},
                            {"id": "close-a", "phase": "close", "at": "15:20",
                             "rule": "r", "enabled": True},
                            {"id": "close-b", "phase": "close", "at": "15:10",
                             "rule": "r", "enabled": True},
                            {"id": "close-off", "phase": "close", "at": "16:00",
                             "rule": "r", "enabled": False},
                            {"id": "open-1", "phase": "open", "at": "09:35",
                             "rule": "r", "enabled": True},
                            {"id": "bad-phase", "phase": "midnight", "at": "01:00",
                             "rule": "r", "enabled": True},
                            {"id": "bad-at", "phase": "weekly", "at": "9:5",
                             "rule": "r", "enabled": True},
                        ]
                    }
                }
            }
        }
        provider = CadenceProvider(fetcher=lambda: payload, cache_seconds=0)
        self.assertEqual(
            provider.entries(),
            {"pre_open": ("08:45",), "close": ("15:10", "15:20"), "open": ("09:35",)},
        )
        self.assertEqual(provider.source, "runtime")

    def test_fetch_error_falls_back_and_logs_only_debug(self) -> None:
        provider = CadenceProvider(fetcher=boom, cache_seconds=0)
        with self.assertLogs("backend.company.scheduler", level="DEBUG") as captured:
            provider.entries()
        self.assertTrue(any(record.levelno == logging.DEBUG for record in captured.records))
        self.assertFalse(any(record.levelno >= logging.ERROR for record in captured.records))

    def test_empty_cadence_falls_back_by_default(self) -> None:
        empty = {"blocks": {"company": {"value": {"cadence": []}}}}
        provider = CadenceProvider(fetcher=lambda: empty, cache_seconds=0)
        self.assertEqual(provider.entries()["close"], ("15:05",))
        self.assertTrue(provider.source.startswith("default"))
        strict = CadenceProvider(fetcher=lambda: empty, cache_seconds=0, empty_falls_back=False)
        self.assertEqual(strict.entries(), {})
        self.assertEqual(strict.source, "runtime(empty)")

    def test_cache_and_refresh(self) -> None:
        calls = {"count": 0}

        def fetcher():
            calls["count"] += 1
            return {"blocks": {"company": {"value": {"cadence": [
                {"id": "c", "phase": "close", "at": "15:05", "rule": "r", "enabled": True},
            ]}}}}

        provider = CadenceProvider(fetcher=fetcher, cache_seconds=300)
        self.assertEqual(provider.entries()["close"], ("15:05",))
        self.assertEqual(provider.entries()["close"], ("15:05",))
        self.assertEqual(calls["count"], 1, "cache_seconds 内不重复请求运行时")
        self.assertEqual(provider.refresh()["close"], ("15:05",))
        self.assertEqual(calls["count"], 2)

    def test_due_phases_respects_clock_and_done(self) -> None:
        provider = make_cadence()
        self.assertEqual(provider.due_phases(datetime(2026, 11, 6, 8, 0)), [])
        after_close = datetime(2026, 11, 6, 15, 10)
        self.assertEqual(
            [phase for phase, _at in provider.due_phases(after_close)], ["pre_open", "close"]
        )
        done = {"pre_open"}
        self.assertEqual(
            [phase for phase, _at in provider.due_phases(
                after_close, is_done=lambda phase, trade_date: phase in done
            )],
            ["close"],
        )
        self.assertEqual(
            [phase for phase, _at in provider.due_phases(
                datetime(2026, 11, 6, 15, 40), trade_date=D5
            )],
            ["pre_open", "close", "weekly", "monthly"],
        )


# ══════════════════════════════════════════════════════════════════
# 调度器公共夹具
# ══════════════════════════════════════════════════════════════════
class SchedulerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-scheduler-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)
        self.paper = PaperAccount(self.db)
        self.risk = RiskEngine(self.db, paper=self.paper)
        self.prices = FakePrices()
        self.calendar = TradingCalendar(self.prices, today="2026-12-31")
        self.addCleanup(self.calendar.close)
        package_logger = logging.getLogger("backend.company")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)
        # P1：调度器失败/部分失败会发告警（写真实 data/notifications.json）。
        # 本套件只验证调度语义，统一静音；告警行为由 test_p1 断言。
        alerts_patcher = mock.patch("backend.company.alerts.emit",
                                    return_value={"ok": True})
        alerts_patcher.start()
        self.addCleanup(alerts_patcher.stop)
        self.scheduler = self.make_scheduler()

    def make_scheduler(
        self,
        *,
        now=None,
        ttl_hours=None,
        cadence=None,
        calendar=None,
        report_dir=None,
    ) -> Scheduler:
        scheduler = Scheduler(
            db=self.db,
            calendar=self.calendar if calendar is None else calendar,
            cadence=self.cadence() if cadence is None else cadence,
            now=datetime(2026, 11, 6, 15, 40) if now is None else now,
            ttl_hours=ttl_hours,
            report_dir=self.root / "reports" if report_dir is None else report_dir,
        )
        self.addCleanup(scheduler.close)
        return scheduler

    @staticmethod
    def cadence(payload=None, *, cache_seconds: float = 0):
        return make_cadence(payload, cache_seconds=cache_seconds)

    def open_book(self, book: str, *, state: str = "paper", capital: str = "100000",
                  limits=None):
        self.paper.open_account(book, capital, state=state)
        if limits:
            self.risk.set_book_limits(book, limits)
        return book

    def buy(self, book: str, *, code: str = "600000", qty: int = 1000,
            price: str = "10.00", at: str = D1 + "T09:35:00"):
        intent = self.paper.submit_intent(
            book, code, "buy", qty, price, f"{book}-{code}-{at}", "tester"
        )
        return self.paper.execute_intent(intent.intent_id, price, "tester", at=at)

    def pending_intent(self, *, requested_at: str, key: str, book: str = "live-1"):
        intent_id = f"li-{key}"
        self.db.execute(
            "INSERT INTO live_intent(intent_id, book, code, side, qty, price_fen, "
            "reason, evidence_refs_json, status, requested_by, requested_at, "
            "idempotency_key) VALUES(?,?, '600000','buy',100,1000,'test','[]',"
            "'pending','pm',?,?)",
            (intent_id, book, requested_at, key),
        )
        return intent_id

    def run_row(self, phase: str, trade_date: str):
        return self.db.query_one(
            "SELECT * FROM schedule_run WHERE run_key = ?", (f"{phase}:{trade_date}",)
        )


# ══════════════════════════════════════════════════════════════════
# 幂等 / 门控 / 重试
# ══════════════════════════════════════════════════════════════════
class IdempotencyTest(SchedulerTestCase):
    def test_second_run_is_skipped(self) -> None:
        self.open_book("p1")
        first = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(first.status, "ok")
        self.assertTrue(first.executed)
        second = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(second.status, "skipped")
        self.assertFalse(second.executed)
        self.assertIn("already done", second.detail)
        row = self.run_row("close", D5)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(int(row["attempt"]), 1)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)
        self.assertEqual(self.audit.count(action="schedule_run"), 1)

    def test_failed_run_is_retried_and_attempt_counts(self) -> None:
        blocker = self.root / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        scheduler = self.make_scheduler(report_dir=blocker / "reports")
        first = scheduler.run_phase("weekly", trade_date=D5)
        self.assertEqual(first.status, "failed")
        row = self.run_row("weekly", D5)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(int(row["attempt"]), 1)
        self.assertIn("failed", row["detail"])
        # 解除故障后下一 tick 重试：覆盖同一行，attempt 累加
        blocker.unlink()
        second = scheduler.run_phase("weekly", trade_date=D5)
        self.assertEqual(second.status, "ok")
        self.assertTrue(second.executed)
        self.assertEqual(second.attempt, 2)
        row = self.run_row("weekly", D5)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(int(row["attempt"]), 2)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)
        self.assertEqual(self.audit.count(action="schedule_run"), 2)

    def test_force_reruns_a_successful_phase(self) -> None:
        self.open_book("p1")
        first = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(first.status, "ok")
        forced = self.scheduler.run_phase("close", trade_date=D5, force=True)
        self.assertEqual(forced.status, "ok")
        self.assertTrue(forced.executed)
        self.assertEqual(forced.attempt, 2)
        row = self.run_row("close", D5)
        self.assertEqual(int(row["attempt"]), 2)
        self.assertEqual(self.audit.count(action="schedule_run"), 2)

    def test_close_skipped_on_weekend_and_recorded_once(self) -> None:
        self.open_book("p1")
        self.buy("p1")
        result = self.scheduler.run_phase("close", trade_date=SATURDAY)
        self.assertEqual(result.status, "skipped")
        self.assertFalse(result.executed)
        self.assertIn("非交易日", result.detail)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM account_day"), 0)
        again = self.scheduler.run_phase("close", trade_date=SATURDAY)
        self.assertEqual(again.status, "skipped")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)
        self.assertEqual(self.audit.count(action="schedule_run"), 1)

    def test_close_skipped_on_weekday_holiday(self) -> None:
        result = self.scheduler.run_phase("close", trade_date=HOLIDAY)
        self.assertEqual(result.status, "skipped")
        self.assertIn("非交易日", result.detail)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)

    def test_weekly_only_on_friday(self) -> None:
        mid_week = self.scheduler.run_phase("weekly", trade_date=D3)
        self.assertEqual(mid_week.status, "skipped")
        self.assertIn("周五", mid_week.detail)
        self.assertFalse((self.root / "reports").exists())
        friday = self.scheduler.run_phase("weekly", trade_date=D5)
        self.assertEqual(friday.status, "ok")
        report_path = self.root / "reports" / f"weekly-{D5}.json"
        self.assertTrue(report_path.is_file())
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["kind"], "weekly")
        self.assertEqual(payload["period"]["trade_date"], D5)
        self.assertEqual(payload["period"]["label"], "2026-W45")
        self.assertEqual(self.audit.count(action="weekly_report"), 1)
        entry = self.audit.list(10, action="weekly_report")[0]
        self.assertEqual(entry.object_type, "report")
        self.assertEqual(entry.object_id, f"weekly-{D5}.json")
        self.assertEqual(self.audit.count(action="schedule_run"), 2)

    def test_monthly_only_on_last_trading_day(self) -> None:
        mid_month = self.scheduler.run_phase("monthly", trade_date=D5)
        self.assertEqual(mid_month.status, "skipped")
        self.assertIn("最后一个交易日", mid_month.detail)
        last = self.scheduler.run_phase("monthly", trade_date=MONTH_END)
        self.assertEqual(last.status, "ok")
        path = self.root / "reports" / "monthly-2026-11.json"
        self.assertTrue(path.is_file())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["kind"], "monthly")
        self.assertEqual(payload["period"]["label"], "2026-11")
        for key in ("books", "risk", "evidence", "live", "audit", "schedule_runs"):
            self.assertIn(key, payload)
        self.assertEqual(payload["live"]["unauthorized"], 0)
        self.assertEqual(self.audit.count(action="monthly_report"), 1)
        self.assertEqual(self.audit.count(action="schedule_run"), 2)

    def test_run_due_executes_due_phases_in_order(self) -> None:
        self.open_book("p1")
        self.buy("p1")
        results = self.scheduler.run_due(now=datetime(2026, 11, 6, 15, 40))
        self.assertEqual(
            [result.phase for result in results],
            ["pre_open", "close", "weekly", "monthly"],
        )
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(results[1].status, "ok")
        self.assertEqual(results[2].status, "ok")
        self.assertEqual(results[3].status, "skipped")  # monthly 门控不通过
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 4)
        again = self.scheduler.run_due(now=datetime(2026, 11, 6, 15, 41))
        self.assertTrue(all(result.status == "skipped" for result in again))
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 4)

    def test_runtime_cadence_controls_due_phases(self) -> None:
        payload = {"blocks": {"company": {"value": {"cadence": [
            {"id": "close-x", "phase": "close", "at": "16:00", "rule": "r", "enabled": True},
        ]}}}}
        scheduler = self.make_scheduler(cadence=self.cadence(payload))
        self.assertEqual(scheduler.run_due(now=datetime(2026, 11, 6, 15, 40)), [])
        results = scheduler.run_due(now=datetime(2026, 11, 6, 16, 30))
        self.assertEqual([result.phase for result in results], ["close"])
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)

    def test_print_due_reports_gate_and_actions(self) -> None:
        self.open_book("p1")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            info = self.scheduler.print_due(now=datetime(2026, 11, 6, 15, 40))
        text = buffer.getvalue()
        self.assertEqual(info["trade_date"], D5)
        self.assertIn("pre_open", info["entries"])
        self.assertIn("due:", text)
        self.assertEqual(
            [item["phase"] for item in info["due"]],
            ["pre_open", "close", "weekly", "monthly"],
        )
        self.assertEqual(
            info["actionable"], ["pre_open@08:30", "close@15:05", "weekly@15:30"]
        )
        self.assertTrue(any(item.startswith("monthly@15:30") for item in info["gated"]))


# ══════════════════════════════════════════════════════════════════
# live 意向 TTL 过期
# ══════════════════════════════════════════════════════════════════
class ExpireIntentsTest(SchedulerTestCase):
    def test_old_pending_expires_fresh_stays_and_repeat_is_idempotent(self) -> None:
        self.open_book("live-1", state="live", capital="500000")
        now = datetime(2026, 11, 6, 8, 45)
        old_id = self.pending_intent(
            key="old", requested_at=(now - timedelta(hours=30)).isoformat(timespec="seconds")
        )
        fresh_id = self.pending_intent(
            key="fresh", requested_at=(now - timedelta(hours=1)).isoformat(timespec="seconds")
        )
        result = self.scheduler.run_phase("pre_open", now=now, trade_date=D5)
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.paper.require_account("live-1").cash_fen, 500000 * 100)
        self.assertEqual(self.scheduler.live.get(old_id).status, "expired")
        self.assertEqual(self.scheduler.live.get(fresh_id).status, "pending")
        self.assertEqual(self.audit.count(action="live_intent_expired"), 1)
        self.assertEqual(self.scheduler.live.get(old_id).decided_by_kind, "system")
        # 重复过期（force 重跑 pre_open）幂等：不新增 live_intent_expired
        again = self.scheduler.run_phase("pre_open", now=now, trade_date=D5, force=True)
        self.assertEqual(again.status, "ok")
        self.assertIn("expired=0", again.detail)
        self.assertEqual(self.scheduler.live.get(old_id).status, "expired")
        self.assertEqual(self.audit.count(action="live_intent_expired"), 1)

    def test_ttl_env_override(self) -> None:
        previous = os.environ.get("SC_COMPANY_LIVE_INTENT_TTL_HOURS")
        self.addCleanup(self._restore_env, "SC_COMPANY_LIVE_INTENT_TTL_HOURS", previous)
        os.environ["SC_COMPANY_LIVE_INTENT_TTL_HOURS"] = "2"
        self.open_book("live-1", state="live", capital="500000")
        now = datetime(2026, 11, 6, 8, 45)
        intent_id = self.pending_intent(
            key="ttl", requested_at=(now - timedelta(hours=3)).isoformat(timespec="seconds")
        )
        scheduler = self.make_scheduler(now=now)
        self.assertEqual(scheduler.ttl_hours, 2.0)
        result = scheduler.run_phase("pre_open", now=now, trade_date=D5)
        self.assertIn("expired=1", result.detail)
        self.assertEqual(scheduler.live.get(intent_id).status, "expired")

    def test_invalid_ttl_env_falls_back_to_24h(self) -> None:
        previous = os.environ.get("SC_COMPANY_LIVE_INTENT_TTL_HOURS")
        self.addCleanup(self._restore_env, "SC_COMPANY_LIVE_INTENT_TTL_HOURS", previous)
        os.environ["SC_COMPANY_LIVE_INTENT_TTL_HOURS"] = "not-a-number"
        self.assertEqual(self.scheduler.ttl_hours, 24.0)
        with self.assertRaises(ValidationError):
            Scheduler(db=self.db, calendar=self.calendar, cadence=self.cadence(),
                      ttl_hours=-1)

    @staticmethod
    def _restore_env(name: str, previous: str | None) -> None:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


# ══════════════════════════════════════════════════════════════════
# close 阶段：纸面 EOD / 影子 EOD / 风控 / 幂等
# ══════════════════════════════════════════════════════════════════
class ClosePhaseTest(SchedulerTestCase):
    def test_close_books_eod_shadow_risk_and_audit(self) -> None:
        self.open_book("p1", limits={"maxDrawdown": "0.01"})
        self.buy("p1")
        self.open_book("s1", state="shadow", limits={"maxDrawdown": "0.01"})
        self.buy("s1")
        result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "ok", result.detail)
        # 纸面 EOD 落库（手算：100000 - 10010.10 = 89989.90 现金 + 8000 市值）
        day = self.db.query_one(
            "SELECT * FROM account_day WHERE book='p1' AND trade_date=?", (D5,)
        )
        self.assertEqual(int(day["nav_fen"]), 9798990)
        self.assertEqual(day["ret"], "-0.02010100")
        # 影子 EOD：只按收盘价重估，不调仓
        shadow = self.db.query_one(
            "SELECT * FROM shadow_run WHERE book='s1' AND trade_date=?", (D5,)
        )
        self.assertEqual(shadow["status"], "ok")
        self.assertEqual(int(shadow["nav_fen"]), 9798990)
        self.assertEqual(int(shadow["fills_count"]), 0)
        self.assertEqual(self.paper.positions("s1")[0].qty, 1000)
        # 风控事件写进 inbox（risk-monitor.jsonl 扁平格式）
        risk_rows = self.inbox.read("risk")
        self.assertTrue(risk_rows, "EOD 后应产生风控事件")
        self.assertTrue(any(row["kind"] == "drawdown" for row in risk_rows))
        self.assertTrue(all(row["book"] in {"p1", "s1"} for row in risk_rows))
        # schedule_run + 审计
        row = self.run_row("close", D5)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["actor"], "scheduler")
        self.assertIn("eod_paper: ok=1", row["detail"])
        entry = self.audit.list(10, action="schedule_run")[0]
        self.assertEqual(entry.actor, "scheduler")
        self.assertEqual(entry.object_type, "schedule")
        self.assertEqual(entry.object_id, f"close:{D5}")
        self.assertEqual(len(entry.payload_sha256), 64)
        # 周五同一轮还能出周报
        weekly = self.scheduler.run_phase("weekly", trade_date=D5)
        self.assertEqual(weekly.status, "ok")
        self.assertTrue((self.root / "reports" / f"weekly-{D5}.json").is_file())

    def test_missing_price_book_is_partial_and_others_continue(self) -> None:
        self.open_book("p1")
        self.buy("p1", code="600000")
        self.open_book("p2")
        self.buy("p2", code="600999")  # 600999 在 D5 没有行情
        result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "partial")
        self.assertIn("missing_price", result.detail)
        p2_steps = [
            step for step in result.steps
            if step.action == "eod_paper" and step.book == "p2"
        ]
        self.assertEqual([step.status for step in p2_steps], ["skipped"])
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM account_day WHERE book='p1'"), 1
        )
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM account_day WHERE book='p2'"), 0
        )
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM schedule_run"), 1)
        self.assertEqual(self.run_row("close", D5)["status"], "partial")
        # partial 也算“执行过”：下一 tick 不再重跑（幂等短路）
        again = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(again.status, "skipped")

    def test_shadow_missing_price_records_failed_run(self) -> None:
        self.open_book("s1", state="shadow")
        self.buy("s1", code="600999")
        result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "partial")
        row = self.db.query_one(
            "SELECT * FROM shadow_run WHERE book='s1' AND trade_date=?", (D5,)
        )
        self.assertEqual(row["status"], "failed")
        self.assertIn("missing_price", row["error"])
        self.assertEqual(self.audit.count(action="shadow_day_failed"), 1)

    def test_failed_eod_step_is_partial_then_force_retries(self) -> None:
        prices = FlakyPrices({**PRICES, ("600999", D5): "4.00"}, bad_codes={"600999"})
        calendar = TradingCalendar(prices, today="2026-12-31")
        self.addCleanup(calendar.close)
        scheduler = self.make_scheduler(calendar=calendar)
        self.open_book("p1")
        self.buy("p1", code="600999")
        first = scheduler.run_phase("close", trade_date=D5)
        self.assertIn("kline unreadable", first.detail)
        self.assertEqual(first.status, "partial")  # 风控那一步仍然成功
        row = self.run_row("close", D5)
        self.assertEqual(row["status"], "partial")
        failed_step = [
            step for step in first.steps
            if step.action == "eod_paper" and step.status == "failed"
        ]
        self.assertEqual(len(failed_step), 1)
        # partial 属于“已成功执行”（README/幂等契约）→ 下一 tick 不重跑
        again = scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(again.status, "skipped")
        # 修好行情源后 force 重跑：覆盖同一行，attempt 累加
        prices.fail = False
        forced = scheduler.run_phase("close", trade_date=D5, force=True)
        self.assertEqual(forced.status, "ok")
        self.assertEqual(forced.attempt, 2)
        self.assertEqual(self.run_row("close", D5)["status"], "ok")


# ══════════════════════════════════════════════════════════════════
# schema v2 → v5 迁移
# ══════════════════════════════════════════════════════════════════
class ScheduleMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-scheduler-mig-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "company.db"
        self.inbox = self.root / "inbox"

    def _seed_v2(self) -> str:
        db = CompanyDB(self.path, inbox_dir=self.inbox)
        paper = PaperAccount(db, emit_events=False)
        paper.open_account("alpha", "100000", actor="tester")
        intent = paper.submit_intent("alpha", "600000", "buy", 100, "10.00", "v2-key", "tester")
        paper.execute_intent(intent.intent_id, "10.00", "broker", at="2026-11-03T09:35:00")
        db.execute("DROP TABLE schedule_run")
        db.execute("UPDATE meta SET v = 'company-db-v2' WHERE k = 'schema_version'")
        db.close()
        return intent.intent_id

    def _tables(self, db: CompanyDB) -> set[str]:
        return {
            str(row["name"])
            for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    def test_v2_database_migrates_to_v5_and_keeps_data(self) -> None:
        intent_id = self._seed_v2()
        migrated = CompanyDB(self.path, inbox_dir=self.inbox)
        try:
            self.assertEqual(migrated.schema_version(), SCHEMA_VERSION)
            self.assertEqual(SCHEMA_VERSION, "company-db-v5")
            # 旧数据仍可读
            self.assertEqual(migrated.require_book("alpha")["state"], "paper")
            self.assertEqual(
                PaperAccount(migrated, emit_events=False).get_intent(intent_id).status,
                "filled",
            )
            self.assertEqual(migrated.scalar("SELECT COUNT(*) FROM fill"), 1)
            self.assertIn("schedule_run", self._tables(migrated))
            self.assertIn("outbox", self._tables(migrated))
            # 新表可用（CHECK 约束生效）
            migrated.execute(
                "INSERT INTO schedule_run(run_key, phase, trade_date, status, detail, "
                "started_at, finished_at, actor, attempt) "
                "VALUES('close:2026-11-03','close','2026-11-03','ok','x','a','b',"
                "'scheduler',1)"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                migrated.execute(
                    "INSERT INTO schedule_run(run_key, phase, trade_date, status, detail, "
                    "started_at, finished_at, actor, attempt) "
                    "VALUES('bad:1','midnight','2026-11-03','ok','x','a','b','scheduler',1)"
                )
            entries = AuditLog(migrated).list(50, action="schema_migrated")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].object_id, "schema_version")
            ok, error = AuditLog(migrated).verify_chain()
            self.assertTrue(ok, msg=str(error))
        finally:
            migrated.close()
        # 重复打开：幂等，不再迁移
        again = CompanyDB(self.path, inbox_dir=self.inbox)
        try:
            self.assertEqual(again.schema_version(), SCHEMA_VERSION)
            self.assertEqual(len(AuditLog(again).list(50, action="schema_migrated")), 1)
            self.assertEqual(again.scalar("SELECT COUNT(*) FROM schedule_run"), 1)
        finally:
            again.close()

    def test_v1_database_migrates_straight_to_v5(self) -> None:
        db = CompanyDB(self.path, inbox_dir=self.inbox)
        db.execute("DROP TABLE committee_vote")
        db.execute("DROP TABLE committee_decision")
        db.execute("DROP TABLE live_intent")
        db.execute("DROP TABLE shadow_run")
        db.execute("DROP TABLE schedule_run")
        db.execute("DROP TABLE outbox")
        db.execute("DROP TABLE model_metric_cursor")
        db.execute("UPDATE meta SET v = 'company-db-v1' WHERE k = 'schema_version'")
        db.close()
        migrated = CompanyDB(self.path, inbox_dir=self.inbox)
        try:
            self.assertEqual(migrated.schema_version(), SCHEMA_VERSION)
            tables = self._tables(migrated)
            for expected in ("live_intent", "committee_decision", "committee_vote",
                             "shadow_run", "schedule_run", "outbox",
                             "model_metric_cursor"):
                self.assertIn(expected, tables)
            self.assertEqual(len(AuditLog(migrated).list(50, action="schema_migrated")), 1)
        finally:
            migrated.close()

    def test_unknown_schema_version_is_still_rejected(self) -> None:
        db = CompanyDB(self.path, inbox_dir=self.inbox)
        db.execute("UPDATE meta SET v = 'company-db-v0' WHERE k = 'schema_version'")
        db.close()
        with self.assertRaises(SchemaVersionError) as ctx:
            CompanyDB(self.path, inbox_dir=self.inbox)
        self.assertEqual(ctx.exception.code, "schema_version_mismatch")
        self.assertEqual(ctx.exception.detail["found"], "company-db-v0")


# ══════════════════════════════════════════════════════════════════
# 线程入口
# ══════════════════════════════════════════════════════════════════
class ThreadEntryTest(unittest.TestCase):
    def test_start_background_is_idempotent_and_stoppable(self) -> None:
        class FakeLoop:
            def __init__(self) -> None:
                self.rounds = 0
                self.closed = False

            def run_forever(self, *, interval=None, stop_event=None, dry_run=False,
                            on_result=None):
                while stop_event is not None and not stop_event.is_set():
                    self.rounds += 1
                    if stop_event.wait(0.01):
                        break
                return self.rounds

            def close(self) -> None:
                self.closed = True

        loop = FakeLoop()
        try:
            thread = start_background(scheduler=loop, interval=0.01)
            self.assertIsNotNone(thread)
            self.assertTrue(scheduler_thread_alive())
            self.assertIsNone(start_background(scheduler=FakeLoop(), interval=0.01))
            self.assertTrue(stop_background(timeout=5.0))
            self.assertFalse(scheduler_thread_alive())
            self.assertTrue(loop.closed)
        finally:
            stop_background(timeout=5.0)

    def test_run_forever_honours_stop_event(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-scheduler-loop-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        db = CompanyDB(root / "company.db", inbox_dir=root / "inbox")
        self.addCleanup(db.close)
        prices = FakePrices()
        calendar = TradingCalendar(prices, today="2026-12-31")
        self.addCleanup(calendar.close)
        empty = CadenceProvider(
            fetcher=lambda: {"blocks": {"company": {"value": {"cadence": []}}}},
            cache_seconds=0,
            empty_falls_back=False,
        )
        scheduler = Scheduler(db=db, calendar=calendar, cadence=empty,
                              now=lambda: datetime(2026, 11, 6, 15, 40))
        self.addCleanup(scheduler.close)
        stop = threading.Event()
        stop.set()
        self.assertEqual(scheduler.run_forever(interval=0.01, stop_event=stop), 0)
        stop.clear()
        timer = threading.Timer(0.2, stop.set)
        timer.start()
        try:
            rounds = scheduler.run_forever(interval=0.02, stop_event=stop)
        finally:
            timer.cancel()
        self.assertGreaterEqual(rounds, 1)
        self.assertFalse(scheduler_thread_alive())


# ══════════════════════════════════════════════════════════════════
# CLI 冒烟（main([...]) + subprocess）
# ══════════════════════════════════════════════════════════════════
KLINE_DDL = (
    "CREATE TABLE kline_2026 (code TEXT, date TEXT, open REAL, high REAL, low REAL, "
    "close REAL, volume INTEGER, amount REAL, turnover REAL DEFAULT 0, "
    "PRIMARY KEY (code, date))"
)


def build_tiny_kline(path: Path) -> Path:
    """tiny kline 库（TEXT 'YYYYMMDD' 日期 + REAL 收盘，与真实库同 schema）。"""
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(KLINE_DDL)
        rows = [
            ("600000", "20261102", 10.00),
            ("600000", "20261106", 8.00),
            ("600000", "20261130", 8.50),
            ("000001", "20261102", 11.00),
            ("000001", "20261106", 11.00),
            ("000001", "20261130", 11.00),
        ]
        con.executemany(
            "INSERT INTO kline_2026(code, date, close) VALUES(?,?,?)", rows
        )
        con.commit()
    finally:
        con.close()
    return path


class CliSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-scheduler-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"
        self.kline = build_tiny_kline(self.root / "kline.db")
        self.previous = {
            name: os.environ.get(name)
            for name in ("SC_KLINE_DB", "SC_COMPANY_DB")
        }
        os.environ["SC_KLINE_DB"] = str(self.kline)
        os.environ["SC_COMPANY_DB"] = str(self.db_path)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for name, value in self.previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_once_print_due_smoke(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(["--once", "--print-due", "--db", str(self.db_path),
                         "--phase", "close", "--date", SATURDAY])
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("pre_open", output)
        self.assertIn("close", output)
        self.assertIn("close 2026-11-07", output)
        self.assertIn("skipped", output)
        self.assertIn("非交易日", output)
        db = CompanyDB(self.db_path, inbox_dir=self.root / "inbox")
        try:
            row = db.query_one(
                "SELECT * FROM schedule_run WHERE run_key='close:2026-11-07'"
            )
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "skipped")
        finally:
            db.close()

    def test_dry_run_does_not_execute(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(["--once", "--dry-run", "--db", str(self.db_path)])
        self.assertEqual(code, 0)
        self.assertIn("dry-run", buffer.getvalue())
        db = CompanyDB(self.db_path, inbox_dir=self.root / "inbox")
        try:
            self.assertEqual(db.scalar("SELECT COUNT(*) FROM schedule_run"), 0)
            self.assertEqual(db.scalar("SELECT COUNT(*) FROM account_day"), 0)
        finally:
            db.close()

    def test_module_entrypoint_subprocess(self) -> None:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run(
            [PYTHON, "-m", "backend.company.scheduler", "--print-due", "--db",
             str(self.db_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr[-2000:])
        self.assertIn("pre_open", result.stdout)
        self.assertIn("due:", result.stdout)


if __name__ == "__main__":
    unittest.main()
