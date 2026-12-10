# -*- coding: utf-8 -*-
"""company blueprint — 量化虚拟公司"公司层"的 HTTP API（Q3 审计视图的数据面）。

只做 HTTP 适配：参数校验 / 错误码映射 / 序列化。业务规则（簿状态、幂等键、
费用口径、风控分级、证据"先撤后改"、审计哈希链）全部在 :mod:`backend.company`，
本模块不复写、不做二次计算。

设计约束：

- **不在请求里建库**：公司库由初始化命令/服务启动时创建一次。这里只打开
  "已存在且非空" 的 DB；缺失/空文件/损坏/schema 版本不符 → 503
  ``company_unavailable``（不抛 500 栈，也不偷偷建一个空库）。
- 默认 ``data/company.db``，环境变量 ``SC_COMPANY_DB`` 覆盖；连接按目标路径
  缓存（一个进程一个连接，CompanyDB 内部 RLock 串行化）。
- 无鉴权（本地桌面应用，与既有 ``/api/*`` 一致）；写端点把 company 层写入的
  审计 id 一并返回，供驾驶舱跳转复核。
- 读端点只用 company 层的读取接口，或用**常数条**聚合查询；overview 不做
  逐簿 N+1。
- ``limit`` 统一走 :func:`backend.api.envelope.int_arg`：数字越界按区间截断、
  非数字回落默认值（与 agent_runtime.logs 一致，不因脏 query 抛 500）。

Q4 端点（live 订单意向 / 投委会 / 影子实盘）::

    GET  /api/company/live/intents?status=&book=&limit=   意向列表 + 状态计数
    GET  /api/company/live/intents/<id>                  意向 + 审计摘要
    POST /api/company/live/intents                       提交意向（**只**创建 pending）
    POST /api/company/live/intents/<id>/approve          人类批准（human + confirmed）
    POST /api/company/live/intents/<id>/reject           人类驳回（同上）
    POST /api/company/live/intents/<id>/record-execution 记录“人已在券商侧执行”
    GET  /api/company/live/kpi                           KPI（unauthorized 恒为 0）
    GET  /api/company/committee/decisions?status=&book=&limit=  决策列表（含 tally）
    GET  /api/company/committee/decisions/<id>           决策 + 票 + 摘要
    POST /api/company/committee/decisions                开票
    POST /api/company/committee/decisions/<id>/votes     投票（一票定终身）
    POST /api/company/committee/decisions/<id>/finalize  收口（chair 规则必须 human）
    GET  /api/company/shadow/runs?book=&status=&limit=   影子运行列表
    GET  /api/company/shadow/nav?book=&dates=            NAV 序列（dates 逗号分隔）
    POST /api/company/shadow/run                         跑区间（真实行情只读）

Q4 错误码（HTTP 状态 → ``error.code``）：

    400 company_book_not_live / company_book_not_shadow / company_missing_price
        company_live_intent_not_pending / company_live_intent_not_approved
        company_human_required / company_confirmation_required
        company_committee_not_approved / company_committee_not_open
        company_duplicate_vote / company_not_committee_member
    404 company_live_intent_not_found / company_committee_not_found /
        company_book_not_found
    409 company_live_intent_already_executed
    503 company_price_unavailable / company_unavailable

P6-1 端点（人工决策闭环：驾驶舱的回答写回 DSH ``human-chat`` Source）::

    POST /api/company/replies/human   回答一条 attention 回复（**桌面通道**）
    GET  /api/company/replies/human   已写回的回答列表（只读，不需要通道）

P6-1 错误码：

    400 company_human_channel_required（缺 X-Company-Channel: desktop）
        company_invalid_argument（unknown_reply / not_attention / text_empty /
        text_too_long / text_type / missing_conversation / 缺 reply_to）
    409 company_already_answered（幂等：已有回答；``error.details.item`` 是已有行）
    503 company_human_reply_write_failed（写盘失败，可重试）

安全不变量（判据全部在 company 层，本模块只透传/序列化）：

- 提交端点**只**创建 ``pending``：body 里的 ``status`` / ``decided_*`` 一律忽略，
  不能通过任何字段把意向直接写成 approved；
- 批准/驳回必须 ``actor_kind == 'human'`` 且 ``confirmed is True``（否则
  ``company_human_required`` / ``company_confirmation_required``）；system/agent
  无法通过任何端点批准 live 意向；
- 没有任何端点能把意向变成订单；``record-execution`` 只记录“人类已在券商侧
  执行”这一事实，且只有 ``approved`` 可记录；
- ``/live/kpi`` 的 ``unauthorized_executions`` 直接来自 company 层 DB 不变量
  查询（``LiveIntentBook.unauthorized_executions``），正常恒为 0。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from functools import wraps
from pathlib import Path

from flask import Blueprint, request

from ..envelope import err, int_arg, ok

logger = logging.getLogger(__name__)

bp = Blueprint("company", __name__, url_prefix="/api/company")

#: 公司库路径覆盖（与 backend.company.db.DB_ENV 同名；这里用字面量避免导入时 IO）。
DB_ENV = "SC_COMPANY_DB"

EVIDENCE_LIMIT = (20, 1, 200)   # (默认, 最小, 最大)
AUDIT_LIMIT = (50, 1, 500)
RISK_EVENT_LIMIT = (20, 1, 200)
LIVE_INTENT_LIMIT = (50, 1, 200)
COMMITTEE_LIMIT = (50, 1, 200)
SHADOW_RUN_LIMIT = (30, 1, 200)
#: 公司类通知（notify kind=company）的列表上限。
ALERT_LIMIT = (50, 1, 200)
#: 一次「已读」最多接收的 ids 数量（通知中心 ``MAX_KEEP=500``，再多也没有对应记录）。
ALERT_READ_MAX_IDS = 500
#: 意向/决策详情里回看的审计条数（固定值，不开放 query）。
AUDIT_SUMMARY_LIMIT = 20

_LOCK = threading.RLock()
_CACHED = None            # type: ignore[var-annotated]  # CompanyDB | None
_CACHED_TARGET: str | None = None


class CompanyUnavailable(RuntimeError):
    """公司 DB 不可用/未初始化（蓝图内部错误，统一映射 503）。"""


# ── 连接管理 ──
def _pkg():
    """延迟导入 backend.company（create_app 时不做 IO、不拖慢启动）。"""
    import backend.company as package

    return package


def db_target() -> str:
    """当前目标 DB：``SC_COMPANY_DB`` 优先，否则 ``<repo>/data/company.db``。"""
    raw = (os.environ.get(DB_ENV) or "").strip()
    if raw:
        return raw
    return str(_pkg().DEFAULT_DB_PATH)


def _db():
    """打开/复用公司 DB 连接；DB 未初始化 → CompanyUnavailable（不建库）。"""
    global _CACHED, _CACHED_TARGET
    target = db_target()
    with _LOCK:
        cached = _CACHED
        if cached is not None and _CACHED_TARGET == target:
            return cached
        connection = _connect(target)
        if cached is not None:
            try:
                cached.close()
            except Exception:  # noqa: BLE001 - 关旧连接失败不影响新连接
                logger.warning("关闭旧的 company DB 连接失败", exc_info=True)
        _CACHED, _CACHED_TARGET = connection, target
        return connection


def _connect(target: str):
    """打开 CompanyDB；只接受已初始化的库。"""
    path = None if target == ":memory:" else Path(target).expanduser()
    if path is not None:
        try:
            missing = not path.exists()
            empty = (not missing) and path.is_file() and path.stat().st_size == 0
        except OSError as exc:  # 权限/路径异常：按不可用处理，不落到 500
            raise CompanyUnavailable(f"公司数据库不可访问: {path}（{exc}）") from exc
        if missing or empty:
            raise CompanyUnavailable(
                f"公司数据库未初始化: {path}；请先运行 company 初始化命令后再访问"
            )
    company = _pkg()
    try:
        return company.CompanyDB(target)
    except company.SchemaVersionError:
        raise
    except (company.CompanyError, sqlite3.Error, OSError) as exc:
        raise CompanyUnavailable(f"公司数据库不可用: {exc}") from exc


def _reset_db_for_tests() -> None:
    """释放缓存的连接（测试用：切换临时 DB 前调用）。"""
    global _CACHED, _CACHED_TARGET
    with _LOCK:
        cached = _CACHED
        _CACHED, _CACHED_TARGET = None, None
    if cached is not None:
        cached.close()


# ── HTTP 适配小工具 ──
def _body() -> dict:
    """读取 JSON body；非 object 直接 400（走 company 的 ValidationError 映射）。"""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise _pkg().ValidationError("请求体必须是 JSON object", detail={"field": "body"})
    return payload


def _book_param(*, required: bool = True) -> str | None:
    """取 ``?book=``；required 时缺失/空白 → 400。"""
    raw = request.args.get("book")
    text = "" if raw is None else str(raw).strip()
    if not text:
        if required:
            raise _pkg().ValidationError("缺少 book 参数", detail={"field": "book"})
        return None
    return text


#: 人类决定（批准/驳回/登记执行）只能来自桌面客户端通道：MCP/agent 调用不带这个头。
#: 说明：本地桌面应用无鉴权，这不是密码学认证；真正的身份边界是 OS 账户隔离（Q5 文档）。
HUMAN_CHANNEL_HEADER = "X-Company-Channel"
HUMAN_CHANNEL = "desktop"


def _human_channel_problem():
    """缺少桌面通道头时返回 400 响应，否则 None。"""
    channel = (request.headers.get(HUMAN_CHANNEL_HEADER) or "").strip().lower()
    if channel != HUMAN_CHANNEL:
        return err(
            400,
            "company_human_channel_required",
            f"批准/驳回/登记执行只能从桌面客户端通道发起（缺少 {HUMAN_CHANNEL_HEADER}: {HUMAN_CHANNEL}）",
        )
    return None


def _audit_id(conn, action: str, object_id: str) -> int | None:
    """定位 company 层刚写入的审计 id。

    company 层的写接口返回领域对象、不返回 audit id（见交付说明"需决策处"），
    这里用一条只读聚合查出该 (action, object_id) 的最新审计号；不做业务判断。
    """
    value = conn.scalar(
        "SELECT MAX(audit_id) FROM audit WHERE action = ? AND object_id = ?",
        (action, object_id),
    )
    return None if value is None else int(value)


def _error_for(exc) -> tuple[int, str]:
    """CompanyError → (HTTP 状态, API 错误码)。"""
    company = _pkg()
    table = (
        (company.SchemaVersionError, 503, "company_unavailable"),
        (company.PriceSourceError, 503, "company_price_unavailable"),
        (company.UnknownBookError, 404, "company_book_not_found"),
        (company.BookNotPaperError, 400, "company_book_not_paper"),
        (company.BookNotLiveError, 400, "company_book_not_live"),
        (company.BookNotShadowError, 400, "company_book_not_shadow"),
        (company.AccountNotFoundError, 404, "company_account_not_found"),
        (company.UnknownEvidenceError, 404, "company_evidence_not_found"),
        (company.EvidenceIncompleteError, 400, "company_evidence_incomplete"),
        (company.EvidenceConflictError, 409, "company_evidence_conflict"),
        (company.UnknownIntentError, 404, "company_intent_not_found"),
        (company.IntentNotPendingError, 400, "company_intent_not_pending"),
        (company.InsufficientCashError, 400, "company_insufficient_cash"),
        (company.InsufficientPositionError, 400, "company_insufficient_position"),
        (company.RiskLimitError, 400, "company_invalid_risk_limits"),
        # ── Q4：live 意向（人审状态机）──
        (company.UnknownLiveIntentError, 404, "company_live_intent_not_found"),
        (company.LiveIntentNotPendingError, 400, "company_live_intent_not_pending"),
        (company.LiveIntentNotApprovedError, 400, "company_live_intent_not_approved"),
        (company.LiveIntentAlreadyExecutedError, 409, "company_live_intent_already_executed"),
        (company.HumanRequiredError, 400, "company_human_required"),
        (company.ConfirmationRequiredError, 400, "company_confirmation_required"),
        (company.CommitteeNotApprovedError, 400, "company_committee_not_approved"),
        # ── Q4：投委会 ──
        (company.UnknownCommitteeError, 404, "company_committee_not_found"),
        (company.CommitteeClosedError, 400, "company_committee_not_open"),
        (company.DuplicateVoteError, 400, "company_duplicate_vote"),
        (company.NotCommitteeMemberError, 400, "company_not_committee_member"),
        # ── Q4：影子实盘 ──
        (company.MissingPriceError, 400, "company_missing_price"),
        # ── P6-1：人工决策闭环（重复回答 409，带已有行）──
        (company.AlreadyAnsweredError, 409, "company_already_answered"),
        (company.ValidationError, 400, "company_invalid_argument"),
        (company.CompanyError, 400, "company_error"),
    )
    for cls, status, code in table:
        if isinstance(exc, cls):
            return status, code
    return 400, "company_error"


def _guard(view):
    """异常 → JSON 错误信封（DB 故障一律 503，不冒出 500 栈）。"""

    @wraps(view)
    def wrapper(*args, **kwargs):
        import backend.company as company

        try:
            return view(*args, **kwargs)
        except CompanyUnavailable as exc:
            return err(503, "company_unavailable", str(exc), retriable=True)
        except (sqlite3.Error, OSError) as exc:
            return err(503, "company_unavailable", f"公司数据库不可用: {exc}", retriable=True)
        except company.CompanyError as exc:
            status, code = _error_for(exc)
            details = getattr(exc, "detail", None) or None
            # schema 版本不符要重建/迁移，重试无用
            retriable = status >= 500 and not isinstance(exc, company.SchemaVersionError)
            return err(status, code, exc.message, retriable=retriable, details=details)

    return wrapper


# ── 1. 总览 ──
@bp.route("/overview")
@_guard
def company_overview():
    """公司总览：簿列表 + 证据计数 + 审计条数。

    固定 5 条查询（book/account/position/evidence/audit），与簿数量无关；
    DB 为空时 books 是空数组，而不是 500。
    """
    conn = _db()
    company = _pkg()
    books = conn.list_books()
    cash_fen = {
        row["book"]: int(row["cash_fen"])
        for row in conn.query("SELECT book, cash_fen FROM account")
    }
    market_fen = {
        row["book"]: int(row["market_fen"] or 0)
        for row in conn.query(
            "SELECT book, COALESCE(SUM(qty * last_price_fen), 0) AS market_fen "
            "FROM position WHERE qty > 0 GROUP BY book"
        )
    }
    by_state = {state: 0 for state in company.EVIDENCE_STATES}
    for row in conn.query("SELECT state, COUNT(*) AS n FROM evidence GROUP BY state"):
        by_state[str(row["state"])] = int(row["n"])

    items = []
    for info in books:
        book_id = info["book"]
        cash = cash_fen.get(book_id)
        nav = None if cash is None else cash + market_fen.get(book_id, 0)
        items.append(
            {
                "id": book_id,
                "name": info["name"],
                "state": info["state"],
                "capital": float(info["capital"]),
                # 库里配置的限额（空 dict 表示未单独配置，生效默认值见 /api/company/risk）
                "limits": {key: float(value) for key, value in info["limits"].items()},
                # 未开纸面账户的簿没有现金/净值，用 null 表示"未开户"而不是 0
                "nav": None if nav is None else float(company.fen_to_money(nav)),
                "cash": None if cash is None else float(company.fen_to_money(cash)),
            }
        )
    return ok(
        {
            "books": items,
            "evidence": {"total": sum(by_state.values()), "by_state": by_state},
            "audit_count": int(conn.scalar("SELECT COUNT(*) FROM audit", (), 0)),
        }
    )


# ── 2. 账户快照 ──
@bp.route("/account")
@_guard
def company_account():
    """某簿的纸面账户快照（cash/nav/positions/updated_at）。"""
    conn = _db()
    company = _pkg()
    book = _book_param()
    conn.require_book(book)  # 未注册 → 404 company_book_not_found
    snapshot = company.PaperAccount(conn, emit_events=False).snapshot(book)
    return ok(snapshot.to_dict())


# ── 3. 风控 ──
@bp.route("/risk")
@_guard
def company_risk():
    """限额 + 风控事件；不带 book 时返回所有簿的限额摘要。"""
    conn = _db()
    company = _pkg()
    book = _book_param(required=False)
    limit = int_arg(request.args.get("limit"), *RISK_EVENT_LIMIT)
    engine = company.RiskEngine(conn)
    if book is not None:
        conn.require_book(book)
        return ok(
            {
                "scope": "book",
                "book": book,
                "limits": {key: float(value) for key, value in engine.limits_of(book).items()},
                "events": [event.to_dict() for event in engine.recent_events(book, limit=limit)],
            }
        )
    books = conn.list_books()
    return ok(
        {
            "scope": "all",
            "book": None,
            "limits": {
                info["book"]: {
                    key: float(value) for key, value in engine.limits_of(info["book"]).items()
                }
                for info in books
            },
            "events": [event.to_dict() for event in engine.recent_events(limit=limit)],
        }
    )


# ── 4/5/6. 证据库 ──
@bp.route("/evidence")
@_guard
def company_evidence_list():
    """证据列表（可按 state 过滤，limit 1..200 默认 20）。"""
    conn = _db()
    company = _pkg()
    limit = int_arg(request.args.get("limit"), *EVIDENCE_LIMIT)
    state = request.args.get("state") or None
    entries = company.EvidenceStore(conn).list(state=state, limit=limit)
    return ok(
        {
            "items": [entry.to_dict() for entry in entries],
            "count": len(entries),
            "limit": limit,
            "state": state,
        }
    )


@bp.route("/evidence", methods=["POST"])
@_guard
def company_evidence_record():
    """登记结论（body 同 EvidenceStore.record）；缺必填字段 → 400。"""
    conn = _db()
    company = _pkg()
    payload = _body()
    store = company.EvidenceStore(conn)
    hypothesis = str(payload.get("hypothesis") or "").strip()
    previous = store.get(hypothesis) if hypothesis else None
    entry = store.record(payload)
    duplicate = previous is not None and previous.evidence_id == entry.evidence_id
    return ok(
        {
            "evidence": entry.to_dict(),
            "duplicate": duplicate,
            "audit_id": None if duplicate else _audit_id(conn, "evidence_recorded", entry.evidence_id),
        }
    )


@bp.route("/evidence/<hypothesis>/retract", methods=["POST"])
@_guard
def company_evidence_retract(hypothesis: str):
    """撤回证据（保留原行）；重复撤回幂等返回 200 + duplicate=true。"""
    conn = _db()
    company = _pkg()
    payload = _body()
    store = company.EvidenceStore(conn)
    previous = store.get(hypothesis)
    if previous is None:
        raise company.UnknownEvidenceError(
            f"证据不存在: {hypothesis}", detail={"hypothesis": hypothesis}
        )
    entry = store.retract(hypothesis, payload.get("reason"), payload.get("actor") or "api")
    duplicate = previous.state == "retracted"
    return ok(
        {
            "evidence": entry.to_dict(),
            "duplicate": duplicate,
            "audit_id": None if duplicate else _audit_id(conn, "evidence_retracted", entry.evidence_id),
        }
    )


# ── 7. 审计 ──
@bp.route("/audit")
@_guard
def company_audit_list():
    """审计列表（倒序，limit 1..500 默认 50）。"""
    conn = _db()
    company = _pkg()
    limit = int_arg(request.args.get("limit"), *AUDIT_LIMIT)
    entries = company.AuditLog(conn).list(limit=limit)
    return ok({"items": [entry.to_dict() for entry in entries], "count": len(entries), "limit": limit})


# ── 8/9. 纸面账户 ──
@bp.route("/paper/intent", methods=["POST"])
@_guard
def company_paper_intent():
    """纸面订单意向（不成交）；同 book+幂等键 → 返回既有 intent 且 duplicate=true。"""
    conn = _db()
    company = _pkg()
    payload = _body()
    book = company.normalize_book(payload.get("book"))
    key = str(payload.get("idempotency_key") or "").strip()
    paper = company.PaperAccount(conn)
    if key:
        row = conn.query_one(
            "SELECT intent_id FROM order_intent WHERE book = ? AND idempotency_key = ?",
            (book, key),
        )
        if row is not None:
            existing = paper.get_intent(row["intent_id"])
            if existing is not None:
                return ok(
                    {
                        "intent": existing.to_dict(),
                        "duplicate": True,
                        "audit_id": _audit_id(conn, "intent_submitted", existing.intent_id),
                    }
                )
    intent = paper.submit_intent(
        book,
        payload.get("code"),
        payload.get("side"),
        payload.get("qty"),
        payload.get("price"),
        key,
        payload.get("actor") or "api",
        note=payload.get("note") or "",
    )
    return ok(
        {
            "intent": intent.to_dict(),
            "duplicate": False,
            "audit_id": _audit_id(conn, "intent_submitted", intent.intent_id),
        }
    )


@bp.route("/paper/fill", methods=["POST"])
@_guard
def company_paper_fill():
    """执行纸面成交；同一 intent 重复成交 → 400 company_intent_not_pending。"""
    conn = _db()
    company = _pkg()
    payload = _body()
    intent_id = str(payload.get("intent_id") or "").strip()
    if not intent_id:
        raise company.ValidationError("缺少 intent_id", detail={"field": "intent_id"})
    paper = company.PaperAccount(conn)
    fill = paper.execute_intent(
        intent_id, payload.get("fill_price"), actor=payload.get("actor") or "api"
    )
    intent = paper.get_intent(intent_id)
    return ok(
        {
            "fill": fill.to_dict(),
            "intent": None if intent is None else intent.to_dict(),
            "audit_id": _audit_id(conn, "intent_filled", fill.fill_id),
        }
    )


# ── 10. 健康检查 ──
@bp.route("/health")
@_guard
def company_health():
    """DB 健康：{ok, db, schema_version}；DB 不可用 → 503。"""
    conn = _db()
    return ok({"ok": True, "db": db_target(), "schema_version": conn.schema_version()})


# ── 11. 首启初始化（人点按钮；普通请求路径仍不建库）──
@bp.route("/init", methods=["POST"])
@_guard
def company_init():
    """初始化公司库（Alpha 三资金簿 + 纸面账户，幂等）；只允许桌面通道。

    这是"人点了初始化按钮"的动作，因此允许建库；重复调用只补缺失项，
    不覆盖已有簿/账户。返回 bootstrap 摘要（created/existing/accounts/books）。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    payload = _body()
    from backend.company.bootstrap import ensure_company

    summary = ensure_company(os.environ.get(DB_ENV) or None,
                            actor=str(payload.get("actor") or "desktop"))
    _reset_db_for_tests()
    return ok(summary)


