# -*- coding: utf-8 -*-
"""P6-1 人工决策闭环：驾驶舱把"待决"回复的答案写回 DSH ``human-chat`` Source。

数据流（与 fork 的 ``src/sources/reply-outbox.ts`` / ``src/sources/human-chat.ts`` 对齐）::

    DSH 工单（kind=attention，停在 person/answer 等人决定）
        │ reply-outbox Channel
        ▼
    <inbox>/replies.jsonl          {at, source, conversation, thread?, kind, ticket_id?, role?, text, id}
        │ 驾驶舱点"回答" → POST /api/company/replies/human
        ▼
    <inbox>/human-chat.jsonl       本模块追加（seq/id/at/conversation/sender/text/addressed/reply_to[/thread][/ticket_id]）
        │ human-chat Source tail（cursor=seq）
        ▼
    工单按 ``reply_to`` 继续（``human-chat`` 的 ``repliesTo`` 指回原消息 id）

本模块只做三件事：**找原回复 → 判断能不能答 → 追加一行 + 写审计**。

语义（与 README §5.10 同一份口径）：

1. ``reply_to`` 必须能在 ``replies.jsonl`` 的**尾窗**（默认末尾 512KB，与
   ``GET /api/company/replies`` 同口径）里找到；找不到 → ``ValidationError``
   （``detail.reason == "unknown_reply"``）。
2. 只允许回答 ``kind == "attention"`` 的回复（缺 ``kind`` 的旧行也拒绝，
   ``reason == "not_attention"``）。``kind=`` 参数可配（``None`` = 不校验），
   默认严格。
3. **幂等**：``human-chat.jsonl`` 里已有 ``reply_to`` 相同的行 →
   :class:`AlreadyAnsweredError`（HTTP 409），并把已有行放进 ``detail["item"]``。
   检查在目录级 ``_inbox.lock`` 内**再做一次**（"检查 + 追加"原子化），
   所以两个并发请求也只会写出**一行**。
4. ``text``：strip 后 1..4000 字符；空/超长 → ``ValidationError``。
5. 行：``seq`` 取 DB 的全局计数器 ``inbox_seq``（与 risk/account/model 事件共享，
   天然单调），``id = human-<seq>-<ts_ms>``，``at`` 是 **UTC** ISO-8601（毫秒），
   ``addressed`` 恒 ``true``（人在回答 = 明确 @ 智能体）。``thread`` / ``ticket_id``
   只在原回复里有的时候才写（照抄，不改写；``thread`` 是完整线程 key，
   如 ``risk-monitor:risk:alpha:concentration``）。
6. **写盘顺序：先追加 JSONL，后写审计**。本模块没有 outbox 兜底（人工动作由人重试），
   所以宁可"行在、审计失败"也不写一条"审计说答了、文件里没有"的记录；
   写盘失败 → :class:`InboxWriteError`（HTTP 503，可重试），``seq`` 留空洞
   （与 inbox 的"空洞但绝不重复"语义一致）。
7. 审计 ``action="human_reply"``、``actor=sender``、``object_type="human_chat"``、
   ``object_id=<行 id>``；payload 含 reply_to / inbox_line_id / text_sha256 / kind
   （审计只落摘要，见 ``audit.py``）。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import util
from .audit import AuditLog
from .errors import CompanyError, InboxWriteError, ValidationError
from .inbox import _MAX_LINE_BYTES, _exclusive_lock, _write_locked

LOGGER = logging.getLogger(__name__)

#: human-chat Source 的 kind / 文件名（fork ``src/sources/human-chat.ts`` 的 ``SOURCE`` / ``FILE``）。
HUMAN_CHAT_KIND = "human-chat"
HUMAN_CHAT_FILE = "human-chat.jsonl"
#: reply-outbox 写的回复文件（fork ``src/sources/reply-outbox.ts`` 的 ``REPLIES_FILE``）。
REPLIES_FILE = "replies.jsonl"

#: 目录级锁文件名（与 ``inbox._append_line`` 是同一把锁：一个收件目录只有一把）。
LOCK_FILE = "_inbox.lock"

#: 尾窗：只读 ``replies.jsonl`` 末尾 512KB（与 ``GET /api/company/replies`` 一致）。
TAIL_BYTES = 512 * 1024

TEXT_MAX = 4000
SENDER_MAX = 100
SENDER_NAME_MAX = 100
REPLY_TO_MAX = 200
DEFAULT_SENDER = "desktop"
DEFAULT_SENDER_NAME = "公司驾驶舱"

#: human-chat.jsonl 的路径覆盖（与 ``SC_COMPANY_REPLIES`` 同层语义）。
HUMAN_CHAT_ENV = "SC_COMPANY_HUMAN_CHAT"
#: inbox 目录（与 ``backend.company.db.INBOX_ENV`` 同名；这里用字面量避免导入期 IO）。
INBOX_ENV = "SC_COMPANY_INBOX"
#: replies.jsonl 的路径覆盖（与 ``backend.api.blueprints.company.REPLIES_ENV`` 同名）。
REPLIES_ENV = "SC_COMPANY_REPLIES"

#: 审计 action / object_type（README §6 的 action 清单同步收录）。
AUDIT_ACTION = "human_reply"
AUDIT_OBJECT_TYPE = "human_chat"


class AlreadyAnsweredError(CompanyError):
    """该 attention 回复已经有人回答过（``human-chat.jsonl`` 已有同 ``reply_to`` 的行）。

    ``detail`` 里带 ``item``（已有的那一行，字段原样）与 ``reply_to``；
    HTTP 层映射 409 ``company_already_answered``。
    """

    code = "already_answered"


@dataclass(frozen=True)
class HumanReply:
    """写进 ``human-chat.jsonl`` 的一行（API 的 ``item`` 就是它的字段）。"""

    id: str
    at: str
    conversation: str
    thread: str
    text: str
    sender: str
    sender_name: str
    reply_to: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "conversation": self.conversation,
            "thread": self.thread,
            "text": self.text,
            "sender": self.sender,
            "sender_name": self.sender_name,
            "reply_to": self.reply_to,
        }


# ── 路径解析（显式参数 → 环境变量 → 默认）──
def resolve_inbox_dir(inbox_dir=None) -> Path:
    """inbox 目录：显式 ``inbox_dir`` → ``SC_COMPANY_INBOX`` → ``<repo>/data/company_inbox``。

    与 ``backend.company.first_run.resolve_inbox_dir`` 同一优先级（这里不 import
    ``first_run``，避免为一个 6 行逻辑把 P2 的大模块拖进导入链）。
    """
    if inbox_dir is not None:
        return Path(inbox_dir).expanduser().absolute()
    configured = (os.environ.get(INBOX_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    from .db import DEFAULT_DB_PATH  # 延迟导入：导入期不做 IO、不建目录

    return DEFAULT_DB_PATH.parent / "company_inbox"


def resolve_human_chat_path(inbox_dir=None, *, default_dir=None) -> Path:
    """``human-chat.jsonl`` 的完整路径。

    优先级：显式 ``inbox_dir`` → ``SC_COMPANY_HUMAN_CHAT``（直接给文件）→
    ``SC_COMPANY_INBOX`` → ``default_dir``（缺省 ``data/company_inbox``）。
    """
    if inbox_dir is not None:
        return resolve_inbox_dir(inbox_dir) / HUMAN_CHAT_FILE
    explicit = (os.environ.get(HUMAN_CHAT_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser().absolute()
    base = resolve_inbox_dir() if default_dir is None else resolve_inbox_dir(default_dir)
    return base / HUMAN_CHAT_FILE


def resolve_replies_path(inbox_dir=None, *, default_dir=None) -> Path:
    """``replies.jsonl`` 的完整路径。

    优先级：显式 ``inbox_dir`` → ``SC_COMPANY_REPLIES``（直接给文件）→
    ``SC_COMPANY_INBOX`` → ``default_dir``。
    """
    if inbox_dir is not None:
        return resolve_inbox_dir(inbox_dir) / REPLIES_FILE
    explicit = (os.environ.get(REPLIES_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser().absolute()
    base = resolve_inbox_dir() if default_dir is None else resolve_inbox_dir(default_dir)
    return base / REPLIES_FILE


def _as_path(value, field: str) -> Path:
    """把 path 类参数归一成绝对 ``Path``；空/非路径类型 → ValidationError。"""
    if value is None or str(value).strip() == "":
        raise ValidationError(f"{field} 不能为空", detail={"field": field})
    return Path(str(value)).expanduser().absolute()


# ── 读（坏行跳过；尾窗或全文件）──
def _read_lines(path: Path, *, tail_bytes: int | None) -> list[str]:
    """按行读文本；``tail_bytes`` 非 None 时只读末尾窗口。

    尾窗起点若落在行中间，丢掉被截断的半行（与 ``/api/company/replies`` 同做法）。
    文件不存在 → ``OSError``（由调用方决定是 "空" 还是 "未知回复"）。
    """
    if tail_bytes is None:
        with path.open("rb") as handle:
            raw = handle.read()
    else:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - int(tail_bytes))
            handle.seek(start)
            raw = handle.read()
        if start > 0:
            newline = raw.find(b"\n")
            raw = b"" if newline < 0 else raw[newline + 1:]
    return raw.decode("utf-8", "replace").splitlines()


def _iter_objects(lines: list[str]):
    """逐行 ``json.loads``；坏行/非对象跳过（不抛，Source 的容错口径）。"""
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except (ValueError, TypeError) as exc:
            LOGGER.debug("跳过坏行（不是 JSON）: %s", exc)
            continue
        if isinstance(item, dict):
            yield item
        else:
            LOGGER.debug("跳过坏行（不是对象）: %s", type(item).__name__)


def find_reply(
    reply_to: str,
    *,
    path=None,
    inbox_dir=None,
    tail_bytes: int = TAIL_BYTES,
) -> dict[str, Any] | None:
    """在 ``replies.jsonl`` 的尾窗里按 ``id`` 找原回复（最新的一条优先）。

    找不到 / 文件不存在 / 尾窗里没有 → ``None``（调用方报 ``unknown_reply``）。
    """
    target = _as_path(path, "path") if path is not None else resolve_replies_path(inbox_dir)
    try:
        lines = _read_lines(target, tail_bytes=tail_bytes)
    except OSError:
        return None
    for item in reversed(list(_iter_objects(lines))):
        if str(item.get("id") or "") == reply_to:
            return item
    return None


def find_human_reply(
    reply_to: str, *, path=None, inbox_dir=None
) -> dict[str, Any] | None:
    """查 ``human-chat.jsonl`` 里是否已有人回答过该 ``reply_to``（**全文件**扫描）。

    幂等检查读全文件而不是尾窗：漏掉一条旧行就会写出重复答案，代价比多读几 MB 大。
    """
    target = _as_path(path, "path") if path is not None else resolve_human_chat_path(inbox_dir)
    try:
        lines = _read_lines(target, tail_bytes=None)
    except OSError:
        return None
    for item in _iter_objects(lines):
        if str(item.get("reply_to") or "") == reply_to:
            return item
    return None


def list_human_replies(
    inbox_dir=None, limit: int = 50, *, path=None
) -> list[dict[str, Any]]:
    """读 ``human-chat.jsonl`` 尾部：倒序（最新在前）、最多 ``limit`` 条。

    - 文件不存在 / 目录不可读 → ``[]``（只读接口不把"还没人答过"变成错误）；
    - 坏行（非 JSON / 非对象 / 空行）跳过；行内字段**原样返回**；
    - 只读末尾 :data:`TAIL_BYTES`（512KB），比窗口更旧的行读不到（见 README §10.6）。
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidationError("limit 必须是正整数", detail={"field": "limit"})
    target = _as_path(path, "path") if path is not None else resolve_human_chat_path(inbox_dir)
    try:
        lines = _read_lines(target, tail_bytes=TAIL_BYTES)
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for item in reversed(list(_iter_objects(lines))):
        items.append(item)
        if len(items) >= limit:
            break
    return items


