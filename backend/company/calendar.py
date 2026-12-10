# -*- coding: utf-8 -*-
"""交易日历（P0-1，2026-11 升级）：**交易所日历优先，行情库兜底**。

数据源优先级
------------

1. 显式构造参数 ``calendar_path``（测试/离线/自定义部署）；
2. 环境变量 ``SC_TRADE_CALENDAR``；
3. ``<repo>/data/trade_calendar.json``。

文件格式：**JSON 数组**，元素是 ``"YYYY-MM-DD"``（已剔除周末与节假日），
仓库里的文件覆盖 1990-12-19 ~ 2026-12-31（8797 个交易日）。首次查询时**懒加载一次**，
内存里缓存成 ``frozenset[date]``（O(1) 命中）+ 升序 ``tuple[date]``（bisect O(log n)），
之后不再读盘。文件缺失/坏 JSON/空数组 → 记 warning 并回退行情判定（可关闭回退）。

**向后兼容规则（重要）**

显式注入 ``price_source`` 且**没有**显式给 ``calendar_path`` 时，实例保持旧语义
（``source="prices"``，只按行情判断，不读日历文件）——既有调用方（含
``tests/test_scheduler.py`` 的假行情源）行为完全不变。调度器生产路径
``TradingCalendar()`` 不注入行情源，默认走日历。要“日历 + 自定义兜底行情源”，
请显式传 ``calendar_path=...``。

判定语义
--------

- 有日历：``is_trading_day(d)`` = ``d in calendar`` 且 ``d <= today``（**未来日期恒 False**，
  与旧语义一致）。日历覆盖范围外（``< min`` 或 ``> max``）→ ``False``，并只 warning 一次。
- 无日历（缺失/坏文件且允许回退）：旧逻辑 = 工作日 **且** 当天 kline 库有行情；
  行情源坏掉 fail-closed（所有日期按非交易日处理）。
- ``previous_trading_day`` / ``next_trading_day``：有日历时用 bisect 直接在有序日历上查，
  可看到“今天之后”的已排定交易日；距离超过 ``MAX_CALENDAR_SCAN_DAYS``（400 天）或没有
  更早/更晚的条目 → ``None``。无日历回退旧逻辑（``max_scan_days``，默认 15 天）。
- ``is_last_trading_day_of_month``：有日历时 = 本月日历里的最后一个交易日恰好是该日
  （精确，不再有“未来工作日保守 False”的漏判）；无日历回退旧逻辑。
- ``trading_days(start, end)``：有日历时直接过滤区间，**包含**未来已排定交易日
  （这是“日历已排定”的语义；``is_trading_day`` 仍保持未来 False）。

今天的 ``False`` 不缓存（行情可能晚于第一次询问才落库）；日历模式没有这个问题，
命中与否都直接查表，不吃 ``_cache``。
"""
from __future__ import annotations

import bisect
import json
import logging
import os
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import util
from .errors import CompanyError, PriceSourceError, ValidationError
from .shadow import RealPrices

LOGGER = logging.getLogger(__name__)

#: 行情模式判定“这天有没有行情”的探针代码（只看有没有数据，不看价格含义）。
DEFAULT_PROBE_CODES: tuple[str, ...] = ("000001", "600000", "000002")
#: 行情模式下 ``previous_trading_day`` / ``next_trading_day`` 最多前后扫描的自然日数。
MAX_SCAN_DAYS = 15
#: 日历模式下 prev/next 允许跨过的最大自然日距离（防止异常日历导致“跨年跳”）。
MAX_CALENDAR_SCAN_DAYS = 400
#: 交易日历文件路径的覆盖环境变量。
CALENDAR_ENV = "SC_TRADE_CALENDAR"
#: 仓库根目录（``backend/company/calendar.py`` 向上两级）。
REPO_ROOT = Path(__file__).resolve().parents[2]
#: 默认交易日历文件（只读）。
DEFAULT_CALENDAR_PATH = REPO_ROOT / "data" / "trade_calendar.json"

__all__ = [
    "CALENDAR_ENV",
    "DEFAULT_CALENDAR_PATH",
    "DEFAULT_PROBE_CODES",
    "MAX_CALENDAR_SCAN_DAYS",
    "MAX_SCAN_DAYS",
    "REPO_ROOT",
    "TradingCalendar",
]