# ── 12. 经营调度器状态（只读；驾驶舱「设置/诊断」与排障用）──
@bp.route("/scheduler")
@_guard
def company_scheduler():
    """调度线程是否在跑 + 最近的 schedule_run 记录；DB 不可用 → 503。"""
    from backend.company.scheduler import scheduler_thread_alive

    conn = _db()
    rows = conn.query(
        "select run_key, phase, trade_date, status, attempt, started_at, detail "
        "from schedule_run order by trade_date desc, phase limit 20"
    )
    return ok({
        "thread_alive": bool(scheduler_thread_alive()),
        "recent_runs": [
            {key: row[key] for key in row.keys()} for row in rows
        ],
    })


# ── 13. 公司类告警（只读；通知中心 kind=company）──
@bp.route("/alerts")
def company_alerts():
    """公司类通知列表（新→旧）+ 过滤后的公司未读数；通知不可用 → 503。

    - 先 ``notify.list_items(limit=300)`` 再按 ``kind == "company"`` 过滤，
      不把 job/daily 等其它通知暴露给公司驾驶舱；
    - ``limit`` 1..200 默认 50，只截断返回列表，不影响未读计数；
    - ``unread`` 是**过滤后**的公司类未读条数（不暴露全站未读数）；
    - 通知存储（notifications.json）读写异常 → 503 ``company_alerts_unavailable``，
      不落 500；本端点不碰公司库。
    """
    limit = int_arg(request.args.get("limit"), *ALERT_LIMIT)
    unread_only = str(request.args.get("unread_only") or "") in ("1", "true", "yes")
    try:
        from backend import notify

        fetched = notify.list_items(limit=300, unread_only=unread_only)
        items = [
            item
            for item in fetched
            if isinstance(item, dict) and item.get("kind") == "company"
        ]
    except Exception as exc:  # noqa: BLE001 - 通知存储故障不该 500
        return err(
            503,
            "company_alerts_unavailable",
            f"通知存储不可用: {exc}",
            retriable=True,
        )
    unread = sum(1 for item in items if not item.get("read"))
    return ok({"items": items[:limit], "unread": unread})


