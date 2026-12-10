# -*- coding: utf-8 -*-
"""量子虚拟公司的"公司后端"（Q3 纸面 + Q4 实盘人审/投委会/影子实盘）。

**安全红线（必读）**：

- 本包**没有下单能力**：只有 ``order intent`` 与纸面成交；不存在券商客户端、
  不存在 ``live`` 调用、不访问网络、不读取任何凭据。
  实盘意向（``LiveIntentBook``）只记录“人批准了什么”，把执行留给券商侧的人。
- 数据目录默认 ``data/company.db``（可用构造参数或 ``SC_COMPANY_DB`` 覆盖）；
  inbox 默认同目录 ``company_inbox/``（``SC_COMPANY_INBOX`` 覆盖）。
  **绝不写入** ``data/kline.db`` / ``minute.db`` 等行情库；影子实盘只以
  ``mode=ro`` 读取行情（``SC_KLINE_DB`` 可覆盖路径）。
- 金额一律整数分（DB）+ Decimal（API）；比率用定点字符串；禁止 float 入账。

快速开始::

    from backend.company import CompanyDB, PaperAccount, RiskEngine, CompanyInbox

    db = CompanyDB("data/company.db")
    paper = PaperAccount(db)
    paper.open_account("alpha", "100000")
    intent = paper.submit_intent(
        "alpha", "600000", "buy", 1000, "10.00",
        idempotency_key="pm-20261103-001", actor="portfolio-manager",
    )
    fill = paper.execute_intent(intent.intent_id, "10.01", actor="paper-broker")
    report = paper.end_of_day("alpha", "2026-11-03", {"600000": "10.50"})
    risk = RiskEngine(db)
    risk.evaluate_and_emit("alpha")

Q4 三件套::

    from backend.company import LiveIntentBook, Committee, ShadowRunner

    committee = Committee(db)
    decision = committee.open_decision(
        "是否加仓 600000", "live-1", ["pm", "risk", "quant"], "majority", "pm"
    )
    committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "信号成立")
    committee.vote(decision.decision_id, "quant", "quant", "m", "approve", "回测支持")
    committee.vote(decision.decision_id, "risk", "risk", "m", "reject", "集中度超限")
    decision = committee.finalize(decision.decision_id, "alice", "human")  # approve

    live = LiveIntentBook(db)
    intent = live.submit(
        "live-1", "600000", "buy", 100, "10.00", "突破加仓",
        [f"committee:{decision.decision_id}"], "pm", idempotency_key="li-1",
    )
    live.approve(intent.intent_id, "alice", "同意", True, actor_kind="human")
    live.record_execution(intent.intent_id, "alice", "human", "BROKER-0001", True)

    shadow = ShadowRunner(db)
    shadow.run_range("shadow-1", ["2026-11-02", "2026-11-03"], None)
"""
from __future__ import annotations

from backend.workbench import protocol as _protocol

from .audit import GENESIS_HASH, AuditLog
from .committee import RESULTS as COMMITTEE_RESULTS
from .committee import RULES as COMMITTEE_RULES
from .committee import VOTES as COMMITTEE_VOTES
from .committee import Committee
from .db import (
    ACTOR_KINDS,
    BOOK_STATES,
    DEFAULT_DB_PATH,
    LEGACY_SCHEMA_VERSIONS,
    LIMIT_KEYS,
    PAPER_BOOK_STATES,
    SCHEMA_VERSION,
    CompanyDB,
    check_actor_kind,
    normalize_book,
)
from .errors import (
    AccountNotFoundError,
    BookNotLiveError,
    BookNotPaperError,
    BookNotShadowError,
    CommitteeClosedError,
    CommitteeNotApprovedError,
    CompanyError,
    ConfirmationRequiredError,
    DuplicateVoteError,
    EvidenceConflictError,
    EvidenceIncompleteError,
    HumanRequiredError,
    InboxError,
    InboxWriteError,
    InsufficientCashError,
    InsufficientPositionError,
    IntentNotPendingError,
    LiveIntentAlreadyExecutedError,
    LiveIntentNotApprovedError,
    LiveIntentNotPendingError,
    MissingPriceError,
    NotCommitteeMemberError,
    PriceSourceError,
    RiskLimitError,
    SchemaVersionError,
    UnknownBookError,
    UnknownCommitteeError,
    UnknownEvidenceError,
    UnknownIntentError,
    UnknownLiveIntentError,
    ValidationError,
)
from .evidence import REQUIRED_FIELDS as EVIDENCE_REQUIRED_FIELDS
from .evidence import STATES as EVIDENCE_STATES
from .evidence import EvidenceStore
from .inbox import (
    ACCOUNT_EVENTS,
    ACCOUNT_SIDES,
    INBOX_SCHEMA,
    KIND_FILES,
    MODEL_METRICS,
    MODEL_STATES,
    PROTOCOL_VERSION,
    RISK_KIND_MAP,
    RISK_KINDS,
    RISK_LEVELS,
    SOURCE,
    CompanyInbox,
)
from .live import COMMITTEE_REF_PREFIX, LIVE_BOOK_STATE, LiveIntentBook
from .models import (
    LIVE_INTENT_STATUSES,
    Account,
    AuditEntry,
    BookState,
    CommitteeDecision,
    CommitteeMember,
    CommitteeVote,
    DissentEntry,
    EODReport,
    EvidenceEntry,
    Fill,
    InboxEvent,
    LiveIntent,
    OrderIntent,
    Position,
    RiskEvent,
    ShadowRange,
    ShadowRun,
)
from .money import fen_to_money, to_decimal, to_fen
from .paper import LOT, PaperAccount, normalize_code
from .risk import DEFAULT_LIMITS, LEVELS, RiskEngine, level_of
from .shadow import (
    DEFAULT_KLINE_DB,
    KLINE_ENV,
    RealPrices,
    ShadowRunner,
    run_shadow_day,
    run_shadow_range,
)

