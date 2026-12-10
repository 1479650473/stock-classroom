# -*- coding: utf-8 -*-
"""P6-1 测试：人工决策闭环（驾驶舱回答 → ``human-chat`` Source）的 unittest（纯标准库）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_p6 -v

约定：

- 公司库与 inbox 一律**临时目录**（绝不打开仓库 ``data/company.db``、绝不写
  ``data/company_inbox``）；
- 不依赖真实 DSH：直接读 ``replies.jsonl`` / ``human-chat.jsonl`` 两个 JSONL
  验证契约（行格式、seq、幂等、尾窗、审计）；
- 写盘失败用 ``mock.patch.object(human_replies, "_write_locked", side_effect=OSError)``
  模拟（磁盘满/权限），不真的把目录弄坏；
- 并发用例用两个线程 + ``threading.Barrier`` 抢同一把 ``_inbox.lock``。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from backend.company import CompanyDB, CompanyInbox
from backend.company import human_replies
from backend.company.audit import AuditLog
from backend.company.errors import InboxWriteError, ValidationError
from backend.company import util

REPLY_AT = "2026-11-04T05:00:00.000+00:00"
#: 让旧行掉出 512KB 尾窗的填充量（空行也算字节）。
TAIL_FILLER = "\n" * 700_000


def reply_line(identifier: str, *, drop: tuple[str, ...] = (), **overrides) -> dict:
    """一条 replies.jsonl 行（默认 attention；``drop`` 用来模拟缺字段的旧行）。"""
    line = {
        "at": REPLY_AT,
        "source": "risk-monitor",
        "conversation": f"risk:alpha:{identifier}",
        "thread": f"risk-monitor:risk:alpha:{identifier}",
        "kind": "attention",
        "text": f"需要你决定：{identifier}",
        "id": f"reply-{identifier}",
    }
    line.update(overrides)
    for key in drop:
        line.pop(key, None)
    return line


class HumanRepliesCase(unittest.TestCase):
    """每个用例一个临时 DB + inbox；环境变量不参与（全部显式传目录）。"""

    ENV_KEYS = (
        human_replies.HUMAN_CHAT_ENV,
        human_replies.INBOX_ENV,
        human_replies.REPLIES_ENV,
    )

    def setUp(self) -> None:
        self._saved_env = {key: os.environ.pop(key, None) for key in self.ENV_KEYS}
        self.addCleanup(self._restore_env)
        temporary = tempfile.TemporaryDirectory(prefix="company-p6-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inbox = self.root / "inbox"
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.inbox)
        self.addCleanup(self.db.close)
        self.replies = self.inbox / "replies.jsonl"
        self.human = self.inbox / "human-chat.jsonl"
        package_logger = logging.getLogger("backend.company")
        previous = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous)

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ── 小工具 ──
    def write_replies(self, *lines) -> None:
        self.inbox.mkdir(parents=True, exist_ok=True)
        with self.replies.open("w", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write((line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)) + "\n")

    def append_replies(self, *lines) -> None:
        with self.replies.open("a", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write((line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)) + "\n")

    def answer(self, reply_to: str = "reply-1", text: str = "按 60% 执行", **kwargs):
        return human_replies.append_human_reply(
            self.db, reply_to=reply_to, text=text, inbox_dir=self.inbox, **kwargs
        )

    def human_lines(self) -> list[dict]:
        if not self.human.exists():
            return []
        return [
            json.loads(text)
            for text in self.human.read_text(encoding="utf-8").splitlines()
            if text.strip()
        ]

    def human_raw(self) -> str:
        return self.human.read_text(encoding="utf-8") if self.human.exists() else ""

    # ── 断言小工具 ──
    def assert_reason(self, reason: str, call, **kwargs) -> ValidationError:
        with self.assertRaises(ValidationError) as ctx:
            call(**kwargs)
        self.assertEqual(ctx.exception.detail.get("reason"), reason)
        return ctx.exception


# ══════════════════════════════════════════════════════════════════
# 1) 行格式 / seq / 追加语义
# ══════════════════════════════════════════════════════════════════
class AppendLineTest(HumanRepliesCase):
    def test_line_has_the_human_chat_fields(self) -> None:
        self.write_replies(reply_line("1", ticket_id="T-7"))
        result = self.answer("reply-1", text="  按 60% 执行，明天开盘卖  ")
        self.assertFalse(result["already"])

        lines = self.human_lines()
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line["seq"], result["seq"])
        self.assertEqual(line["id"], result["id"])
        self.assertRegex(line["id"], r"^human-\d+-\d+$")
        self.assertTrue(line["id"].startswith(f"human-{line['seq']}-"))
        self.assertEqual(line["conversation"], "risk:alpha:1")
        self.assertEqual(line["thread"], "risk-monitor:risk:alpha:1")
        self.assertEqual(line["reply_to"], "reply-1")
        self.assertIs(line["addressed"], True)
        self.assertEqual(line["sender"], "desktop")
        self.assertEqual(line["sender_name"], "公司驾驶舱")
        self.assertEqual(line["text"], "按 60% 执行，明天开盘卖")
        self.assertEqual(line["ticket_id"], "T-7")

        # item 是 HumanReply 的 8 个字段（行里的 seq/ticket_id 不进 item）
        self.assertEqual(
            set(result["item"]),
            {"id", "at", "conversation", "thread", "text", "sender", "sender_name", "reply_to"},
        )
        self.assertEqual(result["item"]["text"], line["text"])

    def test_seq_exceeds_legacy_larger_seq_in_file(self) -> None:
        """历史/导入行可能带更大的 seq（Q2 验收用时间戳）；新行必须越过它。

        DSH inbox Source 以文件内已消费的最大 seq 为游标（``event.seq <= after`` 跳过），
        新行 seq 若小于历史最大值会被永久跳过。
        """
        self.write_replies(reply_line("1"))
        self.human.parent.mkdir(parents=True, exist_ok=True)
        legacy = {
            "seq": 1_793_658_169_752, "id": "q2-hc-old", "at": "2026-11-02T22:14:29+00:00",
            "conversation": "pm-dm", "sender": "pm", "text": "old", "addressed": True,
        }
        self.human.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        result = self.answer("reply-1")
        self.assertGreater(result["seq"], legacy["seq"])
        lines = self.human_lines()
        self.assertEqual(lines[-1]["seq"], result["seq"])
        self.assertGreater(lines[-1]["seq"], lines[0]["seq"])

    def test_at_is_utc_iso_and_matches_id_milliseconds(self) -> None:
        self.write_replies(reply_line("1"))
        result = self.answer("reply-1", at="2026-11-04T05:06:07.890+00:00")
        moment = datetime.fromisoformat(result["item"]["at"])
        self.assertEqual(moment.utcoffset().total_seconds(), 0)
        self.assertEqual(moment.microsecond, 890000)
        self.assertEqual(
            result["id"],
            f"human-{result['seq']}-{round(moment.timestamp() * 1000)}",
            "id 里的毫秒必须与 at 一致",
        )

    def test_seq_is_the_global_inbox_counter(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        inbox = CompanyInbox(self.db)
        inbox.emit(
            "alpha",
            "risk",
            {"kind": "drawdown", "level": "watch", "metric": "maxDrawdown",
             "value": 0.1, "limit": 0.2},
        )
        first = self.answer("reply-1", text="第一条")
        second = self.answer("reply-2", text="第二条")
        self.assertEqual((first["seq"], second["seq"]), (2, 3))
        self.assertEqual(self.db.get_counter("inbox_seq"), 3)
        self.assertEqual([line["seq"] for line in self.human_lines()], [2, 3])

    def test_append_keeps_previous_lines_and_uses_the_directory_lock(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        self.answer("reply-1", text="第一条")
        before = self.human_raw()
        self.answer("reply-2", text="第二条")
        after = self.human_raw()
        self.assertTrue(after.startswith(before), "第二行必须是追加，不能覆盖第一行")
        self.assertEqual(len(self.human_lines()), 2)
        self.assertTrue((self.inbox / human_replies.LOCK_FILE).exists(), "应使用共享的 _inbox.lock")

    def test_creates_missing_directories(self) -> None:
        self.write_replies(reply_line("1"))
        nested = self.root / "deep" / "nested" / "human-chat.jsonl"
        self.answer("reply-1", human_chat_path=nested)
        self.assertTrue(nested.exists())
        self.assertEqual(json.loads(nested.read_text(encoding="utf-8"))["reply_to"], "reply-1")

    def test_thread_and_ticket_are_omitted_when_absent(self) -> None:
        self.write_replies(reply_line("1", drop=("thread", "ticket_id")))
        result = self.answer("reply-1")
        line = self.human_lines()[0]
        self.assertNotIn("thread", line)
        self.assertNotIn("ticket_id", line)
        self.assertEqual(result["item"]["thread"], "")
        # conversation 原样来自 replies 行（不因缺 thread 而丢）
        self.assertEqual(line["conversation"], "risk:alpha:1")

    def test_blank_sender_name_is_omitted(self) -> None:
        self.write_replies(reply_line("1"))
        self.answer("reply-1", sender="alice", sender_name="   ")
        line = self.human_lines()[0]
        self.assertEqual(line["sender"], "alice")
        self.assertNotIn("sender_name", line)


# ══════════════════════════════════════════════════════════════════
# 2) 校验：unknown_reply / not_attention / text / conversation
# ══════════════════════════════════════════════════════════════════
class ValidationTest(HumanRepliesCase):
    def test_unknown_reply(self) -> None:
        self.write_replies(reply_line("1"))
        error = self.assert_reason("unknown_reply", self.answer, reply_to="reply-nope")
        self.assertEqual(error.detail["field"], "reply_to")
        self.assertEqual(error.detail["tail_bytes"], 512 * 1024)
        self.assertFalse(self.human.exists(), "校验失败不能落盘")
        self.assertEqual(AuditLog(self.db).count(), 0, "校验失败不能写审计")

    def test_unknown_reply_when_file_is_missing(self) -> None:
        error = self.assert_reason("unknown_reply", self.answer, reply_to="reply-1")
        self.assertIn("replies.jsonl", error.message)

    def test_reply_must_be_attention(self) -> None:
        self.write_replies(
            reply_line("result", kind="result"),
            reply_line("ack", kind="acknowledgement"),
            reply_line("old", drop=("kind",)),
            reply_line("bogus", kind="pending"),
        )
        for identifier in ("result", "ack", "old", "bogus"):
            with self.subTest(identifier=identifier):
                error = self.assert_reason(
                    "not_attention", self.answer, reply_to=f"reply-{identifier}"
                )
                self.assertEqual(error.detail["required"], "attention")
                self.assertFalse(self.human.exists())

    def test_kind_gate_can_be_disabled(self) -> None:
        self.write_replies(reply_line("result", kind="result"))
        result = self.answer("reply-result", text="结论也照答", kind=None)
        self.assertEqual(result["item"]["reply_to"], "reply-result")
        self.assertEqual(len(self.human_lines()), 1)

    def test_empty_text_is_rejected(self) -> None:
        self.write_replies(reply_line("1"))
        for text in ("", "   ", "\n\t "):
            with self.subTest(text=repr(text)):
                self.assert_reason("text_empty", self.answer, text=text)
        self.assertFalse(self.human.exists())

    def test_text_length_bounds(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        error = self.assert_reason("text_too_long", self.answer, reply_to="reply-1",
                                   text="x" * 4001)
        self.assertEqual(error.detail["max"], 4000)
        result = self.answer("reply-2", text="y" * 4000)
        self.assertEqual(len(result["item"]["text"]), 4000, "4000 字符是允许的上界")

    def test_non_string_text_is_rejected(self) -> None:
        self.write_replies(reply_line("1"))
        self.assert_reason("text_type", self.answer, text=123)

    def test_empty_reply_to_is_rejected(self) -> None:
        self.write_replies(reply_line("1"))
        with self.assertRaises(ValidationError) as ctx:
            self.answer("")
        self.assertEqual(ctx.exception.detail["field"], "reply_to")

    def test_conversation_falls_back_to_thread(self) -> None:
        self.write_replies(reply_line("1", drop=("conversation",)))
        self.answer("reply-1")
        self.assertEqual(self.human_lines()[0]["conversation"], "risk:alpha:1")

    def test_missing_conversation_and_thread_is_rejected(self) -> None:
        self.write_replies(reply_line("1", drop=("conversation", "thread")))
        self.assert_reason("missing_conversation", self.answer, reply_to="reply-1")

    def test_ancient_reply_outside_the_tail_window_is_unknown(self) -> None:
        self.inbox.mkdir(parents=True, exist_ok=True)
        with self.replies.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(reply_line("old"), ensure_ascii=False) + "\n")
            handle.write(TAIL_FILLER)  # 把 old 挤出 512KB 尾窗
            handle.write(json.dumps(reply_line("fresh"), ensure_ascii=False) + "\n")
        self.assert_reason("unknown_reply", self.answer, reply_to="reply-old")
        self.answer("reply-fresh", text="窗口内的照常答")
        self.assertEqual(self.human_lines()[0]["reply_to"], "reply-fresh")


# ══════════════════════════════════════════════════════════════════
# 3) 幂等 / 并发 / 写盘失败
# ══════════════════════════════════════════════════════════════════
class IdempotencyTest(HumanRepliesCase):
    def test_second_answer_raises_already_answered(self) -> None:
        self.write_replies(reply_line("1"))
        first = self.answer("reply-1", text="第一次")
        with self.assertRaises(human_replies.AlreadyAnsweredError) as ctx:
            self.answer("reply-1", text="第二次")
        error = ctx.exception
        self.assertEqual(error.code, "already_answered")
        self.assertEqual(error.detail["reply_to"], "reply-1")
        self.assertEqual(error.detail["item"]["id"], first["id"])
        self.assertEqual(error.detail["item"]["text"], "第一次")
        self.assertEqual(len(self.human_lines()), 1, "重复回答不能写第二行")

    def test_concurrent_answers_only_one_wins(self) -> None:
        self.write_replies(reply_line("1"))
        barrier = threading.Barrier(2)
        guard = threading.Lock()
        successes: list[dict] = []
        conflicts: list[Exception] = []

        def worker() -> None:
            barrier.wait(5)
            try:
                value = self.answer("reply-1", text="并发回答")
            except human_replies.AlreadyAnsweredError as exc:
                with guard:
                    conflicts.append(exc)
            else:
                with guard:
                    successes.append(value)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        self.assertEqual(len(successes), 1, "只允许一个线程写成功")
        self.assertEqual(len(conflicts), 1, "另一个线程必须看到 409")
        lines = self.human_lines()
        self.assertEqual(len(lines), 1, "并发也只能有一行")
        self.assertEqual(lines[0]["id"], successes[0]["id"])

    def test_write_failure_leaves_no_line_and_no_audit_then_retry_works(self) -> None:
        self.write_replies(reply_line("1"))
        with mock.patch.object(human_replies, "_write_locked", side_effect=OSError("disk full")):
            with self.assertRaises(InboxWriteError) as ctx:
                self.answer("reply-1", text="写不进去")
        self.assertEqual(ctx.exception.code, "inbox_write_failed")
        self.assertFalse(self.human.exists(), "写盘失败不能留下半行")
        self.assertEqual(AuditLog(self.db).count(), 0, "写盘失败不能写 human_reply 审计")
        self.assertEqual(self.db.get_counter("inbox_seq"), 1, "seq 已分配：留下空洞（与 inbox 同语义）")

        result = self.answer("reply-1", text="重试成功")
        self.assertEqual(result["seq"], 2)
        self.assertEqual(self.human_lines()[0]["text"], "重试成功")

    def test_write_failure_when_lock_is_unavailable(self) -> None:
        """锁/目录不可用（OSError）同样映射成 InboxWriteError，而不是裸 OSError。"""
        self.write_replies(reply_line("1"))
        with mock.patch.object(
            human_replies, "_exclusive_lock", side_effect=OSError("lock 打不开")
        ):
            with self.assertRaises(InboxWriteError):
                self.answer("reply-1")


# ══════════════════════════════════════════════════════════════════
# 4) 审计
# ══════════════════════════════════════════════════════════════════
class AuditTest(HumanRepliesCase):
    def test_audit_payload_and_chain(self) -> None:
        self.write_replies(reply_line("1", ticket_id="T-7"))
        result = self.answer("reply-1", text="按 60% 执行", sender="alice", sender_name="爱丽丝")
        entry = AuditLog(self.db).list(limit=10)[0]
        self.assertEqual(entry.action, "human_reply")
        self.assertEqual(entry.actor, "alice")
        self.assertEqual(entry.object_type, "human_chat")
        self.assertEqual(entry.object_id, result["id"])
        self.assertEqual(result["audit_id"], entry.audit_id)

        expected = human_replies._audit_payload(
            reply_to="reply-1",
            line_id=result["id"],
            seq=result["seq"],
            text="按 60% 执行",
            kind="attention",
            conversation="risk:alpha:1",
            thread="risk-monitor:risk:alpha:1",
        )
        self.assertTrue({"reply_to", "inbox_line_id", "text_sha256", "kind"} <= set(expected))
        self.assertEqual(expected["text_sha256"], util.sha256_text("按 60% 执行"))
        sha, size = util.digest_payload(expected)
        self.assertEqual((entry.payload_sha256, entry.payload_bytes), (sha, size))

        ok, error = AuditLog(self.db).verify_chain()
        self.assertTrue(ok, error)

    def test_one_audit_per_answer(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        self.answer("reply-1")
        self.answer("reply-2")
        self.assertEqual(AuditLog(self.db).count(action="human_reply"), 2)


# ══════════════════════════════════════════════════════════════════
# 5) 读接口：倒序 / limit / 坏行 / 缺文件
# ══════════════════════════════════════════════════════════════════
class ListTest(HumanRepliesCase):
    def test_missing_file_returns_empty(self) -> None:
        self.assertEqual(human_replies.list_human_replies(self.inbox), [])
        self.assertFalse(self.human.exists(), "只读接口不能顺手建文件")

    def test_newest_first_and_limit(self) -> None:
        self.write_replies(*(reply_line(str(index)) for index in range(1, 4)))
        for index in range(1, 4):
            self.answer(f"reply-{index}", text=f"第 {index} 条")
        items = human_replies.list_human_replies(self.inbox)
        self.assertEqual([item["text"] for item in items], ["第 3 条", "第 2 条", "第 1 条"])
        limited = human_replies.list_human_replies(self.inbox, limit=2)
        self.assertEqual([item["text"] for item in limited], ["第 3 条", "第 2 条"])

    def test_bad_lines_are_skipped(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        self.answer("reply-1", text="合法行")
        with self.human.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("这不是 JSON\n")
            handle.write("[1,2,3]\n")
            handle.write("   \n")
        self.answer("reply-2", text="后面的合法行")
        items = human_replies.list_human_replies(self.inbox)
        self.assertEqual([item["text"] for item in items], ["后面的合法行", "合法行"])

    def test_limit_must_be_positive(self) -> None:
        for bad in (0, -3, True, "10"):
            with self.subTest(limit=bad):
                with self.assertRaises(ValidationError):
                    human_replies.list_human_replies(self.inbox, limit=bad)


if __name__ == "__main__":
    unittest.main()