# ══════════════════════════════════════════════════════════════════════════
# P4：公司告警「已读 / 静默」
#
# 两个写端点都必须走桌面通道（与 Q4 人审写同一条闸门）；GET 静默状态只读，
# 不需要通道。业务规则：
#
# - **已读只动 kind=company**：目标 ids 先从通知中心过滤出来再交给
#   ``notify.mark_read(ids)``；company 未读为 0 时**绝不**调用 ``mark_read()``
#   （notify 的语义是"ids 为空 = 全部已读"，直接传空数组会清空 job/daily 未读）。
# - **静默**落在 ``backend.company.alerts`` 自己的小文件里（不写 notify），
#   ``emit`` 之前短路；分钟数校验/上限/原子写在 alerts 模块，蓝图只做 HTTP 适配。
# ══════════════════════════════════════════════════════════════════════════


def _alert_notify():
    """延迟导入通知中心（不在 import 期建 data/，与 ``backend.company.alerts`` 同口径）。"""
    from backend import notify

    return notify


def _alert_id(raw: object) -> int | None:
    """通知 id 归一：正整数 / 数字字符串 → int；其余（含 bool / 小数）→ None。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            value = int(text)
            return value if value > 0 else None
    return None


def _company_unread_rows(notify) -> list[dict]:
    """通知中心里**未读**且 ``kind == "company"`` 的记录（最新在前，按保留上限取）。"""
    limit = int(getattr(notify, "MAX_KEEP", 500) or 500)
    fetched = notify.list_items(limit=max(limit, 1), unread_only=True)
    return [
        item
        for item in fetched
        if isinstance(item, dict) and item.get("kind") == "company"
    ]


@bp.route("/alerts/read", methods=["POST"])
def company_alerts_read():
    """把公司类通知标记为已读（**只动 kind=company**；桌面通道）。

    body: ``{ids?: number[], all?: bool}``

    - ``ids`` 缺省（或 ``null``）→ 全部 company 未读；``all: true`` 同义且优先；
    - ``ids`` 显式空数组 → **不动作**（空选择不等于"全部"，避免 UI 误传清空未读）；
    - 只接受正整数 id；其它（bool / 小数 / 非数字串）→ 400 ``company_invalid_argument``；
    - 目标 id 先按 kind 过滤，非 company 的 id 会被忽略（不会误标 job/daily）；
    - 通知存储读写异常 → 503 ``company_alerts_unavailable``（与 GET /alerts 同码）；
    - 返回 ``{marked, unread}``：本次实际变更条数 + 标记后的 company 未读数。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return err(
            400, "company_invalid_argument", "请求体必须是 JSON object", details={"field": "body"}
        )
    raw_ids = payload.get("ids")
    ids: list[int] | None = None
    if raw_ids is not None:
        if not isinstance(raw_ids, (list, tuple)):
            return err(
                400, "company_invalid_argument", "ids 必须是整数数组", details={"field": "ids"}
            )
        if len(raw_ids) > ALERT_READ_MAX_IDS:
            return err(
                400,
                "company_invalid_argument",
                f"ids 一次最多 {ALERT_READ_MAX_IDS} 个",
                details={"field": "ids", "max": ALERT_READ_MAX_IDS},
            )
        parsed: list[int] = []
        for raw in raw_ids:
            value = _alert_id(raw)
            if value is None:
                return err(
                    400,
                    "company_invalid_argument",
                    "ids 里只能是正整数",
                    details={"field": "ids", "value": repr(raw)},
                )
            parsed.append(value)
        ids = parsed
    # ids 缺省 → 全部 company 未读；显式空数组 → 不动作（见 docstring）
    mark_all = payload.get("all") is True or ids is None
    try:
        notify = _alert_notify()
        company_unread = _company_unread_rows(notify)
        unread_before = len(company_unread)
        candidates = [
            value
            for value in (_alert_id(item.get("id")) for item in company_unread)
            if value is not None
        ]
        if mark_all:
            targets = candidates
        elif ids:
            wanted = set(ids)
            targets = [value for value in candidates if value in wanted]
        else:
            targets = []
        # 关键：company 未读为 0 时**不能**调用 mark_read([])（那会把其它 kind 全标已读）
        marked = int(notify.mark_read(targets) or 0) if targets else 0
    except Exception as exc:  # noqa: BLE001 - 通知存储故障不该 500
        return err(
            503,
            "company_alerts_unavailable",
            f"通知存储不可用: {exc}",
            retriable=True,
        )
    return ok({"marked": marked, "unread": max(0, unread_before - marked)})


