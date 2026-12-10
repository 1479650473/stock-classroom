# -*- coding: utf-8 -*-
"""交易日历升级（交易所日历优先 + 行情兜底）的 unittest（纯标准库）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_calendar -v

约定：

- 真实日历只**只读**打开 ``data/trade_calendar.json``；文件不存在时整类 skip；
- fixture 日历一律写临时目录（不碰仓库 ``data/``）；
- 旧语义（注入假行情源、不传 ``calendar_path``）保持 ``source="prices"``，由
  ``tests/test_scheduler.py`` 做回归；这里也放一条显式兼容测试；
- 所有 warning 用 ``assertLogs`` 捕获，不污染测试输出。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

from backend.company import TradingCalendar, ValidationError
from backend.company.calendar import (
    CALENDAR_ENV,
    DEFAULT_CALENDAR_PATH,
    MAX_CALENDAR_SCAN_DAYS,
    REPO_ROOT,
)

REPO_CALENDAR = REPO_ROOT / "data" / "trade_calendar.json"
CALENDAR_LOGGER = "backend.company.calendar"

#: 夹具里的“今天”（周三，日历中的交易日）。
TODAY = "2026-11-04"

#: fixture 日历：覆盖国庆长假、周末、月末、以及“今天之后”的已排定交易日。
FIXTURE_DAYS: tuple[str, ...] = (
    "2026-09-29",
    "2026-09-30",  # 9 月最后一个交易日
    "2026-10-08",
    "2026-10-09",
    "2026-10-12",
    "2026-10-13",
    "2026-10-14",
    "2026-10-15",
    "2026-10-29",
    "2026-10-30",  # 10 月最后一个交易日（周五；10-31/11-01 周末）
    "2026-11-02",
    "2026-11-03",
    "2026-11-04",  # today
    "2026-11-05",  # 未来：is_trading_day=False，但 next_trading_day 应能看到
    "2026-11-06",
)

#: 行情模式用的假行情（只有 10-08 / 10-09 有价）。
PRICE_ROWS: dict[tuple[str, str], str] = {
    ("600000", "2026-10-08"): "10.00",
    ("600000", "2026-10-09"): "9.50",
}


class FakePrices:
    """只有 ``close_prices(codes, trade_date)`` 的假行情源（与 RealPrices 同签名）。"""

    def __init__(self, rows: dict[tuple[str, str], str] | None = None) -> None:
        self.rows = dict(PRICE_ROWS if rows is None else rows)
        self.calls = 0

    def close_prices(self, codes, trade_date):
        self.calls += 1
        date_text = str(trade_date)
        found: dict[str, Decimal] = {}
        for code in codes:
            value = self.rows.get((str(code), date_text))
            if value is not None:
                found[str(code)] = Decimal(str(value))
        return found


class CalendarTestCase(unittest.TestCase):
    """临时日历文件 + 环境变量隔离的基类。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.path = self.tmp_path / "trade_calendar.json"
        environ = mock.patch.dict(os.environ, {}, clear=False)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(CALENDAR_ENV, None)

    # ── 夹具 ──
    def write_calendar(self, days, *, path: Path | None = None) -> Path:
        target = Path(path) if path is not None else self.path
        target.write_text(json.dumps(list(days), ensure_ascii=False), encoding="utf-8")
        return target

    def write_raw(self, text: str, *, path: Path | None = None) -> Path:
        target = Path(path) if path is not None else self.path
        target.write_text(text, encoding="utf-8")
        return target

    def make(
        self,
        *,
        days=FIXTURE_DAYS,
        today: object = TODAY,
        price_source: object = None,
        **kwargs,
    ) -> TradingCalendar:
        if days is not None:
            self.write_calendar(days)
        calendar = TradingCalendar(
            price_source, calendar_path=self.path, today=today, **kwargs
        )
        self.addCleanup(calendar.close)
        return calendar


