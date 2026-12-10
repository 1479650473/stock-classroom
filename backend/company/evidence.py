# -*- coding: utf-8 -*-
"""证据库：结论登记、撤回留痕、按假设版本化。

规则（与 ``QUANT_COMPANY_PLAN`` 的证据链要求一致）：

1. ``run_id`` / ``manifest_hash`` / ``protocol_version`` 缺一不可，缺失
   直接 ``evidence_incomplete``；``metric_definition_version`` 建议填写
   （没填不拒绝，但会在 ``to_dict`` 里看到空串）。
2. **先撤后改**：同一 hypothesis 已有未撤回证据时，``record`` 新版本会被
   拒绝（``evidence_conflict``）；必须先 ``retract``。
3. ``retract`` 不删除原行，只把 ``state`` 改为 ``retracted`` 并记录
   时间/人/原因；重复撤回幂等（返回同一行）。
4. 每次写操作都写审计；审计只存摘要（reason/summary 的 sha256）。
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from typing import Any, Mapping

from . import util
from .audit import AuditLog
from .errors import (
    EvidenceConflictError,
    EvidenceIncompleteError,
    UnknownEvidenceError,
    ValidationError,
)
from .models import EvidenceEntry

LOGGER = logging.getLogger(__name__)

STATES = ("accepted", "rejected", "pending", "retracted")
#: 写入时必填的字段（hypothesis 也必需，否则无法索引）。
REQUIRED_FIELDS = ("hypothesis", "run_id", "manifest_hash", "protocol_version")
_CONTENT_FIELDS = (
    "strategy",
    "run_id",
    "state",
    "summary",
    "protocol_version",
    "metric_definition_version",
    "manifest_hash",
    "limitations",
)


class EvidenceStore:
    """证据库服务。"""

    def __init__(self, db) -> None:
        self.db = db
        self.audit = AuditLog(db)

    # ── 写入 ──
    def record(self, entry: Mapping[str, Any]) -> EvidenceEntry:
        """登记一条证据；返回最新一条（幂等/新版本）。"""
        if not isinstance(entry, Mapping):
            raise ValidationError("entry 必须是 dict", detail={"field": "entry"})
        missing = [field for field in REQUIRED_FIELDS if not _text(entry.get(field))]
        if missing:
            raise EvidenceIncompleteError(
                f"证据缺少必需字段: {', '.join(missing)}",
                detail={"missing": missing},
            )
        hypothesis = _text(entry.get("hypothesis"))
        state = _text(entry.get("state")) or "pending"
        if state not in STATES:
            raise ValidationError(
                f"state 必须是 {', '.join(STATES)} 之一",
                detail={"field": "state", "state": state},
            )
        candidate = {
            "hypothesis": hypothesis,
            "strategy": _text(entry.get("strategy")),
            "run_id": _text(entry.get("run_id")),
            "state": state,
            "summary": _text(entry.get("summary")),
            "protocol_version": _text(entry.get("protocol_version")),
            "metric_definition_version": _text(entry.get("metric_definition_version")),
            "manifest_hash": _text(entry.get("manifest_hash")),
            "limitations": _text(entry.get("limitations")),
            "actor": _text(entry.get("actor")) or "system",
        }

        latest = self.get(hypothesis)
        if latest is not None:
            if _same_content(latest, candidate):
                return latest
            if latest.state != "retracted":
                raise EvidenceConflictError(
                    f"hypothesis {hypothesis} 已有未撤回证据（v{latest.version}, "
                    f"state={latest.state}）；请先 retract 再记录新版本",
                    detail={
                        "hypothesis": hypothesis,
                        "version": latest.version,
                        "state": latest.state,
                    },
                )
            version = latest.version + 1
        else:
            version = 1

        evidence_id = f"ev-{uuid.uuid4().hex[:16]}"
        now = util.now_iso()
        try:
            with self.db.transaction():
                self.db.execute(
                    "INSERT INTO evidence(evidence_id, hypothesis, version, strategy, "
                    "run_id, state, summary, protocol_version, metric_definition_version, "
                    "manifest_hash, limitations, actor, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        evidence_id,
                        hypothesis,
                        version,
                        candidate["strategy"],
                        candidate["run_id"],
                        state,
                        candidate["summary"],
                        candidate["protocol_version"],
                        candidate["metric_definition_version"],
                        candidate["manifest_hash"],
                        candidate["limitations"],
                        candidate["actor"],
                        now,
                        now,
                    ),
                )
                self.audit.append(
                    candidate["actor"],
                    "evidence_recorded",
                    "evidence",
                    evidence_id,
                    {
                        "evidence_id": evidence_id,
                        "hypothesis": hypothesis,
                        "version": version,
                        "state": state,
                        "run_id": candidate["run_id"],
                        "manifest_hash": candidate["manifest_hash"],
                        "protocol_version": candidate["protocol_version"],
                        "metric_definition_version": candidate["metric_definition_version"],
                        "summary_sha256": util.sha256_text(candidate["summary"]),
                        "limitations_sha256": util.sha256_text(candidate["limitations"]),
                    },
                )
        except sqlite3.IntegrityError as exc:  # 并发下唯一键冲突
            raise EvidenceConflictError(
                f"hypothesis {hypothesis} 并发写入冲突，请重试",
                detail={"hypothesis": hypothesis, "version": version},
            ) from exc
        return self.get(hypothesis)

    def retract(self, hypothesis: object, reason: object, actor: object = "system") -> EvidenceEntry:
        """撤回最新版本（保留原记录）；重复撤回幂等。"""
        hypothesis_text = util.require_text(hypothesis, "hypothesis", max_len=200)
        reason_text = util.require_text(reason, "reason", max_len=2000)
        actor_text = util.require_text(actor, "actor", max_len=200)
        with self.db.transaction():
            latest = self.get(hypothesis_text)
            if latest is None:
                raise UnknownEvidenceError(
                    f"证据不存在: {hypothesis_text}",
                    detail={"hypothesis": hypothesis_text},
                )
            if latest.state == "retracted":
                return latest
            now = util.now_iso()
            self.db.execute(
                "UPDATE evidence SET state = 'retracted', retracted_at = ?, "
                "retract_reason = ?, retracted_by = ?, updated_at = ? "
                "WHERE evidence_id = ?",
                (now, reason_text, actor_text, now, latest.evidence_id),
            )
            self.audit.append(
                actor_text,
                "evidence_retracted",
                "evidence",
                latest.evidence_id,
                {
                    "evidence_id": latest.evidence_id,
                    "hypothesis": hypothesis_text,
                    "version": latest.version,
                    "previous_state": latest.state,
                    "reason_sha256": util.sha256_text(reason_text),
                },
            )
        return self.get(hypothesis_text)

    # ── 读取 ──
    def get(self, hypothesis: object) -> EvidenceEntry | None:
        """返回该 hypothesis 的最新版本。"""
        hypothesis_text = util.require_text(hypothesis, "hypothesis", max_len=200)
        row = self.db.query_one(
            "SELECT * FROM evidence WHERE hypothesis = ? ORDER BY version DESC LIMIT 1",
            (hypothesis_text,),
        )
        return None if row is None else _entry_from_row(row)

    def history(self, hypothesis: object) -> list[EvidenceEntry]:
        """该 hypothesis 的所有版本（旧 → 新）。"""
        hypothesis_text = util.require_text(hypothesis, "hypothesis", max_len=200)
        rows = self.db.query(
            "SELECT * FROM evidence WHERE hypothesis = ? ORDER BY version ASC",
            (hypothesis_text,),
        )
        return [_entry_from_row(row) for row in rows]

    def list(
        self,
        *,
        state: str | None = None,
        strategy: str | None = None,
        hypothesis: str | None = None,
        latest_only: bool = False,
        limit: int = 100,
    ) -> list[EvidenceEntry]:
        """按 state/strategy/hypothesis 过滤；默认返回所有版本。"""
        if state is not None and state not in STATES:
            raise ValidationError(
                f"state 必须是 {', '.join(STATES)} 之一",
                detail={"field": "state", "state": str(state)},
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError("limit 必须是正整数", detail={"field": "limit"})
        clauses: list[str] = []
        args: list[Any] = []
        for column, value in (("state", state), ("strategy", strategy), ("hypothesis", hypothesis)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(str(value))
        if latest_only:
            clauses.append(
                "version = (SELECT MAX(e2.version) FROM evidence e2 "
                "WHERE e2.hypothesis = evidence.hypothesis)"
            )
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM evidence{where} ORDER BY hypothesis ASC, version DESC LIMIT ?",
            tuple(args),
        )
        return [_entry_from_row(row) for row in rows]

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM evidence", (), 0))


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _same_content(latest: EvidenceEntry, candidate: Mapping[str, str]) -> bool:
    for field in _CONTENT_FIELDS:
        if getattr(latest, field) != candidate[field]:
            return False
    return True


def _entry_from_row(row) -> EvidenceEntry:
    return EvidenceEntry(
        evidence_id=row["evidence_id"],
        hypothesis=row["hypothesis"],
        version=int(row["version"]),
        strategy=row["strategy"],
        run_id=row["run_id"],
        state=row["state"],
        summary=row["summary"],
        protocol_version=row["protocol_version"],
        metric_definition_version=row["metric_definition_version"],
        manifest_hash=row["manifest_hash"],
        limitations=row["limitations"],
        actor=row["actor"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        retracted_at=row["retracted_at"],
        retract_reason=row["retract_reason"],
        retracted_by=row["retracted_by"],
    )


__all__ = ["REQUIRED_FIELDS", "STATES", "EvidenceStore"]