@bp.route("/alerts/silence", methods=["POST"])
def company_alerts_silence():
    """设置/取消公司告警静默（桌面通道）。

    body: ``{minutes: int, codes?: string[]}``

    - ``minutes`` 必填整数：``1..MAX_SILENCE_MINUTES(10080=7 天)``；
      ``0`` / 负数 = 取消静默；非法（缺省 / bool / 小数 / 非数字串 / 超上限）
      → 400 ``company_invalid_argument``；
    - ``codes`` 可选字符串数组；缺省 / ``[]`` = 全部告警码；
    - 写盘失败 → 503 ``company_alert_silence_unavailable``（不影响通知中心）；
    - 返回 ``{"ok": true, **silence_state()}``（``active/until/codes/remaining_seconds/at``）。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return err(
            400, "company_invalid_argument", "请求体必须是 JSON object", details={"field": "body"}
        )
    if "minutes" not in payload:
        return err(
            400,
            "company_invalid_argument",
            "缺少 minutes（0 或负数表示取消静默）",
            details={"field": "minutes"},
        )
    raw_codes = payload.get("codes")
    if raw_codes is not None:
        if isinstance(raw_codes, str) or not isinstance(raw_codes, (list, tuple)):
            return err(
                400, "company_invalid_argument", "codes 必须是字符串数组", details={"field": "codes"}
            )
        if any(not isinstance(item, str) for item in raw_codes):
            return err(
                400, "company_invalid_argument", "codes 里只能是字符串", details={"field": "codes"}
            )
    from backend.company import alerts as alerts_module

    try:
        state = alerts_module.silence(payload.get("minutes"), codes=raw_codes)
    except ValueError as exc:
        return err(
            400, "company_invalid_argument", str(exc), details={"field": "minutes"}
        )
    except OSError as exc:
        return err(
            503,
            "company_alert_silence_unavailable",
            f"告警静默状态写入失败: {exc}",
            retriable=True,
        )
    return ok(state)


@bp.route("/alerts/silence")
def company_alert_silence_state():
    """当前静默状态（只读，不需要桌面通道）。

    文件不存在 / 已过期 / 损坏 → ``active=false``（200，不 404）：
    "没有静默" 是正常状态。读失败才会 503。
    """
    from backend.company import alerts as alerts_module

    try:
        state = alerts_module.silence_state()
    except Exception as exc:  # noqa: BLE001 - 防御性：实现保证不抛，仍不落 500
        return err(
            503,
            "company_alert_silence_unavailable",
            f"告警静默状态不可读: {exc}",
            retriable=True,
        )
    return ok({"ok": True, **state})


# ══════════════════════════════════════════════════════════════════════════
# P2：首启宪章写入（DSH company/policy/executor + 7 个 inbox Source）与
#     公司回复 JSONL（worker → 驾驶舱）
#
# 这一段的业务逻辑在 :mod:`backend.company.first_run`；蓝图只做 HTTP 适配。
# ``/replies`` 是只读文件接口，不碰公司库、不需要桌面通道。
# ══════════════════════════════════════════════════════════════════════════

#: 回复文件路径覆盖（优先于 inbox 目录）。
REPLIES_ENV = "SC_COMPANY_REPLIES"
#: inbox 目录（与 backend.company.db.INBOX_ENV 同名；这里用字面量避免导入 IO）。
INBOX_ENV = "SC_COMPANY_INBOX"
REPLIES_LIMIT = (50, 1, 200)       # (默认, 最小, 最大)
REPLIES_TAIL_BYTES = 512 * 1024    # 只读文件末尾 512KB（与 inbox Source 口径类似）

#: 回复类型（replies.jsonl 每行的 ``kind``；由 fork/worker 侧写入）。
#: 本模块只做**枚举校验 + 透传**：不解释业务含义、不改变行内其它字段。
REPLY_KINDS = ("attention", "result", "acknowledgement", "answer")
#: 缺省/非法 kind 的归一值（旧行没有 kind 字段时前端也能稳定映射文案）。
REPLY_KIND_UNKNOWN = "unknown"
#: ``?kind=`` 允许的过滤值（含 unknown：查"旧行/非法值"用）。
REPLY_KIND_FILTERS = REPLY_KINDS + (REPLY_KIND_UNKNOWN,)


def normalize_reply_kind(value: object) -> str:
    """行内 ``kind`` → 枚举值；缺省 / 非字符串 / 非枚举值一律归 ``"unknown"``。

    只做**精确匹配**（大小写敏感、不做 trim）：契约就是那 4 个字面量，任何变体
    都说明生产者写错了，归 unknown 让它在 UI 里显形，而不是被悄悄"纠正"。
    """
    if isinstance(value, str) and value in REPLY_KINDS:
        return value
    return REPLY_KIND_UNKNOWN


def charter_status(config=None, *, fetch=None):
    """``backend.company.first_run.charter_status`` 的薄代理（便于 mock/测试）。"""
    from backend.company import first_run

    return first_run.charter_status(config, fetch=fetch)


def apply_charter(config=None, **kwargs):
    """``backend.company.first_run.apply_charter`` 的薄代理（便于 mock/测试）。"""
    from backend.company import first_run

    return first_run.apply_charter(config, **kwargs)


def last_apply():
    """最近一次首启 apply 结果（进程内状态；未跑过 → None）。"""
    from backend.company import first_run

    return first_run.last_apply()


def record_apply(result):
    from backend.company import first_run

    return first_run.record_apply(result)


def resolve_inbox_dir(value=None):
    from backend.company import first_run

    return first_run.resolve_inbox_dir(value)


def replies_path() -> Path:
    """回复文件：``SC_COMPANY_REPLIES`` → ``$SC_COMPANY_INBOX/replies.jsonl``
    → ``<repo>/data/company_inbox/replies.jsonl``。"""
    explicit = (os.environ.get(REPLIES_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser().absolute()
    inbox = (os.environ.get(INBOX_ENV) or "").strip()
    if inbox:
        return Path(inbox).expanduser().absolute() / "replies.jsonl"
    return Path(_pkg().DEFAULT_DB_PATH).parent / "company_inbox" / "replies.jsonl"


def _replies_tail_lines(path: Path) -> list[str]:
    """读取文件末尾至多 :data:`REPLIES_TAIL_BYTES`；丢掉开头可能被截断的半行。"""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - REPLIES_TAIL_BYTES)
        handle.seek(start)
        raw = handle.read()
    if start > 0:
        newline = raw.find(b"\n")
        raw = b"" if newline < 0 else raw[newline + 1:]
    return raw.decode("utf-8", "replace").splitlines()


def read_replies(path: Path, limit: int, kind: str | None = None) -> list[dict]:
    """读 replies.jsonl：坏行跳过、倒序（最新在前）、最多 ``limit`` 条。

    - 每行都补一个**规范化后的** ``kind``：缺省/非法值 → ``"unknown"``，合法值原样；
    - ``kind`` 非 None 时只保留该类型；过滤在截断之前做（``limit`` 是"过滤后"条数）；
    - 行内其它字段原样透传（本模块不重写生产者写入的内容）。
    """
    items: list[dict] = []
    for line in reversed(_replies_tail_lines(path)):
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        entry["kind"] = normalize_reply_kind(entry.get("kind"))
        if kind is not None and entry["kind"] != kind:
            continue
        items.append(entry)
        if len(items) >= limit:
            break
    return items


@bp.route("/first-run")
def company_first_run_status():
    """首启宪章状态：运行时可达/配置齐全 + 最近一次 apply（未跑过 last=null）。"""
    status = charter_status()
    return ok({
        "configured": bool(status.get("configured")),
        "runtime_ready": bool(status.get("runtime_ready")),
        "missing": list(status.get("missing") or []),
        "runtime_base": status.get("runtime_base"),
        "last": last_apply(),
    })


@bp.route("/first-run", methods=["POST"])
@_guard
def company_first_run_apply():
    """立即写入公司宪章（只允许桌面通道；幂等）。

    body ``{inbox_dir?}``：缺省 → ``SC_COMPANY_INBOX`` → ``<repo>/data/company_inbox``；
    显式空串表示本次不配置 7 个 source（结果里记 SKIP）。

    运行时不可达 → 502 ``company_first_run_unavailable``；其余失败 → 200 且
    ``data.applied=false``（逐 step 的 error 在 steps 里）。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise _pkg().ValidationError("请求体必须是 JSON object", detail={"field": "body"})
    raw_inbox = payload.get("inbox_dir")
    if raw_inbox is not None and not isinstance(raw_inbox, str):
        raise _pkg().ValidationError("inbox_dir 必须是字符串", detail={"field": "inbox_dir"})

    # 缺省（None）→ SC_COMPANY_INBOX / <repo>/data/company_inbox；
    # 显式空串保留为 ""，由 first_run 解释成“本次不配置 source”。
    inbox_dir = resolve_inbox_dir(None) if raw_inbox is None else raw_inbox
    result = apply_charter(inbox_dir=inbox_dir)
    record_apply(result)
    if result.get("reason") == "runtime_unreachable":
        return err(
            502,
            "company_first_run_unavailable",
            "agent 运行时不可达，无法写入公司宪章（可稍后重试或检查运行时是否启动）",
            retriable=True,
            details={
                "runtime_base": result.get("runtime_base"),
                "error": result.get("error"),
            },
        )
    return ok(result)