# ══════════════════════════════════════════════════════════════════
# fixture 日历：判定语义
# ══════════════════════════════════════════════════════════════════
class FixtureCalendarTest(CalendarTestCase):
    def test_lazy_load_metadata_and_source(self) -> None:
        calendar = self.make()
        self.assertIsNone(calendar.calendar_range, "构造时不应读盘")
        self.assertEqual(calendar.calendar_path, self.path)
        self.assertTrue(calendar.calendar_loaded, "首次诊断读取触发懒加载")
        self.assertEqual(calendar.source, "calendar")
        self.assertTrue(calendar.calendar_loaded)
        self.assertEqual(calendar.calendar_range, (date(2026, 9, 29), date(2026, 11, 6)))
        self.assertIsNone(calendar.calendar_error)

    def test_load_is_attempted_only_once(self) -> None:
        missing = self.tmp_path / "no-such-calendar.json"
        prices = FakePrices()
        calendar = TradingCalendar(
            prices, calendar_path=missing, today=TODAY
        )
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertFalse(calendar.calendar_loaded)
            self.assertFalse(calendar.calendar_loaded)
        self.assertEqual(len(captured.records), 1, "失败也只尝试加载一次")

    def test_hit_miss_weekend(self) -> None:
        calendar = self.make()
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        self.assertTrue(calendar.is_trading_day(date(2026, 10, 9)))
        # 周末不在日历里
        self.assertFalse(calendar.is_trading_day("2026-10-10"))
        self.assertFalse(calendar.is_trading_day("2026-10-11"))
        # 工作日但在国庆假期（在覆盖范围内，不在日历里）→ False，不算“范围外”
        self.assertFalse(calendar.is_trading_day("2026-10-05"))

    def test_future_date_is_false_but_next_sees_calendar(self) -> None:
        calendar = self.make()
        self.assertTrue(calendar.is_trading_day("2026-11-04"))
        self.assertFalse(calendar.is_trading_day("2026-11-05"))
        self.assertFalse(calendar.is_trading_day("2026-11-06"))
        self.assertFalse(calendar.is_trading_day("2027-01-04"))
        self.assertEqual(calendar.next_trading_day("2026-11-04"), date(2026, 11, 5))

    def test_previous_and_next_cross_holiday_and_weekend(self) -> None:
        calendar = self.make()
        self.assertEqual(calendar.next_trading_day("2026-09-30"), date(2026, 10, 8))
        self.assertEqual(calendar.previous_trading_day("2026-10-08"), date(2026, 9, 30))
        self.assertEqual(calendar.next_trading_day("2026-10-09"), date(2026, 10, 12))
        self.assertEqual(calendar.previous_trading_day("2026-10-12"), date(2026, 10, 9))
        self.assertEqual(calendar.next_trading_day("2026-10-13"), date(2026, 10, 14))

    def test_previous_and_next_boundaries_return_none(self) -> None:
        calendar = self.make()
        self.assertIsNone(calendar.previous_trading_day("2026-09-29"))  # 最早一条
        self.assertIsNone(calendar.next_trading_day("2026-11-06"))  # 最晚一条
        self.assertEqual(calendar.previous_trading_day("2026-09-30"), date(2026, 9, 29))
        self.assertEqual(calendar.next_trading_day("2026-11-05"), date(2026, 11, 6))

    def test_prev_next_scan_cap(self) -> None:
        calendar = self.make(days=("2020-01-02", "2026-01-05"))
        self.assertGreater(
            (date(2026, 1, 5) - date(2020, 1, 2)).days, MAX_CALENDAR_SCAN_DAYS
        )
        self.assertIsNone(calendar.next_trading_day("2020-01-02"))
        self.assertIsNone(calendar.previous_trading_day("2026-01-05"))

    def test_last_trading_day_of_month(self) -> None:
        calendar = self.make()
        self.assertTrue(calendar.is_last_trading_day_of_month("2026-10-30"))
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-10-29"))
        self.assertTrue(calendar.is_last_trading_day_of_month("2026-09-30"))
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-11-04"))
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-11-06"))  # 未来恒 False
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-10-31"))  # 周六

    def test_trading_days_inclusive_endpoints_and_empty(self) -> None:
        calendar = self.make()
        self.assertEqual(
            calendar.trading_days("2026-09-29", "2026-10-12"),
            [
                date(2026, 9, 29),
                date(2026, 9, 30),
                date(2026, 10, 8),
                date(2026, 10, 9),
                date(2026, 10, 12),
            ],
        )
        self.assertEqual(
            calendar.trading_days("2026-10-30", "2026-10-30"), [date(2026, 10, 30)]
        )
        self.assertEqual(calendar.trading_days("2026-10-12", "2026-10-08"), [])
        self.assertEqual(calendar.trading_days("2026-10-01", "2026-10-07"), [])

    def test_trading_days_include_future_calendar_days(self) -> None:
        # 日历是“已排定”的：区间过滤包含未来交易日（is_trading_day 仍未来 False）。
        calendar = self.make()
        self.assertEqual(
            calendar.trading_days("2026-11-02", "2026-11-06"),
            [date(2026, 11, day) for day in (2, 3, 4, 5, 6)],
        )

    def test_clear_cache_keeps_calendar(self) -> None:
        calendar = self.make()
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        calendar.clear_cache()
        self.assertTrue(calendar.calendar_loaded)
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        self.assertEqual(calendar.source, "calendar")

    def test_invalid_date_still_raises(self) -> None:
        calendar = self.make()
        with self.assertRaises(ValidationError):
            calendar.is_trading_day("2026-13-40")
        with self.assertRaises(ValidationError):
            calendar.is_trading_day("not-a-date")


