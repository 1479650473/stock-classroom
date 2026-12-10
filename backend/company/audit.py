# -*- coding: utf-8 -*-
"""审计日志：append-only + 哈希链 + payload 只存摘要。

规则（安全边界，README 同步说明）：

1. **只 insert**：本类不提供 update/delete；DB 触发器对 ``audit`` 表的
   UPDATE/DELETE 直接 ``RAISE(ABORT)``，应用层也拿不到改历史的入口。
2. **payload 不落原文**：只存 ``sha256`` 与字节数；需要复核时由调用方
   持有原 payload 重新算哈希比对。
3. **哈希链**：``entry_hash = sha256(ts, actor, action, object_type,
   object_id, payload_sha256, payload_bytes, prev_hash)``；任何一行被篡改
   （绕过触发器）都会让 :meth:`verify_chain` 失败。
4. 审计与业务写共享同一事务：业务回滚时审计一起回滚，不会出现
   “账没变、审计说变了”。

注意：payload 摘要对“敏感原文”只提供完整性，不提供保密——若原文本身
很弱（如短口令），摘要可被字典攻击；因此禁止把凭据/密钥放进 payload。
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from . import util
from .models import AuditEntry

LOGGER = logging.getLogger(__name__)

#: 创世前序哈希（64 个 0）。
GENESIS_HASH = "0" * 64


class AuditLog:
    """审计日志服务。"""

    def __init__(self, db) -> None:
        # 避免顶层循环导入：db 只在类型/运行时使用
        self.db = db

    def append(
        self,
        actor: object,
        action: object,
        object_type: object,
        object_id: object,
        payload: object = None,
    ) -> AuditEntry:
        """追加一条审计并返回。

        ``payload`` 可以是 dict / str / None；只有摘要与字节数落库。
        """
        actor_text = util.require_text(actor, "actor", max_len=200)
        action_text = util.require_text(action, "action", max_len=100)
        type_text = util.require_text(object_type, "object_type", max_len=100)
        object_text = "" if object_id is None else str(object_id).strip()

        from .errors import ValidationError

        if len(object_text) > 200:
            raise ValidationError("object_id 过长（>200 字符）", detail={"field": "object_id"})

        payload_sha256, payload_bytes = util.digest_payload(payload)
        with self.db.transaction():
            last = self.db.query_one(
                "SELECT entry_hash FROM audit ORDER BY audit_id DESC LIMIT 1"
            )
            prev_hash = last["entry_hash"] if last is not None else GENESIS_HASH
            ts = util.now_iso()
            material = {
                "ts": ts,
                "actor": actor_text,
                "action": action_text,
                "object_type": type_text,
                "object_id": object_text,
                "payload_sha256": payload_sha256,
                "payload_bytes": int(payload_bytes),
                "prev_hash": prev_hash,
            }
            entry_hash = util.sha256_text(util.canonical_json(material))
            cursor = self.db.execute(
                "INSERT INTO audit(ts, actor, action, object_type, object_id, "
                "payload_sha256, payload_bytes, prev_hash, entry_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    actor_text,
                    action_text,
                    type_text,
                    object_text,
                    payload_sha256,
                    int(payload_bytes),
                    prev_hash,
                    entry_hash,
                ),
            )
            audit_id = int(cursor.lastrowid)
        return AuditEntry(
            audit_id=audit_id,
            ts=ts,
            actor=actor_text,
            action=action_text,
            object_type=type_text,
            object_id=object_text,
            payload_sha256=payload_sha256,
            payload_bytes=int(payload_bytes),
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

    def list(
        self,
        limit: int = 100,
        *,
        actor: str | None = None,
        action: str | None = None,
        object_type: str | None = None,
        offset: int = 0,
    ) -> list[AuditEntry]:
        """按 audit_id 倒序（最新在前）返回，支持简单过滤。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit 必须是正整数")
        if offset and (isinstance(offset, bool) or not isinstance(offset, int) or offset < 0):
            raise ValueError("offset 必须是非负整数")
        clauses: list[str] = []
        args: list[Any] = []
        for column, value in (
            ("actor", actor),
            ("action", action),
            ("object_type", object_type),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(str(value))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.extend([int(limit), int(offset)])
        rows = self.db.query(
            f"SELECT * FROM audit{where} ORDER BY audit_id DESC LIMIT ? OFFSET ?",
            tuple(args),
        )
        return [_row_to_entry(row) for row in rows]

    def get(self, audit_id: int) -> AuditEntry | None:
        row = self.db.query_one("SELECT * FROM audit WHERE audit_id = ?", (int(audit_id),))
        return None if row is None else _row_to_entry(row)

    def count(self, **filters: Any) -> int:
        clauses: list[str] = []
        args: list[Any] = []
        for column in ("actor", "action", "object_type", "object_id"):
            value = filters.get(column)
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(str(value))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return int(self.db.scalar(f"SELECT COUNT(*) FROM audit{where}", tuple(args), 0))

    def verify_chain(self) -> tuple[bool, str | None]:
        """从头重算哈希链；返回 ``(ok, error)``。"""
        rows = self.db.query("SELECT * FROM audit ORDER BY audit_id ASC")
        prev = GENESIS_HASH
        for row in rows:
            if row["prev_hash"] != prev:
                return False, f"audit_id={row['audit_id']} prev_hash 断裂"
            material = {
                "ts": row["ts"],
                "actor": row["actor"],
                "action": row["action"],
                "object_type": row["object_type"],
                "object_id": row["object_id"],
                "payload_sha256": row["payload_sha256"],
                "payload_bytes": int(row["payload_bytes"]),
                "prev_hash": row["prev_hash"],
            }
            expected = util.sha256_text(util.canonical_json(material))
            if expected != row["entry_hash"]:
                return False, f"audit_id={row['audit_id']} entry_hash 不匹配"
            prev = row["entry_hash"]
        return True, None


def _row_to_entry(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        audit_id=int(row["audit_id"]),
        ts=row["ts"],
        actor=row["actor"],
        action=row["action"],
        object_type=row["object_type"],
        object_id=row["object_id"],
        payload_sha256=row["payload_sha256"],
        payload_bytes=int(row["payload_bytes"]),
        prev_hash=row["prev_hash"],
        entry_hash=row["entry_hash"],
    )


__all__ = ["AuditLog", "GENESIS_HASH"]
