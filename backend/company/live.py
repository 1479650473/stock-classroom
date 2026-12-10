# -*- coding: utf-8 -*-
"""live 订单意向：**只记录意向与人审决定，没有任何下单能力**（Q4）。

安全红线（代码 + SQLite 触发器双重保证）：

1. ``submit`` 只创建 ``pending`` 意向；本模块不存在券商客户端、不存在网络调用、
   不读凭据，也**不会**把意向变成订单。
2. 只有 **人类** 能批准/驳回：``actor_kind`` 必填，``system`` 一律 ``human_required``；
   且必须 ``confirmed is True``（``confirmation_required``）。
3. ``record_execution`` 只记录“人已在券商侧执行”这一事实（写
   ``approved_order_ref``），**不执行任何交易**；只有 ``approved`` 可记录。
4. 状态只能通过 :class:`LiveIntentBook` 的方法推进（没有通用 update）：
   ``pending → approved | rejected | expired``、``approved → recorded_executed``。
5. 数据库层不可能出现“没有人类批准记录的已执行行”：

   - 触发器 ``live_intent_execution_requires_human``：``UPDATE ... SET
     status='recorded_executed'`` 且 ``decided_by`` / ``decided_by_kind='human'`` /
     ``decided_at`` / ``approved_order_ref`` 任一缺失 → ``RAISE(ABORT)``；
   - 触发器 ``live_intent_status_transition``：只允许白名单迁移；
   - 触发器 ``live_intent_payload_immutable``：批准后不能改 book/code/side/qty/price；
   - 触发器 ``live_intent_no_delete``：历史只增不删；
   - :meth:`LiveIntentBook.unauthorized_executions` 给出该不变量的可观测读数
     （正常情况下恒为 0）。

每次写操作都写审计（``audit.py``），payload 只落摘要。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Mapping, Sequence

from . import util
from .audit import AuditLog
from .committee import Committee
from .db import ACTOR_KINDS, check_actor_kind, normalize_book
from .errors import (
    BookNotLiveError,
    CommitteeNotApprovedError,
    ConfirmationRequiredError,
    HumanRequiredError,
    LiveIntentAlreadyExecutedError,
    LiveIntentNotApprovedError,
    LiveIntentNotPendingError,
    UnknownLiveIntentError,
    ValidationError,
)
from .models import LIVE_INTENT_STATUSES, LiveIntent
from .money import fen_to_money, to_decimal, to_fen
from .paper import LOT, SIDES, normalize_code

LOGGER = logging.getLogger(__name__)

#: 能产生 live 意向的 book 状态（唯一）。
LIVE_BOOK_STATE = "live"
#: evidence_refs 里指向投委会决策的前缀：``committee:<decision_id>``。
COMMITTEE_REF_PREFIX = "committee:"
MAX_EVIDENCE_REFS = 20


class LiveIntentBook:
    """live 订单意向簿（人审队列）。"""

    def __init__(self, db, *, committee: Committee | None = None) -> None:
        self.db = db
        self.audit = AuditLog(db)
        self._committee = committee

    @property
    def committee(self) -> Committee:
        if self._committee is None:
            self._committee = Committee(self.db)
        return self._committee

    # ── 提交 ──
    def submit(
        self,
        book: object,
        code: object,
        side: object,
        qty: object,
        price: object,
        reason: object,
        evidence_refs: Sequence[object] | str | None = (),
        actor: object = None,
        idempotency_key: object = None,
    ) -> LiveIntent:
        """提交一条 **pending** 实盘意向（绝不执行）。

        - book 必须已注册且 ``state == 'live'``（否则 ``book_not_live``）；
        - ``qty`` 必须是 100 的整数倍、``price > 0``、``reason`` 必填；
        - ``evidence_refs`` 里的 ``committee:<id>`` 必须指向一个 **approve** 的决策
          （否则 ``committee_not_approved``）；
        - 同 ``(book, idempotency_key)`` 重复提交返回既有 intent（幂等，不重复审计）。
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
            raise ValidationError(
                "price 按 0.01 元量化后必须大于 0", detail={"field": "price"}
            )
        reason_text = util.require_text(reason, "reason", max_len=2000)
        actor_text = util.require_text(actor, "actor", max_len=200)
        refs = _normalize_refs(evidence_refs)
        key = (
            util.require_text(idempotency_key, "idempotency_key", max_len=200)
            if idempotency_key is not None
            else f"auto-{uuid.uuid4().hex}"
        )
        book_info = self.db.require_book(book_id)
        if book_info["state"] != LIVE_BOOK_STATE:
            raise BookNotLiveError(
                f"book {book_id} 状态为 {book_info['state']}，"
                "只有 live 簿能提交实盘订单意向",
                detail={"book": book_id, "state": book_info["state"]},
            )

        with self.db.transaction():
            existing = self.db.query_one(
                "SELECT * FROM live_intent WHERE book = ? AND idempotency_key = ?",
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
                        "live 幂等键 %s 在 book %s 上重复且载荷不同；"
                        "按幂等语义返回既有 intent %s",
                        key,
                        book_id,
                        existing["intent_id"],
                    )
                return _intent_from_row(existing)

            self._check_committee_refs(refs)
            intent_id = f"li-{uuid.uuid4().hex[:16]}"
            now = util.now_iso()
            self.db.execute(
                "INSERT INTO live_intent(intent_id, book, code, side, qty, price_fen, "
                "reason, evidence_refs_json, status, requested_by, requested_at, "
                "idempotency_key) VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?)",
                (
                    intent_id,
                    book_id,
                    code_id,
                    side_text,
                    qty_value,
                    price_fen,
                    reason_text,
                    json.dumps(list(refs), ensure_ascii=False, sort_keys=True),
                    actor_text,
                    now,
                    key,
                ),
            )
            self.audit.append(
                actor_text,
                "live_intent_submitted",
                "live_intent",
                intent_id,
                {
                    "intent_id": intent_id,
                    "book": book_id,
                    "code": code_id,
                    "side": side_text,
                    "qty": qty_value,
                    "price_fen": price_fen,
                    "notional_fen": qty_value * price_fen,
                    "reason_sha256": util.sha256_text(reason_text),
                    "evidence_refs": list(refs),
                    "idempotency_key_sha256": util.sha256_text(key),
                    "status": "pending",
                },
            )
        return self.get(intent_id)

    def _check_committee_refs(self, refs: Sequence[str]) -> None:
        for ref in refs:
            if not ref.startswith(COMMITTEE_REF_PREFIX):
                continue
            decision_id = ref[len(COMMITTEE_REF_PREFIX) :].strip()
            if not decision_id:
                raise ValidationError(
                    f"evidence_ref 缺少决策 id: {ref!r}", detail={"field": "evidence_refs"}
                )
            decision = self.committee.get(decision_id)
            if decision is None:
                raise CommitteeNotApprovedError(
                    f"引用的投委会决策不存在: {decision_id}",
                    detail={"decision_id": decision_id, "ref": ref, "reason": "not_found"},
                )
            if decision.status != "decided":
                raise CommitteeNotApprovedError(
                    f"投委会决策尚未 finalize: {decision_id}",
                    detail={"decision_id": decision_id, "ref": ref, "reason": "open"},
                )
            if decision.result != "approve":
                raise CommitteeNotApprovedError(
                    f"投委会决策未通过（{decision.result}）: {decision_id}",
                    detail={
                        "decision_id": decision_id,
                        "ref": ref,
                        "reason": decision.result,
                    },
                )

    # ── 决定（只有人类）──
    def approve(
        self,
        intent_id: object,
        actor: object = None,
        note: object = "",
        confirmed: object = False,
        *,
        actor_kind: object,
    ) -> LiveIntent:
        """人类批准一条 pending 意向；重复批准幂等返回。"""
        return self._decide(
            intent_id,
            target="approved",
            actor=actor,
            note=note,
            confirmed=confirmed,
            actor_kind=actor_kind,
            audit_action="live_intent_approved",
        )

    def reject(
        self,
        intent_id: object,
        actor: object = None,
        note: object = "",
        confirmed: object = False,
        *,
        actor_kind: object,
    ) -> LiveIntent:
        """人类驳回一条 pending 意向；重复驳回幂等返回。"""
        return self._decide(
            intent_id,
            target="rejected",
            actor=actor,
            note=note,
            confirmed=confirmed,
            actor_kind=actor_kind,
            audit_action="live_intent_rejected",
        )

    def expire(
        self,
        intent_id: object,
        actor: object = "system",
        note: object = "",
        confirmed: object = False,
        *,
        actor_kind: object = "system",
    ) -> LiveIntent:
        """让 pending 意向过期（不执行、不批准）；重复过期幂等返回。

        这是唯一允许 ``system`` 发起的状态迁移，且只发生在 ``pending`` 上，
        不会产生任何执行记录。
        """
        return self._decide(
            intent_id,
            target="expired",
            actor=actor,
            note=note,
            confirmed=confirmed,
            actor_kind=actor_kind,
            audit_action="live_intent_expired",
            human_only=False,
        )

    def _decide(
        self,
        intent_id: object,
        *,
        target: str,
        actor: object,
        note: object,
        confirmed: object,
        actor_kind: object,
        audit_action: str,
        human_only: bool = True,
    ) -> LiveIntent:
        kind = check_actor_kind(actor_kind)
        if human_only and kind != "human":
            raise HumanRequiredError(
                "只有人类可以批准/驳回 live 订单意向（system 一律拒绝）",
                detail={"actor_kind": kind, "intent_id": str(intent_id)},
            )
        if confirmed is not True:
            raise ConfirmationRequiredError(
                "决定 live 订单意向必须显式确认（confirmed=True）",
                detail={"intent_id": str(intent_id), "target": target},
            )
        actor_text = util.require_text(actor, "actor", max_len=200)
        intent_text = util.require_text(intent_id, "intent_id", max_len=100)
        note_text = "" if note is None else str(note)
        if len(note_text) > 2000:
            raise ValidationError("note 过长（>2000 字符）", detail={"field": "note"})
        now = util.now_iso()

        with self.db.transaction():
            row = self.db.query_one(
                "SELECT * FROM live_intent WHERE intent_id = ?", (intent_text,)
            )
            if row is None:
                raise UnknownLiveIntentError(
                    f"live 订单意向不存在: {intent_text}",
                    detail={"intent_id": intent_text},
                )
            status = str(row["status"])
            if _already_decided(status, target, row):
                return _intent_from_row(row)  # 幂等：决定已经发生过
            if status != "pending":
                raise LiveIntentNotPendingError(
                    f"intent {intent_text} 状态为 {status}，不可再决定",
                    detail={
                        "intent_id": intent_text,
                        "status": status,
                        "target": target,
                        "reason": (
                            "inconsistent_state" if status == target else "not_pending"
                        ),
                    },
                )
            cursor = self.db.execute(
                "UPDATE live_intent SET status = ?, decided_by = ?, "
                "decided_by_kind = ?, decided_at = ?, decision_note = ? "
                "WHERE intent_id = ? AND status = 'pending'",
                (target, actor_text, kind, now, note_text, intent_text),
            )
            if cursor.rowcount != 1:  # pragma: no cover - 事务内不应发生
                raise LiveIntentNotPendingError(
                    f"intent {intent_text} 并发状态变化，请重试",
                    detail={"intent_id": intent_text},
                )
            self.audit.append(
                actor_text,
                audit_action,
                "live_intent",
                intent_text,
                {
                    "intent_id": intent_text,
                    "book": row["book"],
                    "status": target,
                    "previous_status": "pending",
                    "actor_kind": kind,
                    "note_sha256": util.sha256_text(note_text),
                },
            )
        return self.get(intent_text)

    # ── 记录“人已在券商侧执行” ──
    def record_execution(
        self,
        intent_id: object,
        actor: object = None,
        actor_kind: object = None,
        order_ref: object = None,
        confirmed: object = False,
    ) -> LiveIntent:
        """记录已在券商侧发生的人为执行（**不下单、不询价、不写券商**）。

        - 必须 ``confirmed is True``；
        - 只有 ``approved`` 可记录（``live_intent_not_approved``）；
        - 重复记录同一 ``order_ref`` 幂等；不同 ``order_ref`` 拒绝
          （``live_intent_already_executed``）；
        - 触发器会在 DB 层再确认一次“人类批准记录存在”。
        """
        kind = check_actor_kind(actor_kind)
        if confirmed is not True:
            raise ConfirmationRequiredError(
                "记录执行必须显式确认（confirmed=True）",
                detail={"intent_id": str(intent_id)},
            )
        actor_text = util.require_text(actor, "actor", max_len=200)
        ref_text = util.require_text(order_ref, "order_ref", max_len=200)
        intent_text = util.require_text(intent_id, "intent_id", max_len=100)

        with self.db.transaction():
            row = self.db.query_one(
                "SELECT * FROM live_intent WHERE intent_id = ?", (intent_text,)
            )
            if row is None:
                raise UnknownLiveIntentError(
                    f"live 订单意向不存在: {intent_text}",
                    detail={"intent_id": intent_text},
                )
            status = str(row["status"])
            if status == "recorded_executed":
                if not _has_human_approval(row):
                    # 只可能是绕过 API 的 SQL 写进来的：不承认、不覆盖
                    raise LiveIntentNotApprovedError(
                        f"intent {intent_text} 的已执行记录缺少人类批准证据",
                        detail={"intent_id": intent_text, "reason": "no_human_approval"},
                    )
                if str(row["approved_order_ref"] or "") == ref_text:
                    return _intent_from_row(row)  # 幂等
                raise LiveIntentAlreadyExecutedError(
                    f"intent {intent_text} 已记录执行（{row['approved_order_ref']}），"
                    f"不允许改成 {ref_text}",
                    detail={
                        "intent_id": intent_text,
                        "approved_order_ref": row["approved_order_ref"],
                        "order_ref": ref_text,
                    },
                )
            if status != "approved":
                raise LiveIntentNotApprovedError(
                    f"intent {intent_text} 状态为 {status}，只有 approved 才能记录执行",
                    detail={"intent_id": intent_text, "status": status},
                )
            if not _has_human_approval(row):  # 防御性检查；触发器也会拒绝
                raise LiveIntentNotApprovedError(
                    f"intent {intent_text} 没有人类批准记录，不能记录执行",
                    detail={"intent_id": intent_text, "reason": "no_human_approval"},
                )
            cursor = self.db.execute(
                "UPDATE live_intent SET status = 'recorded_executed', "
                "approved_order_ref = ? WHERE intent_id = ? AND status = 'approved'",
                (ref_text, intent_text),
            )
            if cursor.rowcount != 1:  # pragma: no cover - 事务内不应发生
                raise LiveIntentNotApprovedError(
                    f"intent {intent_text} 并发状态变化，请重试",
                    detail={"intent_id": intent_text},
                )
            self.audit.append(
                actor_text,
                "live_execution_recorded",
                "live_intent",
                intent_text,
                {
                    "intent_id": intent_text,
                    "book": row["book"],
                    "order_ref": ref_text,
                    "actor_kind": kind,
                    "decided_by": row["decided_by"],
                    "decided_by_kind": row["decided_by_kind"],
                    "price_fen": int(row["price_fen"]),
                    "qty": int(row["qty"]),
                },
            )
        return self.get(intent_text)

    # ── 读取 ──
    def get(self, intent_id: object) -> LiveIntent | None:
        text = util.require_text(intent_id, "intent_id", max_len=100)
        row = self.db.query_one(
            "SELECT * FROM live_intent WHERE intent_id = ?", (text,)
        )
        return None if row is None else _intent_from_row(row)

    def require(self, intent_id: object) -> LiveIntent:
        intent = self.get(intent_id)
        if intent is None:
            raise UnknownLiveIntentError(
                f"live 订单意向不存在: {intent_id}",
                detail={"intent_id": str(intent_id)},
            )
        return intent

    def list(
        self,
        status: str | None = None,
        book: object | None = None,
        limit: int = 50,
    ) -> list[LiveIntent]:
        """按 status/book 过滤（最新在前）；``status`` 必须是合法状态。"""
        if status is not None and status not in LIVE_INTENT_STATUSES:
            raise ValidationError(
                f"status 必须是 {', '.join(LIVE_INTENT_STATUSES)} 之一",
                detail={"field": "status", "status": str(status)},
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError("limit 必须是正整数", detail={"field": "limit"})
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            args.append(status)
        if book is not None:
            clauses.append("book = ?")
            args.append(normalize_book(book))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM live_intent{where} "
            "ORDER BY requested_at DESC, intent_id DESC LIMIT ?",
            tuple(args),
        )
        return [_intent_from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        """各状态计数（驾驶舱用）；含 ``total`` 与 ``unauthorized``。"""
        rows = self.db.query(
            "SELECT status, COUNT(*) AS n FROM live_intent GROUP BY status"
        )
        counts = {status: 0 for status in LIVE_INTENT_STATUSES}
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
        counts["total"] = sum(counts[status] for status in LIVE_INTENT_STATUSES)
        counts["unauthorized"] = self.unauthorized_executions()
        return counts

    def unauthorized_executions(self) -> int:
        """``recorded_executed`` 但没有人类批准记录的行数（必须恒为 0）。

        这个查询就是“未授权实盘订单数 = 0”这条验收指标的可观测读数；
        ``db.py`` 里的触发器保证它不会因为绕过 API 的 SQL 而变成非 0。
        """
        return int(
            self.db.scalar(
                "SELECT COUNT(*) FROM live_intent WHERE status = 'recorded_executed' "
                "AND (decided_by IS NULL OR trim(decided_by) = '' "
                "OR decided_by_kind IS NULL OR decided_by_kind <> 'human' "
                "OR decided_at IS NULL OR trim(decided_at) = '' "
                "OR trim(COALESCE(approved_order_ref, '')) = '')",
                (),
                0,
            )
        )


def _has_human_approval(row: Mapping[str, Any]) -> bool:
    """行内是否有人类批准记录（与 SQL 触发器同一判据）。"""
    return bool(
        str(row["decided_by"] or "").strip()
        and str(row["decided_by_kind"] or "") == "human"
        and str(row["decided_at"] or "").strip()
    )


def _already_decided(status: str, target: str, row: Mapping[str, Any]) -> bool:
    """目标状态是否已经**带证据**地达成（用于幂等返回）。

    只有“已批准且有人类批准记录”才算达成 ``approved``；
    绕过 API 改出来的、空壳的 ``approved`` 不算（会落进 not_pending 分支）。
    """
    if status == "recorded_executed" and target == "approved":
        return _has_human_approval(row)
    if status != target:
        return False
    if target == "approved":
        return _has_human_approval(row)
    return bool(
        str(row["decided_by"] or "").strip() and str(row["decided_at"] or "").strip()
    )


def _normalize_refs(value: Sequence[object] | str | None) -> tuple[str, ...]:
    """evidence_refs 归一：去重、排序、限制条数与长度。"""
    if value is None:
        return ()
    if isinstance(value, str):
        raw: list[object] = [value]
    elif isinstance(value, Mapping):
        raise ValidationError(
            "evidence_refs 必须是字符串序列", detail={"field": "evidence_refs"}
        )
    else:
        raw = list(value)
    refs: list[str] = []
    for item in raw:
        text = util.require_text(item, "evidence_refs", max_len=200)
        if text not in refs:
            refs.append(text)
    if len(refs) > MAX_EVIDENCE_REFS:
        raise ValidationError(
            f"evidence_refs 最多 {MAX_EVIDENCE_REFS} 条",
            detail={"field": "evidence_refs"},
        )
    return tuple(sorted(refs))


def _intent_from_row(row: Mapping[str, Any]) -> LiveIntent:
    try:
        refs = json.loads(row["evidence_refs_json"] or "[]")
    except json.JSONDecodeError:  # pragma: no cover - 库内损坏时兜底
        refs = []
    if not isinstance(refs, list):
        refs = []
    return LiveIntent(
        intent_id=row["intent_id"],
        book=row["book"],
        code=row["code"],
        side=row["side"],
        qty=int(row["qty"]),
        price=fen_to_money(int(row["price_fen"])),
        reason=row["reason"],
        evidence_refs=tuple(str(item) for item in refs),
        status=row["status"],
        requested_by=row["requested_by"],
        requested_at=row["requested_at"],
        decided_by=row["decided_by"],
        decided_by_kind=row["decided_by_kind"],
        decided_at=row["decided_at"],
        decision_note=row["decision_note"] or "",
        approved_order_ref=row["approved_order_ref"],
        idempotency_key=row["idempotency_key"],
    )


__all__ = [
    "ACTOR_KINDS",
    "COMMITTEE_REF_PREFIX",
    "LIVE_BOOK_STATE",
    "LiveIntentBook",
]