@bp.route("/replies")
def company_replies():
    """公司回复列表（worker → 驾驶舱；只读，不需要桌面通道）。

    - ``limit`` 1..200 默认 50；文件不存在/不可读 → 200 空列表（容错）；
    - 坏行跳过；倒序（最新在前）；路径无敏感信息；
    - **类型透传**：每行 ``kind`` ∈ ``REPLY_KINDS``；缺省/非法值 → ``"unknown"``
      （旧行没有 ``kind`` 也能被前端稳定映射），响应里原样带回；
    - **类型过滤**：``?kind=attention|result|acknowledgement|answer|unknown``，
      服务端过滤后再截 ``limit``；**精确匹配**（空串/缺省 = 不筛，大小写变体不纠偏）；
      非空且非枚举 → 400 ``company_invalid_argument``（与其它端点的非法 query
      口径一致：**不静默忽略**，避免"筛了却没筛"的假象）。
    """
    limit = int_arg(request.args.get("limit"), *REPLIES_LIMIT)
    raw_kind = request.args.get("kind")
    text_kind = "" if raw_kind is None else str(raw_kind)
    if text_kind and text_kind not in REPLY_KIND_FILTERS:
        return err(
            400,
            "company_invalid_argument",
            f"kind 必须是 {' / '.join(REPLY_KIND_FILTERS)} 之一",
            details={
                "field": "kind",
                "value": text_kind,
                "allowed": list(REPLY_KIND_FILTERS),
            },
        )
    kind = text_kind or None
    path = replies_path()
    try:
        items = read_replies(path, limit, kind)
    except OSError as exc:  # 含文件不存在；只读接口不把排障变成 500
        logger.debug("公司回复文件不可读 %s: %s", path, exc)
        items = []
    return ok({"items": items, "count": len(items), "path": str(path), "kind": kind})


