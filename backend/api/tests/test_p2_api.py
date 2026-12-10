# -*- coding: utf-8 -*-
"""P2 API 测试：首启宪章端点（GET/POST）、公司回复 JSONL、Flask 启动线程。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.api.tests.test_p2_api -v

约定：

- ``/api/company/first-run`` / ``/api/company/replies`` 的 HTTP 契约在这里测；
  业务逻辑（plan/apply/status）在 ``backend.company.tests.test_first_run``。
- 所有网络调用都被 mock；replies 只读临时目录，绝不碰真实 ``data/``。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

from backend.api.blueprints import company as company_bp
from backend.company import first_run as first_run_module

REPO = Path(__file__).resolve().parents[3]


def reply_line(identifier: str, **overrides) -> dict:
    line = {
        "at": f"2026-11-04T01:0{identifier}:00+08:00",
        "source": "human-chat",
        "conversation": f"conv-{identifier}",
        "thread": f"thread-{identifier}",
        "text": f"结论 {identifier}",
        "id": f"reply-{identifier}",
    }
    line.update(overrides)
    return line


class _EnvMixin:
    """保存/恢复指定环境变量（避免受开发机真实配置影响）。"""

    ENV_KEYS: tuple[str, ...] = (company_bp.INBOX_ENV, company_bp.REPLIES_ENV)

    def setUp(self) -> None:
        self._saved_env = {key: os.environ.pop(key, None) for key in self.ENV_KEYS}
        self.addCleanup(self._restore_env)
        temporary = tempfile.TemporaryDirectory(prefix="p2-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class FirstRunEndpointsTest(_EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        first_run_module.reset_state_for_tests()
        self.addCleanup(first_run_module.reset_state_for_tests)
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(company_bp.bp)
        self.app = app
        self.client = app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"
        self.bare = app.test_client()

    # ── GET ──
    def test_get_reports_status_and_last_apply(self) -> None:
        status = {"configured": True, "runtime_ready": True,
                  "missing": [], "runtime_base": "http://127.0.0.1:3082"}
        last = {"applied": True, "runtime_ready": True,
                "steps": [{"path": "settings/company", "status": "ok"}],
                "summary": {"rules": 9, "books": 3, "sources": 7}}
        with mock.patch.object(company_bp, "charter_status", return_value=status) as fetch, \
                mock.patch.object(company_bp, "last_apply", return_value=last):
            response = self.client.get("/api/company/first-run")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"], {**status, "last": last})
        fetch.assert_called_once_with()

    def test_get_before_first_run_has_null_last(self) -> None:
        status = {"configured": False, "runtime_ready": False,
                  "missing": ["runtime_unreachable"], "runtime_base": None}
        with mock.patch.object(company_bp, "charter_status", return_value=status):
            data = self.client.get("/api/company/first-run").get_json()["data"]
        self.assertEqual(data["last"], None)
        self.assertFalse(data["configured"])

    # ── POST 通道 ──
    def test_post_requires_desktop_channel(self) -> None:
        with mock.patch.object(company_bp, "apply_charter") as apply:
            response = self.bare.post("/api/company/first-run", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"],
                         "company_human_channel_required")
        apply.assert_not_called()

    # ── POST 成功 ──
    def test_post_applies_with_default_inbox_dir(self) -> None:
        result = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        with mock.patch.object(company_bp, "apply_charter", return_value=result) as apply, \
                mock.patch.object(company_bp, "record_apply") as record:
            response = self.client.post("/api/company/first-run", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], result)
        self.assertEqual(apply.call_count, 1)
        kwargs = apply.call_args.kwargs
        self.assertEqual(kwargs["inbox_dir"], str(first_run_module.DEFAULT_INBOX_DIR))
        record.assert_called_once_with(result)

    def test_post_body_inbox_dir_overrides_default(self) -> None:
        result = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        custom = str(self.root / "custom-inbox")
        with mock.patch.object(company_bp, "apply_charter", return_value=result) as apply:
            response = self.client.post("/api/company/first-run",
                                        json={"inbox_dir": custom})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(apply.call_args.kwargs["inbox_dir"], custom)

    def test_post_uses_env_inbox_when_body_missing(self) -> None:
        result = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        env_inbox = str(self.root / "env-inbox")
        os.environ[company_bp.INBOX_ENV] = env_inbox
        with mock.patch.object(company_bp, "apply_charter", return_value=result) as apply:
            self.client.post("/api/company/first-run", json={})
        self.assertEqual(apply.call_args.kwargs["inbox_dir"], env_inbox)

    def test_post_empty_string_inbox_dir_skips_sources(self) -> None:
        result = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        with mock.patch.object(company_bp, "apply_charter", return_value=result) as apply:
            self.client.post("/api/company/first-run", json={"inbox_dir": ""})
        self.assertEqual(apply.call_args.kwargs["inbox_dir"], "")

    def test_post_empty_body_is_accepted(self) -> None:
        result = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        with mock.patch.object(company_bp, "apply_charter", return_value=result):
            response = self.client.post("/api/company/first-run",
                                        data="", content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def test_post_step_failure_returns_200_applied_false(self) -> None:
        result = {"applied": False, "runtime_ready": True,
                  "reason": "steps_failed",
                  "steps": [{"path": "settings/company", "status": "failed",
                             "error": "HTTP 400"}],
                  "summary": {}}
        with mock.patch.object(company_bp, "apply_charter", return_value=result):
            response = self.client.post("/api/company/first-run", json={})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["data"]["applied"])

    def test_post_runtime_unreachable_returns_502(self) -> None:
        result = {"applied": False, "runtime_ready": False,
                  "reason": "runtime_unreachable",
                  "runtime_base": "http://127.0.0.1:3082",
                  "steps": [], "summary": {}}
        with mock.patch.object(company_bp, "apply_charter", return_value=result):
            response = self.client.post("/api/company/first-run", json={})
        self.assertEqual(response.status_code, 502)
        body = response.get_json()
        self.assertIsNone(body["data"])
        self.assertEqual(body["error"]["code"], "company_first_run_unavailable")
        self.assertTrue(body["error"]["retriable"])

    def test_post_invalid_inbox_dir_type_returns_400(self) -> None:
        with mock.patch.object(company_bp, "apply_charter") as apply:
            response = self.client.post("/api/company/first-run",
                                        json={"inbox_dir": 123})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")
        apply.assert_not_called()


class RepliesEndpointTest(_EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        os.environ[company_bp.INBOX_ENV] = str(self.inbox)
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(company_bp.bp)
        self.client = app.test_client()
        self.path = self.inbox / "replies.jsonl"

    def write(self, lines: list[object], *, encoding: str = "utf-8") -> None:
        with self.path.open("w", encoding=encoding, newline="\n") as handle:
            for line in lines:
                if isinstance(line, str):
                    handle.write(line + "\n")
                else:
                    handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def test_reads_valid_lines_newest_first_and_skips_bad(self) -> None:
        self.write([
            reply_line("1"),
            "这不是 JSON",
            reply_line("2", role="portfolio-manager", ticket_id="T-1"),
            [1, 2, 3],
            reply_line("3", source="risk-monitor"),
        ])
        response = self.client.get("/api/company/replies")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual([item["id"] for item in data["items"]],
                         ["reply-3", "reply-2", "reply-1"])
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["items"][1]["ticket_id"], "T-1")
        self.assertEqual(data["items"][1]["role"], "portfolio-manager")
        self.assertTrue(data["path"].endswith("replies.jsonl"))

    def test_missing_file_is_200_empty(self) -> None:
        self.assertFalse(self.path.exists())
        response = self.client.get("/api/company/replies")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["items"], [])
        self.assertEqual(response.get_json()["data"]["count"], 0)

    # ── kind：透传 / 归一 / 服务端过滤（P3） ──
    def test_kind_is_passed_through_and_defaults_to_unknown(self) -> None:
        self.write([
            reply_line("result", kind="result"),
            reply_line("attention", kind="attention"),
            reply_line("ack", kind="acknowledgement"),
            reply_line("answer", kind="answer"),
            reply_line("old"),                        # 旧行：没有 kind 字段
            reply_line("bogus", kind="pending"),       # 未收录枚举
            reply_line("number", kind=3),              # 非字符串
            reply_line("blank", kind="   "),            # 空白
            reply_line("upper", kind="RESULT"),         # 大小写变体：精确匹配，非法
            reply_line("spaced", kind=" result "),      # 带空白：精确匹配，非法
        ])
        data = self.client.get("/api/company/replies").get_json()["data"]
        kinds = {item["id"]: item["kind"] for item in data["items"]}
        self.assertEqual(kinds["reply-result"], "result")
        self.assertEqual(kinds["reply-attention"], "attention")
        self.assertEqual(kinds["reply-ack"], "acknowledgement")
        self.assertEqual(kinds["reply-answer"], "answer")
        self.assertEqual(kinds["reply-old"], "unknown")
        self.assertEqual(kinds["reply-bogus"], "unknown")
        self.assertEqual(kinds["reply-number"], "unknown")
        self.assertEqual(kinds["reply-blank"], "unknown")
        self.assertEqual(kinds["reply-upper"], "unknown")
        self.assertEqual(kinds["reply-spaced"], "unknown")
        self.assertEqual(data["count"], 10)
        self.assertIsNone(data["kind"], "未带过滤时回显 null")
        # 行内其它字段仍然原样透传（这里只归一 kind，不重写正文/来源）
        self.assertEqual(data["items"][-1]["text"], "结论 result")
        self.assertEqual(data["items"][-1]["source"], "human-chat")

    def test_kind_filter_is_server_side_and_applies_before_limit(self) -> None:
        self.write([
            reply_line("r1", kind="result"),
            reply_line("a1", kind="attention"),
            reply_line("r2", kind="result"),
            reply_line("a2", kind="attention"),
            reply_line("r3", kind="result"),
            reply_line("a3", kind="attention"),
            reply_line("old"),  # 无 kind → unknown
        ])
        attention = self.client.get(
            "/api/company/replies?kind=attention&limit=2"
        ).get_json()["data"]
        self.assertEqual([item["id"] for item in attention["items"]],
                         ["reply-a3", "reply-a2"], "先过滤再截 limit")
        self.assertEqual(attention["count"], 2)
        self.assertEqual(attention["kind"], "attention")
        self.assertTrue(all(item["kind"] == "attention" for item in attention["items"]))

        unknown = self.client.get("/api/company/replies?kind=unknown").get_json()["data"]
        self.assertEqual([item["id"] for item in unknown["items"]], ["reply-old"])
        self.assertEqual(unknown["kind"], "unknown")

        empty_filter = self.client.get(
            "/api/company/replies?kind=&limit=9999"
        ).get_json()["data"]
        self.assertEqual(empty_filter["count"], 7, "空 kind = 不过滤")
        self.assertIsNone(empty_filter["kind"])

        result = self.client.get("/api/company/replies?kind=result").get_json()["data"]
        self.assertEqual([item["id"] for item in result["items"]],
                         ["reply-r3", "reply-r2", "reply-r1"])
        self.assertEqual(result["count"], 3)

    def test_invalid_kind_query_returns_400(self) -> None:
        self.write([reply_line("1", kind="result")])
        for bad in ("pending", "results", "RESULT", "%20result%20",
                    "attention,result"):
            response = self.client.get(f"/api/company/replies?kind={bad}")
            self.assertEqual(response.status_code, 400, bad)
            body = response.get_json()
            self.assertIsNone(body["data"])
            self.assertEqual(body["error"]["code"], "company_invalid_argument")
            self.assertEqual(body["error"]["details"]["field"], "kind")
            self.assertIn("attention", body["error"]["details"]["allowed"])

    def test_does_not_require_desktop_channel(self) -> None:
        self.write([reply_line("1")])
        bare = self.app_client()
        response = bare.get("/api/company/replies")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["count"], 1)

    def app_client(self):
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(company_bp.bp)
        return app.test_client()

    def test_limit_bounds(self) -> None:
        self.write([reply_line(str(index)) for index in range(1, 4)])
        first = self.client.get("/api/company/replies?limit=1").get_json()["data"]
        self.assertEqual([item["id"] for item in first["items"]], ["reply-3"])
        self.assertEqual(first["count"], 1)
        zero = self.client.get("/api/company/replies?limit=0").get_json()["data"]
        self.assertEqual(zero["count"], 1, "limit 最小 1")
        high = self.client.get("/api/company/replies?limit=9999").get_json()["data"]
        self.assertEqual(high["count"], 3, "limit 最大 200，但只有 3 行")
        broken = self.client.get("/api/company/replies?limit=NaN").get_json()["data"]
        self.assertEqual(broken["count"], 3, "非法 limit 回落默认 50")

    def test_default_limit_is_50(self) -> None:
        self.write([reply_line(str(index)) for index in range(1, 61)])
        data = self.client.get("/api/company/replies").get_json()["data"]
        self.assertEqual(data["count"], 50)
        self.assertEqual(data["items"][0]["id"], "reply-60")
        self.assertEqual(data["items"][-1]["id"], "reply-11")

    def test_replies_env_has_priority_over_inbox_env(self) -> None:
        explicit = self.root / "explicit.jsonl"
        explicit.write_text(json.dumps(reply_line("explicit")) + "\n", encoding="utf-8")
        self.write([reply_line("inbox")])
        os.environ[company_bp.REPLIES_ENV] = str(explicit)
        data = self.client.get("/api/company/replies").get_json()["data"]
        self.assertEqual([item["id"] for item in data["items"]], ["reply-explicit"])
        self.assertEqual(data["path"], str(explicit.absolute()))

    def test_default_path_is_repo_data_inbox(self) -> None:
        os.environ.pop(company_bp.INBOX_ENV, None)
        data = self.client.get("/api/company/replies").get_json()["data"]
        expected = REPO / "data" / "company_inbox" / "replies.jsonl"
        self.assertEqual(Path(data["path"]), expected.absolute())

    def test_tail_window_drops_ancient_lines(self) -> None:
        self.write([reply_line("ancient")])
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" * 700_000)  # 700KB 空行，把第一行挤出 512KB 窗口
            handle.write(json.dumps(reply_line("fresh")) + "\n")
        data = self.client.get("/api/company/replies").get_json()["data"]
        self.assertEqual([item["id"] for item in data["items"]], ["reply-fresh"])

    def test_directory_path_is_200_empty(self) -> None:
        os.environ[company_bp.REPLIES_ENV] = str(self.root)
        response = self.client.get("/api/company/replies")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["items"], [])

    def test_blank_lines_are_skipped(self) -> None:
        self.write([reply_line("1"), "", "   ", reply_line("2")])
        data = self.client.get("/api/company/replies").get_json()["data"]
        self.assertEqual(data["count"], 2)


class ServerFirstRunWiringTest(unittest.TestCase):
    """Flask create_app 尾部钩子：SC_COMPANY_FIRST_RUN=1 时起 daemon 线程。"""

    ENV_KEYS = (
        "SC_COMPANY_FIRST_RUN",
        "SC_COMPANY_INBOX",
        "SC_COMPANY_AUTO_INIT",
        "SC_COMPANY_SCHEDULER",
        "SC_AGENT_RUNTIME_AUTO_START",
        "SC_AGENT_RUNTIME_WATCHDOG",
    )

    def setUp(self) -> None:
        from backend.api import server

        self.server = server
        self._saved_env = {key: os.environ.pop(key, None) for key in self.ENV_KEYS}
        self.addCleanup(self._restore_env)
        server._reset_company_first_run_for_tests()
        self.addCleanup(server._reset_company_first_run_for_tests)

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _join(self, timeout: float = 5.0) -> None:
        thread = self.server._FIRST_RUN_THREAD
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def test_create_app_starts_first_run_thread_when_env_set(self) -> None:
        os.environ["SC_COMPANY_FIRST_RUN"] = "1"
        called = threading.Event()
        calls: list[float] = []

        def fake_wait(*, timeout: float = 180.0):
            calls.append(timeout)
            called.set()
            return {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}

        with mock.patch("backend.company.first_run.wait_and_apply", side_effect=fake_wait):
            app = self.server.create_app()
            self.assertIsNotNone(app)
            thread = self.server._FIRST_RUN_THREAD
            self.assertIsNotNone(thread)
            self.assertTrue(thread.daemon)
            self._join()
        self.assertTrue(called, "wait_and_apply 未被调用")
        self.assertEqual(calls, [180.0])

    def test_create_app_skips_first_run_without_env(self) -> None:
        with mock.patch("backend.company.first_run.wait_and_apply") as wait:
            app = self.server.create_app()
        self.assertIsNotNone(app)
        self.assertIsNone(self.server._FIRST_RUN_THREAD)
        wait.assert_not_called()

    def test_singleton_guard_starts_only_one_thread(self) -> None:
        os.environ["SC_COMPANY_FIRST_RUN"] = "1"
        started = threading.Event()
        release = threading.Event()

        def fake_wait(*, timeout: float = 180.0):
            started.set()
            release.wait(5)
            return {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}

        with mock.patch("backend.company.first_run.wait_and_apply",
                        side_effect=fake_wait) as wait:
            try:
                self.server.create_app()
                first = self.server._FIRST_RUN_THREAD
                self.assertTrue(started.wait(5), "首启线程未启动")
                self.server.create_app()
                self.assertIs(self.server._FIRST_RUN_THREAD, first)
            finally:
                release.set()
                self._join()
        self.assertEqual(wait.call_count, 1)


if __name__ == "__main__":
    unittest.main()