# ── 写 ──
def _utc_at_and_ms(value=None) -> tuple[str, int]:
    """``at``（UTC ISO-8601、毫秒）与同一时刻的 epoch 毫秒（拼 ``id``）。

    ``round`` 而不是 ``int``：epoch 毫秒是浮点乘出来的，截断可能少 1ms，
    而 ``id`` 里的毫秒必须与 ``at`` 字面一致（驾驶舱会拿两者对账）。
    """
    moment = datetime.now(timezone.utc) if value is None else util.to_datetime(value)
    utc = moment.astimezone(timezone.utc)
    return utc.isoformat(timespec="milliseconds"), int(round(utc.timestamp() * 1000))


def _normalize_text(value) -> str:
    """回答正文：必须是字符串，strip 后 1..:data:`TEXT_MAX` 字符。"""
    if not isinstance(value, str):
        raise ValidationError(
            "text 必须是字符串",
            detail={"field": "text", "reason": "text_type", "type": type(value).__name__},
        )
    text = value.strip()
    if not text:
        raise ValidationError(
            "text 不能为空", detail={"field": "text", "reason": "text_empty"}
        )
    if len(text) > TEXT_MAX:
        raise ValidationError(
            f"text 过长（>{TEXT_MAX} 字符）",
            detail={"field": "text", "reason": "text_too_long", "max": TEXT_MAX},
        )
    return text