# ══════════════════════════════════════════════════════════════════
# fixture 日历：回退 / 警告 / 环境变量 / 兼容
# ══════════════════════════════════════════════════════════════════
class CalendarFallbackTest(CalendarTestCase):
    def test_missing_file_falls_back_to_prices(self) -> None:
        missing = self.tmp_path / "no-such-calendar.json"
        prices = FakePrices()
        calendar = TradingCalendar(
            prices, calendar_path=missing, today=TODAY
        )
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertEqual(calendar.source, "prices")
        self.assertTrue(captured.records, "文件缺失必须 warning")
        self.assertFalse(calendar.calendar_loaded)
        self.assertEqual(calendar.calendar_path, missing)
        self.assertIn("FileNotFoundError", calendar.calendar_error or "")
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        self.assertTrue(calendar.is_trading_day("2026-10-09"))
        self.assertFalse(calendar.is_trading_day("2026-10-05"))  # 无行情的工作日
        self.assertFalse(calendar.is_trading_day("2026-10-10"))  # 周末（不查行情）
        self.assertEqual(calendar.previous_trading_day("2026-10-09"), date(2026, 10, 8))

    def test_bad_json_falls_back_with_warning(self) -> None:
        self.write_raw("{this is not json")
        prices = FakePrices()
        calendar = TradingCalendar(prices, calendar_path=self.path, today=TODAY)
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertEqual(calendar.source, "prices")
        self.assertTrue(captured.records)
        self.assertFalse(calendar.calendar_loaded)
        self.assertIn("JSONDecodeError", calendar.calendar_error or "")
        self.assertTrue(calendar.is_trading_day("2026-10-08"))

    def test_empty_array_falls_back_with_warning(self) -> None:
        self.write_raw("[]")
        prices = FakePrices()
        calendar = TradingCalendar(prices, calendar_path=self.path, today=TODAY)
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertEqual(calendar.source, "prices")
        self.assertTrue(captured.records)
        self.assertIn("empty", calendar.calendar_error or "")
        self.assertTrue(calendar.is_trading_day("2026-10-08"))

    def test_non_array_json_falls_back_with_warning(self) -> None:
        self.write_raw('{"days": ["2026-10-08"]}')
        prices = FakePrices()
        calendar = TradingCalendar(prices, calendar_path=self.path, today=TODAY)
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertEqual(calendar.source, "prices")
        self.assertTrue(captured.records)
        self.assertIn("顶层不是数组", calendar.calendar_error or "")
        self.assertTrue(calendar.is_trading_day("2026-10-08"))

    def test_invalid_entries_are_skipped(self) -> None:
        self.write_calendar(["2026-10-08", "2026-10-08", "not-a-date", 20261009])
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            calendar = TradingCalendar(
                None, calendar_path=self.path, today=TODAY
            )
            self.addCleanup(calendar.close)
            self.assertEqual(calendar.source, "calendar")
        self.assertTrue(any("非法日期" in record.getMessage() for record in captured.records))
        self.assertEqual(calendar.calendar_range, (date(2026, 10, 8), date(2026, 10, 8)))
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        self.assertEqual(
            calendar.trading_days("2026-10-01", "2026-10-31"), [date(2026, 10, 8)]
        )

    def test_fallback_disabled_fails_closed(self) -> None:
        missing = self.tmp_path / "no-such-calendar.json"
        prices = FakePrices()
        calendar = TradingCalendar(
            prices,
            calendar_path=missing,
            fallback_to_prices=False,
            today=TODAY,
        )
        self.addCleanup(calendar.close)
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING"):
            self.assertEqual(calendar.source, "unavailable")
        self.assertFalse(calendar.calendar_loaded)
        self.assertFalse(calendar.is_trading_day("2026-10-08"))
        self.assertEqual(calendar.trading_days("2026-10-01", "2026-10-20"), [])
        self.assertIsNone(calendar.previous_trading_day("2026-10-08"))
        self.assertIsNone(calendar.next_trading_day("2026-10-08"))
        self.assertFalse(calendar.is_last_trading_day_of_month("2026-10-30"))
        self.assertEqual(prices.calls, 0, "fail-closed 不应触碰行情源")

    def test_out_of_range_lower_bound_warns_once(self) -> None:
        calendar = self.make()
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertFalse(calendar.is_trading_day("1989-12-29"))
            self.assertFalse(calendar.is_trading_day("1989-12-28"))
        self.assertEqual(len(captured.records), 1, "范围外只 warning 一次")
        self.assertIn("覆盖范围", captured.records[0].getMessage())
        self.assertTrue(calendar.calendar_loaded)

    def test_out_of_range_upper_bound_warns_once(self) -> None:
        calendar = self.make(today="2027-06-30")
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertFalse(calendar.is_trading_day("2027-01-04"))
            self.assertFalse(calendar.is_trading_day("2027-01-05"))
        self.assertEqual(len(captured.records), 1)
        self.assertIn("覆盖范围", captured.records[0].getMessage())

    def test_env_override_is_used(self) -> None:
        self.write_calendar(FIXTURE_DAYS)
        with mock.patch.dict(os.environ, {CALENDAR_ENV: str(self.path)}):
            calendar = TradingCalendar(today=TODAY)
            self.addCleanup(calendar.close)
            self.assertEqual(calendar.calendar_path, self.path)
            self.assertEqual(calendar.source, "calendar")
            self.assertTrue(calendar.is_trading_day("2026-10-08"))
            self.assertFalse(calendar.is_trading_day("2026-10-05"))

    def test_env_is_ignored_in_injected_price_mode(self) -> None:
        # 向后兼容：显式注入行情源且没传 calendar_path → 行情模式（不读环境变量）。
        self.write_calendar(FIXTURE_DAYS)
        prices = FakePrices()
        with mock.patch.dict(os.environ, {CALENDAR_ENV: str(self.path)}):
            calendar = TradingCalendar(prices, today=TODAY)
            self.addCleanup(calendar.close)
            self.assertIsNone(calendar.calendar_path)
            self.assertEqual(calendar.source, "prices")
            self.assertFalse(calendar.calendar_loaded)
            self.assertTrue(calendar.is_trading_day("2026-10-08"))  # 有行情
            self.assertFalse(calendar.is_trading_day("2026-10-12"))  # 日历里有，但行情模式不看

    def test_legacy_signature_is_unchanged(self) -> None:
        prices = FakePrices()
        calendar = TradingCalendar(prices, today=TODAY)
        self.addCleanup(calendar.close)
        self.assertEqual(calendar.source, "prices")
        self.assertFalse(calendar.calendar_loaded)
        self.assertTrue(calendar.is_trading_day("2026-10-08"))
        self.assertFalse(calendar.is_trading_day("2026-10-12"))  # 工作日无行情
        self.assertFalse(calendar.is_trading_day("2026-10-10"))  # 周末
        self.assertEqual(prices.calls, 2, "周末不查行情；历史结果缓存")
        self.assertIsNone(calendar.previous_trading_day("2026-10-08"))

    def test_explicit_calendar_path_with_price_fallback_source(self) -> None:
        # 显式 calendar_path = 日历优先；price_source 只在日历坏掉时兜底。
        prices = FakePrices()
        calendar = self.make(price_source=prices)
        self.assertEqual(calendar.source, "calendar")
        self.assertTrue(calendar.is_trading_day("2026-10-09"))
        self.assertFalse(calendar.is_trading_day("2026-10-05"))
        self.assertEqual(prices.calls, 0, "日历命中时不应查行情")

    def test_close_prices_delegates_even_in_calendar_mode(self) -> None:
        prices = FakePrices()
        calendar = self.make(price_source=prices)
        self.assertEqual(
            calendar.close_prices(["600000"], "2026-10-08"),
            {"600000": Decimal("10.00")},
        )
        self.assertEqual(calendar.close_prices([], "2026-10-08"), {})

    def test_default_path_points_into_repo_data(self) -> None:
        calendar = TradingCalendar(today=TODAY)
        self.addCleanup(calendar.close)
        self.assertEqual(
            DEFAULT_CALENDAR_PATH, REPO_ROOT / "data" / "trade_calendar.json"
        )
        self.assertEqual(calendar.calendar_path, DEFAULT_CALENDAR_PATH)