#: P0-1（交易日历 + 调度器）/ P1（告警 + outbox）按需导入。
#:
#: 不在这里 `from .scheduler import ...` 的原因：``python -m backend.company.scheduler``
#: 会先 import 包，如果包已经把同名模块导进来，runpy 会警告
#: “found in sys.modules after import of package ... may result in unpredictable
#: behaviour”，并让模块被加载两次。用 PEP 562 的模块级 ``__getattr__`` 懒加载，
#: 既保留 ``from backend.company import Scheduler`` 的便利，又让 ``-m`` 干净启动。
_LAZY_EXPORTS: dict[str, str] = {
    # calendar
    "DEFAULT_PROBE_CODES": "calendar",
    "MAX_SCAN_DAYS": "calendar",
    "TradingCalendar": "calendar",
    # scheduler
    "AUDIT_ACTION": "scheduler",
    "CadenceProvider": "scheduler",
    "DEFAULT_CADENCE": "scheduler",
    "DEFAULT_INTERVAL_SECONDS": "scheduler",
    "DEFAULT_TTL_HOURS": "scheduler",
    "PHASE_ORDER": "scheduler",
    "PHASES": "scheduler",
    "REPORT_DIRNAME": "scheduler",
    "REPORT_SCHEMA": "scheduler",
    "RUN_STATUSES": "scheduler",
    "SUCCESS_STATUSES": "scheduler",
    "TRADING_PHASES": "scheduler",
    "ScheduleResult": "scheduler",
    "Scheduler": "scheduler",
    "StepOutcome": "scheduler",
    "scheduler_thread_alive": "scheduler",
    "start_background": "scheduler",
    "stop_background": "scheduler",
    # alerts（P1：告警码常量；函数请 `from backend.company import alerts`）
    "ALERT_CODES": "alerts",
    "ALERT_KIND": "alerts",
    "LIVE_INTENT_EXPIRED": "alerts",
    "MODEL_METRIC_BREACH": "alerts",
    "MODEL_METRIC_RECOVERED": "alerts",
    "OUTBOX_FAILED": "alerts",
    "RISK_EMIT_FAILED": "alerts",
    "SCHEDULE_FAILED": "alerts",
    "SCHEDULE_PARTIAL": "alerts",
    "WATCHDOG_EVENT": "alerts",
    # outbox（P1：表/重试常量；函数请 `from backend.company import outbox`）
    "BASE_BACKOFF_SECONDS": "outbox",
    "MAX_ATTEMPTS": "outbox",
    "OUTBOX_KINDS": "outbox",
    "OUTBOX_STATUSES": "outbox",
    # model_metrics_source（P3：工作台指标同步的映射表；函数请 import 子模块）
    "DEFAULT_METRIC_MAP": "model_metrics_source",
    "DEFAULT_THRESHOLDS": "model_metrics_source",
    "DIRECTION": "model_metrics_source",
    # first_run（P2：DSH 公司宪章 / inbox Source 首启配置；纯标准库，无 IO）
    "apply_charter": "first_run",
    "charter_status": "first_run",
    "plan_charter": "first_run",
    "wait_and_apply": "first_run",
    # human_replies（P6-1：驾驶舱回答 attention 回复 → human-chat Source）
    "AlreadyAnsweredError": "human_replies",
    "HUMAN_CHAT_FILE": "human_replies",
    "HUMAN_CHAT_KIND": "human_replies",
    "HumanReply": "human_replies",
    "append_human_reply": "human_replies",
    "find_human_reply": "human_replies",
    "find_reply": "human_replies",
    "list_human_replies": "human_replies",
    "resolve_human_chat_path": "human_replies",
}