def _conversation_of(item: Mapping[str, Any], thread: str) -> str:
    """原回复的 ``conversation``；空时按 thread key 回退（去掉 ``<source>:`` 前缀）。

    fork 的 ``replyLine`` 写的是 Channel 地址里的 conversation（inbox 没显式给时
    回退成 thread id），所以正常不会为空；这里只是不让一行缺字段把 human-chat
    的 zod 校验（``conversation: min(1)``）整行打掉。
    """
    conversation = str(item.get("conversation") or "").strip()
    if conversation:
        return conversation
    if thread:
        _, _, remainder = thread.partition(":")
        return remainder or thread
    raise ValidationError(
        "原回复缺少 conversation，无法写回 human-chat",
        detail={"field": "conversation", "reason": "missing_conversation"},
    )


def _audit_payload(
    *,
    reply_to: str,
    line_id: str,
    seq: int,
    text: str,
    kind: str,
    conversation: str,
    thread: str,
) -> dict[str, Any]:
    """``human_reply`` 审计的 payload（**只落摘要**，原文见 human-chat.jsonl）。"""
    return {
        "reply_to": reply_to,
        "inbox_line_id": line_id,
        "text_sha256": util.sha256_text(text),
        "kind": kind,
        "seq": int(seq),
        "conversation": conversation,
        "thread": thread,
        "file": HUMAN_CHAT_FILE,
    }


