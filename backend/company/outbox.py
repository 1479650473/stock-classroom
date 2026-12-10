# -*- coding: utf-8 -*-
"""发件 outbox（P1）：JSONL 写失败的事件**先落库**，再由调度器 / CLI 补发。

背景：``inbox`` 的三类 JSONL（risk/account/model）是 DSH Source 的唯一输入。
写文件失败（磁盘满、权限、目录被占用、网络盘掉线）过去只是抛 ``InboxWriteError``，
事件就此丢失；风控还有 1 小时去重窗口，漏掉就再也不会重发。outbox 把"失败"
变成一个可重试的持久队列。

状态机::

    enqueue ──> pending ──flush 成功──> sent    （终态；不再重发）
                  │  │
                  │  └──flush 失败──> pending（attempts+1，退避 30/60/…/300 秒）
                  │
                  └──attempts>=10──> failed  （终态；发 OUTBOX_FAILED 告警）
                                        │
                                        └──replay_failed（人工）──> pending（attempts=0）→ 立即 flush

三条语义（必须知道）：

1. **at-least-once，绝不丢**：先写 JSONL，成功后才把行标 ``sent``；两步之间崩溃
   会重发同一条（``seq/id`` 不变，Source 按 ``seq`` 游标或 ``id`` 去重即可）。
   不会出现"标了 sent 但文件里没有"。
2. **幂等 + 并发安全**：只处理 ``status='pending' AND next_attempt_at<=now``；
   每条在 ``BEGIN IMMEDIATE`` 事务里**重读**行状态（行级标记），另一个进程/线程
   已经发过的行会被跳过。重复调用 ``flush`` 不会重复写。
3. **不重新分配 seq**：``payload_json`` 存的是 ``inbox._build_event`` 已经构造好的
   **完整信封**（seq/id/at/type/thread 全在）。补发只调用
   ``inbox._append_event(kind, event)`` 追加同一行，不碰 ``counters.inbox_seq``、
   不重复写 ``event_emitted`` 审计——所以 seq 不变，输出字节与首次写入一致。

表结构与迁移见 ``db.DDL_V4`` / README §3.12；告警码见 ``alerts``。
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any, Dict, Mapping

from . import alerts, util
from .audit import AuditLog
from .errors import ValidationError

LOGGER = logging.getLogger(__name__)

#: 允许进 outbox 的 inbox kind（与 ``outbox.kind`` 的 CHECK 约束同源）。
OUTBOX_KINDS: tuple[str, ...] = ("risk", "account", "model")
#: ``outbox.status`` 的取值（DB CHECK 同源）。
OUTBOX_STATUSES: tuple[str, ...] = ("pending", "sent", "failed")

PENDING = "pending"
SENT = "sent"
FAILED = "failed"

#: 失败超过这个次数就放弃（转 ``failed`` 并发 ``OUTBOX_FAILED`` 告警）。
MAX_ATTEMPTS = 10
#: 退避基数：第 n 次失败后等 ``min(300, 30*n)`` 秒。
BASE_BACKOFF_SECONDS = 30
#: 退避上限（秒）。
MAX_BACKOFF_SECONDS = 300
#: 单次 ``flush`` 默认最多处理多少条（防止一次卡太久）。
DEFAULT_FLUSH_LIMIT = 50
#: ``last_error`` 列的长度上限（只存一句话，不存 traceback）。
MAX_ERROR_CHARS = 500

AUDIT_ACTOR = "outbox"
#: 入队审计（payload 只放 kind/attempts/摘要，不放原文）。
AUDIT_ENQUEUED = "outbox_enqueued"
#: 补发成功审计。
AUDIT_DELIVERED = "outbox_delivered"
#: 放弃（attempts 达上限）审计。
AUDIT_FAILED = "outbox_failed"
#: 人工重放（failed → pending）审计。
AUDIT_REPLAYED = "outbox_replayed"

__all__ = [
    "AUDIT_DELIVERED",
    "AUDIT_ENQUEUED",
    "AUDIT_FAILED",
    "AUDIT_REPLAYED",
    "BASE_BACKOFF_SECONDS",
    "DEFAULT_FLUSH_LIMIT",
    "FAILED",
    "MAX_ATTEMPTS",
    "MAX_BACKOFF_SECONDS",
    "OUTBOX_KINDS",
    "OUTBOX_STATUSES",
    "PENDING",
    "SENT",
    "enqueue",
    "failed_count",
    "flush",
    "list_failed",
    "pending_count",
    "replay_failed",
]


# ══════════════════════════════════════════════════════════════════
# 1) 内部工具
# ══════════════════════════════════════════════════════════════════
def _now_text(now: object = None) -> str:
    """统一时间口径（本地时区、秒精度 ISO-8601）；``None`` → 现在。"""
    return util.to_iso(now) if now is not None else util.now_iso()


def _error_text(error: object) -> str:
    """异常/对象 → 一句话（``TypeError(code): message``），截断到 :data:`MAX_ERROR_CHARS`。"""
    if isinstance(error, BaseException):
        code = getattr(error, "code", None)
        label = type(error).__name__ if not code else f"{type(error).__name__}({code})"
        text = f"{label}: {error}"
    else:
        text = str(error)
    return text[:MAX_ERROR_CHARS]


def _check_kind(kind: object) -> str:
    text = str(kind or "").strip()
    if text not in OUTBOX_KINDS:
        raise ValidationError(
            f"未知 outbox kind: {kind!r}（允许: {', '.join(OUTBOX_KINDS)}）",
            detail={"field": "kind", "kind": str(kind)},
        )
    return text


def _digest(text: str) -> str:
    return util.sha256_text(text)


def _backoff_seconds(attempts: int) -> int:
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * max(int(attempts), 1))


def _next_attempt_at(now_text: str, seconds: int) -> str:
    moment = util.to_datetime(now_text) + timedelta(seconds=int(seconds))
    return moment.isoformat(timespec="seconds")


def _summary(outbox_id: int, kind: str, attempts: int, event: Mapping[str, Any],
             payload_json: str, error_text: str) -> Dict[str, Any]:
    """审计摘要：只放 id/kind/attempts 与哈希，不放事件原文。"""
    event_id = str(event.get("id") or "")
    seq = event.get("seq")
    return {
        "outbox_id": int(outbox_id),
        "kind": kind,
        "attempts": int(attempts),
        "event_id": event_id,
        "seq": int(seq) if isinstance(seq, int) else None,
        "payload_sha256": _digest(payload_json),
        "payload_bytes": len(payload_json.encode("utf-8")),
        "error_sha256": _digest(error_text),
        "error_bytes": len(error_text.encode("utf-8")),
    }


def _append(inbox: object, kind: str, event: Mapping[str, Any]) -> None:
    """调用 inbox 的**只写文件**入口（不重新分配 seq/不重复审计）。"""
    append = getattr(inbox, "_append_event", None)
    if not callable(append):
        raise ValidationError(
            "inbox 必须提供 _append_event(kind, event)",
            detail={"field": "inbox", "type": type(inbox).__name__},
        )
    append(kind, event)


# ══════════════════════════════════════════════════════════════════
# 2) 入队 / 计数
# ══════════════════════════════════════════════════════════════════
def enqueue(
    db,
    kind: str,
    event: Mapping[str, Any],
    error: object = "",
    *,
    now: object = None,
) -> int:
    """把一条**已经构造好**（含 seq/id）的 inbox 信封放进 pending 队列。

    :return: ``outbox.id``（自增主键）。
    :raises ValidationError: kind 非法 / event 不是可 JSON 序列化的 Mapping。
    """
    kind_text = _check_kind(kind)
    if not isinstance(event, Mapping):
        raise ValidationError("event 必须是 Mapping", detail={"field": "event"})
    payload = util.jsonable(dict(event))
    if not isinstance(payload, dict):  # pragma: no cover - jsonable 保证
        raise ValidationError("event 必须是 Mapping", detail={"field": "event"})
    try:
        payload_json = util.dumps_line(payload)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"outbox 事件无法序列化：{exc}", detail={"field": "event"}
        ) from exc
    now_text = _now_text(now)
    error_text = _error_text(error)
    with db.transaction():
        cursor = db.execute(
            "INSERT INTO outbox(kind, payload_json, status, attempts, next_attempt_at, "
            "last_error, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (kind_text, payload_json, PENDING, 0, now_text, error_text, now_text, now_text),
        )
        outbox_id = int(cursor.lastrowid)
        AuditLog(db).append(
            AUDIT_ACTOR,
            AUDIT_ENQUEUED,
            "outbox",
            str(outbox_id),
            _summary(outbox_id, kind_text, 0, payload, payload_json, error_text),
        )
    LOGGER.warning(
        "inbox 写失败，事件已入 outbox id=%s kind=%s event=%s",
        outbox_id,
        kind_text,
        payload.get("id"),
    )
    return outbox_id


def pending_count(db) -> int:
    """还有多少条等待补发（含正在退避的）。"""
    return int(db.scalar("SELECT COUNT(*) FROM outbox WHERE status = ?", (PENDING,), 0))


def failed_count(db) -> int:
    """已经放弃（attempts 达上限）的条数。"""
    return int(db.scalar("SELECT COUNT(*) FROM outbox WHERE status = ?", (FAILED,), 0))


# ══════════════════════════════════════════════════════════════════
# 3) 补发
# ══════════════════════════════════════════════════════════════════
def flush(db, inbox: object, *, now: object = None, limit: int = DEFAULT_FLUSH_LIMIT) -> Dict[str, Any]:
    """把到期的 pending 事件补写进 JSONL（幂等；可反复调用）。

    单条处理顺序（每条一个 ``BEGIN IMMEDIATE`` 事务）：

    1. 事务内**重读**该行：已 ``sent``/``failed`` 或 ``next_attempt_at`` 未到 → 跳过；
    2. 用 ``inbox._append_event(kind, event)`` 按原 seq/id 追加同一行；
    3. 成功 → ``status='sent'`` + ``outbox_delivered`` 审计；
       失败 → ``attempts+1`` + ``next_attempt_at=now+min(300,30*attempts)``；
       ``attempts>=MAX_ATTEMPTS`` → ``status='failed'`` + ``outbox_failed`` 审计 +
       ``alerts.emit(OUTBOX_FAILED)``（事务提交后再发，避免持锁写通知文件）。

    :return: ``{"sent": n, "failed": n, "pending": m, "skipped": k, "errors": [...]}``
        （``failed`` 是**本次**新放弃的条数；``pending`` 是 flush 之后的存量）。
    """
    now_text = _now_text(now)
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = DEFAULT_FLUSH_LIMIT
    limit_n = max(1, limit_n)

    due = db.query(
        "SELECT id FROM outbox WHERE status = ? AND next_attempt_at <= ? "
        "ORDER BY next_attempt_at ASC, id ASC LIMIT ?",
        (PENDING, now_text, limit_n),
    )
    summary: Dict[str, Any] = {
        "sent": 0,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "errors": [],
    }
    abandoned: list[Dict[str, Any]] = []

    for row in due:
        outbox_id = int(row["id"])
        with db.transaction():  # BEGIN IMMEDIATE：行级标记 + 跨进程串行化
            current = db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
            if current is None or str(current["status"]) != PENDING:
                summary["skipped"] += 1
                continue
            if str(current["next_attempt_at"]) > now_text:
                summary["skipped"] += 1
                continue
            kind = str(current["kind"])
            attempts = int(current["attempts"])
            payload_json = str(current["payload_json"])
            event: Mapping[str, Any] = {}
            try:
                parsed = json.loads(payload_json)
                if not isinstance(parsed, Mapping):
                    raise ValueError("outbox payload 不是 JSON 对象")
                event = parsed
                _append(inbox, kind, event)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它行
                new_attempts = attempts + 1
                error_text = _error_text(exc)
                if new_attempts >= MAX_ATTEMPTS:
                    db.execute(
                        "UPDATE outbox SET status = ?, attempts = ?, last_error = ?, "
                        "updated_at = ? WHERE id = ?",
                        (FAILED, new_attempts, error_text, now_text, outbox_id),
                    )
                    AuditLog(db).append(
                        AUDIT_ACTOR,
                        AUDIT_FAILED,
                        "outbox",
                        str(outbox_id),
                        _summary(outbox_id, kind, new_attempts, event, payload_json, error_text),
                    )
                    summary["failed"] += 1
                    abandoned.append(
                        {
                            "outbox_id": outbox_id,
                            "kind": kind,
                            "attempts": new_attempts,
                            "event_id": str(event.get("id") or ""),
                            "error": error_text,
                        }
                    )
                else:
                    next_at = _next_attempt_at(now_text, _backoff_seconds(new_attempts))
                    db.execute(
                        "UPDATE outbox SET attempts = ?, next_attempt_at = ?, "
                        "last_error = ?, updated_at = ? WHERE id = ?",
                        (new_attempts, next_at, error_text, now_text, outbox_id),
                    )
                    summary["errors"].append(f"outbox#{outbox_id}: {error_text}")
                    LOGGER.warning(
                        "outbox 补发失败 id=%s kind=%s attempts=%s（%s 秒后重试）：%s",
                        outbox_id,
                        kind,
                        new_attempts,
                        _backoff_seconds(new_attempts),
                        error_text,
                    )
            else:
                db.execute(
                    "UPDATE outbox SET status = ?, attempts = ?, last_error = '', "
                    "updated_at = ? WHERE id = ?",
                    (SENT, attempts, now_text, outbox_id),
                )
                AuditLog(db).append(
                    AUDIT_ACTOR,
                    AUDIT_DELIVERED,
                    "outbox",
                    str(outbox_id),
                    _summary(outbox_id, kind, attempts, event, payload_json, ""),
                )
                summary["sent"] += 1

    summary["pending"] = pending_count(db)

    for item in abandoned:
        alerts.emit(
            "error",
            alerts.OUTBOX_FAILED,
            f"outbox 补发失败（{item['kind']}，attempts={item['attempts']}）",
            f"event={item['event_id']} error={item['error']}",
            key=str(item["kind"]),
            extra={
                "outbox_id": item["outbox_id"],
                "kind": item["kind"],
                "attempts": item["attempts"],
                "event_id": item["event_id"],
            },
        )
    return summary


# ══════════════════════════════════════════════════════════════════
# 4) 终态重放（P3：failed → pending → 立即 flush）
# ══════════════════════════════════════════════════════════════════
def _event_of(payload_json: object) -> Mapping[str, Any]:
    """尽力从 ``payload_json`` 取回信封（坏了就返回空 Mapping，不影响列摘要）。"""
    try:
        parsed = json.loads(str(payload_json))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def list_failed(db) -> list[Dict[str, Any]]:
    """全部 ``status='failed'`` 行（按 id 升序），带信封里的 ``event_id``/``seq``。

    :return: 每项 ``{id, kind, status, attempts, next_attempt_at, last_error,
        created_at, updated_at, event_id, seq}``。
    """
    rows = db.query(
        "SELECT * FROM outbox WHERE status = ? ORDER BY id ASC", (FAILED,)
    )
    out: list[Dict[str, Any]] = []
    for row in rows:
        event = _event_of(row["payload_json"])
        seq = event.get("seq")
        out.append(
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "status": str(row["status"]),
                "attempts": int(row["attempts"]),
                "next_attempt_at": str(row["next_attempt_at"]),
                "last_error": str(row["last_error"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "event_id": str(event.get("id") or ""),
                "seq": int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None,
            }
        )
    return out


def _normalize_ids(ids: object) -> list[int] | None:
    """``ids`` → 去重后的 int 列表（保持输入顺序）；``None`` → ``None``（全部）。"""
    if ids is None:
        return None
    if isinstance(ids, (str, bytes, int)):
        ids = [ids]
    wanted: list[int] = []
    seen: set[int] = set()
    for value in ids:  # type: ignore[union-attr]
        try:
            number = int(value)
        except (TypeError, ValueError):
            LOGGER.debug("忽略非法 outbox id：%r", value)
            continue
        if number in seen:
            continue
        seen.add(number)
        wanted.append(number)
    return wanted


def replay_failed(
    db,
    inbox: object = None,
    *,
    ids: object = None,
    now: object = None,
) -> Dict[str, Any]:
    """人工重放终态 ``failed`` 行：重置为 pending（attempts=0）后**立即** flush。

    每个被重放的行在 ``BEGIN IMMEDIATE`` 事务里重读（并发安全：另一个进程刚重放过
    就不再计数），重置 ``status='pending'``、``attempts=0``、``last_error=''``、
    ``next_attempt_at=now``，并写一条 ``outbox_replayed`` 审计；随后调用
    :func:`flush` 把队列里**到期的**事件按原 ``seq/id`` 补写进 JSONL。

    :param ids: 只重放这些 ``outbox.id``（int/数字字符串；不存在的 id 静默跳过）；
        ``None`` → 全部 failed 行。
    :return: ``{"replayed": n, "sent": s, "pending": p, "failed": f, "errors": [...]}``
        —— ``replayed`` 是本次真正从 failed 重置的行数；``sent`` 是**这些行里**
        补发成功的条数；``pending`` 是 flush 之后的全局 pending 存量；
        ``failed`` 是本次 flush 中新放弃的条数（再次达到 attempts 上限）。
    """
    now_text = _now_text(now)
    if inbox is None:
        from .inbox import CompanyInbox

        inbox = CompanyInbox(db)

    wanted = _normalize_ids(ids)
    if wanted is None:
        targets = [
            int(row["id"])
            for row in db.query(
                "SELECT id FROM outbox WHERE status = ? ORDER BY id ASC", (FAILED,)
            )
        ]
    else:
        targets = wanted

    replayed_ids: list[int] = []
    for outbox_id in targets:
        with db.transaction():
            current = db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
            if current is None or str(current["status"]) != FAILED:
                continue  # 不存在 / 已经不是 failed：静默跳过
            kind = str(current["kind"])
            attempts = int(current["attempts"])
            event = _event_of(current["payload_json"])
            error_text = str(current["last_error"])
            db.execute(
                "UPDATE outbox SET status = ?, attempts = 0, next_attempt_at = ?, "
                "last_error = '', updated_at = ? WHERE id = ?",
                (PENDING, now_text, now_text, outbox_id),
            )
            payload = _summary(
                outbox_id,
                kind,
                0,
                event,
                str(current["payload_json"]),
                "",
            )
            payload["previous_attempts"] = attempts
            payload["previous_error_sha256"] = _digest(error_text)
            AuditLog(db).append(
                AUDIT_ACTOR, AUDIT_REPLAYED, "outbox", str(outbox_id), payload
            )
        replayed_ids.append(outbox_id)

    summary: Dict[str, Any] = {
        "replayed": len(replayed_ids),
        "sent": 0,
        "pending": pending_count(db),
        "failed": 0,
        "errors": [],
    }
    if not replayed_ids:
        return summary

    try:
        flushed = flush(
            db,
            inbox,
            now=now_text,
            limit=max(DEFAULT_FLUSH_LIMIT, len(replayed_ids)),
        )
    except Exception as exc:  # noqa: BLE001 - 重放失败要返回结构化结果，不炸 CLI
        summary["errors"].append(f"flush: {_error_text(exc)}")
        summary["pending"] = pending_count(db)
        return summary

    placeholders = ",".join("?" for _ in replayed_ids)
    summary["sent"] = int(
        db.scalar(
            f"SELECT COUNT(*) FROM outbox WHERE status = ? AND id IN ({placeholders})",
            (SENT, *replayed_ids),
            0,
        )
    )
    summary["pending"] = pending_count(db)
    summary["failed"] = int(flushed.get("failed") or 0)
    summary["errors"] = list(flushed.get("errors") or [])
    return summary