def __getattr__(name: str) -> object:
    """懒加载 P0-1 导出（只在第一次访问时 import 对应子模块）。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(f".{module_name}", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


__version__ = "0.3.0"

#: 与工作台协议保持同一来源（费用/滑点/合约常量）。
WB_PROTOCOL_VERSION = _protocol.PROTOCOL_VERSION

__all__ = [
    "ACCOUNT_EVENTS",
    "ACCOUNT_SIDES",
    "ACTOR_KINDS",
    "ALERT_CODES",
    "ALERT_KIND",
    "AUDIT_ACTION",
    "Account",
    "AccountNotFoundError",
    "AlreadyAnsweredError",
    "AuditEntry",
    "AuditLog",
    "BASE_BACKOFF_SECONDS",
    "BOOK_STATES",
    "BookNotLiveError",
    "BookNotPaperError",
    "BookNotShadowError",
    "BookState",
    "CadenceProvider",
    "COMMITTEE_REF_PREFIX",
    "COMMITTEE_RESULTS",
    "COMMITTEE_RULES",
    "COMMITTEE_VOTES",
    "Committee",
    "CommitteeClosedError",
    "CommitteeDecision",
    "CommitteeMember",
    "CommitteeNotApprovedError",
    "CommitteeVote",
    "CompanyDB",
    "CompanyError",
    "CompanyInbox",
    "ConfirmationRequiredError",
    "DEFAULT_CADENCE",
    "DEFAULT_DB_PATH",
    "DEFAULT_INTERVAL_SECONDS",
    "DEFAULT_KLINE_DB",
    "DEFAULT_LIMITS",
    "DEFAULT_METRIC_MAP",
    "DEFAULT_PROBE_CODES",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_TTL_HOURS",
    "DIRECTION",
    "DissentEntry",
    "DuplicateVoteError",
    "EODReport",
    "EVIDENCE_REQUIRED_FIELDS",
    "EVIDENCE_STATES",
    "EvidenceConflictError",
    "EvidenceEntry",
    "EvidenceIncompleteError",
    "EvidenceStore",
    "Fill",
    "GENESIS_HASH",
    "HUMAN_CHAT_FILE",
    "HUMAN_CHAT_KIND",
    "HumanReply",
    "HumanRequiredError",
    "INBOX_SCHEMA",
    "InboxError",
    "InboxEvent",
    "InboxWriteError",
    "InsufficientCashError",
    "InsufficientPositionError",
    "IntentNotPendingError",
    "KIND_FILES",
    "KLINE_ENV",
    "LEGACY_SCHEMA_VERSIONS",
    "LEVELS",
    "LIMIT_KEYS",
    "LIVE_BOOK_STATE",
    "LIVE_INTENT_EXPIRED",
    "LIVE_INTENT_STATUSES",
    "LOT",
    "LiveIntent",
    "LiveIntentAlreadyExecutedError",
    "LiveIntentBook",
    "LiveIntentNotApprovedError",
    "LiveIntentNotPendingError",
    "MAX_ATTEMPTS",
    "MAX_SCAN_DAYS",
    "MODEL_METRICS",
    "MODEL_METRIC_BREACH",
    "MODEL_METRIC_RECOVERED",
    "MODEL_STATES",
    "MissingPriceError",
    "NotCommitteeMemberError",
    "OrderIntent",
    "OUTBOX_FAILED",
    "OUTBOX_KINDS",
    "OUTBOX_STATUSES",
    "PAPER_BOOK_STATES",
    "PHASE_ORDER",
    "PHASES",
    "PROTOCOL_VERSION",
    "PaperAccount",
    "Position",
    "PriceSourceError",
    "REPORT_DIRNAME",
    "REPORT_SCHEMA",
    "RISK_KIND_MAP",
    "RISK_KINDS",
    "RISK_LEVELS",
    "RISK_EMIT_FAILED",
    "RUN_STATUSES",
    "RealPrices",
    "RiskEngine",
    "RiskEvent",
    "RiskLimitError",
    "SCHEMA_VERSION",
    "SCHEDULE_FAILED",
    "SCHEDULE_PARTIAL",
    "SOURCE",
    "SUCCESS_STATUSES",
    "SchemaVersionError",
    "ScheduleResult",
    "Scheduler",
    "ShadowRange",
    "ShadowRun",
    "ShadowRunner",
    "StepOutcome",
    "TRADING_PHASES",
    "TradingCalendar",
    "UnknownBookError",
    "UnknownCommitteeError",
    "UnknownEvidenceError",
    "UnknownIntentError",
    "UnknownLiveIntentError",
    "ValidationError",
    "WATCHDOG_EVENT",
    "WB_PROTOCOL_VERSION",
    "append_human_reply",
    "apply_charter",
    "charter_status",
    "check_actor_kind",
    "fen_to_money",
    "find_human_reply",
    "find_reply",
    "level_of",
    "list_human_replies",
    "normalize_book",
    "normalize_code",
    "plan_charter",
    "resolve_human_chat_path",
    "run_shadow_day",
    "run_shadow_range",
    "scheduler_thread_alive",
    "start_background",
    "stop_background",
    "to_decimal",
    "to_fen",
    "wait_and_apply",
]