# ══════════════════════════════════════════════════════════════════════════
# P6-1：人工决策闭环 —— 驾驶舱的回答写回 DSH `human-chat` Source
#
# 业务规则（尾窗查找、kind 闸门、幂等、文本校验、行格式、审计）全在
# :mod:`backend.company.human_replies`；本模块只做 HTTP 适配：
# 通道闸门 / body 解析 / 错误码映射 / 序列化。
#
# - POST 是**人类决定**（和批准 live 意向同级），必须桌面通道；
# - GET 只读文件，不需要通道，也不碰公司库（DB 未初始化也能看已写回的回答）；
# - 重复回答是 409 而不是 200 幂等：驾驶舱要能区分"这次写的"与"早就答过"，
#   已有那一行放在 ``error.details.item`` 里，前端可直接展示。
# ══════════════════════════════════════════════════════════════════════════

#: 已写回回答的列表上限 (默认, 最小, 最大)。
HUMAN_REPLY_LIMIT = (50, 1, 200)


def human_chat_path() -> Path:
    """``human-chat.jsonl``：``SC_COMPANY_HUMAN_CHAT`` → ``$SC_COMPANY_INBOX/human-chat.jsonl``
    → ``<repo>/data/company_inbox/human-chat.jsonl``（解析在 human_replies 一处）。"""
    from backend.company import human_replies

    return human_replies.resolve_human_chat_path()


