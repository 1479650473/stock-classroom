# -*- coding: utf-8 -*-
"""P6-1 API 测试：驾驶舱回答写回 ``human-chat`` Source 的 HTTP 契约。

覆盖：

- ``POST /api/company/replies/human``：无桌面通道 400；正常 200（item/seq/id）；
  unknown_reply 400、not_attention 400、空/超长 text 400；重复回答 409
  （``company_already_answered`` + ``details.item``）；写盘失败 503（可重试）；
  body 不是 JSON object → 400 ``company_invalid_argument``。
- ``GET /api/company/replies/human``：倒序 + ``{items, count, limit, path}``；
  limit 夹取（0→1、9999→200、NaN→默认 50）；缺文件 200 空列表；
  不需要桌面通道，也不需要公司库（DB 未初始化也能读）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.api.tests.test_p6_api -v

约定：公司库与 inbox 都是临时目录（``SC_COMPANY_DB`` / ``SC_COMPANY_INBOX``
注入），绝不打开仓库 ``data/company.db``、绝不写 ``data/company_inbox``。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

from backend.api.blueprints import company as company_bp
from backend.company import CompanyDB
from backend.company import human_replies
from backend.company.audit import AuditLog

#: 桌面通道头（Flask test client 的 environ 写法）。
DESKTOP_HEADER = {"HTTP_X_COMPANY_CHANNEL": "desktop"}
#: 一次回答的默认 body。
ANSWER = {"reply_to": "reply-1", "text": "按 60% 执行，明天开盘减仓"}


def reply_line(identifier: str, *, drop: tuple[str, ...] = (), **overrides) -> dict:
    line = {
        "at": "2026-11-04T05:00:00.000+00:00",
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


def make_client(*, desktop: bool = True):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(company_bp.bp)
    client = app.test_client()
    if desktop:
        client.environ_base.update(DESKTOP_HEADER)
    return client


class HumanReplyApiCase(unittest.TestCase):
    """临时 DB + 临时 inbox；每例结束先放连接再删目录。"""

    ENV_KEYS = (
        "SC_COMPANY_DB",
        company_bp.INBOX_ENV,
        company_bp.REPLIES_ENV,
        human_replies.HUMAN_CHAT_ENV,
    )

    def setUp(self) -> None:
        self._saved_env = {key: os.environ.pop(key, None) for key in self.ENV_KEYS}
        self.addCleanup(self._restore_env)
        temporary = tempfile.TemporaryDirectory(prefix="p6-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.db_path = self.root / "company.db"
        self.replies = self.inbox / "replies.jsonl"
        self.human = self.inbox / "human-chat.jsonl"
        os.environ["SC_COMPANY_DB"] = str(self.db_path)
        os.environ[company_bp.INBOX_ENV] = str(self.inbox)

        company_db = CompanyDB(str(self.db_path), inbox_dir=self.inbox)
        company_db.close()
        company_bp._reset_db_for_tests()
        self.addCleanup(company_bp._reset_db_for_tests)

        self.client = make_client()
        self.bare = make_client(desktop=False)

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ── 小工具 ──
    def write_replies(self, *lines) -> None:
        with self.replies.open("w", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def human_lines(self) -> list[dict]:
        if not self.human.exists():
            return []
        return [
            json.loads(text)
            for text in self.human.read_text(encoding="utf-8").splitlines()
            if text.strip()
        ]

    def post(self, body, *, client=None):
        return (client or self.client).post("/api/company/replies/human", json=body)

    def audit_count(self) -> int:
        db = CompanyDB(str(self.db_path))
        try:
            return AuditLog(db).count(action="human_reply")
        finally:
            db.close()


# ══════════════════════════════════════════════════════════════════
# POST
# ══════════════════════════════════════════════════════════════════
class HumanReplyPostTest(HumanReplyApiCase):
    def test_requires_desktop_channel(self) -> None:
        self.write_replies(reply_line("1"))
        response = self.post(ANSWER, client=self.bare)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["code"], 400)
        self.assertIsNone(body["data"])
        self.assertEqual(body["error"]["code"], "company_human_channel_required")
        self.assertFalse(body["error"]["retriable"])
        self.assertFalse(self.human.exists(), "没有通道就不能落盘")
        self.assertEqual(self.audit_count(), 0)

    def test_ok_returns_item_and_writes_one_line(self) -> None:
        self.write_replies(reply_line("1", ticket_id="T-7"))
        response = self.post(ANSWER)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        data = body["data"]
        self.assertFalse(data["already"])
        item = data["item"]
        self.assertEqual(item["reply_to"], "reply-1")
        self.assertEqual(item["text"], ANSWER["text"])
        self.assertEqual(item["conversation"], "risk:alpha:1")
        self.assertEqual(item["thread"], "risk-monitor:risk:alpha:1")
        self.assertEqual(item["sender"], "desktop")
        self.assertEqual(item["sender_name"], "公司驾驶舱")
        self.assertEqual(item["id"], data["id"])
        self.assertEqual(data["seq"], 1)
        self.assertEqual(item["id"], self.human_lines()[0]["id"])
        self.assertEqual(data["audit_id"], 1)

        line = self.human_lines()[0]
        self.assertEqual(line["reply_to"], "reply-1")
        self.assertIs(line["addressed"], True)
        self.assertEqual(line["ticket_id"], "T-7")
        self.assertEqual(line["thread"], "risk-monitor:risk:alpha:1")

    def test_custom_sender_is_passed_through(self) -> None:
        self.write_replies(reply_line("1"))
        response = self.post({**ANSWER, "sender": "alice", "sender_name": "爱丽丝"})
        self.assertEqual(response.status_code, 200)
        line = self.human_lines()[0]
        self.assertEqual((line["sender"], line["sender_name"]), ("alice", "爱丽丝"))

    def test_unknown_reply_returns_400(self) -> None:
        self.write_replies(reply_line("1"))
        response = self.post({**ANSWER, "reply_to": "reply-nope"})
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_invalid_argument")
        self.assertEqual(body["error"]["details"]["reason"], "unknown_reply")
        self.assertEqual(body["error"]["details"]["field"], "reply_to")
        self.assertFalse(body["error"]["retriable"])
        self.assertFalse(self.human.exists())

    def test_not_attention_returns_400(self) -> None:
        self.write_replies(reply_line("1", kind="result"))
        response = self.post(ANSWER)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_invalid_argument")
        self.assertEqual(body["error"]["details"]["reason"], "not_attention")
        self.assertEqual(body["error"]["details"]["required"], "attention")

    def test_text_validation_returns_400(self) -> None:
        self.write_replies(reply_line("1"))
        empty = self.post({**ANSWER, "text": "   "})
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.get_json()["error"]["details"]["reason"], "text_empty")
        too_long = self.post({**ANSWER, "text": "x" * 4001})
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.get_json()["error"]["details"]["reason"], "text_too_long")
        not_text = self.post({**ANSWER, "text": 42})
        self.assertEqual(not_text.status_code, 400)
        self.assertEqual(not_text.get_json()["error"]["details"]["reason"], "text_type")
        self.assertFalse(self.human.exists())

    def test_missing_reply_to_returns_400(self) -> None:
        self.write_replies(reply_line("1"))
        response = self.post({"text": "只有正文"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["details"]["field"], "reply_to")

    def test_duplicate_returns_409_with_existing_item(self) -> None:
        self.write_replies(reply_line("1"))
        first = self.post(ANSWER).get_json()["data"]
        second = self.post({**ANSWER, "text": "再答一次"})
        self.assertEqual(second.status_code, 409)
        body = second.get_json()
        self.assertEqual(body["code"], 409)
        self.assertIsNone(body["data"])
        self.assertEqual(body["error"]["code"], "company_already_answered")
        self.assertFalse(body["error"]["retriable"])
        self.assertEqual(body["error"]["details"]["item"]["id"], first["id"])
        self.assertEqual(body["error"]["details"]["item"]["text"], ANSWER["text"])
        self.assertEqual(len(self.human_lines()), 1, "409 不能再写一行")

    def test_body_must_be_json_object(self) -> None:
        response = self.client.post(
            "/api/company/replies/human", data="not-json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")

    def test_write_failure_returns_retriable_503(self) -> None:
        self.write_replies(reply_line("1"))
        with mock.patch.object(
            human_replies, "_write_locked", side_effect=OSError("disk full")
        ):
            response = self.post(ANSWER)
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertIsNone(body["data"])
        self.assertEqual(body["error"]["code"], "company_human_reply_write_failed")
        self.assertTrue(body["error"]["retriable"])
        self.assertFalse(self.human.exists())
        self.assertEqual(self.audit_count(), 0)


# ══════════════════════════════════════════════════════════════════
# GET
# ══════════════════════════════════════════════════════════════════
class HumanReplyGetTest(HumanReplyApiCase):
    def test_missing_file_is_200_empty(self) -> None:
        response = self.client.get("/api/company/replies/human")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["items"], [])
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["limit"], 50)
        self.assertTrue(data["path"].endswith("human-chat.jsonl"))

    def test_newest_first_count_and_limit(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"), reply_line("3"))
        for index in (1, 2, 3):
            self.post({"reply_to": f"reply-{index}", "text": f"第 {index} 条"})
        data = self.client.get("/api/company/replies/human").get_json()["data"]
        self.assertEqual([item["text"] for item in data["items"]],
                         ["第 3 条", "第 2 条", "第 1 条"])
        self.assertEqual(data["count"], 3)
        limited = self.client.get("/api/company/replies/human?limit=2").get_json()["data"]
        self.assertEqual([item["text"] for item in limited["items"]], ["第 3 条", "第 2 条"])
        self.assertEqual((limited["count"], limited["limit"]), (2, 2))

    def test_limit_is_clamped(self) -> None:
        self.write_replies(reply_line("1"), reply_line("2"))
        for index in (1, 2):
            self.post({"reply_to": f"reply-{index}", "text": f"第 {index} 条"})
        low = self.client.get("/api/company/replies/human?limit=0").get_json()["data"]
        self.assertEqual((low["count"], low["limit"]), (1, 1), "limit 最小 1")
        high = self.client.get("/api/company/replies/human?limit=9999").get_json()["data"]
        self.assertEqual(high["limit"], 200, "limit 最大 200")
        self.assertEqual(high["count"], 2)
        broken = self.client.get("/api/company/replies/human?limit=NaN").get_json()["data"]
        self.assertEqual(broken["limit"], 50, "非法 limit 回落默认 50")
        self.assertEqual(broken["count"], 2)

    def test_bad_lines_are_skipped(self) -> None:
        self.write_replies(reply_line("1"))
        self.post(ANSWER)
        with self.human.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("这不是 JSON\n[1,2]\n\n")
        data = self.client.get("/api/company/replies/human").get_json()["data"]
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["reply_to"], "reply-1")

    def test_does_not_need_channel_or_database(self) -> None:
        self.write_replies(reply_line("1"))
        self.post(ANSWER)
        # 把 DB 指到不存在的路径：只读端点不应因此 503
        os.environ["SC_COMPANY_DB"] = str(self.root / "missing" / "company.db")
        company_bp._reset_db_for_tests()
        response = self.bare.get("/api/company/replies/human")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["count"], 1)

    def test_replies_env_override_does_not_move_human_chat(self) -> None:
        self.write_replies(reply_line("1"))
        other = self.root / "elsewhere" / "replies.jsonl"
        other.parent.mkdir()
        other.write_text(json.dumps(reply_line("2")) + "\n", encoding="utf-8")
        os.environ[company_bp.REPLIES_ENV] = str(other)

        self.assertEqual(self.post({**ANSWER, "reply_to": "reply-2"}).status_code, 200)
        self.assertEqual(self.human_lines()[0]["reply_to"], "reply-2")
        self.assertEqual(
            self.human_lines()[0]["conversation"], "risk:alpha:2"
        )
        # 人文件仍在 inbox 目录，GET 读的也是它
        data = self.client.get("/api/company/replies/human").get_json()["data"]
        self.assertEqual(data["count"], 1)
        self.assertEqual(Path(data["path"]), self.human.absolute())


if __name__ == "__main__":
    unittest.main()