def _append_guarded(path: Path, data: bytes, reply_to: str) -> dict[str, Any] | None:
    """持 ``_inbox.lock`` 完成「幂等复查 + 单次 O_APPEND 写入」。

    返回 ``None`` 表示这一行由本次调用写入；返回 dict 表示锁内复查发现
    ``reply_to`` 已经有行了（本次不写，由调用方转 409）。锁/目录/写盘任一
    ``OSError`` → :class:`InboxWriteError`（HTTP 503，可重试）。
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive_lock(path.parent / LOCK_FILE):
            existing = find_human_reply(reply_to, path=path)
            if existing is not None:
                return existing
            _write_locked(path, data)
    except OSError as exc:
        raise InboxWriteError(
            f"human-chat 追加失败: {path}",
            detail={"path": str(path), "reply_to": reply_to, "error": str(exc)},
        ) from exc
    return None


def _already(reply_to: str, item: Mapping[str, Any], path: Path) -> AlreadyAnsweredError:
    return AlreadyAnsweredError(
        f"该回复已有回答（reply_to={reply_to}），不重复写入",
        detail={"reply_to": reply_to, "item": dict(item), "human_chat": str(path)},
    )


def _last_seq_in_file(path: Path) -> int:
    """human-chat.jsonl 里已有的最大 seq（没有则 0）。

    DSH 的 inbox Source 以「文件内已消费的最大 seq」为游标（fork ``src/sources/inbox.ts``：
    ``if (event.seq <= after) continue``）。如果历史/导入行用了更大的 seq（例如 Q2 验收
    用时间戳 1.79e12，而公司库计数器只有 28），新写入的小 seq 会被当成旧行永久跳过。
    因此新行的 seq 必须大于文件里已有的最大 seq。
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    best = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line).get("seq")
        except (ValueError, AttributeError):
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            best = max(best, value)
    return best