def _as_date(value: object) -> date:
    """任意日期表示 → :class:`datetime.date`（非法值抛 ``invalid_argument``）。"""
    return date.fromisoformat(util.to_date(value))


def _month_end(day: date) -> date:
    """当月的最后一个自然日。"""
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


class TradingCalendar:
    """交易日历：交易所日历优先，行情库兜底（懒加载 + 内存缓存）。

    参数
    ----
    price_source:
        ``None`` → 默认日历模式；日历不可用且允许回退时懒加载
        :class:`~backend.company.shadow.RealPrices`（默认 ``data/kline.db``，
        ``SC_KLINE_DB`` 可覆盖）。也可注入任何带
        ``close_prices(codes, trade_date)`` 的对象（测试/离线）。
        **显式注入且未给 calendar_path 时保持旧语义（行情模式，不读日历）。**
    calendar_path:
        ``None`` → ``SC_TRADE_CALENDAR`` → :data:`DEFAULT_CALENDAR_PATH`。
        显式给出（str / Path）时强制日历模式；文件不可用时按
        ``fallback_to_prices`` 决定回退行情还是 fail-closed。
    fallback_to_prices:
        日历不可用（缺失/坏 JSON/空数组）时是否回退行情判定（默认 ``True``）。
        ``False`` → fail-closed：所有日期按非交易日处理（``source="unavailable"``），
        适合“宁可当天不跑，也不用可能漏数据的行情判断”的部署。
    probe_codes:
        行情模式下判定“有行情”的探针代码，至少 1 个。
    max_scan_days:
        行情模式 ``previous/next_trading_day`` 的最大扫描天数（默认 15）。
    today:
        ``None`` → ``date.today()``；也可给 ``date`` / ``YYYY-MM-DD`` /
        ``callable() -> date``（测试夹具用，保证“未来日期”判定可复现）。
    """

    def __init__(
        self,
        price_source: object = None,
        *,
        calendar_path: object = None,
        fallback_to_prices: bool = True,
        probe_codes: Iterable[object] = DEFAULT_PROBE_CODES,
        max_scan_days: int = MAX_SCAN_DAYS,
        today: object = None,
    ) -> None:
        codes = [str(code).strip() for code in probe_codes]
        codes = [code for code in codes if code]
        if not codes:
            raise ValidationError("probe_codes 不能为空", detail={"field": "probe_codes"})
        if isinstance(max_scan_days, bool) or not isinstance(max_scan_days, int) or max_scan_days <= 0:
            raise ValidationError(
                "max_scan_days 必须是正整数", detail={"field": "max_scan_days"}
            )
        if not isinstance(fallback_to_prices, bool):
            raise ValidationError(
                "fallback_to_prices 必须是 bool", detail={"field": "fallback_to_prices"}
            )

        if calendar_path is not None:
            if not str(calendar_path).strip():
                raise ValidationError(
                    "calendar_path 不能是空字符串", detail={"field": "calendar_path"}
                )
            try:
                resolved: Path | None = Path(calendar_path)  # type: ignore[arg-type]
            except TypeError:
                raise ValidationError(
                    "calendar_path 必须是 str 或 Path",
                    detail={"field": "calendar_path"},
                ) from None
        elif price_source is None:
            env_path = os.environ.get(CALENDAR_ENV, "").strip()
            resolved = Path(env_path) if env_path else DEFAULT_CALENDAR_PATH
        else:
            # 兼容规则：显式注入行情源且没指定日历 → 旧行情模式（不读日历文件）。
            resolved = None

        self._source = price_source
        self._own_source = False
        self._closed = False
        self.probe_codes: tuple[str, ...] = tuple(codes)
        self.max_scan_days = int(max_scan_days)
        self._today = today
        self._cache: dict[date, bool] = {}
        self._source_error: str | None = None

        # ── 日历状态（懒加载）──
        self._calendar_path: Path | None = resolved
        self._fallback_to_prices = fallback_to_prices
        self._calendar: frozenset[date] | None = None
        self._calendar_days: tuple[date, ...] = ()
        self._calendar_min: date | None = None
        self._calendar_max: date | None = None
        self._calendar_attempted = False
        self._calendar_error: str | None = None
        self._range_warned = False
        self._lock = threading.Lock()

    # ── 日历元信息 ──
    @property
    def calendar_path(self) -> Path | None:
        """实际使用的日历文件路径；``None`` 表示行情模式（未尝试读日历）。"""
        return self._calendar_path

    @property
    def calendar_loaded(self) -> bool:
        """日历是否可用（首次读取会触发一次懒加载；行情模式下恒 ``False``）。"""
        return self._ensure_calendar() is not None

    @property
    def calendar_error(self) -> str | None:
        """日历加载失败原因（读取会触发懒加载；正常为 ``None``）。"""
        self._ensure_calendar()
        return self._calendar_error

    @property
    def calendar_range(self) -> tuple[date, date] | None:
        """已加载日历的 ``(最早, 最晚)`` 交易日；未加载返回 ``None``。"""
        if self._calendar_min is None or self._calendar_max is None:
            return None
        return (self._calendar_min, self._calendar_max)

    @property
    def source(self) -> str:
        """实际判定来源：``"calendar"`` / ``"prices"`` / ``"unavailable"``。

        ``"unavailable"`` 只在日历加载失败且 ``fallback_to_prices=False`` 时出现
        （fail-closed，所有日期非交易日）。读取该属性会触发一次懒加载（用于报告/诊断）。
        """
        if self._ensure_calendar() is not None:
            return "calendar"
        if self._calendar_path is None:
            return "prices"
        return "prices" if self._fallback_to_prices else "unavailable"

    # ── 行情源 ──
    @property
    def price_source(self) -> object:
        """行情源（``None`` 时懒加载 :class:`RealPrices`，失败抛 ``price_source_unavailable``）。"""
        if self._closed:
            raise PriceSourceError(
                "交易日历已关闭", detail={"probe_codes": list(self.probe_codes)}
            )
        if self._source is None:
            self._source = RealPrices()
            self._own_source = True
        return self._source

    @property
    def price_source_error(self) -> str | None:
        """行情源不可用时的错误文本（可用性诊断用，正常为 ``None``）。"""
        return self._source_error

    def close_prices(self, codes: Iterable[object], trade_date: object) -> dict[str, Any]:
        """取 ``codes`` 在某日的收盘价（缺价的不在结果里）；供调度器 EOD 复用同一只读连接。"""
        wanted = [str(code) for code in codes]
        if not wanted:
            return {}
        source = self.price_source
        return source.close_prices(wanted, util.to_date(trade_date))  # type: ignore[attr-defined]

    # ── 时钟 ──
    def today(self) -> date:
        """注入的“今天”（默认系统本地日期）。"""
        raw = self._today
        if raw is None:
            return date.today()
        if callable(raw):
            return _as_date(raw())
        return _as_date(raw)

    # ── 日历加载 ──
    def _ensure_calendar(self) -> frozenset[date] | None:
        """懒加载日历（线程安全，最多尝试一次）；不可用返回 ``None``。"""
        if self._calendar is not None:
            return self._calendar
        if self._calendar_path is None or self._closed:
            return None
        if self._calendar_attempted:
            return None
        with self._lock:
            if self._calendar is not None:
                return self._calendar
            if self._calendar_attempted:
                return None
            self._calendar_attempted = True
            self._load_calendar()
        return self._calendar

    def _fallback_hint(self) -> str:
        return "回退行情判定" if self._fallback_to_prices else "不启用回退（所有日期按非交易日处理）"

    def _load_calendar(self) -> None:
        path = self._calendar_path
        if path is None:  # pragma: no cover - 调用前已保证
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            self._calendar_error = f"{type(exc).__name__}: {exc}"
            LOGGER.warning(
                "交易日历不可用（%s）：%s；%s", path, exc, self._fallback_hint()
            )
            return
        if not isinstance(payload, list):
            self._calendar_error = f"顶层不是数组: {type(payload).__name__}"
            LOGGER.warning(
                "交易日历格式错误（%s）：顶层应为 JSON 数组，实际是 %s；%s",
                path,
                type(payload).__name__,
                self._fallback_hint(),
            )
            return

        entries: list[date] = []
        invalid = 0
        for item in payload:
            if not isinstance(item, str):
                invalid += 1
                continue
            try:
                entries.append(date.fromisoformat(item.strip()))
            except ValueError:
                invalid += 1
        if invalid:
            LOGGER.warning("交易日历 %s 有 %d 条非法日期，已跳过", path, invalid)
        if not entries:
            self._calendar_error = "empty: 无有效日期"
            LOGGER.warning(
                "交易日历为空（%s，无有效日期）；%s", path, self._fallback_hint()
            )
            return

        ordered = tuple(sorted(set(entries)))
        self._calendar_days = ordered
        self._calendar_min = ordered[0]
        self._calendar_max = ordered[-1]
        # 最后赋值 frozenset：``_ensure_calendar`` 以它为“已加载”标志。
        self._calendar = frozenset(ordered)

    def _warn_out_of_range(self, day: date) -> None:
        """覆盖范围外的日期只 warning 一次（避免每 tick 刷屏）。"""
        if self._range_warned:
            return
        self._range_warned = True
        LOGGER.warning(
            "日期 %s 超出交易日历覆盖范围（%s ~ %s），按非交易日处理",
            day,
            self._calendar_min,
            self._calendar_max,
        )

    # ── 判定 ──
    def is_trading_day(self, value: object) -> bool:
        """``value`` 是否交易日。

        - 有日历：``value in calendar`` 且 ``value <= today``；覆盖范围外恒 ``False``；
        - 无日历：工作日 **且** 当天有行情（旧逻辑）；未来日期恒 ``False``。
        """
        day = _as_date(value)
        if day > self.today():
            return False
        calendar = self._ensure_calendar()
        if calendar is not None:
            assert self._calendar_min is not None and self._calendar_max is not None
            if day < self._calendar_min or day > self._calendar_max:
                self._warn_out_of_range(day)
                return False
            return day in calendar
        if self._calendar_path is not None and not self._fallback_to_prices:
            return False
        return self._price_is_trading_day(day)

    def _price_is_trading_day(self, day: date) -> bool:
        """旧语义：工作日且当天有行情（历史结果缓存；今天的 False 不缓存）。"""
        if day in self._cache:
            return self._cache[day]
        if day.weekday() >= 5:
            result = False
        else:
            result = self._has_quotes(day)
        # 今天的“无行情”可能只是行情管线还没跑完：不缓存，留待下一次询问重试。
        if not (result is False and day == self.today()):
            self._cache[day] = result
        return result

    def _has_quotes(self, day: date) -> bool:
        """只读查一次行情，判断当天是否至少有一个探针代码有收盘价。"""
        try:
            prices = self.close_prices(self.probe_codes, day)
        except (PriceSourceError, CompanyError, OSError, ValueError) as exc:
            # fail-closed：行情源不可用时**不把任何一天**当交易日（宁可不跑，不用错价）。
            if self._source_error is None:
                LOGGER.warning("交易日历行情源不可用（%s）；所有日期按非交易日处理", exc)
                self._source_error = f"{type(exc).__name__}: {exc}"
            return False
        return any(price is not None for price in prices.values())

    def previous_trading_day(self, value: object) -> date | None:
        """上一个交易日；有日历时用 bisect（最多跨 400 天），没有更早条目返回 ``None``。"""
        day = _as_date(value)
        calendar = self._ensure_calendar()
        if calendar is not None:
            index = bisect.bisect_left(self._calendar_days, day) - 1
            if index < 0:
                return None
            candidate = self._calendar_days[index]
            if (day - candidate).days > MAX_CALENDAR_SCAN_DAYS:
                return None
            return candidate
        if self._calendar_path is not None and not self._fallback_to_prices:
            return None
        return self._price_previous_trading_day(day)

    def _price_previous_trading_day(self, day: date) -> date | None:
        """旧语义：向前最多 ``max_scan_days`` 天逐日判行情。"""
        for offset in range(1, self.max_scan_days + 1):
            candidate = day - timedelta(days=offset)
            if self.is_trading_day(candidate):
                return candidate
        return None

    def next_trading_day(self, value: object) -> date | None:
        """下一个交易日；有日历时可看到未来已排定交易日（最多跨 400 天）。"""
        day = _as_date(value)
        calendar = self._ensure_calendar()
        if calendar is not None:
            index = bisect.bisect_right(self._calendar_days, day)
            if index >= len(self._calendar_days):
                return None
            candidate = self._calendar_days[index]
            if (candidate - day).days > MAX_CALENDAR_SCAN_DAYS:
                return None
            return candidate
        if self._calendar_path is not None and not self._fallback_to_prices:
            return None
        return self._price_next_trading_day(day)

    def _price_next_trading_day(self, day: date) -> date | None:
        """旧语义：向后最多 ``max_scan_days`` 天逐日判行情。"""
        for offset in range(1, self.max_scan_days + 1):
            candidate = day + timedelta(days=offset)
            if self.is_trading_day(candidate):
                return candidate
        return None

    def is_last_trading_day_of_month(self, value: object) -> bool:
        """``value`` 是否本月最后一个交易日。

        - 有日历：本月日历里的最后一个交易日 == 该日（精确）；
        - 无日历：旧保守口径（见 ``_price_is_last_trading_day_of_month``）。
        """
        day = _as_date(value)
        if not self.is_trading_day(day):
            return False
        calendar = self._ensure_calendar()
        if calendar is not None:
            return self._last_calendar_day_of_month(day) == day
        if self._calendar_path is not None and not self._fallback_to_prices:
            return False
        return self._price_is_last_trading_day_of_month(day)

    def _last_calendar_day_of_month(self, day: date) -> date | None:
        """本月日历里的最后一个交易日；日历未覆盖到月末时返回 ``None``（无法证明）。"""
        if self._calendar_max is None or _month_end(day) > self._calendar_max:
            return None
        next_month = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        index = bisect.bisect_left(self._calendar_days, next_month) - 1
        if index < 0:
            return None
        candidate = self._calendar_days[index]
        if candidate.year != day.year or candidate.month != day.month:
            return None
        return candidate

    def _price_is_last_trading_day_of_month(self, day: date) -> bool:
        """旧保守口径：已知日期逐日查行情；未来工作日无法证明不是交易日 → False。"""
        end = _month_end(day)
        if day >= end:
            return True
        today = self.today()
        cursor = day + timedelta(days=1)
        while cursor <= end:
            if cursor.weekday() < 5:
                if cursor > today:
                    # 未来工作日：没有行情证据，不能断言“没交易” → 保守判 False。
                    return False
                if self.is_trading_day(cursor):
                    return False
            cursor += timedelta(days=1)
        return True

    def trading_days(self, start: object, end: object) -> list[date]:
        """``[start, end]`` 区间内的交易日（升序；``start > end`` 返回空表）。

        有日历时直接过滤已加载日历（**包含未来已排定交易日**，不含周末/节假日）；
        无日历时逐日判行情（旧语义，未来日期不计入）。
        """
        first = _as_date(start)
        last = _as_date(end)
        if first > last:
            return []
        calendar = self._ensure_calendar()
        if calendar is not None:
            lo = bisect.bisect_left(self._calendar_days, first)
            hi = bisect.bisect_right(self._calendar_days, last)
            return list(self._calendar_days[lo:hi])
        if self._calendar_path is not None and not self._fallback_to_prices:
            return []
        days: list[date] = []
        cursor = first
        while cursor <= last:
            if self.is_trading_day(cursor):
                days.append(cursor)
            cursor += timedelta(days=1)
        return days

    # ── 维护 ──
    def clear_cache(self) -> None:
        """清空行情模式的日期缓存（跨日重跑/测试用）；不影响已加载的日历。"""
        self._cache.clear()

    def close(self) -> None:
        """关闭自己打开的行情源与已加载日历（注入的行情源由调用方负责关闭）。"""
        if self._own_source and self._source is not None:
            close = getattr(self._source, "close", None)
            if callable(close):
                close()
            self._source = None
        self._own_source = False
        self._closed = True
        self._cache.clear()
        self._calendar = None
        self._calendar_days = ()
        self._calendar_min = None
        self._calendar_max = None

    def __enter__(self) -> "TradingCalendar":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        if self._calendar is not None:
            label = f"calendar={len(self._calendar)}d"
        elif self._calendar_path is None:
            label = "prices"
        else:
            label = f"calendar_path={str(self._calendar_path)!r}"
        return f"TradingCalendar({label}, probe_codes={self.probe_codes!r})"