@bp.route("/replies/human", methods=["POST"])
@_guard
def company_human_reply_create():
    """回答一条 ``kind=attention`` 的回复（**桌面通道**）：写一行 ``human-chat.jsonl``。

    body: ``{reply_to, text, sender?, sender_name?}``

    - ``reply_to`` 必须能在 ``replies.jsonl`` 尾窗（512KB）里找到 → 否则 400
      ``company_invalid_argument``（``details.reason = "unknown_reply"``）；
    - 只允许回答 ``kind=="attention"``（缺失 kind 的旧行也拒绝，
      ``details.reason = "not_attention"``）；
    - ``text`` strip 后 1..4000 字符（``text_empty`` / ``text_too_long``）；
    - **幂等**：同一 ``reply_to`` 已回答 → 409 ``company_already_answered``
      （``error.details.item`` 是已有那一行；不写第二行）；
    - 行里 ``seq`` 取全局 ``inbox_seq``、``id=human-<seq>-<ts_ms>``、``at`` 为 UTC、
      ``addressed=true``、``reply_to`` 指回原行、``thread``/``ticket_id`` 照抄原回复；
    - 写盘失败 → 503 ``company_human_reply_write_failed``（可重试）；
    - 返回 ``{item, already:false, seq, id, audit_id}``。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    from backend.company import human_replies

    payload = _body()
    conn = _db()
    sender = payload.get("sender")
    sender_name = payload.get("sender_name")
    try:
        result = human_replies.append_human_reply(
            conn,
            reply_to=payload.get("reply_to"),
            text=payload.get("text"),
            sender=human_replies.DEFAULT_SENDER if sender is None else sender,
            sender_name=(
                human_replies.DEFAULT_SENDER_NAME if sender_name is None else sender_name
            ),
            replies_path=replies_path(),
            human_chat_path=human_chat_path(),
        )
    except human_replies.InboxWriteError as exc:
        return err(
            503,
            "company_human_reply_write_failed",
            f"回答写入 human-chat.jsonl 失败: {exc.message}",
            retriable=True,
            details=exc.detail or None,
        )
    return ok(
        {
            "item": result["item"],
            "already": False,
            "seq": result["seq"],
            "id": result["id"],
            "audit_id": result["audit_id"],
        }
    )


@bp.route("/replies/human")
@_guard
def company_human_replies():
    """已写回的回答列表（只读，不需要桌面通道；不碰公司库）。

    - ``limit`` 1..200 默认 50；倒序（最新在前）；
    - 文件不存在 / 不可读 → 200 空列表（"还没人答过"不是错误）；
    - 只读末尾 512KB（更旧的行读不到，见 README §10.6）；坏行跳过、字段原样返回。
    """
    from backend.company import human_replies

    limit = int_arg(request.args.get("limit"), *HUMAN_REPLY_LIMIT)
    path = human_chat_path()
    items = human_replies.list_human_replies(limit=limit, path=path)
    return ok({"items": items, "count": len(items), "limit": limit, "path": str(path)})


# ══════════════════════════════════════════════════════════════════════════
# Q4：live 订单意向（人审状态机）/ 投委会 / 影子实盘
#
# 这一段的每个端点都只做三件事：读 body/query → 调 company 层接口 → `ok(...)`
# 序列化。命令式状态迁移、审批判据、法定人数、缺价口径全部在 company 层；
# 这里不复制、不预判、也不提供任何“绕过”的入口。
# ══════════════════════════════════════════════════════════════════════════


def _query_text(name: str) -> str | None:
    """取可选 query 参数；strip 后为空 → None（不把 ``""`` 当过滤值）。"""
    raw = request.args.get(name)
    text = "" if raw is None else str(raw).strip()
    return text or None


def _audit_summary(conn, object_type: str, object_id: str) -> dict:
    """某业务对象的审计摘要（2 条常数量查询；payload 只回摘要哈希）。

    审计契约不允许回读原文（只存 sha256/字节数），所以这里也只给摘要，
    备注/理由原文在各自的业务表里。
    """
    total = int(
        conn.scalar(
            "SELECT COUNT(*) FROM audit WHERE object_type = ? AND object_id = ?",
            (object_type, object_id),
            0,
        )
    )
    rows = conn.query(
        "SELECT audit_id, ts, actor, action, payload_sha256 FROM audit "
        "WHERE object_type = ? AND object_id = ? ORDER BY audit_id ASC LIMIT ?",
        (object_type, object_id, AUDIT_SUMMARY_LIMIT),
    )
    return {
        "count": total,
        "limit": AUDIT_SUMMARY_LIMIT,
        "items": [
            {
                "audit_id": int(row["audit_id"]),
                "ts": row["ts"],
                "actor": row["actor"],
                "action": row["action"],
                "payload_sha256": row["payload_sha256"],
            }
            for row in rows
        ],
    }


def _date_list(raw: object) -> list[str]:
    """POST body 的日期数组；容忍 ``"2026-11-02,2026-11-03"`` 逗号串。"""
    company = _pkg()
    if isinstance(raw, str):
        items: list[object] = [item.strip() for item in raw.split(",") if item.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    if not items:
        raise company.ValidationError(
            "dates 必须是非空日期数组（YYYY-MM-DD）", detail={"field": "dates"}
        )
    return [str(item) for item in items]


def _code_list(raw: object) -> tuple[object, ...]:
    """POST body 的观察池代码数组（``None`` → 空）。"""
    company = _pkg()
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise company.ValidationError("codes 必须是代码数组", detail={"field": "codes"})
    return tuple(raw)


# ── 11/12. live 意向：列表 / 详情 ──
@bp.route("/live/intents")
@_guard
def company_live_intents():
    """live 意向列表（status/book 过滤，最新在前）+ 各状态计数。

    ``counts`` 是全域计数（不受 status/book 过滤），供驾驶舱显示队列水位；
    ``book`` 只是过滤条件，未注册的簿返回空列表（不做 404）。
    """
    conn = _db()
    company = _pkg()
    limit = int_arg(request.args.get("limit"), *LIVE_INTENT_LIMIT)
    status = _query_text("status")
    book = _book_param(required=False)
    live = company.LiveIntentBook(conn)
    intents = live.list(status=status, book=book, limit=limit)
    return ok(
        {
            "items": [intent.to_dict() for intent in intents],
            "count": len(intents),
            "counts": live.counts(),
            "limit": limit,
            "status": status,
            "book": book,
        }
    )


@bp.route("/live/intents/<intent_id>")
@_guard
def company_live_intent_detail(intent_id: str):
    """单条意向 + 审计摘要（审计只回摘要哈希，不含备注原文）。"""
    conn = _db()
    company = _pkg()
    intent = company.LiveIntentBook(conn).require(intent_id)
    return ok(
        {
            "intent": intent.to_dict(),
            "audit": _audit_summary(conn, "live_intent", intent.intent_id),
        }
    )


# ── 13. live 意向：提交（只创建 pending）──
@bp.route("/live/intents", methods=["POST"])
@_guard
def company_live_intent_submit():
    """提交 live 订单意向：**只创建 pending**，不批准、不执行、不下单。

    body: ``{book, code, side, qty, price, reason, evidence_refs?, idempotency_key?, actor?}``

    - 非 live 簿 → 400 ``company_book_not_live``（company 层判据）；
    - ``evidence_refs`` 里的 ``committee:<id>`` 未 finalize / 未 approve →
      400 ``company_committee_not_approved``；
    - body 里的 ``status`` / ``decided_*`` / ``approved_order_ref`` **一律忽略**，
      所以这个端点无法被用来“提交即批准”；
    - 同 ``(book, idempotency_key)`` 重复提交返回既有 intent + ``duplicate=true``。
    """
    conn = _db()
    company = _pkg()
    payload = _body()
    book = company.normalize_book(payload.get("book"))
    key = str(payload.get("idempotency_key") or "").strip()
    live = company.LiveIntentBook(conn)
    previous = None
    if key:
        row = conn.query_one(
            "SELECT intent_id FROM live_intent WHERE book = ? AND idempotency_key = ?",
            (book, key),
        )
        if row is not None:
            previous = live.get(row["intent_id"])
    intent = live.submit(
        book,
        payload.get("code"),
        payload.get("side"),
        payload.get("qty"),
        payload.get("price"),
        payload.get("reason"),
        payload.get("evidence_refs"),
        payload.get("actor") or "api",
        key or None,
    )
    duplicate = previous is not None and previous.intent_id == intent.intent_id
    return ok(
        {
            "intent": intent.to_dict(),
            "duplicate": duplicate,
            "audit_id": _audit_id(conn, "live_intent_submitted", intent.intent_id),
        }
    )


# ── 14/15. live 意向：人类批准 / 驳回 ──
@bp.route("/live/intents/<intent_id>/approve", methods=["POST"])
@_guard
def company_live_intent_approve(intent_id: str):
    """人类批准（body ``{actor, note, confirmed:true, actor_kind:"human"}``）。

    - 非 human（如 ``system``）→ 400 ``company_human_required``；
    - ``confirmed`` 不是 JSON ``true`` → 400 ``company_confirmation_required``；
    - 非 pending（已驳回/已执行）→ 400 ``company_live_intent_not_pending``；
    - 重复批准幂等（不新增审计，audit_id 仍是首次批准那条）。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    conn = _db()
    company = _pkg()
    payload = _body()
    intent = company.LiveIntentBook(conn).approve(
        intent_id,
        payload.get("actor"),
        payload.get("note") or "",
        payload.get("confirmed"),
        actor_kind=payload.get("actor_kind"),
    )
    return ok(
        {
            "intent": intent.to_dict(),
            "audit_id": _audit_id(conn, "live_intent_approved", intent.intent_id),
        }
    )


@bp.route("/live/intents/<intent_id>/reject", methods=["POST"])
@_guard
def company_live_intent_reject(intent_id: str):
    """人类驳回（body 同 approve）；重复驳回幂等。"""
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    conn = _db()
    company = _pkg()
    payload = _body()
    intent = company.LiveIntentBook(conn).reject(
        intent_id,
        payload.get("actor"),
        payload.get("note") or "",
        payload.get("confirmed"),
        actor_kind=payload.get("actor_kind"),
    )
    return ok(
        {
            "intent": intent.to_dict(),
            "audit_id": _audit_id(conn, "live_intent_rejected", intent.intent_id),
        }
    )


# ── 16. live 意向：记录“人已在券商侧执行” ──
@bp.route("/live/intents/<intent_id>/record-execution", methods=["POST"])
@_guard
def company_live_intent_record_execution(intent_id: str):
    """记录人已在券商侧执行（**不构成下单**；本系统没有券商通道）。

    body: ``{actor, actor_kind:"human", order_ref, confirmed:true}``

    - 只有 ``approved`` 可记录 → 否则 400 ``company_live_intent_not_approved``；
    - 未确认 → 400 ``company_confirmation_required``；
    - 同 ``order_ref`` 重复记录幂等，换号 → 409
      ``company_live_intent_already_executed``（不改历史）；
    - DB 触发器会再确认一次“人类批准记录存在”，所以不可能出现无人类批准的
      已执行行。
    """
    channel_problem = _human_channel_problem()
    if channel_problem is not None:
        return channel_problem
    conn = _db()
    company = _pkg()
    payload = _body()
    intent = company.LiveIntentBook(conn).record_execution(
        intent_id,
        actor=payload.get("actor"),
        actor_kind=payload.get("actor_kind"),
        order_ref=payload.get("order_ref"),
        confirmed=payload.get("confirmed"),
    )
    return ok(
        {
            "intent": intent.to_dict(),
            "audit_id": _audit_id(conn, "live_execution_recorded", intent.intent_id),
        }
    )