# ══════════════════════════════════════════════════════════════════
# 真实日历文件（存在才跑）
# ══════════════════════════════════════════════════════════════════
@unittest.skipUnless(REPO_CALENDAR.exists(), f"仓库里没有 {REPO_CALENDAR}")
class RealCalendarFileTest(unittest.TestCase):
    """只读真实 ``data/trade_calendar.json``（不写）。"""

    def setUp(self) -> None:
        environ = mock.patch.dict(os.environ, {}, clear=False)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(CALENDAR_ENV, None)
        self.calendar = TradingCalendar(today=TODAY)
        self.addCleanup(self.calendar.close)

    def test_national_day_holiday_is_not_trading(self) -> None:
        self.assertFalse(self.calendar.is_trading_day("2026-10-01"))
        self.assertFalse(self.calendar.is_trading_day("2026-10-05"))
        self.assertFalse(self.calendar.is_trading_day("2026-10-07"))

    def test_weekend_and_normal_trading_day(self) -> None:
        self.assertFalse(self.calendar.is_trading_day("2026-10-03"))
        self.assertFalse(self.calendar.is_trading_day("2026-10-04"))
        self.assertFalse(self.calendar.is_trading_day("2026-10-10"))
        self.assertTrue(self.calendar.is_trading_day("2026-11-04"))
        self.assertTrue(self.calendar.is_trading_day("2026-10-30"))
        self.assertTrue(self.calendar.is_trading_day("2026-11-03"))  # 周二交易日

    def test_future_is_false_and_next_trading_day(self) -> None:
        self.assertFalse(self.calendar.is_trading_day("2026-11-05"))
        self.assertFalse(self.calendar.is_trading_day("2026-12-31"))
        self.assertEqual(
            self.calendar.next_trading_day("2026-11-04"), date(2026, 11, 5)
        )
        self.assertIsNone(self.calendar.next_trading_day("2026-12-31"))

    def test_real_prev_next_skips_national_day(self) -> None:
        self.assertEqual(
            self.calendar.next_trading_day("2026-09-30"), date(2026, 10, 8)
        )
        self.assertEqual(
            self.calendar.previous_trading_day("2026-10-08"), date(2026, 9, 30)
        )
        self.assertEqual(
            self.calendar.next_trading_day("2026-10-09"), date(2026, 10, 12)
        )
        self.assertEqual(
            self.calendar.previous_trading_day("2027-01-01"), date(2026, 12, 31)
        )

    def test_real_metadata_and_range(self) -> None:
        self.assertEqual(self.calendar.source, "calendar")
        self.assertTrue(self.calendar.calendar_loaded)
        self.assertEqual(
            self.calendar.calendar_range, (date(1990, 12, 19), date(2026, 12, 31))
        )
        self.assertEqual(self.calendar.calendar_path, DEFAULT_CALENDAR_PATH)
        self.assertTrue(self.calendar.is_trading_day("1990-12-19"))

    def test_real_month_last_day(self) -> None:
        self.assertTrue(self.calendar.is_last_trading_day_of_month("2026-10-30"))
        self.assertFalse(self.calendar.is_last_trading_day_of_month("2026-10-29"))
        self.assertTrue(self.calendar.is_last_trading_day_of_month("2026-09-30"))
        self.assertFalse(self.calendar.is_last_trading_day_of_month("2026-11-30"))

    def test_real_trading_days_range(self) -> None:
        self.assertEqual(
            [day.isoformat() for day in self.calendar.trading_days("2026-10-01", "2026-10-09")],
            ["2026-10-08", "2026-10-09"],
        )
        self.assertEqual(
            self.calendar.trading_days("2026-10-01", "2026-10-07"), []
        )
        self.assertEqual(
            [day.isoformat() for day in self.calendar.trading_days("2026-12-30", "2027-01-04")],
            ["2026-12-30", "2026-12-31"],
        )

    def test_real_out_of_range_warns_once(self) -> None:
        with self.assertLogs(CALENDAR_LOGGER, level="WARNING") as captured:
            self.assertFalse(self.calendar.is_trading_day("1989-12-29"))
            self.assertFalse(self.calendar.is_trading_day("1989-12-28"))
        self.assertEqual(len(captured.records), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