def append_human_reply(
    db,
    *,
    reply_to: str,
    text: str,
    sender: str = DEFAULT_SENDER,
    sender_name: str = DEFAULT_SENDER_NAME,
    kind: str | None = "attention",
    inbox_dir=None,
    replies_path=None,
    human_chat_path=None,
    at=None,
) -> dict[str, Any]:
    """把驾驶舱的一条人工回答写进 ``human-chat.jsonl``，返回 ``{item, already, seq, ...}``。

    参数：

    - ``db``：``CompanyDB``（用它的 ``inbox_seq`` 计数器与审计表）；
    - ``reply_to``：要回答的 ``replies.jsonl`` 行的 ``id``（必须还在尾窗里）；
    - ``text``：回答正文（strip 后 1..4000 字符）；
    - ``sender`` / ``sender_name``：DSH 侧的发送者 id / 展示名（默认
      ``desktop`` / ``公司驾驶舱``）；
    - ``kind``：**要求**原回复的 ``kind`` 等于它（默认 ``attention``；``None``
      关闭校验）；
    - ``inbox_dir`` / ``replies_path`` / ``human_chat_path``：路径覆盖（测试/运维）；
    - ``at``：时间注入（缺省取当前 UTC）。

    异常（全部 ``CompanyError`` 子类，HTTP 层按 §5.10 映射）：

    - ``ValidationError``（reason = ``unknown_reply`` / ``not_attention`` /
      ``text_*`` / ``missing_conversation``）→ 400；
    - :class:`AlreadyAnsweredError` → 409（``detail["item"]`` 是已有行）；
    - ``InboxWriteError`` → 503（可重试；``seq`` 留空洞）。
    """
    reply_to_text = util.require_text(reply_to, "reply_to", max_len=REPLY_TO_MAX)
    text_text = _normalize_text(text)
    sender_text = util.require_text(sender, "sender", max_len=SENDER_MAX)
    sender_name_text = "" if sender_name is None else str(sender_name).strip()
    if len(sender_name_text) > SENDER_NAME_MAX:
        raise ValidationError(
            f"sender_name 过长（>{SENDER_NAME_MAX} 字符）",
            detail={"field": "sender_name"},
        )

    inbox = resolve_inbox_dir(inbox_dir) if inbox_dir is not None else Path(db.inbox_dir)
    # 显式 inbox_dir 优先于环境变量（测试/嵌入方给了目录就按它走）；
    # 只给 db 时才让 SC_COMPANY_HUMAN_CHAT / SC_COMPANY_REPLIES 说话。
    if replies_path is not None:
        source_path = _as_path(replies_path, "replies_path")
    elif inbox_dir is not None:
        source_path = resolve_replies_path(inbox_dir)
    else:
        source_path = resolve_replies_path(default_dir=inbox)
    if human_chat_path is not None:
        target = _as_path(human_chat_path, "human_chat_path")
    elif inbox_dir is not None:
        target = resolve_human_chat_path(inbox_dir)
    else:
        target = resolve_human_chat_path(default_dir=inbox)

    source = find_reply(reply_to_text, path=source_path)
    if source is None:
        raise ValidationError(
            f"unknown_reply: replies.jsonl 尾窗里找不到 id={reply_to_text!r}",
            detail={
                "field": "reply_to",
                "reason": "unknown_reply",
                "reply_to": reply_to_text,
                "replies": str(source_path),
                "tail_bytes": TAIL_BYTES,
            },
        )

    source_kind = str(source.get("kind") or "")
    if kind is not None and source_kind != str(kind):
        raise ValidationError(
            f"not_attention: 只能回答 kind={kind!r} 的回复（本条 kind={source_kind or '缺失'}）",
            detail={
                "field": "kind",
                "reason": "not_attention",
                "kind": source_kind or None,
                "required": str(kind),
                "reply_to": reply_to_text,
            },
        )

    thread_text = str(source.get("thread") or "").strip()
    conversation_text = _conversation_of(source, thread_text)
    ticket_id = str(source.get("ticket_id") or "").strip()

    # 预检查（不取锁）：常见路径是"重复点击"，不该为它消耗一个全局 seq。
    existing = find_human_reply(reply_to_text, path=target)
    if existing is not None:
        raise _already(reply_to_text, existing, target)

    with db.transaction():
        counter_seq = int(db.next_counter("inbox_seq"))
    # 见 _last_seq_in_file 的说明：游标是文件内最大 seq，新行必须越过历史更大值。
    file_seq = _last_seq_in_file(target)
    seq = counter_seq if counter_seq > file_seq else file_seq + 1
    at_iso, ts_ms = _utc_at_and_ms(at)
    line_id = f"human-{seq}-{ts_ms}"

    line: dict[str, Any] = {
        "seq": seq,
        "id": line_id,
        "at": at_iso,
        "conversation": conversation_text,
        "sender": sender_text,
        "text": text_text,
        "addressed": True,
        "reply_to": reply_to_text,
    }
    if sender_name_text:
        line["sender_name"] = sender_name_text
    if thread_text:
        line["thread"] = thread_text
    if ticket_id:
        line["ticket_id"] = ticket_id

    data = (util.dumps_line(line) + "\n").encode("utf-8")
    if len(data) > _MAX_LINE_BYTES:  # pragma: no cover - 4000 字符远小于 256KB
        raise InboxWriteError(
            f"human-chat 单行超过 {_MAX_LINE_BYTES} 字节", detail={"path": str(target)}
        )

    # 锁内复查：并发两请求只有一个能写（另一个走 409）。
    raced = _append_guarded(target, data, reply_to_text)
    if raced is not None:
        raise _already(reply_to_text, raced, target)

    audit_entry = AuditLog(db).append(
        sender_text,
        AUDIT_ACTION,
        AUDIT_OBJECT_TYPE,
        line_id,
        _audit_payload(
            reply_to=reply_to_text,
            line_id=line_id,
            seq=seq,
            text=text_text,
            kind=source_kind,
            conversation=conversation_text,
            thread=thread_text,
        ),
    )

    return {
        "item": HumanReply(
            id=line_id,
            at=at_iso,
            conversation=conversation_text,
            thread=thread_text,
            text=text_text,
            sender=sender_text,
            sender_name=sender_name_text,
            reply_to=reply_to_text,
        ).to_dict(),
        "already": False,
        "seq": seq,
        "id": line_id,
        "audit_id": int(audit_entry.audit_id),
        "path": str(target),
    }


__all__ = [
    "AUDIT_ACTION",
    "AUDIT_OBJECT_TYPE",
    "AlreadyAnsweredError",
    "DEFAULT_SENDER",
    "DEFAULT_SENDER_NAME",
    "HUMAN_CHAT_ENV",
    "HUMAN_CHAT_FILE",
    "HUMAN_CHAT_KIND",
    "HumanReply",
    "LOCK_FILE",
    "REPLIES_FILE",
    "TAIL_BYTES",
    "TEXT_MAX",
    "append_human_reply",
    "find_human_reply",
    "find_reply",
    "list_human_replies",
    "resolve_human_chat_path",
    "resolve_inbox_dir",
    "resolve_replies_path",
]
