# -*- coding: utf-8 -*-
"""公司后端 SQLite 存储层（纯标准库，WAL）。

设计要点：

1. **金额列一律 INTEGER 分**，绝不使用 REAL；比例用定点字符串（TEXT）。
2. 连接用 ``isolation_level=None`` + 显式 ``BEGIN IMMEDIATE``，写事务串行化；
   :meth:`CompanyDB.transaction` 支持嵌套调用（服务层组合操作共享同一事务）。
3. ``counters`` 表保存全局自增序号（inbox seq）与其它计数器；用
   ``UPDATE ... RETURNING`` 在事务内自增，跨进程安全。
4. ``audit`` 表由数据库触发器强制 append-only（UPDATE/DELETE 直接 ABORT）。
5. schema 版本存 ``meta.schema_version``。**Q4 起支持前向迁移**：可识别的历史版本
   （``LEGACY_SCHEMA_VERSIONS``）在打开时执行幂等 DDL 升到当前版本并写
   ``schema_migrated`` 审计；无法识别的版本仍然直接拒绝打开。

表一览（详见 README）：

- ``book``              book 注册表（state: paper/shadow/live/research/retired）
- ``account``           纸面账户（cash/high_water_mark/realized_pnl，单位分）
- ``position``          持仓（qty/cost_fen/last_price_fen）
- ``order_intent``      订单意向（幂等键唯一）
- ``fill``              纸面成交（一个 intent 最多一笔）
- ``account_day``       日终净值序列（EOD 幂等与收益）
- ``risk_state``        风控去重窗口
- ``risk_event``        风控事件历史
- ``evidence``          证据库（按 hypothesis 版本化）
- ``audit``             审计（哈希链、append-only）
- ``counters``          全局计数器（inbox seq）
- ``live_intent``       Q4 实盘订单意向（人审状态机，触发器强制）
- ``committee_decision``/``committee_vote``  Q4 投委会决策与票
- ``shadow_run``        Q4 影子实盘逐日运行记录
- ``schedule_run``      P0-1 调度器逐阶段执行记录（``run_key`` 幂等 + attempt）
- ``outbox``            P1 发件 outbox（inbox 写失败的事件重试队列，状态 pending/sent/failed）
- ``model_metric_cursor``  P3 模型指标 JSONL 的读取游标（offset + 每个 strategy|metric 的最近状态）
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from . import util
from .errors import CompanyError, SchemaVersionError, UnknownBookError, ValidationError
from .money import fen_to_money, to_decimal, to_fen

LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = "company-db-v5"
#: 可由本版本自动升级的历史 schema 版本（Q3 v1 / Q4 v2 / P0-1 v3 / P1 v4）。
#: 其它版本一律拒绝打开。
LEGACY_SCHEMA_VERSIONS = (
    "company-db-v1",
    "company-db-v2",
    "company-db-v3",
    "company-db-v4",
)
DB_ENV = "SC_COMPANY_DB"
INBOX_ENV = "SC_COMPANY_INBOX"

#: ``live`` 是 Q4 新增的实盘簿状态：只能产生 live 订单意向（人审），
#: 不能直接纸面记账（``PAPER_BOOK_STATES`` 不含 live）。
BOOK_STATES = ("paper", "shadow", "live", "research", "retired")
#: 允许把纸面订单意向写进账本的 book 状态（研究簿只能研究）。
PAPER_BOOK_STATES = frozenset({"paper", "shadow"})

#: 风控限额键（risk.RiskEngine 与 db 共用，避免循环导入）。
LIMIT_KEYS = ("maxDrawdown", "maxExposure", "maxSingleWeight", "maxDailyTurnover")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "company.db"

_UNSET = object()

#: Q3 基线 DDL（`company-db-v1`）：全部 `IF NOT EXISTS`，可反复执行。
DDL_BASE = """
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
  name  TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS book (
  book          TEXT PRIMARY KEY,
  name          TEXT NOT NULL DEFAULT '',
  state         TEXT NOT NULL,
  capital_fen   INTEGER NOT NULL DEFAULT 0,
  strategy_ids  TEXT NOT NULL DEFAULT '[]',
  limits_json   TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account (
  book                  TEXT PRIMARY KEY REFERENCES book(book),
  cash_fen              INTEGER NOT NULL,
  initial_capital_fen   INTEGER NOT NULL,
  high_water_mark_fen   INTEGER NOT NULL,
  realized_pnl_fen      INTEGER NOT NULL DEFAULT 0,
  opened_at             TEXT NOT NULL,
  updated_at            TEXT NOT NULL,
  last_eod_date         TEXT,
  last_eod_nav_fen      INTEGER
);

CREATE TABLE IF NOT EXISTS position (
  book            TEXT NOT NULL,
  code            TEXT NOT NULL,
  qty             INTEGER NOT NULL,
  cost_fen        INTEGER NOT NULL,
  last_price_fen  INTEGER NOT NULL,
  updated_at      TEXT NOT NULL,
  PRIMARY KEY (book, code)
);

CREATE TABLE IF NOT EXISTS order_intent (
  intent_id        TEXT PRIMARY KEY,
  book             TEXT NOT NULL,
  code             TEXT NOT NULL,
  side             TEXT NOT NULL,
  qty              INTEGER NOT NULL,
  price_fen        INTEGER NOT NULL,
  idempotency_key  TEXT NOT NULL,
  actor            TEXT NOT NULL,
  note             TEXT NOT NULL DEFAULT '',
  status           TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  filled_at        TEXT,
  fill_id          TEXT,
  UNIQUE (book, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_intent_book_created
  ON order_intent(book, created_at DESC);

CREATE TABLE IF NOT EXISTS fill (
  fill_id          TEXT PRIMARY KEY,
  intent_id        TEXT NOT NULL UNIQUE,
  book             TEXT NOT NULL,
  code             TEXT NOT NULL,
  side             TEXT NOT NULL,
  qty              INTEGER NOT NULL,
  price_fen        INTEGER NOT NULL,
  notional_fen     INTEGER NOT NULL,
  commission_fen   INTEGER NOT NULL,
  transfer_fen     INTEGER NOT NULL,
  stamp_fen        INTEGER NOT NULL,
  slippage_fen     INTEGER NOT NULL,
  cash_delta_fen   INTEGER NOT NULL,
  realized_pnl_fen INTEGER NOT NULL DEFAULT 0,
  at               TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  actor            TEXT NOT NULL,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fill_book_date ON fill(book, trade_date);
CREATE INDEX IF NOT EXISTS idx_fill_book_at ON fill(book, at);

CREATE TABLE IF NOT EXISTS account_day (
  book             TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  nav_fen          INTEGER NOT NULL,
  cash_fen         INTEGER NOT NULL,
  market_value_fen INTEGER NOT NULL,
  prev_nav_fen     INTEGER,
  pnl_fen          INTEGER NOT NULL,
  ret              TEXT NOT NULL,
  positions_count  INTEGER NOT NULL,
  computed_at      TEXT NOT NULL,
  event_seq        INTEGER,
  PRIMARY KEY (book, trade_date)
);

CREATE TABLE IF NOT EXISTS risk_state (
  book    TEXT NOT NULL,
  kind    TEXT NOT NULL,
  level   TEXT NOT NULL,
  last_at TEXT NOT NULL,
  value   TEXT NOT NULL,
  PRIMARY KEY (book, kind, level)
);

CREATE TABLE IF NOT EXISTS risk_event (
  event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  book         TEXT NOT NULL,
  kind         TEXT NOT NULL,
  level        TEXT NOT NULL,
  value        TEXT NOT NULL,
  limit_value  TEXT NOT NULL,
  ratio        TEXT NOT NULL,
  message      TEXT NOT NULL,
  at           TEXT NOT NULL,
  dedup_key    TEXT NOT NULL,
  inbox_seq    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_risk_event_book ON risk_event(book, event_id DESC);

CREATE TABLE IF NOT EXISTS evidence (
  evidence_id                TEXT PRIMARY KEY,
  hypothesis                 TEXT NOT NULL,
  version                    INTEGER NOT NULL,
  strategy                   TEXT NOT NULL DEFAULT '',
  run_id                     TEXT NOT NULL,
  state                      TEXT NOT NULL,
  summary                    TEXT NOT NULL DEFAULT '',
  protocol_version           TEXT NOT NULL,
  metric_definition_version  TEXT NOT NULL DEFAULT '',
  manifest_hash              TEXT NOT NULL,
  limitations                TEXT NOT NULL DEFAULT '',
  actor                      TEXT NOT NULL,
  created_at                 TEXT NOT NULL,
  updated_at                 TEXT NOT NULL,
  retracted_at               TEXT,
  retract_reason             TEXT,
  retracted_by               TEXT,
  UNIQUE (hypothesis, version)
);
CREATE INDEX IF NOT EXISTS idx_evidence_hypothesis
  ON evidence(hypothesis, version);

CREATE TABLE IF NOT EXISTS audit (
  audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts              TEXT NOT NULL,
  actor           TEXT NOT NULL,
  action          TEXT NOT NULL,
  object_type     TEXT NOT NULL,
  object_id       TEXT NOT NULL,
  payload_sha256  TEXT NOT NULL,
  payload_bytes   INTEGER NOT NULL,
  prev_hash       TEXT NOT NULL,
  entry_hash      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit(action, audit_id DESC);

CREATE TRIGGER IF NOT EXISTS audit_no_update
BEFORE UPDATE ON audit
BEGIN
  SELECT RAISE(ABORT, 'audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_no_delete
BEFORE DELETE ON audit
BEGIN
  SELECT RAISE(ABORT, 'audit is append-only');
END;
"""

#: Q4 增量（`company-db-v1` → `company-db-v2`）。全部语句幂等，可反复执行。
DDL_V2 = """
-- ── Q4-1: live 订单意向（人审状态机；只记录，不下单）──
CREATE TABLE IF NOT EXISTS live_intent (
  intent_id           TEXT PRIMARY KEY,
  book                TEXT NOT NULL,
  code                TEXT NOT NULL,
  side                TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
  qty                 INTEGER NOT NULL CHECK (qty > 0 AND qty % 100 = 0),
  price_fen           INTEGER NOT NULL CHECK (price_fen > 0),
  reason              TEXT NOT NULL,
  evidence_refs_json  TEXT NOT NULL DEFAULT '[]',
  status              TEXT NOT NULL
    CHECK (status IN ('pending', 'approved', 'rejected', 'expired',
                      'recorded_executed')),
  requested_by        TEXT NOT NULL,
  requested_at        TEXT NOT NULL,
  decided_by          TEXT,
  decided_by_kind     TEXT CHECK (decided_by_kind IS NULL
                                  OR decided_by_kind IN ('human', 'system')),
  decided_at          TEXT,
  decision_note       TEXT NOT NULL DEFAULT '',
  approved_order_ref  TEXT,
  idempotency_key     TEXT NOT NULL,
  UNIQUE (book, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_live_intent_book_status
  ON live_intent(book, status, requested_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_intent_status
  ON live_intent(status, requested_at DESC);

-- 状态迁移白名单：pending → approved/rejected/expired；approved → recorded_executed。
CREATE TRIGGER IF NOT EXISTS live_intent_status_transition
BEFORE UPDATE OF status ON live_intent
WHEN NEW.status <> OLD.status AND NOT (
  (OLD.status = 'pending'  AND NEW.status IN ('approved', 'rejected', 'expired'))
  OR (OLD.status = 'approved' AND NEW.status = 'recorded_executed')
)
BEGIN
  SELECT RAISE(ABORT, 'illegal live_intent status transition');
END;

-- 核心安全不变量：没有“人类 approve 记录”的行永远不能变成 recorded_executed。
-- 覆盖绕过 API 的直接 SQL（UPDATE ... SET status = 'recorded_executed'）。
CREATE TRIGGER IF NOT EXISTS live_intent_execution_requires_human
BEFORE UPDATE ON live_intent
WHEN NEW.status = 'recorded_executed' AND (
  NEW.decided_by IS NULL OR trim(NEW.decided_by) = ''
  OR NEW.decided_by_kind IS NULL OR NEW.decided_by_kind <> 'human'
  OR NEW.decided_at IS NULL OR trim(NEW.decided_at) = ''
  OR NEW.approved_order_ref IS NULL OR trim(NEW.approved_order_ref) = ''
)
BEGIN
  SELECT RAISE(ABORT,
    'live intent requires a human approval record before execution');
END;

-- 也不允许直接 INSERT 一条“已执行”的行（必须从 pending 走过来）。
CREATE TRIGGER IF NOT EXISTS live_intent_no_executed_insert
BEFORE INSERT ON live_intent
WHEN NEW.status = 'recorded_executed'
BEGIN
  SELECT RAISE(ABORT,
    'live intent cannot be inserted as recorded_executed');
END;

-- 意向载荷一经提交不可修改：防止“批准后被改单”。
CREATE TRIGGER IF NOT EXISTS live_intent_payload_immutable
BEFORE UPDATE ON live_intent
WHEN NEW.book <> OLD.book
  OR NEW.code <> OLD.code
  OR NEW.side <> OLD.side
  OR NEW.qty <> OLD.qty
  OR NEW.price_fen <> OLD.price_fen
  OR NEW.requested_by <> OLD.requested_by
  OR NEW.requested_at <> OLD.requested_at
  OR NEW.idempotency_key <> OLD.idempotency_key
BEGIN
  SELECT RAISE(ABORT, 'live intent payload is immutable');
END;

CREATE TRIGGER IF NOT EXISTS live_intent_no_delete
BEFORE DELETE ON live_intent
BEGIN
  SELECT RAISE(ABORT, 'live intent history is append-only');
END;

-- ── Q4-2: 投委会（k 份独立评估 + 分歧留痕）──
CREATE TABLE IF NOT EXISTS committee_decision (
  decision_id   TEXT PRIMARY KEY,
  topic         TEXT NOT NULL,
  book          TEXT NOT NULL DEFAULT '',
  rule          TEXT NOT NULL CHECK (rule IN ('majority', 'unanimous', 'chair')),
  members_json  TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN ('open', 'decided')),
  result        TEXT CHECK (result IS NULL
                            OR result IN ('approve', 'reject', 'no_quorum')),
  dissent_json  TEXT NOT NULL DEFAULT '[]',
  created_by    TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  decided_at    TEXT,
  chair_actor   TEXT
);
CREATE INDEX IF NOT EXISTS idx_committee_decision_book
  ON committee_decision(book, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_committee_decision_status
  ON committee_decision(status, created_at DESC);

CREATE TABLE IF NOT EXISTS committee_vote (
  decision_id  TEXT NOT NULL REFERENCES committee_decision(decision_id),
  member_id    TEXT NOT NULL,
  role         TEXT NOT NULL DEFAULT '',
  model        TEXT NOT NULL DEFAULT '',
  vote         TEXT NOT NULL CHECK (vote IN ('approve', 'reject', 'abstain')),
  rationale    TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  PRIMARY KEY (decision_id, member_id)
);

-- 票一投定终身：不允许改票/删票（否则可以事后翻转结论）。
CREATE TRIGGER IF NOT EXISTS committee_vote_no_update
BEFORE UPDATE ON committee_vote
BEGIN
  SELECT RAISE(ABORT, 'committee vote is immutable once cast');
END;

CREATE TRIGGER IF NOT EXISTS committee_vote_no_delete
BEFORE DELETE ON committee_vote
BEGIN
  SELECT RAISE(ABORT, 'committee vote cannot be deleted');
END;

-- 已 finalize 的决策不可改结论/分歧留痕。
CREATE TRIGGER IF NOT EXISTS committee_decision_decided_immutable
BEFORE UPDATE ON committee_decision
WHEN OLD.status = 'decided' AND (
  NEW.status <> 'decided'
  OR NEW.result IS NOT OLD.result
  OR NEW.dissent_json <> OLD.dissent_json
  OR NEW.decided_at IS NOT OLD.decided_at
)
BEGIN
  SELECT RAISE(ABORT, 'decided committee decision is immutable');
END;

-- ── Q4-3: 影子实盘（真实收盘价 + 纸面成交）──
CREATE TABLE IF NOT EXISTS shadow_run (
  book         TEXT NOT NULL,
  trade_date   TEXT NOT NULL,
  status       TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
  nav_fen      INTEGER,
  ret          TEXT,
  prices_json  TEXT NOT NULL DEFAULT '{}',
  fills_count  INTEGER NOT NULL DEFAULT 0,
  error        TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  PRIMARY KEY (book, trade_date),
  CHECK (status IN ('ok', 'failed')
         AND (status = 'failed' OR nav_fen IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_shadow_run_book_date
  ON shadow_run(book, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_shadow_run_status
  ON shadow_run(status, trade_date DESC);
"""

#: P0-1 增量（`company-db-v2` → `company-db-v3`）：调度器执行记录。全部语句幂等。
DDL_V3 = """
-- ── P0-1: 经营调度器（每个 phase × 交易日一行；成功即幂等短路）──
CREATE TABLE IF NOT EXISTS schedule_run (
  run_key     TEXT PRIMARY KEY,               -- "<phase>:<trade_date>"
  phase       TEXT NOT NULL
    CHECK (phase IN ('pre_open', 'open', 'close', 'weekly', 'monthly')),
  trade_date  TEXT NOT NULL,                  -- YYYY-MM-DD
  status      TEXT NOT NULL
    CHECK (status IN ('ok', 'partial', 'failed', 'skipped')),
  detail      TEXT NOT NULL DEFAULT '',
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  actor       TEXT NOT NULL DEFAULT 'scheduler',
  attempt     INTEGER NOT NULL DEFAULT 1      -- 重试/force 覆盖时累加
);
CREATE INDEX IF NOT EXISTS idx_schedule_run_date
  ON schedule_run(trade_date DESC, phase);
CREATE INDEX IF NOT EXISTS idx_schedule_run_status
  ON schedule_run(status, trade_date DESC);
"""

#: P1 增量（`company-db-v3` → `company-db-v4`）：发件 outbox（写失败的事件重试队列）。
DDL_V4 = """
-- ── P1: outbox（inbox JSONL 写失败 → 落库 → 退避重试，绝不丢事件）──
CREATE TABLE IF NOT EXISTS outbox (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  kind            TEXT NOT NULL CHECK(kind IN ('risk','account','model')),
  payload_json    TEXT NOT NULL,              -- 完整 inbox 信封（seq/id/at/type 已在其中）
  status          TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','sent','failed')),
  attempts        INTEGER NOT NULL DEFAULT 0, -- 已失败次数（成功补发不增加）
  next_attempt_at TEXT NOT NULL,              -- 下一次可尝试时间（ISO-8601）
  last_error      TEXT NOT NULL DEFAULT '',   -- 最近一次失败的摘要（≤500 字符）
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
-- flush 的取数路径：status + next_attempt_at 覆盖 (pending, due) 查询。
CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status, next_attempt_at);
"""

#: P3 增量（`company-db-v4` → `company-db-v5`）：模型指标 JSONL 的读取游标。
#:
#: 主键 ``source`` = ``model_metrics:<指标文件绝对路径>``（``model_monitor.source_key``），
#: 一个 feed 一行；换文件/换路径各自独立，不会拿 A 文件的 offset 去读 B 文件。
#: ``last_state`` / ``last_value`` 不是标量，而是**按 ``strategy|metric`` 索引的 JSON 对象**
#: （列类型仍是 TEXT）：同一个指标文件可以含多个策略/指标，单标量会把 A 策略的
#: ``breach`` 误用到 B 策略上，从而漏发/误吞告警。空串表示"还没有任何历史状态"。
DDL_V5 = """
-- ── P3: 模型指标 file cursor（model_monitor.check 的幂等/去重依据）──
CREATE TABLE IF NOT EXISTS model_metric_cursor (
  source      TEXT PRIMARY KEY,               -- 'model_metrics:<指标文件绝对路径>'
  offset      INTEGER NOT NULL DEFAULT 0,     -- 已消费的字节偏移（0 = 文件开头）
  updated_at  TEXT NOT NULL,                  -- 最后一次成功读取的时间（ISO-8601）
  last_state  TEXT NOT NULL DEFAULT '',       -- JSON: {"<strategy>|<metric>": "breach"|"recovered"}
  last_value  TEXT NOT NULL DEFAULT ''        -- JSON: {"<strategy>|<metric>": "<float 字符串>"}
);
"""

#: 当前版本要执行的全部 DDL（Q3 基线 + Q4 增量 + P0-1 增量 + P1 增量 + P3 增量；全部幂等）。
DDL = DDL_BASE + DDL_V2 + DDL_V3 + DDL_V4 + DDL_V5

#: 迁移时新建的表（写进 ``schema_migrated`` 审计的 payload）。
MIGRATION_TABLES: dict[str, tuple[str, ...]] = {
    "company-db-v1": (
        "live_intent",
        "committee_decision",
        "committee_vote",
        "shadow_run",
        "schedule_run",
        "outbox",
        "model_metric_cursor",
    ),
    "company-db-v2": ("schedule_run", "outbox", "model_metric_cursor"),
    "company-db-v3": ("outbox", "model_metric_cursor"),
    "company-db-v4": ("model_metric_cursor",),
}


def _enable_wal(con: sqlite3.Connection, timeout: float) -> None:
    """把库切到 WAL；并发首开撞上 ``database is locked`` 时有界重试。

    背景：两个进程同时打开一个**新建**的公司库时，先到者正在写 WAL 头，后到者的
    ``PRAGMA journal_mode = WAL`` 可能返回 ``SQLITE_BUSY``（即使设了 busy_timeout）。
    WAL 是文件级持久设置：只要库已经是 WAL 就不必再改；仍不是 WAL 时短暂退避重试，
    超时后原样抛出（不静默降级到 rollback journal，避免掩盖真实故障）。
    """
    deadline = time.monotonic() + min(max(float(timeout), 1.0), 10.0)
    delay = 0.02
    while True:
        try:
            row = con.execute("PRAGMA journal_mode = WAL").fetchone()
            mode = str(row[0]).lower() if row is not None else ""
            if mode == "wal":
                return
            raise sqlite3.OperationalError(f"journal_mode={mode or 'unknown'}")
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


def normalize_book(book: object) -> str:
    """book id 归一：非空、无空白、长度 ≤ 64。"""
    if book is None:
        raise ValidationError("book 不能为空", detail={"field": "book"})
    if not isinstance(book, str):
        raise ValidationError("book 必须是字符串", detail={"field": "book"})
    text = book.strip()
    if not text:
        raise ValidationError("book 不能为空", detail={"field": "book"})
    if len(text) > 64:
        raise ValidationError("book 过长（>64 字符）", detail={"field": "book"})
    if any(ch.isspace() for ch in text) or "/" in text or "\\" in text:
        raise ValidationError("book 不能包含空白或路径分隔符", detail={"field": "book"})
    return text


def check_book_state(state: object) -> str:
    text = str(state or "").strip()
    if text not in BOOK_STATES:
        raise ValidationError(
            f"book 状态必须是 {', '.join(BOOK_STATES)} 之一",
            detail={"field": "state", "state": text},
        )
    return text


#: Q4：谁在动作。``system`` 永远不能批准实盘意向（见 ``live.py``）。
ACTOR_KINDS = ("human", "system")


def check_actor_kind(value: object) -> str:
    """``actor_kind`` 归一（只接受 ``human`` / ``system``）。"""
    text = str(value or "").strip().lower()
    if text not in ACTOR_KINDS:
        raise ValidationError(
            f"actor_kind 必须是 {', '.join(ACTOR_KINDS)} 之一",
            detail={"field": "actor_kind", "actor_kind": str(value)},
        )
    return text


def limits_to_json(limits: Mapping[str, Any]) -> str:
    """限额 → JSON（Decimal 用定点字符串，不用 float）。"""
    from .money import ratio

    payload: dict[str, str] = {}
    for key, value in dict(limits).items():
        if key not in LIMIT_KEYS:
            raise ValidationError(
                f"未知限额键: {key}（允许: {', '.join(LIMIT_KEYS)}）",
                detail={"field": "limits", "key": key},
            )
        payload[key] = format(ratio(value, key), "f")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class CompanyDB:
    """公司数据库连接（一个实例一个连接；多线程用内部 RLock 串行化）。"""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        inbox_dir: str | os.PathLike[str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        raw = path if path is not None else (os.environ.get(DB_ENV) or DEFAULT_DB_PATH)
        self._raw_target = str(raw)
        self._memory = self._raw_target.strip() == ":memory:"
        if self._memory:
            self.path: Path | None = None
        else:
            self.path = Path(self._raw_target).expanduser().absolute()
            self.path.parent.mkdir(parents=True, exist_ok=True)

        if inbox_dir is not None:
            resolved_inbox = Path(inbox_dir).expanduser().absolute()
        else:
            configured = os.environ.get(INBOX_ENV)
            if configured:
                resolved_inbox = Path(configured).expanduser().absolute()
            elif self.path is not None:
                resolved_inbox = self.path.parent / "company_inbox"
            else:
                resolved_inbox = DEFAULT_DB_PATH.parent / "company_inbox"
        self._inbox_dir = resolved_inbox

        self._lock = threading.RLock()
        self._txn_depth = 0
        self._closed = False
        self.con = sqlite3.connect(
            self._raw_target,
            timeout=float(timeout),
            check_same_thread=False,
            isolation_level=None,
        )
        self.con.row_factory = sqlite3.Row
        try:
            self.con.execute(f"PRAGMA busy_timeout = {int(float(timeout) * 1000)}")
            if not self._memory:
                _enable_wal(self.con, float(timeout))
            self.con.execute("PRAGMA synchronous = NORMAL")
            self.con.execute("PRAGMA foreign_keys = ON")
            self._ensure_schema()
        except BaseException:
            self.con.close()
            raise

    # ── 生命周期 ──
    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"CompanyDB({self._raw_target!r}, inbox_dir={str(self._inbox_dir)!r})"

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._txn_depth == 0:
                    self.con.commit()
            except sqlite3.Error:  # pragma: no cover - 关闭时的兜底
                pass
            finally:
                self.con.close()

    def __enter__(self) -> "CompanyDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise CompanyError("数据库已关闭", detail={"path": self._raw_target})

    def _ensure_schema(self) -> None:
        migrated_from: str | None = None
        with self._lock:
            self.con.executescript(DDL)
            row = self.con.execute(
                "SELECT v FROM meta WHERE k = 'schema_version'"
            ).fetchone()
            if row is None:
                self.con.execute(
                    "INSERT INTO meta(k, v) VALUES('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
            else:
                found = str(row[0])
                if found != SCHEMA_VERSION:
                    if found not in LEGACY_SCHEMA_VERSIONS:
                        raise SchemaVersionError(
                            f"company.db schema 版本不匹配：{found} != {SCHEMA_VERSION}",
                            detail={
                                "found": found,
                                "expected": SCHEMA_VERSION,
                                "upgradable_from": list(LEGACY_SCHEMA_VERSIONS),
                            },
                        )
                    # 迁移：上面的幂等 DDL 已经把新表/触发器建好，这里只落版本号。
                    self.con.execute(
                        "UPDATE meta SET v = ? WHERE k = 'schema_version'",
                        (SCHEMA_VERSION,),
                    )
                    migrated_from = found
        if migrated_from is not None:
            from .audit import AuditLog

            AuditLog(self).append(
                "system",
                "schema_migrated",
                "meta",
                "schema_version",
                {
                    "from": migrated_from,
                    "to": SCHEMA_VERSION,
                    "tables": list(MIGRATION_TABLES.get(migrated_from, ())),
                },
            )

    # ── 事务与查询 ──
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务（BEGIN IMMEDIATE）；支持嵌套（内层加入外层事务）。"""
        with self._lock:
            self._ensure_open()
            if self._txn_depth:
                self._txn_depth += 1
                try:
                    yield self.con
                finally:
                    self._txn_depth -= 1
                return
            self.con.execute("BEGIN IMMEDIATE")
            self._txn_depth = 1
            try:
                yield self.con
            except BaseException:
                self.con.rollback()
                raise
            else:
                self.con.commit()
            finally:
                self._txn_depth = 0

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            self._ensure_open()
            return self.con.execute(sql, tuple(params))

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            self._ensure_open()
            return list(self.con.execute(sql, tuple(params)).fetchall())

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            self._ensure_open()
            return self.con.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = self.query_one(sql, params)
        if row is None:
            return default
        return row[0]

    # ── 计数器 ──
    def next_counter(self, name: str = "inbox_seq") -> int:
        """事务内自增并返回新值（跨进程安全）。"""
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("计数器名不能为空", detail={"field": "name"})
        with self._lock:
            self._ensure_open()
            self.con.execute(
                "INSERT OR IGNORE INTO counters(name, value) VALUES(?, 0)", (name,)
            )
            row = self.con.execute(
                "UPDATE counters SET value = value + 1 WHERE name = ? RETURNING value",
                (name,),
            ).fetchone()
            if row is None:  # pragma: no cover - INSERT OR IGNORE 之后不应发生
                raise CompanyError(f"计数器 {name} 自增失败")
            return int(row[0])

    def get_counter(self, name: str = "inbox_seq", default: int = 0) -> int:
        value = self.scalar("SELECT value FROM counters WHERE name = ?", (name,))
        return int(default if value is None else value)

    def set_counter(self, name: str, value: int) -> None:
        with self.transaction():
            self.execute(
                "INSERT INTO counters(name, value) VALUES(?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (name, int(value)),
            )

    # ── book registry ──
    def register_book(
        self,
        book: object,
        *,
        state: object = _UNSET,
        name: object = _UNSET,
        capital: object = _UNSET,
        strategy_ids: object = _UNSET,
        limits: object = _UNSET,
        actor: str = "system",
    ) -> dict[str, Any]:
        """注册/更新 book；写 ``book_registered`` / ``book_updated`` 审计。"""
        book_id = normalize_book(book)
        state_value = None if state is _UNSET else check_book_state(state)
        name_value = None if name is _UNSET else str(name or "")
        capital_fen = None if capital is _UNSET else to_fen(capital, "capital")
        if capital_fen is not None and capital_fen < 0:
            raise ValidationError("capital 不能为负", detail={"field": "capital"})
        strategy_value: list[str] | None = None
        if strategy_ids is not _UNSET:
            raw_ids = strategy_ids or ()
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            strategy_value = [str(item) for item in raw_ids]
        limits_value: Mapping[str, Any] | None = None
        if limits is not _UNSET:
            if not isinstance(limits, Mapping):
                raise ValidationError("limits 必须是 dict", detail={"field": "limits"})
            limits_value = dict(limits)

        from .audit import AuditLog  # 延迟导入，避免循环依赖

        now = util.now_iso()
        with self.transaction():
            existing = self.query_one("SELECT * FROM book WHERE book = ?", (book_id,))
            if existing is None:
                self.execute(
                    "INSERT INTO book(book, name, state, capital_fen, strategy_ids, "
                    "limits_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        book_id,
                        name_value or "",
                        state_value or "paper",
                        int(capital_fen or 0),
                        json.dumps(strategy_value or [], ensure_ascii=False),
                        limits_to_json(limits_value or {}),
                        now,
                        now,
                    ),
                )
                AuditLog(self).append(
                    actor,
                    "book_registered",
                    "book",
                    book_id,
                    {
                        "book": book_id,
                        "state": state_value or "paper",
                        "capital_fen": int(capital_fen or 0),
                        "name": name_value or "",
                    },
                )
                return self.require_book(book_id)

            changes: dict[str, Any] = {}
            if state_value is not None and state_value != existing["state"]:
                changes["state"] = state_value
            if name_value is not None and name_value != existing["name"]:
                changes["name"] = name_value
            if capital_fen is not None and int(capital_fen) != int(existing["capital_fen"]):
                changes["capital_fen"] = int(capital_fen)
            if strategy_value is not None:
                current_ids = _json_list(existing["strategy_ids"])
                if strategy_value != current_ids:
                    changes["strategy_ids"] = json.dumps(strategy_value, ensure_ascii=False)
            if limits_value is not None:
                new_limits = limits_to_json(limits_value)
                if new_limits != existing["limits_json"]:
                    changes["limits_json"] = new_limits
            if changes:
                assignments = ", ".join(f"{key} = ?" for key in changes)
                self.execute(
                    f"UPDATE book SET {assignments}, updated_at = ? WHERE book = ?",
                    (*changes.values(), now, book_id),
                )
                AuditLog(self).append(
                    actor,
                    "book_updated",
                    "book",
                    book_id,
                    {"book": book_id, "changed": sorted(changes)},
                )
        return self.require_book(book_id)

    def get_book(self, book: object) -> dict[str, Any] | None:
        book_id = normalize_book(book)
        row = self.query_one("SELECT * FROM book WHERE book = ?", (book_id,))
        if row is None:
            return None
        return _row_to_book(row)

    def require_book(self, book: object) -> dict[str, Any]:
        info = self.get_book(book)
        if info is None:
            raise UnknownBookError(f"book 未注册: {book}", detail={"book": str(book)})
        return info

    def set_book_state(
        self, book: object, state: object, *, actor: str = "system"
    ) -> dict[str, Any]:
        book_id = normalize_book(book)
        target = check_book_state(state)
        from .audit import AuditLog

        with self.transaction():
            current = self.require_book(book_id)
            if current["state"] != target:
                self.execute(
                    "UPDATE book SET state = ?, updated_at = ? WHERE book = ?",
                    (target, util.now_iso(), book_id),
                )
                AuditLog(self).append(
                    actor,
                    "book_state_changed",
                    "book",
                    book_id,
                    {"book": book_id, "from": current["state"], "to": target},
                )
        return self.require_book(book_id)

    def list_books(self) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM book ORDER BY book")
        return [_row_to_book(row) for row in rows]

    def schema_version(self) -> str | None:
        value = self.scalar("SELECT v FROM meta WHERE k = 'schema_version'")
        return None if value is None else str(value)


def _row_to_book(row: sqlite3.Row) -> dict[str, Any]:
    limits_raw = json.loads(row["limits_json"] or "{}")
    limits = {str(key): to_decimal(value, key) for key, value in limits_raw.items()}
    return {
        "book": row["book"],
        "name": row["name"],
        "state": row["state"],
        "capital_fen": int(row["capital_fen"]),
        "capital": fen_to_money(int(row["capital_fen"])),
        "strategy_ids": _json_list(row["strategy_ids"]),
        "limits": limits,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _json_list(text: str | None) -> list[str]:
    try:
        value = json.loads(text or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


__all__ = [
    "ACTOR_KINDS",
    "BOOK_STATES",
    "DEFAULT_DB_PATH",
    "DDL",
    "DDL_BASE",
    "DDL_V2",
    "DDL_V3",
    "DDL_V4",
    "DDL_V5",
    "LEGACY_SCHEMA_VERSIONS",
    "LIMIT_KEYS",
    "MIGRATION_TABLES",
    "PAPER_BOOK_STATES",
    "SCHEMA_VERSION",
    "CompanyDB",
    "check_actor_kind",
    "check_book_state",
    "limits_to_json",
    "normalize_book",
]
