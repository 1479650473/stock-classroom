# -*- coding: utf-8 -*-
"""投委会评估：k 份独立判断 + 分歧留痕（Q4，对应计划 E4）。

规则（``rule``）：

- ``majority``  ：赞成 > 反对（弃权不计）且参与票数 ≥ 成员半数（向上取整），
  否则 ``no_quorum``（参与不足）或 ``reject``（票数不够/平票）；
- ``unanimous`` ：全部成员赞成、且至少 2 票；否则参与不足 2 票 → ``no_quorum``，
  其余 → ``reject``；
- ``chair``     ：必须 **人类** 主席 finalize（``actor_kind='human'``，
  否则 ``human_required``），且至少 1 票；票数上不反对（赞成 ≥ 反对且至少 1 票）
  才 ``approve``，否则 ``reject``；0 票 → ``no_quorum``。
  主席只能签署，不能代投（投票必须由成员本人 ``vote``）。

不可变约束（DB 触发器）：

- 票一投定终身：``committee_vote`` 禁 UPDATE / DELETE；
- 已 ``decided`` 的决策禁改 ``result`` / ``dissent_json`` / ``decided_at``。

每次写操作写审计（``committee_opened`` / ``committee_vote_cast`` /
``committee_finalized``）。``live.LiveIntentBook.submit`` 会读取
``committee:<decision_id>`` 引用，只有 ``approve`` 的决策才放行（``committee_not_approved``）。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Mapping, Sequence

from . import util
from .audit import AuditLog
from .db import check_actor_kind, normalize_book
from .errors import (
    CommitteeClosedError,
    DuplicateVoteError,
    HumanRequiredError,
    NotCommitteeMemberError,
    UnknownCommitteeError,
    ValidationError,
)
from .models import (
    CommitteeDecision,
    CommitteeMember,
    CommitteeVote,
    DissentEntry,
)

LOGGER = logging.getLogger(__name__)

RULES = ("majority", "unanimous", "chair")
VOTES = ("approve", "reject", "abstain")
RESULTS = ("approve", "reject", "no_quorum")
STATUSES = ("open", "decided")
MAX_MEMBERS = 32


class Committee:
    """投委会服务（决策 + 票 + finalize + 驾驶舱摘要）。"""

    def __init__(self, db) -> None:
        self.db = db
        self.audit = AuditLog(db)

    # ── 开会 ──
    def open_decision(
        self,
        topic: object,
        book: object = "",
        members: Sequence[object] | str = (),
        rule: object = "majority",
        actor: object = "system",
    ) -> CommitteeDecision:
        """开一个投委会决策（``status='open'``）。

        ``members`` 接受 ``["m1", "m2"]`` 或
        ``[{"member_id": "m1", "role": "chair", "model": "..."}, ...]``；
        成员 id 唯一，``unanimous`` 至少 2 名成员。
        """
        topic_text = util.require_text(topic, "topic", max_len=500)
        rule_text = str(rule or "").strip().lower()
        if rule_text not in RULES:
            raise ValidationError(
                f"rule 必须是 {', '.join(RULES)} 之一",
                detail={"field": "rule", "rule": str(rule)},
            )
        members_list = _normalize_members(members)
        if rule_text == "unanimous" and len(members_list) < 2:
            raise ValidationError(
                "unanimous 规则至少需要 2 名成员",
                detail={"field": "members", "count": len(members_list)},
            )
        book_id = ""
        if book is not None and str(book).strip():
            book_id = normalize_book(book)
            self.db.require_book(book_id)
        actor_text = util.require_text(actor, "actor", max_len=200)

        decision_id = f"cd-{uuid.uuid4().hex[:16]}"
        now = util.now_iso()
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO committee_decision(decision_id, topic, book, rule, "
                "members_json, status, result, dissent_json, created_by, created_at) "
                "VALUES(?,?,?,?,?,'open',NULL,'[]',?,?)",
                (
                    decision_id,
                    topic_text,
                    book_id,
                    rule_text,
                    json.dumps(
                        [member.to_dict() for member in members_list],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    actor_text,
                    now,
                ),
            )
            self.audit.append(
                actor_text,
                "committee_opened",
                "committee_decision",
                decision_id,
                {
                    "decision_id": decision_id,
                    "topic_sha256": util.sha256_text(topic_text),
                    "book": book_id,
                    "rule": rule_text,
                    "members": [member.member_id for member in members_list],
                    "members_count": len(members_list),
                },
            )
        return self.require(decision_id)

    # ── 投票 ──
    def vote(
        self,
        decision_id: object,
        member_id: object,
        role: object = "",
        model: object = "",
        vote: object = None,
        rationale: object = "",
    ) -> CommitteeVote:
        """成员投一票（一票定终身；成员必须在名单内）。"""
        decision_text = util.require_text(decision_id, "decision_id", max_len=100)
        member_text = util.require_text(member_id, "member_id", max_len=64)
        vote_text = str(vote or "").strip().lower()
        if vote_text not in VOTES:
            raise ValidationError(
                f"vote 必须是 {', '.join(VOTES)} 之一",
                detail={"field": "vote", "vote": str(vote)},
            )
        rationale_text = "" if rationale is None else str(rationale).strip()
        if len(rationale_text) > 2000:
            raise ValidationError("rationale 过长（>2000 字符）", detail={"field": "rationale"})
        if vote_text != "approve" and not rationale_text:
            raise ValidationError(
                f"{vote_text} 必须填写理由（分歧留痕）",
                detail={"field": "rationale", "vote": vote_text},
            )

        with self.db.transaction():
            decision = self.get(decision_text)
            if decision is None:
                raise UnknownCommitteeError(
                    f"投委会决策不存在: {decision_text}",
                    detail={"decision_id": decision_text},
                )
            if decision.status != "open":
                raise CommitteeClosedError(
                    f"投委会决策已 finalize（{decision.result}），不能再投票",
                    detail={"decision_id": decision_text, "result": decision.result},
                )
            member = _member_of(decision, member_text)
            if member is None:
                raise NotCommitteeMemberError(
                    f"{member_text} 不在该决策的成员名单里",
                    detail={
                        "decision_id": decision_text,
                        "member_id": member_text,
                        "members": list(decision.member_ids()),
                    },
                )
            existing = self.db.query_one(
                "SELECT * FROM committee_vote WHERE decision_id = ? AND member_id = ?",
                (decision_text, member_text),
            )
            if existing is not None:
                raise DuplicateVoteError(
                    f"{member_text} 已投过票（{existing['vote']}），票不可修改",
                    detail={
                        "decision_id": decision_text,
                        "member_id": member_text,
                        "vote": existing["vote"],
                    },
                )
            role_text = str(role or "").strip() or member.role
            model_text = str(model or "").strip() or member.model
            if len(role_text) > 64 or len(model_text) > 64:
                raise ValidationError(
                    "role/model 过长（>64 字符）", detail={"field": "role"}
                )
            now = util.now_iso()
            self.db.execute(
                "INSERT INTO committee_vote(decision_id, member_id, role, model, "
                "vote, rationale, created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    decision_text,
                    member_text,
                    role_text,
                    model_text,
                    vote_text,
                    rationale_text,
                    now,
                ),
            )
            self.audit.append(
                member_text,
                "committee_vote_cast",
                "committee_vote",
                f"{decision_text}:{member_text}",
                {
                    "decision_id": decision_text,
                    "member_id": member_text,
                    "vote": vote_text,
                    "role": role_text,
                    "model": model_text,
                    "rationale_sha256": util.sha256_text(rationale_text),
                },
            )
        return CommitteeVote(
            decision_id=decision_text,
            member_id=member_text,
            role=role_text,
            model=model_text,
            vote=vote_text,
            rationale=rationale_text,
            created_at=now,
        )

    # ── 收口 ──
    def finalize(
        self, decision_id: object, actor: object = None, actor_kind: object = None
    ) -> CommitteeDecision:
        """按规则计算并落定结果（幂等；``chair`` 必须人类签署）。"""
        kind = check_actor_kind(actor_kind)
        actor_text = util.require_text(actor, "actor", max_len=200)
        decision_text = util.require_text(decision_id, "decision_id", max_len=100)

        with self.db.transaction():
            decision = self.get(decision_text)
            if decision is None:
                raise UnknownCommitteeError(
                    f"投委会决策不存在: {decision_text}",
                    detail={"decision_id": decision_text},
                )
            if decision.status == "decided":
                return decision  # 幂等：不重算、不重复审计
            if decision.rule == "chair" and kind != "human":
                raise HumanRequiredError(
                    "chair 规则必须由人类主席签署 finalize（actor_kind='human'）",
                    detail={"decision_id": decision_text, "actor_kind": kind},
                )
            votes = self.votes(decision_text)
            tally = tally_of(decision, votes)
            result = result_of(decision, tally)
            dissent = tuple(
                DissentEntry(
                    member_id=item.member_id,
                    vote=item.vote,
                    rationale=item.rationale,
                    role=item.role,
                    model=item.model,
                )
                for item in votes
                if item.vote != "approve"
            )
            now = util.now_iso()
            chair_actor = actor_text if decision.rule == "chair" else None
            cursor = self.db.execute(
                "UPDATE committee_decision SET status = 'decided', result = ?, "
                "dissent_json = ?, decided_at = ?, chair_actor = ? "
                "WHERE decision_id = ? AND status = 'open'",
                (
                    result,
                    json.dumps(
                        [entry.to_dict() for entry in dissent],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now,
                    chair_actor,
                    decision_text,
                ),
            )
            if cursor.rowcount != 1:  # pragma: no cover - 事务内不应发生
                return self.require(decision_text)
            self.audit.append(
                actor_text,
                "committee_finalized",
                "committee_decision",
                decision_text,
                {
                    "decision_id": decision_text,
                    "rule": decision.rule,
                    "result": result,
                    "actor_kind": kind,
                    "approve": tally["approve"],
                    "reject": tally["reject"],
                    "abstain": tally["abstain"],
                    "participation": tally["participation"],
                    "members_count": tally["members_count"],
                    "quorum_required": tally["quorum_required"],
                    "dissent_count": len(dissent),
                },
            )
        return self.require(decision_text)

    # ── 读取 ──
    def get(self, decision_id: object) -> CommitteeDecision | None:
        text = util.require_text(decision_id, "decision_id", max_len=100)
        row = self.db.query_one(
            "SELECT * FROM committee_decision WHERE decision_id = ?", (text,)
        )
        return None if row is None else _decision_from_row(row)

    def require(self, decision_id: object) -> CommitteeDecision:
        decision = self.get(decision_id)
        if decision is None:
            raise UnknownCommitteeError(
                f"投委会决策不存在: {decision_id}",
                detail={"decision_id": str(decision_id)},
            )
        return decision

    def votes(self, decision_id: object) -> list[CommitteeVote]:
        text = util.require_text(decision_id, "decision_id", max_len=100)
        rows = self.db.query(
            "SELECT * FROM committee_vote WHERE decision_id = ? "
            "ORDER BY created_at ASC, member_id ASC",
            (text,),
        )
        return [_vote_from_row(row) for row in rows]

    def list(
        self,
        *,
        status: str | None = None,
        book: object | None = None,
        limit: int = 50,
    ) -> list[CommitteeDecision]:
        if status is not None and status not in STATUSES:
            raise ValidationError(
                f"status 必须是 {', '.join(STATUSES)} 之一",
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
            f"SELECT * FROM committee_decision{where} "
            "ORDER BY created_at DESC, decision_id DESC LIMIT ?",
            tuple(args),
        )
        return [_decision_from_row(row) for row in rows]

    def summary(self, decision_id: object) -> dict[str, Any]:
        """驾驶舱摘要：票数、法定人数、分歧、缺席成员、下一步动作。"""
        decision = self.require(decision_id)
        votes = self.votes(decision.decision_id)
        tally = tally_of(decision, votes)
        voted = {item.member_id for item in votes}
        absent = [mid for mid in decision.member_ids() if mid not in voted]
        if not decision.is_open:
            next_action = "closed"
        elif tally["quorum_ok"]:
            next_action = "finalize"
        else:
            next_action = "vote"
        payload = decision.to_dict()
        payload.update(
            {
                "votes": [item.to_dict() for item in votes],
                "tally": tally,
                "absent": absent,
                "next": next_action,
                "approved": decision.is_approved,
            }
        )
        return payload


def tally_of(
    decision: CommitteeDecision, votes: Sequence[CommitteeVote]
) -> dict[str, Any]:
    """票数统计与法定人数判定（finalize 与 summary 共用同一函数）。"""
    members_count = len(decision.members)
    approve = sum(1 for item in votes if item.vote == "approve")
    reject = sum(1 for item in votes if item.vote == "reject")
    abstain = sum(1 for item in votes if item.vote == "abstain")
    participation = len(votes)
    if decision.rule == "majority":
        required = (members_count + 1) // 2
        quorum_ok = participation >= required
    elif decision.rule == "unanimous":
        required = members_count
        quorum_ok = members_count >= 2 and approve == members_count
    else:  # chair
        required = 1
        quorum_ok = participation >= 1
    return {
        "approve": approve,
        "reject": reject,
        "abstain": abstain,
        "participation": participation,
        "members_count": members_count,
        "quorum_required": required,
        "quorum_ok": quorum_ok,
        "absent_count": max(members_count - participation, 0),
    }


def result_of(
    decision: CommitteeDecision,
    tally: Mapping[str, Any],
) -> str:
    """按规则把票数换算成 ``approve`` / ``reject`` / ``no_quorum``。

    ``chair`` 的人类签署要求由 :meth:`Committee.finalize` 在调用前检查
    （``actor_kind`` 不属于票数口径）。
    """
    approve = int(tally["approve"])
    reject = int(tally["reject"])
    participation = int(tally["participation"])
    if decision.rule == "majority":
        if participation < int(tally["quorum_required"]):
            return "no_quorum"
        return "approve" if approve > reject else "reject"
    if decision.rule == "unanimous":
        if approve == len(decision.members) and approve >= 2:
            return "approve"
        if participation < 2:
            return "no_quorum"
        return "reject"
    # chair：人类主席签署 + 票数不反对
    if participation < 1:
        return "no_quorum"
    if approve >= reject and approve >= 1:
        return "approve"
    return "reject"


def _normalize_members(members: Sequence[object] | str) -> list[CommitteeMember]:
    if members is None:
        raw: list[object] = []
    elif isinstance(members, str):
        raw = [members]
    elif isinstance(members, Mapping):
        raise ValidationError(
            "members 必须是成员 id 或 {member_id, role, model} 的序列",
            detail={"field": "members"},
        )
    else:
        raw = list(members)
    if not raw:
        raise ValidationError("members 不能为空", detail={"field": "members"})
    if len(raw) > MAX_MEMBERS:
        raise ValidationError(
            f"members 最多 {MAX_MEMBERS} 人", detail={"field": "members"}
        )
    out: list[CommitteeMember] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, Mapping):
            member_id = util.require_text(
                item.get("member_id") or item.get("member"), "member_id", max_len=64
            )
            role = str(item.get("role") or "").strip()
            model = str(item.get("model") or "").strip()
        else:
            member_id = util.require_text(item, "member_id", max_len=64)
            role = ""
            model = ""
        if len(role) > 64 or len(model) > 64:
            raise ValidationError(
                "role/model 过长（>64 字符）", detail={"field": "members", "member_id": member_id}
            )
        if member_id in seen:
            raise ValidationError(
                f"members 成员重复: {member_id}",
                detail={"field": "members", "member_id": member_id},
            )
        seen.add(member_id)
        out.append(CommitteeMember(member_id=member_id, role=role, model=model))
    return out


def _member_of(decision: CommitteeDecision, member_id: str) -> CommitteeMember | None:
    for member in decision.members:
        if member.member_id == member_id:
            return member
    return None


def _decision_from_row(row: Mapping[str, Any]) -> CommitteeDecision:
    try:
        members_raw = json.loads(row["members_json"] or "[]")
    except json.JSONDecodeError:  # pragma: no cover - 库内损坏时兜底
        members_raw = []
    try:
        dissent_raw = json.loads(row["dissent_json"] or "[]")
    except json.JSONDecodeError:  # pragma: no cover - 库内损坏时兜底
        dissent_raw = []
    members = tuple(
        CommitteeMember(
            member_id=str(item.get("member_id", "")),
            role=str(item.get("role", "") or ""),
            model=str(item.get("model", "") or ""),
        )
        for item in members_raw
        if isinstance(item, Mapping) and item.get("member_id")
    )
    dissent = tuple(
        DissentEntry(
            member_id=str(item.get("member_id", "")),
            vote=str(item.get("vote", "")),
            rationale=str(item.get("rationale", "") or ""),
            role=str(item.get("role", "") or ""),
            model=str(item.get("model", "") or ""),
        )
        for item in dissent_raw
        if isinstance(item, Mapping)
    )
    return CommitteeDecision(
        decision_id=row["decision_id"],
        topic=row["topic"],
        book=row["book"],
        rule=row["rule"],
        members=members,
        status=row["status"],
        result=row["result"],
        dissent=dissent,
        created_by=row["created_by"],
        created_at=row["created_at"],
        decided_at=row["decided_at"],
        chair_actor=row["chair_actor"],
    )


def _vote_from_row(row: Mapping[str, Any]) -> CommitteeVote:
    return CommitteeVote(
        decision_id=row["decision_id"],
        member_id=row["member_id"],
        role=row["role"],
        model=row["model"],
        vote=row["vote"],
        rationale=row["rationale"],
        created_at=row["created_at"],
    )


__all__ = [
    "Committee",
    "RESULTS",
    "RULES",
    "STATUSES",
    "VOTES",
    "result_of",
    "tally_of",
]