# ── 17. live KPI ──
@bp.route("/live/kpi")
@_guard
def company_live_kpi():
    """live 队列 KPI；``unauthorized_executions`` 来自 company 层 DB 不变量。"""
    conn = _db()
    company = _pkg()
    counts = company.LiveIntentBook(conn).counts()
    payload = {status: int(counts.get(status, 0)) for status in company.LIVE_INTENT_STATUSES}
    payload["unauthorized_executions"] = int(counts.get("unauthorized", 0))
    return ok(payload)


# ── 18/19. 投委会：列表 / 详情 ──
@bp.route("/committee/decisions")
@_guard
def company_committee_decisions():
    """决策列表（含 tally 摘要；每票原文只在详情端点返回）。"""
    conn = _db()
    company = _pkg()
    limit = int_arg(request.args.get("limit"), *COMMITTEE_LIMIT)
    status = _query_text("status")
    book = _book_param(required=False)
    committee = company.Committee(conn)
    decisions = committee.list(status=status, book=book, limit=limit)
    items = []
    for decision in decisions:
        entry = committee.summary(decision.decision_id)
        entry.pop("votes", None)  # 列表不重复带每票 rationale 原文
        items.append(entry)
    return ok(
        {
            "items": items,
            "count": len(items),
            "limit": limit,
            "status": status,
            "book": book,
        }
    )


@bp.route("/committee/decisions/<decision_id>")
@_guard
def company_committee_decision_detail(decision_id: str):
    """决策 + 每票 + 摘要（tally / 缺席 / 下一步 / 是否通过）。"""
    conn = _db()
    company = _pkg()
    committee = company.Committee(conn)
    decision = committee.require(decision_id)
    votes = committee.votes(decision.decision_id)
    summary = committee.summary(decision.decision_id)
    return ok(
        {
            "decision": decision.to_dict(),
            "votes": [vote.to_dict() for vote in votes],
            "summary": {
                key: summary[key] for key in ("tally", "absent", "next", "approved")
            },
        }
    )


# ── 20. 投委会：开票 ──
@bp.route("/committee/decisions", methods=["POST"])
@_guard
def company_committee_decision_open():
    """开票：``{topic, book?, members, rule, actor}``。

    成员为空 / 成员重复 / rule 非法 / unanimous 少于 2 人 → 400
    ``company_invalid_argument``（判据在 company 层）。
    """
    conn = _db()
    company = _pkg()
    payload = _body()
    decision = company.Committee(conn).open_decision(
        payload.get("topic"),
        payload.get("book") or "",
        payload.get("members") or (),
        payload.get("rule") or "majority",
        payload.get("actor") or "api",
    )
    return ok(
        {
            "decision": decision.to_dict(),
            "audit_id": _audit_id(conn, "committee_opened", decision.decision_id),
        }
    )


# ── 21. 投委会：投票 ──
@bp.route("/committee/decisions/<decision_id>/votes", methods=["POST"])
@_guard
def company_committee_vote(decision_id: str):
    """投一票：``{member_id, role?, model?, vote, rationale}``。

    非成员 → 400 ``company_not_committee_member``；重复投票 → 400
    ``company_duplicate_vote``；已 finalize → 400 ``company_committee_not_open``。
    """
    conn = _db()
    company = _pkg()
    payload = _body()
    vote = company.Committee(conn).vote(
        decision_id,
        payload.get("member_id"),
        payload.get("role") or "",
        payload.get("model") or "",
        payload.get("vote"),
        payload.get("rationale") or "",
    )
    return ok(
        {
            "vote": vote.to_dict(),
            "audit_id": _audit_id(
                conn, "committee_vote_cast", f"{vote.decision_id}:{vote.member_id}"
            ),
        }
    )


# ── 22. 投委会：收口 ──
@bp.route("/committee/decisions/<decision_id>/finalize", methods=["POST"])
@_guard
def company_committee_finalize(decision_id: str):
    """收口：``{actor, actor_kind}``；``chair`` 规则必须 human（否则 400）。"""
    conn = _db()
    company = _pkg()
    payload = _body()
    committee = company.Committee(conn)
    previous = committee.get(decision_id)
    decision = committee.finalize(
        decision_id, payload.get("actor"), payload.get("actor_kind")
    )
    duplicate = previous is not None and previous.status == "decided"
    return ok(
        {
            "decision": decision.to_dict(),
            "duplicate": duplicate,
            "audit_id": _audit_id(conn, "committee_finalized", decision.decision_id),
        }
    )


# ── 23/24. 影子实盘：运行列表 / NAV 序列 ──
@bp.route("/shadow/runs")
@_guard
def company_shadow_runs():
    """影子运行列表（book/status 过滤，交易日倒序）。"""
    conn = _db()
    company = _pkg()
    limit = int_arg(request.args.get("limit"), *SHADOW_RUN_LIMIT)
    status = _query_text("status")
    book = _book_param(required=False)
    runs = company.ShadowRunner(conn).list_runs(book, status=status, limit=limit)
    return ok(
        {
            "items": [run.to_dict() for run in runs],
            "count": len(runs),
            "limit": limit,
            "status": status,
            "book": book,
        }
    )


@bp.route("/shadow/nav")
@_guard
def company_shadow_nav():
    """NAV 序列（成功日、交易日升序）；``dates`` 可选，逗号分隔 YYYY-MM-DD。"""
    conn = _db()
    company = _pkg()
    book = _book_param()
    conn.require_book(book)  # 未注册 → 404 company_book_not_found
    raw = request.args.get("dates")
    dates: list[str] | None = None
    if raw is not None and str(raw).strip():
        parsed = [item.strip() for item in str(raw).split(",") if item.strip()]
        dates = parsed or None
    series = company.ShadowRunner(conn).nav_series(book, dates)
    return ok(
        {
            "book": book,
            "dates": dates,
            "count": len(series),
            "series": [
                {"trade_date": trade_date, "nav": float(nav)}
                for trade_date, nav in series
            ],
        }
    )


# ── 25. 影子实盘：跑区间 ──
@bp.route("/shadow/run", methods=["POST"])
@_guard
def company_shadow_run():
    """跑影子实盘区间（真实收盘价只读 + 纸面成交；book 必须 shadow）。

    body: ``{book, dates:[...], weights?:{code:w}, codes?:[...], stop_on_error?}``

    - 行情源是 company 层的 ``ShadowRunner``（``mode=ro`` 只读真实行情库，
      ``SC_KLINE_DB`` 可覆盖路径）；本模块不读不写任何行情文件；
    - 缺价日 → 该日 ``status='failed'`` 后继续（响应里的 ``failed_dates``）；
    - ``stop_on_error=true`` 时当天失败即 400 ``company_missing_price``
      （失败行仍已落库，便于审计）；
    - 非 shadow 簿 → 400 ``company_book_not_shadow``；行情库打不开 → 503
      ``company_price_unavailable``；
    - 区间跑 N 天写 N 条审计，因此返回 ``audit_ids``（交易日 → 审计号）而不是
      单个 audit_id。
    """
    conn = _db()
    company = _pkg()
    body = _body()
    book = company.normalize_book(body.get("book"))
    result = company.ShadowRunner(conn).run_range(
        book,
        _date_list(body.get("dates")),
        body.get("weights"),
        stop_on_error=body.get("stop_on_error") is True,
        codes=_code_list(body.get("codes")),
    )
    audit_ids = {
        run.trade_date: _audit_id(
            conn,
            "shadow_day_booked" if run.status == "ok" else "shadow_day_failed",
            f"{result.book}:{run.trade_date}",
        )
        for run in result.runs
    }
    payload = result.to_dict()
    payload["audit_ids"] = audit_ids
    return ok(payload)
