# -*- coding: utf-8 -*-
"""公司对外事件 inbox：JSONL 文件，seq 由 DB 计数器保证全局单调。

文件名与 DSH Source 约定（Q2/Q3 验收）：

===========  ==========================  =========================
kind         文件                         对应 Source
===========  ==========================  =========================
``risk``     ``risk-monitor.jsonl``       S6 risk-monitor
``account``  ``account-paper.jsonl``      S7 account-paper
``model``    ``model-monitor.jsonl``      S5 model-monitor
===========  ==========================  =========================

**行格式是扁平的**（Source 用 ``z.looseObject`` 解析，业务字段必须在顶层，
额外字段允许）。每行至少包含：

.. code-block:: text

    seq   int >= 0      全局单调递增（跨 kind、跨进程），DSH 游标
    id    str           全局唯一，形如 risk-42；Source 用它派生 Trigger id
    at    str           ISO-8601（本地时区、秒精度）
    book  str           资金簿（model 事件可为空）

各 kind 的必需业务字段（与 dsh-quant-company 的 schema 对齐）：

**risk-monitor.jsonl**::

    kind   ∈ drawdown | exposure | concentration | liquidity | turnover | correlation
    level  ∈ watch | breach | critical
    metric str（本包用内部限额键，如 maxDrawdown）
    value  number（比例）
    limit  number（限额）
    detail str（可选）

**account-paper.jsonl**::

    date   YYYY-MM-DD
    event  ∈ fill | reject | eod
    order_id / code / side / qty / price / reason / nav（按事件可选）

**model-monitor.jsonl**::

    strategy str
    metric   ∈ ic | decay | drift | live_backtest_gap
    value    number
    threshold number
    state    ∈ breach | recovered
    detail   str（可选）

信封额外字段（Source 忽略）：``schema``、``source``、``inbox_kind``、
``thread``（建议 Thread）、``type``（如 ``risk.drawdown``）、``protocol_version``。

语义：

- ``seq``：全局单调递增，由 ``counters.inbox_seq`` 在 ``BEGIN IMMEDIATE``
  事务内自增；进程崩溃可能留下**空洞**，但绝不重复。
- 追加：先提交 ``seq`` + ``event_emitted`` 审计，再用 ``O_APPEND`` 单次
  write + fsync 写文件；目录级 ``_inbox.lock`` 文件锁串行化多进程写入。
  Source 只读 ``*.jsonl``，忽略 ``_inbox.lock``；读到半行按坏行跳过即可。
- **写失败不丢（P1）**：文件追加失败（磁盘/权限/IO）时，先把**同一个信封**
  （seq/id/at/type/thread 全在）放进 ``outbox``（同库 ``outbox`` 表，pending），
  再把 ``InboxWriteError`` 抛给调用方；调度器每轮 ``outbox.flush`` 按原 seq/id
  补写同一行（见 ``outbox.py`` 与 README §5.8）。因此 ``emit`` 失败后**不要**
  手工重发同一业务事件：补发由 outbox 负责，重复发只会产生新 seq。
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping

from backend.workbench import protocol as _protocol

from . import util
from .audit import AuditLog
from .errors import InboxWriteError, ValidationError
from .models import InboxEvent
from .money import to_decimal

LOGGER = logging.getLogger(__name__)

INBOX_SCHEMA = "company-inbox-v1"
SOURCE = "stock-classroom/company"
PROTOCOL_VERSION = _protocol.PROTOCOL_VERSION

KIND_FILES: dict[str, str] = {
    "risk": "risk-monitor.jsonl",
    "account": "account-paper.jsonl",
    "model": "model-monitor.jsonl",
}

# ── 与 dsh-quant-company Source schema 对齐的枚举 ──
RISK_KINDS = ("drawdown", "exposure", "concentration", "liquidity", "turnover", "correlation")
RISK_LEVELS = ("watch", "breach", "critical")
#: 内部限额键 → Source 的风险类型。
RISK_KIND_MAP = {
    "maxDrawdown": "drawdown",
    "maxExposure": "exposure",
    "maxSingleWeight": "concentration",
    "maxDailyTurnover": "turnover",
}
ACCOUNT_EVENTS = ("fill", "reject", "eod")
ACCOUNT_SIDES = ("buy", "sell")
MODEL_METRICS = ("ic", "decay", "drift", "live_backtest_gap")
MODEL_STATES = ("breach", "recovered")

_MAX_LINE_BYTES = 256 * 1024


class CompanyInbox:
    """把公司事件写成 Source 可解析的 JSONL。"""

    def __init__(self, db, inbox_dir: str | os.PathLike[str] | None = None) -> None:
        self.db = db
        self.audit = AuditLog(db)
        raw = inbox_dir if inbox_dir is not None else db.inbox_dir
        self.dir = Path(raw).expanduser().absolute()

    # ── 路径 ──
    @property
    def path(self) -> Path:
        return self.dir

    def path_for(self, kind: str) -> Path:
        if kind not in KIND_FILES:
            raise ValidationError(
                f"未知 inbox kind: {kind!r}（允许: {', '.join(KIND_FILES)}）",
                detail={"field": "kind", "kind": str(kind)},
            )
        return self.dir / KIND_FILES[kind]

    # ── 通用写入 ──
    def emit(
        self,
        book: object,
        kind: str,
        event: Mapping[str, Any],
        *,
        event_type: str | None = None,
        thread: str | None = None,
        actor: str = "system",
        at: object = None,
    ) -> int:
        """写入一条事件并返回全局 ``seq``；``event`` 的业务字段写在行顶层。"""
        return self.emit_detailed(
            book,
            kind,
            event,
            event_type=event_type,
            thread=thread,
            actor=actor,
            at=at,
        ).seq

    def emit_detailed(
        self,
        book: object,
        kind: str,
        event: Mapping[str, Any],
        *,
        event_type: str | None = None,
        thread: str | None = None,
        actor: str = "system",
        at: object = None,
    ) -> InboxEvent:
        """构造一条事件并追加进 JSONL；**文件写失败时先入 outbox 再抛错**。

        失败语义（P1）：``seq`` 已分配、``event_emitted`` 审计已提交，但文件没有写入。
        此时把**同一个信封**（seq/id/at/type 全在）放进 ``outbox``（pending），
        由调度器 ``outbox.flush`` 按原 seq/id 补发，事件不再丢失；
        原异常照旧抛出，``paper`` / ``risk`` 的既有 catch 语义不变。
        """
        built = self._build_event(
            book,
            kind,
            event,
            event_type=event_type,
            thread=thread,
            actor=actor,
            at=at,
        )
        try:
            self._append_event(kind, built)
        except (OSError, InboxWriteError) as exc:
            self._enqueue_failed(kind, built, exc)
            raise
        return built

    def _build_event(
        self,
        book: object,
        kind: str,
        event: Mapping[str, Any],
        *,
        event_type: str | None = None,
        thread: str | None = None,
        actor: str = "system",
        at: object = None,
    ) -> InboxEvent:
        """校验 + 分配全局 seq + 写 ``event_emitted`` 审计，返回内存事件（**不写文件**）。

        与 :meth:`_append_event` 拆开是为了 outbox：补发只能复用已经分配好的
        seq/id，绝不能重新走 ``next_counter`` 或重复审计。
        """
        if kind not in KIND_FILES:
            raise ValidationError(
                f"未知 inbox kind: {kind!r}（允许: {', '.join(KIND_FILES)}）",
                detail={"field": "kind", "kind": str(kind)},
            )
        if not isinstance(event, Mapping):
            raise ValidationError("event 必须是 dict", detail={"field": "event"})
        book_text = "" if book is None else str(book).strip()
        if len(book_text) > 64:
            raise ValidationError("book 过长（>64 字符）", detail={"field": "book"})

        payload = util.jsonable(dict(event))
        if not isinstance(payload, dict):  # pragma: no cover - jsonable 保证
            raise ValidationError("event 必须是 dict", detail={"field": "event"})
        at_iso = util.to_iso(at if at is not None else payload.get("at"))
        etype = str(event_type or payload.get("type") or kind)
        thread_text = str(thread or _default_thread(kind, book_text, etype, payload, at_iso))
        target = self.path_for(kind)

        with self.db.transaction():
            seq = self.db.next_counter("inbox_seq")
            event_id = f"{kind}-{seq}"
            envelope = _envelope(
                seq=seq,
                event_id=event_id,
                kind=kind,
                etype=etype,
                thread=thread_text,
                at_iso=at_iso,
                book=book_text,
                payload=payload,
            )
            line = util.dumps_line(envelope)
            event_hash = util.sha256_text(line)
            self.audit.append(
                actor,
                "event_emitted",
                "inbox",
                event_id,
                {
                    "kind": kind,
                    "book": book_text,
                    "seq": seq,
                    "type": etype,
                    "file": KIND_FILES[kind],
                    "thread": thread_text,
                    "event_sha256": event_hash,
                },
            )

        return InboxEvent(
            seq=seq,
            event_id=event_id,
            kind=kind,
            type=etype,
            book=book_text,
            thread=thread_text,
            at=at_iso,
            path=str(target),
            payload=payload,
        )

    def _append_event(self, kind: str, event: InboxEvent | Mapping[str, Any]) -> None:
        """只写文件：把一条事件追加进对应 JSONL（**不碰 DB / 不分配 seq**）。

        - ``event`` 是 :class:`InboxEvent`（正常发件路径）→ 由 :meth:`_envelope` 重建
          与 ``_build_event`` 完全一致的信封后写出；
        - ``event`` 是 Mapping（outbox 补发路径，来自 ``payload_json``）→ 原样写出，
          因此 ``seq/id`` 不变、字节与首次写入一致。

        失败：``OSError`` → :class:`InboxWriteError`；超长行等自带异常原样上抛。
        """
        if kind not in KIND_FILES:
            raise ValidationError(
                f"未知 inbox kind: {kind!r}（允许: {', '.join(KIND_FILES)}）",
                detail={"field": "kind", "kind": str(kind)},
            )
        target = self.path_for(kind)
        if isinstance(event, InboxEvent):
            envelope: dict[str, Any] = _envelope(
                seq=event.seq,
                event_id=event.event_id,
                kind=event.kind,
                etype=event.type,
                thread=event.thread,
                at_iso=event.at,
                book=event.book,
                payload=event.payload,
            )
            seq: object = event.seq
            event_id: object = event.event_id
        else:
            if not isinstance(event, Mapping):
                raise ValidationError(
                    "event 必须是 InboxEvent 或 Mapping",
                    detail={"field": "event", "type": type(event).__name__},
                )
            envelope = dict(event)
            seq = envelope.get("seq")
            event_id = envelope.get("id")
        line = util.dumps_line(envelope)
        try:
            _append_line(target, line)
        except OSError as exc:
            raise InboxWriteError(
                f"inbox 追加失败: {target}",
                detail={
                    "seq": seq,
                    "id": event_id,
                    "path": str(target),
                    "error": str(exc),
                },
            ) from exc

    def _enqueue_failed(self, kind: str, event: InboxEvent, error: BaseException) -> int | None:
        """把写失败的事件放进 outbox；outbox 也坏时只记日志，**不掩盖原异常**。

        延迟 import ``outbox``：``outbox`` 会 import ``alerts`` / ``audit``，而
        ``inbox`` 是包内基础模块；顶层互相 import 会成环。
        """
        try:
            from . import outbox

            return outbox.enqueue(self.db, kind, self._envelope(event), error)
        except Exception:  # noqa: BLE001 - 兜底：绝不让“入队失败”覆盖“写文件失败”
            LOGGER.exception(
                "inbox 写失败且 outbox 入队失败 kind=%s id=%s", kind, event.event_id
            )
            return None

    def _envelope(self, event: InboxEvent) -> dict[str, Any]:
        """内存事件 → 完整信封（与 :meth:`_build_event` 写进文件的那一份逐字段一致）。"""
        return _envelope(
            seq=event.seq,
            event_id=event.event_id,
            kind=event.kind,
            etype=event.type,
            thread=event.thread,
            at_iso=event.at,
            book=event.book,
            payload=event.payload,
        )

    # ── 便捷方法（按 Source schema 校验）──
    def emit_risk_events(
        self,
        book: object,
        events: Iterable[Any],
        *,
        actor: str = "system",
        at: object = None,
    ) -> list[int]:
        """把 ``RiskEngine.evaluate`` 的结果批量写成 risk 事件。"""
        seqs: list[int] = []
        for item in events:
            payload = item.to_dict() if hasattr(item, "to_dict") else dict(item)
            internal = str(payload.get("kind") or "")
            risk_kind = RISK_KIND_MAP.get(internal, internal)
            if risk_kind not in RISK_KINDS:
                raise ValidationError(
                    f"risk kind 不合法: {internal!r}（允许: {', '.join(RISK_KINDS)}）",
                    detail={"field": "kind", "kind": internal},
                )
            level = str(payload.get("level") or "")
            if level not in RISK_LEVELS:
                raise ValidationError(
                    f"risk level 不合法: {level!r}（允许: {', '.join(RISK_LEVELS)}）",
                    detail={"field": "level", "level": level},
                )
            event_book = str(payload.get("book") or str(book).strip())
            data: dict[str, Any] = {
                "kind": risk_kind,
                "level": level,
                "metric": internal or risk_kind,
                "value": float(to_decimal(payload.get("value"), "value")),
                "limit": float(to_decimal(payload.get("limit"), "limit")),
                "book": event_book,
            }
            message = payload.get("message") or payload.get("detail")
            if message:
                data["detail"] = str(message)
            if payload.get("ratio") is not None:
                data["ratio"] = float(to_decimal(payload.get("ratio"), "ratio"))
            if payload.get("risk_event_id") is not None:
                data["risk_event_id"] = int(payload["risk_event_id"])
            if payload.get("dedup_key"):
                data["dedup_key"] = str(payload["dedup_key"])
            seqs.append(
                self.emit(
                    book,
                    "risk",
                    data,
                    event_type=f"risk.{risk_kind}",
                    thread=f"risk:{event_book}:{risk_kind}",
                    actor=actor,
                    at=at if at is not None else payload.get("at"),
                )
            )
        return seqs

    def emit_account_event(
        self,
        book: object,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        actor: str = "system",
        at: object = None,
    ) -> int:
        """写 account-paper 事件：``event`` ∈ fill/reject/eod。"""
        event_name = str(event_type)
        if event_name.startswith("account."):
            event_name = event_name.split(".", 1)[1]
        if event_name not in ACCOUNT_EVENTS:
            raise ValidationError(
                f"account event 不合法: {event_name!r}（允许: {', '.join(ACCOUNT_EVENTS)}）",
                detail={"field": "event", "event": event_name},
            )
        data = dict(payload)
        date_value = data.get("date") or util.date_of(
            at if at is not None else data.get("at")
        )
        data["date"] = util.to_date(date_value)
        data["event"] = event_name
        at_iso = util.to_iso(at if at is not None else data.get("at"))
        data["at"] = at_iso
        if event_name in ("fill", "reject"):
            code = str(data.get("code") or "").strip()
            if not code:
                raise ValidationError("fill/reject 事件缺少 code", detail={"field": "code"})
            side = str(data.get("side") or "").strip().lower()
            if side not in ACCOUNT_SIDES:
                raise ValidationError(
                    f"side 不合法: {side!r}（允许: {', '.join(ACCOUNT_SIDES)}）",
                    detail={"field": "side", "side": side},
                )
            data["code"] = code
            data["side"] = side
            for field in ("qty", "price"):
                if data.get(field) is None:
                    raise ValidationError(
                        f"fill/reject 事件缺少 {field}", detail={"field": field}
                    )
                data[field] = float(to_decimal(data[field], field))
        return self.emit(
            book,
            "account",
            data,
            event_type=f"account.{event_name}",
            thread=f"account:{str(book).strip()}:{data['date']}",
            actor=actor,
            at=at_iso,
        )

    def emit_model_event(
        self,
        book: object,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        actor: str = "system",
        at: object = None,
    ) -> int:
        """写 model-monitor 事件：``state`` ∈ breach/recovered。"""
        state = str(event_type)
        if state.startswith("model."):
            state = state.split(".", 1)[1]
        state = str(payload.get("state") or state)
        if state not in MODEL_STATES:
            raise ValidationError(
                f"model state 不合法: {state!r}（允许: {', '.join(MODEL_STATES)}）",
                detail={"field": "state", "state": state},
            )
        metric = str(payload.get("metric") or "")
        if metric not in MODEL_METRICS:
            raise ValidationError(
                f"model metric 不合法: {metric!r}（允许: {', '.join(MODEL_METRICS)}）",
                detail={"field": "metric", "metric": metric},
            )
        strategy = util.require_text(payload.get("strategy"), "strategy", max_len=200)
        data = dict(payload)
        data["state"] = state
        data["metric"] = metric
        data["strategy"] = strategy
        for field in ("value", "threshold"):
            if data.get(field) is None:
                raise ValidationError(
                    f"model 事件缺少 {field}", detail={"field": field}
                )
            data[field] = float(to_decimal(data[field], field))
        at_iso = util.to_iso(at if at is not None else data.get("at"))
        data["at"] = at_iso
        return self.emit(
            book,
            "model",
            data,
            event_type=f"model.{state}",
            thread=f"model:{strategy}:{metric}",
            actor=actor,
            at=at_iso,
        )

    # ── 读取（运维/测试用；DSH Source 自己读文件）──
    def read(self, kind: str) -> list[dict[str, Any]]:
        path = self.path_for(kind)
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        with open(path, encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                text = line.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ValidationError(
                        f"inbox 行不是合法 JSON: {path}:{lineno}",
                        detail={"path": str(path), "line": lineno},
                    ) from exc
                if not isinstance(obj, dict):
                    raise ValidationError(
                        f"inbox 行不是对象: {path}:{lineno}",
                        detail={"path": str(path), "line": lineno},
                    )
                out.append(obj)
        return out

    def read_all(self) -> dict[str, list[dict[str, Any]]]:
        return {kind: self.read(kind) for kind in KIND_FILES}

    def count(self, kind: str) -> int:
        path = self.path_for(kind)
        if not path.exists():
            return 0
        with open(path, encoding="utf-8") as handle:
            return sum(1 for line in handle if line.strip())

    def last_event(self, kind: str) -> dict[str, Any] | None:
        rows = self.read(kind)
        return rows[-1] if rows else None


def _default_thread(
    kind: str, book: str, etype: str, payload: Mapping[str, Any], at_iso: str
) -> str:
    if kind == "risk":
        risk_kind = str(payload.get("kind") or etype.split(".")[-1])
        return f"risk:{book}:{risk_kind}"
    if kind == "account":
        return f"account:{book}:{payload.get('date') or at_iso[:10]}"
    strategy = str(payload.get("strategy") or "") or book
    metric = str(payload.get("metric") or "")
    return f"model:{strategy}:{metric or 'metric'}"


def _envelope(
    *,
    seq: int,
    event_id: str,
    kind: str,
    etype: str,
    thread: str,
    at_iso: str,
    book: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """拼装 Source 信封：业务字段写在顶层，信封字段最后覆盖（不可被业务载荷改写）。

    唯一实现：``_build_event``（写文件）与 outbox 补发（``_append_event`` 收 Mapping）
    都走这里，保证**同一事件两次序列化字节一致**。
    """
    base: dict[str, Any] = {
        # Source 必需字段（业务字段由 payload 覆盖 kind/level/...）
        "seq": seq,
        "id": event_id,
        "schema": INBOX_SCHEMA,
        "source": SOURCE,
        "inbox_kind": kind,
        "type": etype,
        "thread": thread,
        "at": at_iso,
        "book": book,
        "protocol_version": PROTOCOL_VERSION,
    }
    envelope = dict(base)
    envelope.update(payload)
    # 信封字段不可被业务载荷改写，防止 seq/id 冲突导致 Source 游标错乱
    envelope.update(base)
    return envelope


@contextmanager
def _exclusive_lock(path: Path):
    """跨进程文件锁（锁文件，不锁数据文件）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:  # pragma: no cover - 本机是 Windows，POSIX 分支保留
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        locked = True
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _write_locked(path: Path, data: bytes) -> None:
    """**已持锁**前提下的一次 ``O_APPEND`` 写入 + ``fsync``（不取锁、不建目录）。

    拆出来是为了让需要"检查 + 追加"原子化的写者复用同一份写盘实现：
    ``_append_line`` 自己取 ``_inbox.lock``；P6-1 的 human-chat 回复
    （``human_replies.py``）要在同一把锁里先做幂等检查再写，而
    ``msvcrt.locking`` 的锁**不可重入**（同进程再开一个句柄会阻塞），
    所以那把锁只能由调用方持一次。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, 0o644)
    try:
        written = os.write(fd, data)
        if written != len(data):
            raise OSError(f"写入不完整：{written}/{len(data)} 字节")
        os.fsync(fd)
    finally:
        os.close(fd)


def _append_line(path: Path, line: str) -> None:
    """单行原子追加：锁文件 → O_APPEND 单次 write → flush/fsync。"""
    data = (line + "\n").encode("utf-8")
    if len(data) > _MAX_LINE_BYTES:
        raise InboxWriteError(
            f"inbox 单行超过 {_MAX_LINE_BYTES} 字节", detail={"path": str(path)}
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    # 单个目录级锁文件：所有 kind 共用一把锁；Source 只读 *.jsonl，忽略它。
    lock_path = path.parent / "_inbox.lock"
    with _exclusive_lock(lock_path):
        _write_locked(path, data)


__all__ = [
    "ACCOUNT_EVENTS",
    "ACCOUNT_SIDES",
    "INBOX_SCHEMA",
    "KIND_FILES",
    "MODEL_METRICS",
    "MODEL_STATES",
    "PROTOCOL_VERSION",
    "RISK_KIND_MAP",
    "RISK_KINDS",
    "RISK_LEVELS",
    "SOURCE",
    "CompanyInbox",
]
