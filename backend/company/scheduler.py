# -*- coding: utf-8 -*-
"""公司经营调度器（P0-1）：cadence → 交易日门控 → 阶段任务 → 幂等 + 审计。

它把 DSH 运行时 ``company.cadence``（``{id, phase, at, rule, enabled}``）变成
**真正会跑的公司业务**；没有运行时/读不到设置时回落到 UX 默认表。纯标准库，
没有下单能力，也不写行情库。

一张表看懂（详见 ``README.md`` §5.7）：

============  ==============================  =======================================
phase         门控                             动作
============  ==============================  =======================================
``pre_open``  ``is_trading_day``               过期 live 意向 + 风控评估
``open``      ``is_trading_day``               仅风控评估（默认表**不排** open 条目）
``close``     ``is_trading_day``               纸面 EOD + 影子 EOD + 风控 + 过期意向 + 模型指标同步/检查
``weekly``    交易日 且 ``weekday()==4``（周五） 周报 JSON + 审计
``monthly``   本月最后一个交易日               月报 JSON + 审计
============  ==============================  =======================================

三条必须知道的行为约定：

1. **门控是“当天行情已落库”**：``is_trading_day(today)`` 依赖 ``data/kline.db``
   里当天有没有 K 线。行情管线晚于 ``at`` 时，阶段不会用旧价假装当日，而是先记
   ``skipped`` 并在数据落库后的第一个 tick 补跑（``at`` 是“最早时间”，不是固定时间）。
2. **幂等按 ``run_key = "<phase>:<trade_date>"``**：``ok``/``partial`` 之后同一
   ``run_key`` 再调直接返回 ``skipped``（不写库、不再审计）；``failed``/``skipped``
   允许下一 tick 重试（覆盖同一行并累加 ``attempt``）；``force=True`` 忽略“已执行”。
3. **返回值状态 ≠ 库里的行状态**：``run_phase`` 返回的是**本次调用**的结果
   （幂等跳过时是 ``skipped``），``schedule_run`` 行保留最近一次**真实执行**的
   状态，两者都写进 ``detail`` 方便驾驶舱解释。

CLI::

    python -m backend.company.scheduler --print-due --db data/company.db
    python -m backend.company.scheduler --once --phase close --db D:\\tmp\\company.db
    python -m backend.company.scheduler --once --date 2026-11-03 --force
    python -m backend.company.scheduler --loop          # 常驻（SC_COMPANY_SCHEDULER_INTERVAL）
    python -m backend.company.scheduler --check-models --db data/company.db
    python -m backend.company.scheduler --sync-model-metrics --db data/company.db
    python -m backend.company.scheduler --outbox-list --db data/company.db
    python -m backend.company.scheduler --outbox-replay --id 12 --db data/company.db

Flask 接线请用模块级 :func:`start_background` / :func:`stop_background`
（同进程内只启动一个线程；跨进程只应有一个 owner）。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import alerts, model_metrics_source, model_monitor, outbox, util
from .audit import AuditLog
from .calendar import TradingCalendar
from .db import DEFAULT_DB_PATH, CompanyDB
from .errors import CompanyError, PriceSourceError, ValidationError
from .evidence import EvidenceStore
from .inbox import CompanyInbox
from .live import LiveIntentBook
from .money import to_fen
from .paper import PaperAccount
from .risk import RiskEngine
from .shadow import ShadowRunner

LOGGER = logging.getLogger(__name__)

#: 运行时设置的五个 phase（与 fork ``CadenceSchema`` 完全一致，多一个都忽略）。
PHASES: tuple[str, ...] = ("pre_open", "open", "close", "weekly", "monthly")
#: 执行顺序：盘前 → 开盘 → 收盘 → 周 → 月。
PHASE_ORDER: tuple[str, ...] = PHASES
#: 需要“当天是交易日”的 phase。
TRADING_PHASES: tuple[str, ...] = ("pre_open", "open", "close")
#: ``schedule_run.status`` 的取值（DB CHECK 同源）。
RUN_STATUSES: tuple[str, ...] = ("ok", "partial", "failed", "skipped")
#: 视为“已成功”的状态（幂等短路只看这两个）。
SUCCESS_STATUSES: tuple[str, ...] = ("ok", "partial")
#: 单个 step 的状态：``ignored`` 只出现在内存结果里（不适用），不影响整体状态。
STEP_STATUSES: tuple[str, ...] = ("ok", "skipped", "failed", "ignored")

#: UX 默认节奏（运行时读不到 cadence 时使用；``open`` 默认不排）。
DEFAULT_CADENCE: dict[str, tuple[str, ...]] = {
    "pre_open": ("08:30",),
    "close": ("15:05",),
    "weekly": ("15:30",),
    "monthly": ("15:30",),
}

DEFAULT_TTL_HOURS = 24.0
DEFAULT_INTERVAL_SECONDS = 30.0
TTL_ENV = "SC_COMPANY_LIVE_INTENT_TTL_HOURS"
INTERVAL_ENV = "SC_COMPANY_SCHEDULER_INTERVAL"
RUNTIME_PORT_ENV = "SC_AGENT_RUNTIME_PORT"
RUNTIME_URL_ENV = "SC_ORCHESTRATOR_URL"
SETTINGS_PATH = "/orchestrator/api/settings"
RUNTIME_DEFAULT_PORT = "3082"
HTTP_TIMEOUT_SECONDS = 1.5
HTTP_MAX_BYTES = 2_000_000
SCHEDULE_ACTOR = "scheduler"
REPORT_SCHEMA = "company-report-v1"
REPORT_DIRNAME = "reports"

_AT_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

__all__ = [
    "AUDIT_ACTION",
    "CadenceProvider",
    "DEFAULT_CADENCE",
    "DEFAULT_INTERVAL_SECONDS",
    "DEFAULT_TTL_HOURS",
    "PHASE_ORDER",
    "PHASES",
    "REPORT_DIRNAME",
    "REPORT_SCHEMA",
    "RUN_STATUSES",
    "SUCCESS_STATUSES",
    "ScheduleResult",
    "Scheduler",
    "StepOutcome",
    "TRADING_PHASES",
    "main",
    "scheduler_thread_alive",
    "start_background",
    "stop_background",
]

#: 审计 action（``schedule_run`` 每次实际执行一条；周/月报额外一条）。
AUDIT_ACTION = "schedule_run"


# ══════════════════════════════════════════════════════════════════
# 1) cadence：运行时设置 → phase 时间表（失败/无运行时 → UX 默认表）
# ══════════════════════════════════════════════════════════════════
def _runtime_base(value: object = None) -> str | None:
    """运行时基址：显式参数 → ``SC_ORCHESTRATOR_URL`` → ``127.0.0.1:<port>``。"""
    raw = value
    if raw is None:
        raw = os.environ.get(RUNTIME_URL_ENV) or ""
    text = str(raw or "").strip()
    if text:
        base = text.rstrip("/")
        if base.endswith(SETTINGS_PATH):
            base = base[: -len(SETTINGS_PATH)]
        return base
    port_text = str(os.environ.get(RUNTIME_PORT_ENV) or RUNTIME_DEFAULT_PORT).strip()
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        return None
    if not 0 < port < 65536:
        return None
    return f"http://127.0.0.1:{port}"


def _settings_endpoint(base: str) -> str:
    return base.rstrip("/") + SETTINGS_PATH


def _http_get_json(endpoint: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> dict[str, Any]:
    """GET 运行时设置（只读、带 ``x-orchestrator-request: 1``）。失败抛异常由调用方回退。"""
    request = urllib.request.Request(
        endpoint,
        method="GET",
        headers={
            "x-orchestrator-request": "1",
            "Accept": "application/json",
            "User-Agent": "stock-classroom-scheduler/0.1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=float(timeout)) as response:
        raw = response.read(HTTP_MAX_BYTES)
        status = int(getattr(response, "status", 200) or 200)
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("响应顶层不是 JSON 对象")
    return data


def _company_value(payload: object) -> Mapping[str, Any] | None:
    """从 ``{blocks:{company:{value:...}}}`` 里取 company 值（兼容裸公司的几种形态）。"""
    if not isinstance(payload, Mapping):
        return None
    blocks = payload.get("blocks")
    if isinstance(blocks, Mapping):
        block = blocks.get("company")
        if isinstance(block, Mapping):
            value = block.get("value")
            if isinstance(value, Mapping):
                return value
    company = payload.get("company")
    if isinstance(company, Mapping):
        return company
    if "cadence" in payload:
        return payload
    return None


def _parse_cadence(payload: object) -> dict[str, tuple[str, ...]]:
    """``company.cadence[]`` → ``{phase: (at, ...)}``（只留 enabled / 合法 phase / ``HH:MM``）。"""
    value = _company_value(payload)
    if value is None:
        return {}
    raw = value.get("cadence")
    if isinstance(raw, Mapping):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return {}
    grouped: dict[str, list[str]] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        phase = str(item.get("phase") or "").strip()
        if phase not in PHASES:
            continue
        if not item.get("enabled", True):
            continue
        at = str(item.get("at") or "").strip()
        if not _AT_RE.match(at):
            continue
        bucket = grouped.setdefault(phase, [])
        if at not in bucket:
            bucket.append(at)
    return {phase: tuple(sorted(times)) for phase, times in grouped.items() if times}


def _default_entries() -> dict[str, tuple[str, ...]]:
    return {phase: tuple(times) for phase, times in DEFAULT_CADENCE.items()}


def _due_entries(
    entries: Mapping[str, Sequence[str]],
    clock: dtime,
    trade_date: str,
    is_done: Callable[[str, str], bool] | None,
) -> list[tuple[str, str]]:
    """``now.time() >= at`` 且当天该 phase 未成功的条目（按 phase 顺序）。"""
    due: list[tuple[str, str]] = []
    for phase in PHASE_ORDER:
        for at in entries.get(phase, ()):  # type: ignore[arg-type]
            hour_text, minute_text = at.split(":")
            if clock < dtime(int(hour_text), int(minute_text)):
                continue
            if is_done is not None and is_done(phase, trade_date):
                continue
            due.append((phase, at))
    return due


class CadenceProvider:
    """cadence 读取器（缓存 + 失败静默回退 UX 默认表）。

    - 优先 ``GET <runtime>/orchestrator/api/settings``（仅 enabled 条目、按 phase 分组、
      phase 不在五个里的忽略、``at`` 必须是 ``HH:MM``）；
    - 失败/超时/无运行时 → :data:`DEFAULT_CADENCE`；**日志只到 debug**，不在每个 tick
      刷错误；
    - 成功但 ``cadence`` 为空数组时，默认也回落到 UX 默认表（``empty_falls_back``）：
      空数组是 schema 的默认值，语义是“还没配”，不是“配了但一个都不跑”；要停某个
      phase 请把它的条目标成 ``enabled: false``。
    - ``fetcher`` 可注入（测试/离线）：零参可调用，返回 settings 的 dict；
      ``is_done(phase, trade_date)`` 由调度器注入，决定“当天是否已成功执行”。
    """

    def __init__(
        self,
        runtime_base: object = None,
        fetcher: Callable[[], Mapping[str, Any]] | None = None,
        cache_seconds: float = 300.0,
        *,
        is_done: Callable[[str, str], bool] | None = None,
        empty_falls_back: bool = True,
        timeout: float = HTTP_TIMEOUT_SECONDS,
    ) -> None:
        if isinstance(cache_seconds, bool) or not isinstance(cache_seconds, (int, float)):
            raise ValidationError("cache_seconds 必须是数字", detail={"field": "cache_seconds"})
        if float(cache_seconds) < 0:
            raise ValidationError("cache_seconds 不能为负", detail={"field": "cache_seconds"})
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or float(timeout) <= 0:
            raise ValidationError("timeout 必须大于 0", detail={"field": "timeout"})
        self._runtime_base = runtime_base
        self._fetcher = fetcher
        self.cache_seconds = float(cache_seconds)
        self.timeout = float(timeout)
        self._is_done = is_done
        self.empty_falls_back = bool(empty_falls_back)
        self._entries: dict[str, tuple[str, ...]] | None = None
        self._cached_at = 0.0
        self._source = "default"
        self.last_error: str | None = None
        self._lock = threading.RLock()

    # ── 读取 ──
    @property
    def endpoint(self) -> str | None:
        base = _runtime_base(self._runtime_base)
        return None if base is None else _settings_endpoint(base)

    @property
    def source(self) -> str:
        """``default`` 或 ``runtime``（附最近一次回退原因）。"""
        return self._source

    def entries(self) -> dict[str, tuple[str, ...]]:
        """``{phase: (at, ...)}``（带缓存；``cache_seconds=0`` 表示每次都刷新）。"""
        with self._lock:
            fresh = (
                self._entries is not None
                and (time.monotonic() - self._cached_at) < self.cache_seconds
            )
            if not fresh:
                self._load()
            assert self._entries is not None
            return {phase: tuple(times) for phase, times in self._entries.items()}

    def refresh(self) -> dict[str, tuple[str, ...]]:
        """强制重新读取（忽略缓存）。"""
        with self._lock:
            self._load()
            assert self._entries is not None
            return {phase: tuple(times) for phase, times in self._entries.items()}

    def due_phases(
        self,
        now: object = None,
        *,
        trade_date: str | None = None,
        is_done: Callable[[str, str], bool] | None = None,
    ) -> list[tuple[str, str]]:
        """当前应执行的 ``[(phase, at)]``：``now.time() >= at`` 且当天未成功执行。"""
        moment = util.to_datetime(now)
        date_text = util.to_date(trade_date) if trade_date is not None else moment.date().isoformat()
        done = is_done if is_done is not None else self._is_done
        return _due_entries(self.entries(), moment.time(), date_text, done)

    # ── 内部 ──
    def _load(self) -> None:
        payload: Mapping[str, Any] | None = None
        error: str | None = None
        if self._fetcher is not None:
            try:
                payload = self._fetcher()
            except Exception as exc:  # noqa: BLE001 - 注入的 fetcher 什么都可能抛
                error = f"{type(exc).__name__}: {exc}"
        else:
            endpoint = self.endpoint
            if endpoint is None:
                error = "没有可用的运行时地址"
            else:
                try:
                    payload = _http_get_json(endpoint, self.timeout)
                except Exception as exc:  # noqa: BLE001 - 网络/JSON 一律静默回退
                    error = f"{type(exc).__name__}: {exc}"
        parsed = _parse_cadence(payload) if payload is not None else {}
        if parsed:
            self._entries = parsed
            self._source = "runtime"
        elif payload is not None and not self.empty_falls_back:
            self._entries = {}
            self._source = "runtime(empty)"
        else:
            self._entries = _default_entries()
            reason = error or ("cadence 为空" if payload is not None else "无运行时设置")
            self._source = f"default ({reason})"
            if error:
                LOGGER.debug("cadence 读取失败，回退默认表：%s", error)
        self.last_error = error
        self._cached_at = time.monotonic()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"CadenceProvider(source={self._source!r}, endpoint={self.endpoint!r})"


# ══════════════════════════════════════════════════════════════════
# 2) 结果模型
# ══════════════════════════════════════════════════════════════════
@dataclass(frozen=True, slots=True)
class StepOutcome:
    """单个动作（一本书 / 一次报告 / 一次过期扫描）的结果。"""

    action: str
    book: str = ""
    status: str = "ok"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "book": self.book,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    """一次 ``run_phase`` 调用的结果（``status`` 是**本次调用**的状态）。"""

    phase: str
    trade_date: str
    status: str
    detail: str = ""
    run_key: str = ""
    attempt: int = 0
    started_at: str = ""
    finished_at: str = ""
    executed: bool = False
    steps: tuple[StepOutcome, ...] = field(default_factory=tuple)
    report_path: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def succeeded(self) -> bool:
        return self.status in SUCCESS_STATUSES

    @property
    def failed(self) -> bool:
        return self.status == "failed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "trade_date": self.trade_date,
            "status": self.status,
            "detail": self.detail,
            "run_key": self.run_key,
            "attempt": self.attempt,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "executed": self.executed,
            "report_path": self.report_path,
            "steps": [step.to_dict() for step in self.steps],
        }


# ══════════════════════════════════════════════════════════════════
# 3) 调度器
# ══════════════════════════════════════════════════════════════════
def default_db_path() -> Path:
    """公司库默认路径（与 UX 一致：``SC_COMPANY_DB`` → ``SC_DATA_DIR`` → 仓库 data/）。"""
    try:
        from .bootstrap import default_path

        return Path(default_path())
    except Exception:  # pragma: no cover - bootstrap 不可用时的兜底
        return DEFAULT_DB_PATH


class Scheduler:
    """公司经营调度器（一个实例一条公司库连接 + 一个只读行情源）。"""

    def __init__(
        self,
        company_db_path: object = None,
        *,
        calendar: object = None,
        cadence: CadenceProvider | None = None,
        now: object = None,
        ttl_hours: object = None,
        db: CompanyDB | None = None,
        report_dir: object = None,
    ) -> None:
        if db is not None and company_db_path not in (None, ""):
            raise ValidationError(
                "db 与 company_db_path 不能同时给出", detail={"field": "db"}
            )
        self._own_db = db is None
        self.db = db if db is not None else CompanyDB(company_db_path or default_db_path())
        self._own_calendar = calendar is None
        self.calendar = calendar if calendar is not None else TradingCalendar()
        self.audit = AuditLog(self.db)
        self.paper = PaperAccount(self.db)
        self.risk = RiskEngine(self.db, paper=self.paper)
        self.inbox = CompanyInbox(self.db)
        self.evidence = EvidenceStore(self.db)
        self.live = LiveIntentBook(self.db)
        self.cadence = cadence if cadence is not None else CadenceProvider(
            is_done=self._phase_done
        )
        self._now = now
        self.ttl_hours = self._resolve_ttl(ttl_hours)
        self._report_dir = Path(report_dir) if report_dir is not None else None

    # ── 生命周期 ──
    def close(self) -> None:
        if self._own_calendar:
            close = getattr(self.calendar, "close", None)
            if callable(close):
                close()
        if self._own_db:
            self.db.close()

    def __enter__(self) -> "Scheduler":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Scheduler(db={self.db.path!r}, ttl_hours={self.ttl_hours})"

    # ── 时间 ──
    def _resolve_now(self, now: object = None) -> datetime:
        raw = self._now if now is None else now
        if callable(raw):
            raw = raw()
        return util.to_datetime(raw)

    @staticmethod
    def _resolve_ttl(value: object) -> float:
        raw = value
        if raw is None:
            raw = os.environ.get(TTL_ENV)
            if raw in (None, ""):
                return DEFAULT_TTL_HOURS
            try:
                hours = float(raw)
            except (TypeError, ValueError):
                LOGGER.warning("%s=%r 不是数字，使用默认 %.1fh", TTL_ENV, raw, DEFAULT_TTL_HOURS)
                return DEFAULT_TTL_HOURS
            if not math.isfinite(hours) or hours <= 0:
                LOGGER.warning("%s=%r 不是正数，使用默认 %.1fh", TTL_ENV, raw, DEFAULT_TTL_HOURS)
                return DEFAULT_TTL_HOURS
            return hours
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError("ttl_hours 必须是数字", detail={"field": "ttl_hours"})
        hours = float(value)
        if not math.isfinite(hours) or hours <= 0:
            raise ValidationError("ttl_hours 必须大于 0", detail={"field": "ttl_hours"})
        return hours

    # ── 对外：执行 ──
    def run_due(
        self,
        now: object = None,
        force: bool = False,
        *,
        trade_date: object = None,
    ) -> list[ScheduleResult]:
        """执行当前所有到点且未成功的 phase（``failed``/``skipped`` 会重试）。

        P1：**每个 tick 先补发 outbox**（即使今天没有任何 phase 到点）——
        发件失败的事件不该等下一次业务触发才送达。
        """
        moment = self._resolve_now(now)
        date_text = util.to_date(trade_date) if trade_date is not None else moment.date().isoformat()
        flushed = self._flush_outbox(moment)
        due = self.cadence.due_phases(
            moment, trade_date=date_text, is_done=self._phase_done
        )
        return [
            self.run_phase(
                phase, now=moment, force=force, trade_date=date_text, _outbox=flushed
            )
            for phase, _at in due
        ]

    def run_phase(
        self,
        phase: object,
        now: object = None,
        force: bool = False,
        *,
        trade_date: object = None,
        _outbox: Mapping[str, Any] | None = None,
    ) -> ScheduleResult:
        """执行一个 phase；**不抛业务异常**（失败记为 ``failed``，线程要活）。

        P1 追加两件事：

        - 开头先 ``outbox.flush``（``_outbox`` 由 :meth:`run_due` 传入避免重复刷）；
        - ``failed``/``partial`` 结果发 ``SCHEDULE_FAILED``/``SCHEDULE_PARTIAL``
          告警（best-effort，不影响返回值）；``ok``/``skipped`` 不发。
        """
        phase_text = self._normalize_phase(phase)
        moment = self._resolve_now(now)
        date_text = util.to_date(trade_date) if trade_date is not None else moment.date().isoformat()
        flushed = self._flush_outbox(moment) if _outbox is None else _outbox
        run_key = f"{phase_text}:{date_text}"
        existing = self._get_run(run_key)

        if existing is not None and existing["status"] in SUCCESS_STATUSES and not force:
            return ScheduleResult(
                phase=phase_text,
                trade_date=date_text,
                status="skipped",
                detail=(
                    f"already done（{existing['status']}，attempt={int(existing['attempt'])}）"
                ),
                run_key=run_key,
                attempt=int(existing["attempt"]),
                started_at=existing["started_at"],
                finished_at=existing["finished_at"] or "",
                executed=False,
            )

        gate = self._gate(phase_text, date_text, moment)
        if gate is not None:
            if existing is not None and existing["status"] == "skipped":
                return self._result_from_row(existing, executed=False)
            attempt = 1 if existing is None else int(existing["attempt"]) + 1
            skipped = ScheduleResult(
                phase=phase_text,
                trade_date=date_text,
                status="skipped",
                detail=gate,
                run_key=run_key,
                attempt=attempt,
                started_at=util.now_iso(),
                finished_at=util.now_iso(),
                executed=False,
            )
            self._record(skipped, attempt=attempt)
            return skipped

        started_at = util.now_iso()
        steps: list[StepOutcome] = []
        fatal: str | None = None
        report_path: str | None = None
        try:
            report_path = self._run_actions(phase_text, moment, date_text, steps)
        except Exception as exc:  # noqa: BLE001 - 线程必须活；失败落库后继续
            fatal = self._error_text(exc)
            LOGGER.warning("调度 %s 失败：%s", run_key, fatal)
        finished_at = util.now_iso()
        status, detail = self._summarize(phase_text, steps, fatal)
        detail = _append_outbox_note(detail, flushed)
        attempt = 1 if existing is None else int(existing["attempt"]) + 1
        result = ScheduleResult(
            phase=phase_text,
            trade_date=date_text,
            status=status,
            detail=detail,
            run_key=run_key,
            attempt=attempt,
            started_at=started_at,
            finished_at=finished_at,
            executed=True,
            steps=tuple(steps),
            report_path=report_path,
        )
        self._record(result, attempt=attempt)
        self._alert_result(result)
        return result

    def flush_outbox(self, now: object = None, *, limit: int = outbox.DEFAULT_FLUSH_LIMIT) -> dict[str, Any]:
        """补发 outbox 里到期的事件（幂等；只追加 JSONL，不重新分配 seq）。"""
        moment = self._resolve_now(now)
        return outbox.flush(self.db, self.inbox, now=moment, limit=limit)

    def check_models(self, now: object = None) -> dict[str, Any]:
        """消费模型指标 JSONL 并写 ``model-monitor`` 事件（P3；**永不抛异常**）。

        close phase 末尾自动调用；CLI ``--check-models`` 也可单独触发。
        返回值与 :func:`backend.company.model_monitor.check` 相同；失败时额外
        带 ``{"error": "..."}``（调度器据此把 step 记为 ``failed`` → 整体 ``partial``）。
        """
        moment = self._resolve_now(now)
        try:
            return model_monitor.check(self.db, self.inbox, now=moment)
        except Exception as exc:  # noqa: BLE001 - 指标 feed 坏掉不能拖垮 close
            message = self._error_text(exc)
            LOGGER.warning("模型指标检查失败：%s", message)
            return {
                "read": 0,
                "emitted": 0,
                "skipped": 0,
                "offset": 0,
                "error": message,
            }

    def sync_models(
        self, now: object = None, *, workbench_db: object = None
    ) -> dict[str, Any]:
        """把工作台已完成 run 的指标同步进模型指标 feed（P3；**永不抛异常**）。

        close phase 在 ``model_check`` **之前**调用（先产出、再消费）；CLI
        ``--sync-model-metrics`` 也可单独触发。返回值与
        :func:`backend.company.model_metrics_source.sync` 相同；失败时额外带
        ``{"error": "..."}``（调度器据此把 step 记为 ``failed`` → 整体 ``partial``）。
        """
        moment = self._resolve_now(now)
        try:
            return model_metrics_source.sync(
                self.db, workbench_db=workbench_db, now=moment
            )
        except Exception as exc:  # noqa: BLE001 - 工作台坏掉不能拖垮 close
            message = self._error_text(exc)
            LOGGER.warning("模型指标同步失败：%s", message)
            return {
                "runs": 0,
                "emitted": 0,
                "skipped": 0,
                "missing": False,
                "error": message,
            }

    def _flush_outbox(self, moment: datetime) -> dict[str, Any]:
        """``flush_outbox`` 的容错包装：补发坏了只告警日志，绝不让 phase 失败。"""
        try:
            return self.flush_outbox(moment)
        except Exception as exc:  # noqa: BLE001 - outbox 坏掉不能拖垮调度
            message = self._error_text(exc)
            LOGGER.warning("outbox 补发失败：%s", message)
            return {"sent": 0, "failed": 0, "pending": 0, "errors": [message]}

    def _alert_result(self, result: ScheduleResult) -> None:
        """``failed`` → error、``partial`` → warn；``ok``/``skipped`` 不打扰。"""
        if result.status not in ("failed", "partial"):
            return
        code = (
            alerts.SCHEDULE_FAILED
            if result.status == "failed"
            else alerts.SCHEDULE_PARTIAL
        )
        label = "调度阶段失败" if result.status == "failed" else "调度阶段部分失败"
        alerts.emit(
            alerts.level_for_status(result.status),
            code,
            f"{label}：{result.phase} {result.trade_date}",
            result.detail,
            key=f"{result.phase}:{result.trade_date}",
            extra={
                "phase": result.phase,
                "trade_date": result.trade_date,
                "attempt": result.attempt,
                "run_key": result.run_key,
            },
        )

    def print_due(
        self, now: object = None, *, trade_date: object = None
    ) -> dict[str, Any]:
        """打印“今天每个 phase 的门控/执行状态 + 当前到点项”，并返回结构化摘要。"""
        moment = self._resolve_now(now)
        date_text = util.to_date(trade_date) if trade_date is not None else moment.date().isoformat()
        entries = self.cadence.entries()
        clock = moment.time()
        plan: list[dict[str, Any]] = []
        lines = [
            f"now={moment.isoformat(timespec='seconds')}  trade_date={date_text}  "
            f"cadence={self.cadence.source}"
        ]
        for phase in PHASE_ORDER:
            for at in entries.get(phase, ()):
                run_key = f"{phase}:{date_text}"
                row = self._get_run(run_key)
                gate = self._gate(phase, date_text, moment)
                done = row is not None and row["status"] in SUCCESS_STATUSES
                if row is None:
                    state = "pending"
                elif done:
                    state = f"done({row['status']})"
                else:
                    state = f"{row['status']}（可重试）"
                hour_text, minute_text = at.split(":")
                time_reached = clock >= dtime(int(hour_text), int(minute_text))
                is_due = bool(gate is None and time_reached and not done)
                flag = "DUE" if is_due else "-"
                lines.append(
                    f"  {phase:<8} {at}  {date_text}  gate={gate or 'ok'}  state={state}  {flag}"
                )
                plan.append(
                    {
                        "phase": phase,
                        "at": at,
                        "trade_date": date_text,
                        "gate": gate,
                        "state": state,
                        "time_reached": time_reached,
                        "due": is_due,
                    }
                )
        due = self.cadence.due_phases(moment, trade_date=date_text, is_done=self._phase_done)
        gates = {f"{phase}@{at}": self._gate(phase, date_text, moment) for phase, at in due}
        actionable = [
            f"{phase}@{at}" for phase, at in due if gates.get(f"{phase}@{at}") is None
        ]
        gated = [
            f"{phase}@{at}（{gates[f'{phase}@{at}']}）"
            for phase, at in due
            if gates.get(f"{phase}@{at}") is not None
        ]
        lines.append("due: " + (", ".join(actionable) or "(none)"))
        if gated:
            lines.append("gated: " + ", ".join(gated))
        text = "\n".join(lines)
        print(text, flush=True)
        return {
            "now": moment.isoformat(timespec="seconds"),
            "trade_date": date_text,
            "cadence_source": self.cadence.source,
            "entries": {phase: list(times) for phase, times in entries.items()},
            "plan": plan,
            "due": [{"phase": phase, "at": at} for phase, at in due],
            "actionable": actionable,
            "gated": gated,
            "text": text,
        }

    def run_forever(
        self,
        *,
        interval: object = None,
        stop_event: threading.Event | None = None,
        dry_run: bool = False,
        on_result: Callable[[ScheduleResult], None] | None = None,
    ) -> int:
        """常驻循环（阻塞直到 ``stop_event`` 置位 / ``KeyboardInterrupt``）；返回轮次。"""
        seconds = self._interval(interval)
        rounds = 0
        LOGGER.info("公司调度器启动：interval=%.1fs dry_run=%s", seconds, dry_run)
        while stop_event is None or not stop_event.is_set():
            try:
                if dry_run:
                    self.print_due()
                else:
                    for result in self.run_due():
                        if on_result is not None:
                            on_result(result)
            except KeyboardInterrupt:
                raise
            except Exception:  # noqa: BLE001 - 循环必须活
                LOGGER.exception("调度循环本轮失败（继续下一轮）")
            rounds += 1
            if stop_event is not None:
                if stop_event.wait(seconds):
                    break
            else:
                time.sleep(seconds)
        return rounds

    @staticmethod
    def _interval(value: object = None) -> float:
        raw = value if value is not None else os.environ.get(INTERVAL_ENV)
        if raw in (None, ""):
            return DEFAULT_INTERVAL_SECONDS
        try:
            seconds = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            LOGGER.warning("%s=%r 不是数字，使用默认 %.0fs", INTERVAL_ENV, raw, DEFAULT_INTERVAL_SECONDS)
            return DEFAULT_INTERVAL_SECONDS
        if not math.isfinite(seconds) or seconds <= 0:
            LOGGER.warning("%s=%r 不是正数，使用默认 %.0fs", INTERVAL_ENV, raw, DEFAULT_INTERVAL_SECONDS)
            return DEFAULT_INTERVAL_SECONDS
        return seconds

    # ── 门控 ──
    @staticmethod
    def _normalize_phase(phase: object) -> str:
        text = str(phase or "").strip()
        if text not in PHASES:
            raise ValidationError(
                f"phase 必须是 {', '.join(PHASES)} 之一",
                detail={"field": "phase", "phase": text},
            )
        return text

    def _gate(self, phase: str, date_text: str, moment: datetime) -> str | None:
        """返回 ``None`` 表示可执行；否则是跳过原因（写进 ``schedule_run.detail``）。"""
        day = date.fromisoformat(date_text)
        try:
            trading = bool(self.calendar.is_trading_day(day))
        except Exception as exc:  # noqa: BLE001 - 日历坏掉时 fail-closed
            return f"交易日历不可用：{self._error_text(exc)}"
        if phase in TRADING_PHASES:
            if not trading:
                return f"非交易日或无该日行情数据（{date_text}）"
            return None
        if phase == "weekly":
            if not trading:
                return f"非交易日或无该日行情数据（{date_text}）"
            if day.weekday() != 4:
                return "weekly 只在周五执行"
            return None
        if phase == "monthly":
            try:
                last = bool(self.calendar.is_last_trading_day_of_month(day))
            except Exception as exc:  # noqa: BLE001
                return f"交易日历不可用：{self._error_text(exc)}"
            if not last:
                return f"不是本月最后一个交易日（{date_text}）"
            return None
        return f"未知 phase 门控：{phase}"  # pragma: no cover - PHASES 已校验

    # ── 动作编排 ──
    def _run_actions(
        self,
        phase: str,
        moment: datetime,
        date_text: str,
        steps: list[StepOutcome],
    ) -> str | None:
        """执行 phase 的动作；返回周/月报文件路径（其它 phase 返回 ``None``）。"""
        if phase == "pre_open":
            steps.append(self._expire_intents(moment))
            steps.extend(self._risk_assess())
            return None
        if phase == "open":
            steps.extend(self._risk_assess())
            return None
        if phase == "close":
            steps.extend(self._eod_paper(date_text))
            steps.extend(self._eod_shadow(date_text))
            steps.extend(self._risk_assess())
            steps.append(self._expire_intents(moment))
            steps.append(self._model_sync(moment))
            steps.append(self._model_check(moment))
            return None
        if phase == "weekly":
            path, step = self._write_report(phase, date_text, moment)
            steps.append(step)
            return path
        if phase == "monthly":
            path, step = self._write_report(phase, date_text, moment)
            steps.append(step)
            return path
        raise ValidationError(f"未知 phase: {phase}")  # pragma: no cover

    # ── 选簿 ──
    def _accounts(self) -> set[str]:
        return {
            str(row["book"])
            for row in self.db.query("SELECT book FROM account")
        }

    def _select_books(
        self, *, states: Sequence[str] | None = None
    ) -> tuple[list[str], list[StepOutcome]]:
        """选簿：返回 ``(可执行 book, 不适用 book 的 ignored steps)``。

        - ``retired`` 永远不选（历史保留，不再产生新事件）；
        - ``states`` 非空时只选这些状态；
        - 没有纸面账户的 book 不选（``ignored:no_account``）——EOD/风控都需要账户。
        """
        accounts = self._accounts()
        selected: list[str] = []
        ignored: list[StepOutcome] = []
        for info in self.db.list_books():
            book = str(info["book"])
            state = str(info["state"])
            if state == "retired":
                ignored.append(StepOutcome(action="", book=book, status="ignored", detail="retired"))
                continue
            if states is not None and state not in states:
                ignored.append(
                    StepOutcome(action="", book=book, status="ignored", detail=f"state={state}")
                )
                continue
            if book not in accounts:
                ignored.append(
                    StepOutcome(action="", book=book, status="ignored", detail="no_account")
                )
                continue
            selected.append(book)
        return selected, ignored

    def _held_codes(self, book: str) -> list[str]:
        rows = self.db.query(
            "SELECT code FROM position WHERE book = ? AND qty > 0 ORDER BY code", (book,)
        )
        return [str(row["code"]) for row in rows]

    def _price_source(self) -> object | None:
        """日历持有的只读行情源（不可用返回 ``None``，不抛）。

        优先用 ``calendar.price_source``；若日历是只提供 ``close_prices`` 的鸭子类型，
        就把日历本身当行情源（它同样满足 ``close_prices(codes, trade_date)``）。
        """
        getter = getattr(self.calendar, "price_source", None)
        if getter is None:
            return self.calendar if hasattr(self.calendar, "close_prices") else None
        try:
            return getter
        except (PriceSourceError, CompanyError, OSError, ValueError) as exc:
            LOGGER.warning("行情源不可用：%s", self._error_text(exc))
            return None

    def _close_prices(self, codes: Iterable[str], trade_date: str) -> dict[str, Any]:
        wanted = list(dict.fromkeys(str(code) for code in codes))
        if not wanted:
            return {}
        fetcher = getattr(self.calendar, "close_prices", None)
        if fetcher is None:
            raise ValidationError(
                "calendar 必须提供 close_prices(codes, trade_date) 才能做 EOD",
                detail={"field": "calendar"},
            )
        return fetcher(wanted, trade_date)

    # ── 动作：EOD（纸面）──
    def _eod_paper(self, date_text: str) -> list[StepOutcome]:
        books, ignored = self._select_books(states=("paper",))
        steps = [self._relabel(step, "eod_paper") for step in ignored]
        for book in books:
            codes = self._held_codes(book)
            prices: dict[str, Any] = {}
            if codes:
                try:
                    prices = self._close_prices(codes, date_text)
                except (PriceSourceError, CompanyError, OSError, ValueError, sqlite3.Error) as exc:
                    steps.append(
                        StepOutcome("eod_paper", book, "failed", self._error_text(exc))
                    )
                    continue
                missing = [code for code in codes if code not in prices]
                if missing:
                    steps.append(
                        StepOutcome(
                            "eod_paper", book, "skipped", f"missing_price: {', '.join(missing)}"
                        )
                    )
                    continue
            try:
                report = self.paper.end_of_day(book, date_text, prices, actor=SCHEDULE_ACTOR)
            except CompanyError as exc:
                status = "skipped" if exc.code == "missing_price" else "failed"
                steps.append(StepOutcome("eod_paper", book, status, self._error_text(exc)))
                continue
            except (OSError, sqlite3.Error) as exc:
                steps.append(StepOutcome("eod_paper", book, "failed", self._error_text(exc)))
                continue
            steps.append(
                StepOutcome(
                    "eod_paper",
                    book,
                    "ok",
                    f"nav={report.nav} ret={report.ret} emitted={report.emitted}",
                )
            )
        return steps

    # ── 动作：EOD（影子）──
    def _eod_shadow(self, date_text: str) -> list[StepOutcome]:
        books, ignored = self._select_books(states=("shadow",))
        steps = [self._relabel(step, "eod_shadow") for step in ignored]
        source = self._price_source() if books else None
        if books and source is None:
            for book in books:
                steps.append(
                    StepOutcome(
                        "eod_shadow", book, "failed", "price_source_unavailable（只读行情源打不开）"
                    )
                )
            return steps
        runner = ShadowRunner(self.db, prices=source)
        for book in books:
            try:
                result = runner.run_range(book, [date_text])
            except (CompanyError, OSError, sqlite3.Error) as exc:
                steps.append(StepOutcome("eod_shadow", book, "failed", self._error_text(exc)))
                continue
            run = result.runs[0] if result.runs else None
            if run is None:  # pragma: no cover - 正常一定会有一条
                steps.append(StepOutcome("eod_shadow", book, "failed", "no_run_returned"))
            elif run.ok:
                steps.append(
                    StepOutcome(
                        "eod_shadow",
                        book,
                        "ok",
                        f"nav={run.nav} ret={run.ret} fills={run.fills_count}",
                    )
                )
            else:
                steps.append(
                    StepOutcome("eod_shadow", book, "skipped", f"shadow_day_failed: {run.error}")
                )
        return steps

    # ── 动作：风控 ──
    def _risk_assess(self) -> list[StepOutcome]:
        books, ignored = self._select_books()
        steps = [self._relabel(step, "risk_assess") for step in ignored]
        for book in books:
            try:
                events = self.risk.evaluate_and_emit(book, actor=SCHEDULE_ACTOR)
            except (CompanyError, OSError, sqlite3.Error) as exc:
                steps.append(StepOutcome("risk_assess", book, "failed", self._error_text(exc)))
                continue
            emitted = sum(1 for _event, seq in events if seq is not None)
            steps.append(
                StepOutcome(
                    "risk_assess", book, "ok", f"events={len(events)} emitted={emitted}"
                )
            )
        return steps

    # ── 动作：过期 live 意向 ──
    def _expire_intents(self, moment: datetime) -> StepOutcome:
        ttl = timedelta(hours=self.ttl_hours)
        rows = self.db.query(
            "SELECT intent_id, book, requested_at FROM live_intent "
            "WHERE status = 'pending' ORDER BY requested_at ASC"
        )
        expired: list[str] = []
        fresh = 0
        failures: list[str] = []
        for row in rows:
            intent_id = str(row["intent_id"])
            try:
                requested = util.to_datetime(row["requested_at"])
            except CompanyError as exc:
                failures.append(f"{intent_id}:{self._error_text(exc)}")
                continue
            if moment - requested < ttl:
                fresh += 1
                continue
            note = f"pending 超过 {self.ttl_hours:g}h 未决策（scheduler TTL）"
            try:
                self.live.expire(
                    intent_id,
                    actor=SCHEDULE_ACTOR,
                    note=note,
                    confirmed=True,
                    actor_kind="system",
                )
                expired.append(intent_id)
            except CompanyError as exc:
                if exc.code == "live_intent_not_pending":
                    # 并发：人刚批准/驳回 → 不覆盖，视为已处理
                    fresh += 1
                    continue
                failures.append(f"{intent_id}:{self._error_text(exc)}")
        detail = f"expired={len(expired)} fresh={fresh} failed={len(failures)}"
        if expired:
            detail += f" ids=[{','.join(expired[:10])}{'...' if len(expired) > 10 else ''}]"
            # 过期是「正常但需要人知道」的事件 → info（watchdog/人审队列会看）
            alerts.emit(
                "info",
                alerts.LIVE_INTENT_EXPIRED,
                f"live 意向过期 {len(expired)} 条（TTL {self.ttl_hours:g}h）",
                detail,
                extra={
                    "count": len(expired),
                    "ids": expired[:20],
                    "ttl_hours": self.ttl_hours,
                },
            )
        if failures:
            detail += f" errors=[{'; '.join(failures[:5])}]"
            return StepOutcome("expire_live_intents", "", "failed", detail)
        return StepOutcome("expire_live_intents", "", "ok", detail)

    # ── 动作：模型指标（P3）──
    def _model_sync(self, moment: datetime) -> StepOutcome:
        """close 链在 ``model_check`` 之前把工作台指标同步进 feed；失败只记 issue。"""
        result = self.sync_models(moment)
        if result.get("error"):
            return StepOutcome("model_sync", "", "failed", str(result["error"]))
        detail = (
            f"runs={_as_int(result.get('runs'))} "
            f"emitted={_as_int(result.get('emitted'))} "
            f"skipped={_as_int(result.get('skipped'))}"
        )
        if result.get("missing"):
            detail += " missing=true"
        elif result.get("errors"):
            detail += f" errors={len(result['errors'])}"
        return StepOutcome("model_sync", "", "ok", detail)

    def _model_check(self, moment: datetime) -> StepOutcome:
        """close 链末尾消费模型指标 feed；失败只记 issue（partial），不中断其它任务。"""
        result = self.check_models(moment)
        if result.get("error"):
            return StepOutcome("model_check", "", "failed", str(result["error"]))
        detail = (
            f"read={_as_int(result.get('read'))} "
            f"emitted={_as_int(result.get('emitted'))} "
            f"skipped={_as_int(result.get('skipped'))} "
            f"offset={_as_int(result.get('offset'))}"
        )
        if result.get("missing"):
            detail += " missing=true"
        elif result.get("errors"):
            # 单条坏行/发件失败不算 phase 失败，但要在 detail 里留痕
            detail += f" errors={len(result['errors'])}"
        return StepOutcome("model_check", "", "ok", detail)

    # ── 动作：周报/月报 ──
    def _reports_dir(self) -> Path:
        if self._report_dir is not None:
            return self._report_dir
        base = self.db.path.parent if self.db.path is not None else Path.cwd()
        return base / REPORT_DIRNAME

    def _write_report(
        self, phase: str, date_text: str, moment: datetime
    ) -> tuple[str | None, StepOutcome]:
        filename = (
            f"weekly-{date_text}.json" if phase == "weekly" else f"monthly-{date_text[:7]}.json"
        )
        action = f"{phase}_report"
        directory = self._reports_dir()
        path = directory / filename
        try:
            payload = self._report_payload(phase, date_text, moment)
            directory.mkdir(parents=True, exist_ok=True)
            text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, path)
        except (OSError, CompanyError, ValueError, TypeError) as exc:
            return None, StepOutcome(action, "", "failed", self._error_text(exc))
        try:
            self.audit.append(
                SCHEDULE_ACTOR,
                action,
                "report",
                filename,
                {
                    "kind": phase,
                    "trade_date": date_text,
                    "path": str(path),
                    "books": len(payload.get("books", [])),
                    "report_schema": REPORT_SCHEMA,
                },
            )
        except (CompanyError, OSError, sqlite3.Error) as exc:  # pragma: no cover - 写审计失败
            return str(path), StepOutcome(action, "", "failed", self._error_text(exc))
        return str(path), StepOutcome(
            action, "", "ok", f"path={path} books={len(payload.get('books', []))}"
        )

    def _report_payload(self, phase: str, date_text: str, moment: datetime) -> dict[str, Any]:
        iso = date.fromisoformat(date_text).isocalendar()
        week_label = f"{iso.year}-W{iso.week:02d}"
        books: list[dict[str, Any]] = []
        for info in self.db.list_books():
            book = str(info["book"])
            entry: dict[str, Any] = {
                "book": book,
                "name": info["name"],
                "state": info["state"],
                "capital_fen": int(info["capital_fen"]),
                "strategy_ids": list(info["strategy_ids"]),
            }
            account = self.paper.get_account(book)
            if account is None:
                entry.update(
                    {
                        "has_account": False,
                        "nav": None,
                        "nav_fen": None,
                        "cash_fen": None,
                        "market_value_fen": None,
                        "positions_count": 0,
                        "positions": [],
                        "last_eod_date": None,
                    }
                )
            else:
                snapshot = self.paper.snapshot(book)
                entry.update(
                    {
                        "has_account": True,
                        "nav": float(snapshot.nav),
                        "nav_fen": to_fen(snapshot.nav),
                        "cash": float(snapshot.cash),
                        "cash_fen": to_fen(snapshot.cash),
                        "market_value": float(snapshot.market_value),
                        "market_value_fen": to_fen(snapshot.market_value),
                        "positions_count": len(snapshot.positions),
                        "positions": [
                            {"code": position.code, "qty": position.qty}
                            for position in snapshot.positions
                        ],
                        "high_water_mark": float(account.high_water_mark),
                        "realized_pnl": float(account.realized_pnl),
                        "last_eod_date": account.last_eod_date,
                    }
                )
            books.append(entry)

        risk_events = self.risk.recent_events(limit=20)
        risk = {
            "total": int(self.db.scalar("SELECT COUNT(*) FROM risk_event", (), 0)),
            "by_level": {
                str(row["level"]): int(row["n"])
                for row in self.db.query(
                    "SELECT level, COUNT(*) AS n FROM risk_event GROUP BY level"
                )
            },
            "by_kind": {
                str(row["kind"]): int(row["n"])
                for row in self.db.query(
                    "SELECT kind, COUNT(*) AS n FROM risk_event GROUP BY kind"
                )
            },
            "recent": [event.to_dict() for event in risk_events],
        }
        evidence = {
            "total": self.evidence.count(),
            "by_state": {
                str(row["state"]): int(row["n"])
                for row in self.db.query(
                    "SELECT state, COUNT(*) AS n FROM evidence GROUP BY state"
                )
            },
        }
        counts = self.live.counts()
        schedule_counts = {
            str(row["status"]): int(row["n"])
            for row in self.db.query(
                "SELECT status, COUNT(*) AS n FROM schedule_run GROUP BY status"
            )
        }
        return {
            "schema": REPORT_SCHEMA,
            "kind": phase,
            "generated_at": util.now_iso(),
            "actor": SCHEDULE_ACTOR,
            "run_key": f"{phase}:{date_text}",
            "period": {
                "phase": phase,
                "trade_date": date_text,
                "month": date_text[:7],
                "iso_week": week_label,
                "label": week_label if phase == "weekly" else date_text[:7],
                "as_of": moment.isoformat(timespec="seconds"),
            },
            "books": books,
            "risk": risk,
            "evidence": evidence,
            "live": counts,
            "audit": {
                "count": self.audit.count(),
                "recent": [
                    {
                        "audit_id": entry.audit_id,
                        "ts": entry.ts,
                        "actor": entry.actor,
                        "action": entry.action,
                        "object_type": entry.object_type,
                        "object_id": entry.object_id,
                    }
                    for entry in self.audit.list(limit=10)
                ],
            },
            "schedule_runs": schedule_counts,
        }

    # ── 汇总 ──
    def _summarize(
        self, phase: str, steps: Sequence[StepOutcome], fatal: str | None
    ) -> tuple[str, str]:
        counts: dict[str, dict[str, int]] = {}
        for step in steps:
            bucket = counts.setdefault(
                step.action, {"ok": 0, "skipped": 0, "failed": 0, "ignored": 0}
            )
            bucket[step.status] = bucket.get(step.status, 0) + 1
        parts = [
            f"{action}: ok={bucket['ok']} skipped={bucket['skipped']} "
            f"failed={bucket['failed']}"
            + (f" ignored={bucket['ignored']}" if bucket["ignored"] else "")
            for action, bucket in counts.items()
        ]
        # 聚合动作（过期扫描 / 周月报）没有 book，把它们的细节写进 detail，
        # 否则驾驶舱只知道“跑过”，不知道过期几条、报告写在哪。
        notes = [
            f"[{step.action}] {step.detail[:160]}"
            for step in steps
            if not step.book
            and step.status == "ok"
            and step.action not in ("model_check", "model_sync")
        ]
        # P3：工作台指标同步读数固定写成 `model_sync: runs=N emitted=M skipped=K`。
        sync_notes = [
            step.detail[:160]
            for step in steps
            if step.action == "model_sync" and step.status == "ok"
        ]
        # P3：模型指标读数固定写成 `model_check: read=N emitted=M ...`，方便驾驶舱解析。
        model_notes = [
            step.detail[:160]
            for step in steps
            if step.action == "model_check" and step.status == "ok"
        ]
        issues = [
            f"{step.action}/{step.book or '-'}: {step.detail[:120]}"
            for step in steps
            if step.status in ("skipped", "failed")
        ]
        if fatal:
            issues.insert(0, f"error: {fatal[:200]}")
        total_ok = sum(1 for step in steps if step.status == "ok")
        total_failed = sum(1 for step in steps if step.status == "failed")
        total_skipped = sum(1 for step in steps if step.status == "skipped")
        if (fatal and total_ok == 0) or (total_failed and total_ok == 0):
            status = "failed"
        elif fatal or total_failed or total_skipped:
            status = "partial"
        else:
            status = "ok"
        detail = "; ".join(parts) if parts else "no work"
        if notes:
            detail += "; " + "; ".join(notes)
        if sync_notes:
            detail += f"; model_sync: {sync_notes[0]}"
        if model_notes:
            detail += f"; model_check: {model_notes[0]}"
        if issues:
            detail += "; issues=[" + ", ".join(issues) + "]"
        if len(detail) > 1900:
            detail = detail[:1897] + "..."
        return status, detail

    @staticmethod
    def _relabel(step: StepOutcome, action: str) -> StepOutcome:
        return StepOutcome(action, step.book, step.status, step.detail)

    @staticmethod
    def _error_text(exc: BaseException) -> str:
        code = getattr(exc, "code", None)
        label = type(exc).__name__ if not code else f"{type(exc).__name__}({code})"
        return f"{label}: {exc}"

    # ── 幂等：读写 schedule_run ──
    def _get_run(self, run_key: str) -> sqlite3.Row | None:
        return self.db.query_one("SELECT * FROM schedule_run WHERE run_key = ?", (run_key,))

    def _phase_done(self, phase: str, trade_date: str) -> bool:
        row = self._get_run(f"{phase}:{trade_date}")
        return row is not None and row["status"] in SUCCESS_STATUSES

    def _result_from_row(self, row: sqlite3.Row, *, executed: bool) -> ScheduleResult:
        return ScheduleResult(
            phase=row["phase"],
            trade_date=row["trade_date"],
            status=row["status"],
            detail=row["detail"],
            run_key=row["run_key"],
            attempt=int(row["attempt"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"] or "",
            executed=executed,
        )

    def _record(self, result: ScheduleResult, *, attempt: int) -> None:
        payload = {
            "phase": result.phase,
            "trade_date": result.trade_date,
            "status": result.status,
            "attempt": int(attempt),
            "executed": bool(result.executed),
            "detail": result.detail[:500],
            "report": result.report_path,
        }
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO schedule_run(run_key, phase, trade_date, status, detail, "
                "started_at, finished_at, actor, attempt) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(run_key) DO UPDATE SET phase = excluded.phase, "
                "trade_date = excluded.trade_date, status = excluded.status, "
                "detail = excluded.detail, started_at = excluded.started_at, "
                "finished_at = excluded.finished_at, actor = excluded.actor, "
                "attempt = excluded.attempt",
                (
                    result.run_key,
                    result.phase,
                    result.trade_date,
                    result.status,
                    result.detail,
                    result.started_at,
                    result.finished_at or None,
                    SCHEDULE_ACTOR,
                    int(attempt),
                ),
            )
            self.audit.append(
                SCHEDULE_ACTOR,
                AUDIT_ACTION,
                "schedule",
                result.run_key,
                payload,
            )


# ══════════════════════════════════════════════════════════════════
# 4) 线程入口（供 Flask / 桌面壳接线；同进程内只启动一个）
# ══════════════════════════════════════════════════════════════════
_THREAD_LOCK = threading.RLock()
_THREAD_STATE: dict[str, Any] = {"thread": None, "scheduler": None, "stop": None}


def start_background(
    *,
    scheduler: object = None,
    interval: object = None,
    dry_run: bool = False,
    name: str = "company-scheduler",
) -> threading.Thread | None:
    """幂等启动后台调度线程：已在跑 → 返回 ``None``。

    ``scheduler`` 默认新建 :class:`Scheduler`（用 ``SC_COMPANY_DB`` 等默认路径）。
    返回线程对象；线程退出时会关闭 scheduler（调用方传进来的也会被关闭）。
    """
    with _THREAD_LOCK:
        running = _THREAD_STATE.get("thread")
        if running is not None and running.is_alive():
            return None
        instance = scheduler if scheduler is not None else Scheduler()
        stop = threading.Event()

        def _main() -> None:
            try:
                runner = getattr(instance, "run_forever")
                runner(interval=interval, stop_event=stop, dry_run=dry_run)
            except KeyboardInterrupt:  # pragma: no cover - 线程里不会收到
                pass
            except Exception:  # noqa: BLE001 - 线程不许把异常抛出去
                LOGGER.exception("公司调度线程异常退出")
            finally:
                stop.set()
                closer = getattr(instance, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        LOGGER.debug("关闭调度器失败", exc_info=True)
                with _THREAD_LOCK:
                    _THREAD_STATE["thread"] = None
                    _THREAD_STATE["scheduler"] = None
                    _THREAD_STATE["stop"] = None

        thread = threading.Thread(target=_main, name=name, daemon=True)
        _THREAD_STATE.update({"thread": thread, "scheduler": instance, "stop": stop})
        thread.start()
        return thread


def stop_background(timeout: float = 5.0) -> bool:
    """请求后台线程退出并等待；返回是否已退出（没在跑也返回 ``True``）。"""
    with _THREAD_LOCK:
        thread = _THREAD_STATE.get("thread")
        stop = _THREAD_STATE.get("stop")
    if thread is None:
        return True
    if stop is not None:
        stop.set()
    thread.join(float(timeout))
    return not thread.is_alive()


def scheduler_thread_alive() -> bool:
    """后台调度线程是否在跑（Flask 侧防止重复启动的读数）。"""
    thread = _THREAD_STATE.get("thread")
    return bool(thread is not None and thread.is_alive())


# ══════════════════════════════════════════════════════════════════
# 5) CLI
# ══════════════════════════════════════════════════════════════════
def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _outbox_note(flushed: Mapping[str, Any] | None) -> str:
    """``outbox: sent=N pending=M[ failed=K]``；本次没动作且队列为空时返回空串。"""
    if not flushed:
        return ""
    sent = _as_int(flushed.get("sent"))
    failed = _as_int(flushed.get("failed"))
    pending = _as_int(flushed.get("pending"))
    if not (sent or failed or pending):
        return ""
    note = f"outbox: sent={sent} pending={pending}"
    if failed:
        note += f" failed={failed}"
    return note


def _append_outbox_note(detail: str, flushed: Mapping[str, Any] | None) -> str:
    """把 outbox 摘要拼进 ``schedule_run.detail``（长度上限与 ``_summarize`` 一致）。"""
    note = _outbox_note(flushed)
    if not note:
        return detail
    merged = f"{detail}; {note}" if detail else note
    return merged if len(merged) <= 1900 else merged[:1897] + "..."


def _format_outbox(summary: Mapping[str, Any]) -> str:
    return (
        f"outbox: sent={_as_int(summary.get('sent'))} "
        f"pending={_as_int(summary.get('pending'))} "
        f"failed={_as_int(summary.get('failed'))}"
    )


def _format_replay(summary: Mapping[str, Any]) -> str:
    """``outbox replay: replayed=N sent=S pending=P[ failed=F]``。"""
    text = (
        f"outbox replay: replayed={_as_int(summary.get('replayed'))} "
        f"sent={_as_int(summary.get('sent'))} "
        f"pending={_as_int(summary.get('pending'))}"
    )
    failed = _as_int(summary.get("failed"))
    if failed:
        text += f" failed={failed}"
    return text


def _format_model_check(result: Mapping[str, Any]) -> str:
    """CLI 单行读数：``model_check: read=N emitted=M skipped=K offset=B``。"""
    if result.get("error"):
        return f"model_check: FAILED {result.get('error')}"
    text = (
        f"model_check: read={_as_int(result.get('read'))} "
        f"emitted={_as_int(result.get('emitted'))} "
        f"skipped={_as_int(result.get('skipped'))} "
        f"offset={_as_int(result.get('offset'))}"
    )
    if result.get("missing"):
        text += " (feed missing)"
    return text


def _format_model_sync(result: Mapping[str, Any]) -> str:
    """CLI 单行读数：``model_sync: runs=N emitted=M skipped=K[ missing=true]``。"""
    if result.get("error"):
        return f"model_sync: FAILED {result.get('error')}"
    text = (
        f"model_sync: runs={_as_int(result.get('runs'))} "
        f"emitted={_as_int(result.get('emitted'))} "
        f"skipped={_as_int(result.get('skipped'))}"
    )
    if result.get("missing"):
        text += " missing=true"
    return text


def _print_outbox_list(database) -> None:
    """``--outbox-list``：打印 failed/pending 计数与行摘要（failed 全列，pending 最多 20 行）。"""
    failed = outbox.list_failed(database)
    pending = outbox.pending_count(database)
    print(f"outbox: pending={pending} failed={len(failed)}", flush=True)
    for row in failed:
        print(
            f"  #{row['id']} failed kind={row['kind']} attempts={row['attempts']} "
            f"event={row['event_id'] or '-'} error={row['last_error'][:120]}",
            flush=True,
        )
    rows = database.query(
        "SELECT id, kind, attempts, next_attempt_at FROM outbox WHERE status = ? "
        "ORDER BY next_attempt_at ASC, id ASC LIMIT 20",
        (outbox.PENDING,),
    )
    for row in rows:
        print(
            f"  #{int(row['id'])} pending kind={row['kind']} "
            f"attempts={int(row['attempts'])} next={row['next_attempt_at']}",
            flush=True,
        )


def _format_result(result: ScheduleResult) -> str:
    label = {
        "ok": "ok",
        "partial": "partial",
        "failed": "FAILED",
        "skipped": "skipped",
    }.get(result.status, result.status)
    return (
        f"[{label}] {result.phase} {result.trade_date} attempt={result.attempt} "
        f"executed={result.executed}: {result.detail}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.company.scheduler",
        description="公司经营调度器（P0-1）：cadence 门控 + EOD/风控/周月报（不下单、不写行情库）",
        epilog=(
            "默认（不带动作参数）等价于 --print-due；常驻请用 --loop，"
            "验收请用 --once。--force 只忽略“已执行”，不绕过交易日/周五/月末门控。"
        ),
    )
    parser.add_argument("--once", action="store_true", help="立即跑一次（到点的 phase，或 --phase 指定的）")
    parser.add_argument("--loop", action="store_true", help="常驻循环（默认 30s，Ctrl+C 退出）")
    parser.add_argument("--phase", choices=list(PHASES), default=None, help="只跑指定 phase")
    parser.add_argument("--date", default=None, help="覆盖交易日（YYYY-MM-DD），用于补跑/验收")
    parser.add_argument("--force", action="store_true", help="忽略“已成功执行”（不绕过门控）")
    parser.add_argument("--print-due", dest="print_due", action="store_true", help="只打印将执行项")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="只打印，不执行业务动作")
    parser.add_argument(
        "--flush-outbox",
        dest="flush_outbox",
        action="store_true",
        help="先补发 outbox 里到期的事件（打印 sent/pending），可单独使用",
    )
    parser.add_argument(
        "--outbox-list",
        dest="outbox_list",
        action="store_true",
        help="打印 outbox 的 failed/pending 计数与行摘要（不补发）",
    )
    parser.add_argument(
        "--outbox-replay",
        dest="outbox_replay",
        action="store_true",
        help="把 failed 行重置为 pending 并立即补发（可配合 --id 只重放指定行）",
    )
    parser.add_argument(
        "--id",
        dest="ids",
        action="append",
        type=int,
        default=None,
        metavar="N",
        help="配合 --outbox-replay：只重放指定 outbox.id（可重复；不存在的 id 跳过）",
    )
    parser.add_argument(
        "--check-models",
        dest="check_models",
        action="store_true",
        help="立即消费一次模型指标 JSONL（model_metrics.jsonl）并打印读数",
    )
    parser.add_argument(
        "--sync-model-metrics",
        dest="sync_model_metrics",
        action="store_true",
        help="立即把工作台已完成 run 的指标同步进 model_metrics.jsonl 并打印读数",
    )
    parser.add_argument(
        "--workbench-db",
        dest="workbench_db",
        default="",
        help="配合 --sync-model-metrics：工作台库路径（默认 SC_WORKBENCH_DB → data/workbench.db）",
    )
    parser.add_argument("--db", default="", help="公司库路径（默认 SC_COMPANY_DB → SC_DATA_DIR → data/）")
    parser.add_argument("--interval", type=float, default=None, help="--loop 间隔秒数（默认 30）")
    parser.add_argument("--ttl-hours", type=float, default=None, help="live 意向 pending 过期小时数")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 入口；返回 0（无 failed）/ 1（有 failed）——方便运维脚本判失败。"""
    args = _build_parser().parse_args(argv)
    scheduler = Scheduler(
        args.db or None, ttl_hours=args.ttl_hours, now=None
    )
    try:
        exit_code = 0
        if args.outbox_list:
            _print_outbox_list(scheduler.db)
        if args.outbox_replay:
            if args.dry_run:
                print("dry-run: 未重放 outbox（failed 行保持原状）", flush=True)
            else:
                try:
                    replayed = outbox.replay_failed(
                        scheduler.db, scheduler.inbox, ids=args.ids or None
                    )
                except Exception as exc:  # noqa: BLE001 - CLI 要给出可读错误
                    print(f"outbox 重放失败：{type(exc).__name__}: {exc}", flush=True)
                    exit_code = 1
                else:
                    print(_format_replay(replayed), flush=True)
                    for line in list(replayed.get("errors") or [])[:10]:
                        print(f"  error: {line}", flush=True)
                    if replayed.get("errors"):
                        exit_code = 1
        if args.sync_model_metrics:
            if args.dry_run:
                print(
                    "dry-run: 未同步模型指标（不写 model_metrics.jsonl / 状态文件）",
                    flush=True,
                )
            else:
                synced = scheduler.sync_models(workbench_db=args.workbench_db or None)
                print(_format_model_sync(synced), flush=True)
                if synced.get("error"):
                    exit_code = 1
        if args.check_models:
            if args.dry_run:
                print(
                    "dry-run: 未消费模型指标（不写 model-monitor.jsonl / 不推进游标）",
                    flush=True,
                )
            else:
                measured = scheduler.check_models()
                print(_format_model_check(measured), flush=True)
                if measured.get("error"):
                    exit_code = 1
        standalone = bool(
            args.outbox_list
            or args.outbox_replay
            or args.check_models
            or args.sync_model_metrics
        ) and not (
            args.once or args.phase or args.loop or args.print_due or args.flush_outbox
        )
        if standalone:
            return exit_code
        if args.flush_outbox:
            if args.dry_run:
                print("dry-run: 未补发 outbox（不写 JSONL）", flush=True)
            else:
                try:
                    flushed = scheduler.flush_outbox()
                except Exception as exc:  # noqa: BLE001 - CLI 要给出可读错误
                    print(f"outbox 补发失败：{type(exc).__name__}: {exc}", flush=True)
                    return 1
                print(_format_outbox(flushed), flush=True)
        if args.print_due:
            scheduler.print_due(trade_date=args.date)
        if args.loop:
            try:
                scheduler.run_forever(
                    interval=args.interval,
                    dry_run=args.dry_run,
                    on_result=lambda result: print(_format_result(result), flush=True),
                )
            except KeyboardInterrupt:
                print("stopped (KeyboardInterrupt)", flush=True)
            return 0
        run_once = bool(args.once or args.phase)
        if not run_once:
            if args.flush_outbox:
                return exit_code
            if not args.print_due:
                scheduler.print_due(trade_date=args.date)
            return exit_code
        if args.dry_run:
            scheduler.print_due(trade_date=args.date)
            print("dry-run: 未执行任何阶段（未写 schedule_run / 未跑 EOD）", flush=True)
            return 0
        if args.phase:
            results = [
                scheduler.run_phase(args.phase, force=args.force, trade_date=args.date)
            ]
        else:
            results = scheduler.run_due(force=args.force, trade_date=args.date)
        if not results:
            print("[skipped] 没有到点的阶段（用 --phase/--force/--date 可强制）", flush=True)
            return 0
        for result in results:
            print(_format_result(result), flush=True)
        if exit_code:
            return exit_code
        return 1 if any(result.status == "failed" for result in results) else 0
    finally:
        scheduler.close()


if __name__ == "__main__":  # pragma: no cover - CLI
    logging.basicConfig(
        level=os.environ.get("SC_COMPANY_SCHEDULER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    sys.exit(main())
