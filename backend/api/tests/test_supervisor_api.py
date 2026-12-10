# -*- coding: utf-8 -*-
"""主管对话代理接口测试（不连接真实 5000/3082）.

覆盖：桌面通道/本机闸门、after/limit/text/mode 校验、上游不可达 503、
上游 200/202 透传、上游 4xx/5xx → 502 且不回显正文、方法限制、no-store、
对话正文不落日志。上游一律由 ``urllib.request.urlopen`` 的 mock 提供。
"""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend.api.blueprints import agent_runtime as bp_module

STATE_PATH = "/api/agent_runtime/supervisor/state"
MESSAGES_PATH = "/api/agent_runtime/supervisor/messages"
INTERRUPT_PATH = "/api/agent_runtime/supervisor/interrupt"
UPSTREAM_BASE = "http://127.0.0.1:3082/orchestrator/api/supervisor"


class FakeResponse:
    """最小 urlopen 响应替身（上下文管理器 + status + read）。"""

    def __init__(self, payload, status: int = 200) -> None:
        self.status = status
        self._body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeManager:
    """只暴露 supervisor 代理需要的 config/status。"""

    def __init__(self, *, port: int = 3082) -> None:
        self.config = SimpleNamespace(
            host="127.0.0.1",
            port=port,
            profile="quant-company",
        )
        self.running = True
        self.ready = True
        self.state_port: int | None = None
        self.status_error: Exception | None = None
        self.calls: list[tuple] = []

    def status(self, probe: bool = True):
        self.calls.append(("status", probe))
        if self.status_error is not None:
            raise self.status_error
        return SimpleNamespace(
            running=self.running,
            ready=self.ready,
            pid=4321 if self.running else None,
            port=self.state_port or self.config.port,
        )


class SupervisorProxyApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from backend.api.server import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    def setUp(self) -> None:
        self.manager = FakeManager()
        patcher = mock.patch.object(bp_module, "_MANAGER", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 默认吞掉预期内的 warning（503/502 用例），避免污染测试输出；
        # 需要断言日志内容的用例会再包一层 logger patch。
        quiet = mock.patch.object(bp_module, "logger")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

    # -- 工具 ---------------------------------------------------------
    def patch_urlopen(self, *, response=None, side_effect=None):
        patcher = mock.patch.object(bp_module.urllib.request, "urlopen")
        mocked = patcher.start()
        if side_effect is not None:
            mocked.side_effect = side_effect
        else:
            mocked.return_value = response
        self.addCleanup(patcher.stop)
        return mocked

    def upstream_headers(self, request_object) -> dict:
        return {name.lower(): value for name, value in request_object.headers.items()}

    def assert_error(self, response, status: int, code: str) -> dict:
        self.assertEqual(response.status_code, status)
        body = response.get_json()
        self.assertEqual(body["code"], status)
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], code)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return body["error"]

    # -- 闸门 ---------------------------------------------------------
    def test_all_endpoints_require_desktop_channel(self) -> None:
        bare = self.app.test_client()
        cases = (
            ("get", STATE_PATH),
            ("get", MESSAGES_PATH),
            ("post", MESSAGES_PATH),
            ("post", INTERRUPT_PATH),
        )
        for method, path in cases:
            with self.subTest(method=method, path=path):
                response = getattr(bare, method)(path)
                self.assert_error(
                    response, 400, "company_human_channel_required"
                )

    def test_all_endpoints_reject_non_local_remote_addr(self) -> None:
        for method, path in (
            ("get", STATE_PATH),
            ("get", MESSAGES_PATH),
            ("post", MESSAGES_PATH),
            ("post", INTERRUPT_PATH),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    path, environ_base={"REMOTE_ADDR": "10.0.0.9"}
                )
                self.assert_error(response, 403, "company_local_only")

    # -- GET /state ---------------------------------------------------
    def test_state_passthrough_and_runtime_snapshot(self) -> None:
        upstream = {
            "session_id": "sess-1",
            "title": "主管会话",
            "status": "idle",
            "message_count": 2,
            "last_seq": 7,
            "updated_at": "2026-11-04T10:00:00+08:00",
        }
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(STATE_PATH)

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["session_id"], "sess-1")
        self.assertEqual(data["status"], "idle")
        self.assertEqual(data["message_count"], 2)
        self.assertEqual(data["runtime"], {"running": True, "ready": True})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "GET")
        self.assertEqual(request_object.full_url, f"{UPSTREAM_BASE}/state")
        headers = self.upstream_headers(request_object)
        self.assertEqual(headers["x-orchestrator-request"], "1")
        self.assertNotIn("x-company-channel", headers)
        self.assertEqual(mocked.call_args.kwargs["timeout"], 8.0)

    def test_state_survives_status_snapshot_failure(self) -> None:
        self.manager.status_error = RuntimeError("state file broken")
        self.patch_urlopen(response=FakeResponse({"session_id": "s", "status": "idle"}))

        response = self.client.get(STATE_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"]["runtime"],
            {"running": False, "ready": False},
        )

    def test_state_uses_actual_runtime_port(self) -> None:
        # 3082 被占用时 start() 会顺延端口并写进 runtime.json，代理要跟着走。
        self.manager.config.port = 3999
        self.manager.state_port = 3083
        mocked = self.patch_urlopen(response=FakeResponse({"session_id": "s"}))

        response = self.client.get(STATE_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mocked.call_args.args[0].full_url,
            "http://127.0.0.1:3083/orchestrator/api/supervisor/state",
        )

    def test_state_falls_back_to_config_port(self) -> None:
        self.manager.config.port = 3999
        self.manager.status_error = RuntimeError("state file unreadable")
        mocked = self.patch_urlopen(response=FakeResponse({"session_id": "s"}))

        response = self.client.get(STATE_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mocked.call_args.args[0].full_url,
            "http://127.0.0.1:3999/orchestrator/api/supervisor/state",
        )

    def test_state_unreachable_returns_503_with_hint(self) -> None:
        self.patch_urlopen(side_effect=urllib.error.URLError("connection refused"))

        response = self.client.get(STATE_PATH)

        error = self.assert_error(response, 503, "agent_runtime_unavailable")
        self.assertTrue(error["retriable"])
        self.assertEqual(error["details"]["hint"], "先启动运行时")

    def test_state_timeout_returns_503(self) -> None:
        self.patch_urlopen(side_effect=TimeoutError("timed out"))

        response = self.client.get(STATE_PATH)

        self.assert_error(response, 503, "agent_runtime_unavailable")

    # -- GET /messages ------------------------------------------------
    def test_messages_passthrough_whitelists_fields(self) -> None:
        upstream = {
            "items": [
                {
                    "seq": 1,
                    "role": "user",
                    "text": "你好",
                    "at": "2026-11-04T10:00:00+08:00",
                }
            ],
            "next_after": 1,
            "status": "running",
            "session_id": "sess-1",
            "internal_debug": "must-not-leak",
        }
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(f"{MESSAGES_PATH}?after=3&limit=10")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(
            data,
            {
                "items": upstream["items"],
                "next_after": 1,
                "has_more": False,  # 上游没给 → 兜底 false
                "status": "running",
                "session_id": "sess-1",
            },
        )
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        request_object = mocked.call_args.args[0]
        self.assertEqual(
            request_object.full_url,
            f"{UPSTREAM_BASE}/messages?after=3&limit=10",
        )
        self.assertEqual(mocked.call_args.kwargs["timeout"], 8.0)

    def test_messages_defaults_limit_and_omits_cursor(self) -> None:
        # 不给 after/before = 最新 limit 条；上游查询串里就不该出现游标。
        mocked = self.patch_urlopen(
            response=FakeResponse(
                {"items": [], "next_after": 0, "status": "idle", "session_id": "s"}
            )
        )

        response = self.client.get(MESSAGES_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mocked.call_args.args[0].full_url, f"{UPSTREAM_BASE}/messages?limit=100"
        )
        self.assertEqual(response.get_json()["data"]["has_more"], False)

    def test_messages_rejects_invalid_after(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for raw in ("-1", "abc", "1.5", "None"):
            with self.subTest(after=raw):
                response = self.client.get(f"{MESSAGES_PATH}?after={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_after")
        mocked.assert_not_called()

    def test_messages_rejects_invalid_limit(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for raw in ("0", "201", "-5", "abc"):
            with self.subTest(limit=raw):
                response = self.client.get(f"{MESSAGES_PATH}?limit={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_limit")
                self.assertEqual(error["details"]["max"], 200)
        mocked.assert_not_called()

    def test_messages_accepts_limit_boundaries(self) -> None:
        for raw in ("1", "200"):
            with self.subTest(limit=raw):
                mocked = self.patch_urlopen(
                    response=FakeResponse(
                        {
                            "items": [],
                            "next_after": 0,
                            "status": "idle",
                            "session_id": "s",
                        }
                    )
                )
                response = self.client.get(f"{MESSAGES_PATH}?limit={raw}")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    mocked.call_args.args[0].full_url.endswith(f"limit={raw}")
                )

    # -- POST /messages -----------------------------------------------
    def test_post_passthrough_strips_text_and_forwards_mode(self) -> None:
        upstream = {
            "accepted": True,
            "request_id": "req-1",
            "message_id": "msg-1",
            "session_id": "sess-1",
            "status": "running",
        }
        mocked = self.patch_urlopen(response=FakeResponse(upstream, status=202))

        response = self.client.post(
            MESSAGES_PATH, json={"text": "  分析 000001  ", "mode": "queue"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], upstream)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "POST")
        self.assertEqual(request_object.full_url, f"{UPSTREAM_BASE}/messages")
        self.assertEqual(
            json.loads(request_object.data.decode("utf-8")),
            {"text": "分析 000001", "mode": "queue"},
        )
        headers = self.upstream_headers(request_object)
        self.assertEqual(headers["x-orchestrator-request"], "1")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn("x-company-channel", headers)
        self.assertEqual(mocked.call_args.kwargs["timeout"], 15.0)

    def test_post_defaults_to_steer_and_normalizes_mode(self) -> None:
        for sent, expected in ((None, "steer"), (" QUEUE ", "queue"), ("Steer", "steer")):
            with self.subTest(mode=sent):
                mocked = self.patch_urlopen(
                    response=FakeResponse({"accepted": True, "status": "running"})
                )
                payload: dict = {"text": "你好"}
                if sent is not None:
                    payload["mode"] = sent
                response = self.client.post(MESSAGES_PATH, json=payload)
                self.assertEqual(response.status_code, 200)
                body = json.loads(mocked.call_args.args[0].data.decode("utf-8"))
                self.assertEqual(body["mode"], expected)

    def test_post_accepts_exactly_max_length(self) -> None:
        text = "x" * bp_module.SUPERVISOR_TEXT_MAX
        mocked = self.patch_urlopen(
            response=FakeResponse({"accepted": True, "status": "running"})
        )

        response = self.client.post(MESSAGES_PATH, json={"text": text})

        self.assertEqual(response.status_code, 200)
        sent = json.loads(mocked.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(len(sent["text"]), bp_module.SUPERVISOR_TEXT_MAX)

    def test_post_rejects_empty_or_overlong_text(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for text, reason in (
            ("", "empty_text"),
            ("   \n\t ", "empty_text"),
            ("x" * (bp_module.SUPERVISOR_TEXT_MAX + 1), "text_too_long"),
        ):
            with self.subTest(reason=reason):
                response = self.client.post(MESSAGES_PATH, json={"text": text})
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], reason)
        mocked.assert_not_called()

    def test_post_rejects_non_string_or_missing_text(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for payload in ({"text": 123}, {"text": None}, {}, {"text": ["hi"]}):
            with self.subTest(payload=payload):
                response = self.client.post(MESSAGES_PATH, json=payload)
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_text")
        mocked.assert_not_called()

    def test_post_rejects_invalid_mode(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for mode in ("broadcast", "steer queue", 1, ["steer"]):
            with self.subTest(mode=mode):
                response = self.client.post(
                    MESSAGES_PATH, json={"text": "你好", "mode": mode}
                )
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_mode")
                self.assertEqual(error["details"]["allowed"], ["steer", "queue"])
        mocked.assert_not_called()

    def test_post_rejects_non_object_payload(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        not_json = self.client.post(
            MESSAGES_PATH, data="not-json", content_type="application/json"
        )
        error = self.assert_error(not_json, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_payload")

        list_body = self.client.post(MESSAGES_PATH, json=[1, 2])
        error = self.assert_error(list_body, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_payload")
        mocked.assert_not_called()

    # -- 上游错误 -----------------------------------------------------
    def test_post_upstream_400_maps_to_400_without_echoing_body(self) -> None:
        secret = "SECRET-UPSTREAM-BODY 用户原文"
        stream = io.BytesIO(secret.encode("utf-8"))
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/messages",
            400,
            "Bad Request SECRET-REASON",
            None,
            stream,
        )
        self.addCleanup(error.close)  # 显式关闭，避免 ResourceWarning 污染输出
        self.patch_urlopen(side_effect=error)

        response = self.client.post(MESSAGES_PATH, json={"text": "正常问题"})

        # 上游 400 = 消息本身被拒绝（参数/附件引用），对调用方是 400 而不是网关 502。
        body = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(body["details"]["reason"], "supervisor_rejected")
        self.assertFalse(body["retriable"])
        text = response.get_data(as_text=True)
        self.assertNotIn("SECRET-UPSTREAM-BODY", text)
        self.assertNotIn("SECRET-REASON", text)
        # 上游错误正文一个字节都没读（不转述、不落日志）。
        self.assertEqual(stream.tell(), 0)

    def test_get_upstream_4xx_maps_to_502_without_echoing_body(self) -> None:
        secret = "SECRET-UPSTREAM-BODY 用户原文"
        stream = io.BytesIO(secret.encode("utf-8"))
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/state",
            400,
            "Bad Request SECRET-REASON",
            None,
            stream,
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(STATE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 400)
        self.assertFalse(body["retriable"])
        self.assertEqual(stream.tell(), 0)

    def test_upstream_5xx_maps_to_retriable_502(self) -> None:
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/state", 500, "Internal Server Error", None, None
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(STATE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 500)
        self.assertTrue(body["retriable"])

    def test_upstream_invalid_json_maps_to_502(self) -> None:
        self.patch_urlopen(response=FakeResponse(b"{not-json", status=200))

        response = self.client.get(STATE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 200)

    def test_upstream_non_object_json_maps_to_502(self) -> None:
        self.patch_urlopen(response=FakeResponse([1, 2, 3], status=200))

        response = self.client.get(MESSAGES_PATH)

        self.assert_error(response, 502, "supervisor_upstream_error")

    # -- interrupt ----------------------------------------------------
    def test_interrupt_passthrough(self) -> None:
        upstream = {"interrupted": True, "session_id": "sess-1"}
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.post(INTERRUPT_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], upstream)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.full_url, f"{UPSTREAM_BASE}/interrupt")
        self.assertEqual(json.loads(request_object.data.decode("utf-8")), {})
        self.assertEqual(mocked.call_args.kwargs["timeout"], 15.0)

    def test_interrupt_accepts_204_no_content(self) -> None:
        self.patch_urlopen(response=FakeResponse(b"", status=204))

        response = self.client.post(INTERRUPT_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {})

    def test_interrupt_unsupported_upstream_returns_501(self) -> None:
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/interrupt", 404, "Unknown operation", None, None
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.post(INTERRUPT_PATH)

        body = self.assert_error(response, 501, "supervisor_not_supported")
        self.assertEqual(body["details"]["upstream_status"], 404)

    # -- 方法与日志 ---------------------------------------------------
    def test_http_methods_are_enforced(self) -> None:
        self.assertEqual(self.client.post(STATE_PATH).status_code, 405)
        self.assertEqual(self.client.get(INTERRUPT_PATH).status_code, 405)

    def test_user_text_is_not_logged(self) -> None:
        self.patch_urlopen(
            response=FakeResponse({"accepted": True, "status": "running"})
        )
        secret = "绝密用户文本-XYZ-998877"

        with mock.patch.object(bp_module, "logger") as fake_logger:
            response = self.client.post(MESSAGES_PATH, json={"text": secret})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(secret, repr(fake_logger.mock_calls))
        self.assertNotIn(secret, response.get_data(as_text=True))

    def test_request_helper_is_directly_testable(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({"ok": True}))

        status, data = bp_module._supervisor_request("GET", "/state")

        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(
            mocked.call_args.args[0].full_url, f"{UPSTREAM_BASE}/state"
        )
        self.assertEqual(mocked.call_args.kwargs["timeout"], 8.0)


if __name__ == "__main__":
    unittest.main()
