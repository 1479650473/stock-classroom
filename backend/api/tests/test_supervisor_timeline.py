# -*- coding: utf-8 -*-
"""主管 messages 分页 + timeline 代理测试（不连接真实 5000/3082）.

覆盖：messages tail/after/before 三种分页透传、``has_more`` 兜底、after+before 互斥
（400 ``invalid_page``）、limit 1..200 校验；timeline 成功透传（message/tool_call/
tool_result/turn 混合条目、``human``/``source``/``interrupted`` 字段原样保留）、
参数校验、互斥、桌面通道/本机闸门、上游不可达 503、上游 4xx/5xx → 502（不读、不回显
正文）、no-store、方法限制、只转发白名单 query。上游一律由 ``urllib.request.urlopen``
的 mock 提供，测试不发真实网络请求。
"""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend.api.blueprints import agent_runtime as bp_module

MESSAGES_PATH = "/api/agent_runtime/supervisor/messages"
TIMELINE_PATH = "/api/agent_runtime/supervisor/timeline"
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


class TrackingReader(io.BytesIO):
    """记录 read 次数的错误正文替身（断言代理没有回读上游错误正文）。"""

    def __init__(self, payload: bytes) -> None:
        super().__init__(payload)
        self.read_calls = 0

    def read(self, *args, **kwargs) -> bytes:
        self.read_calls += 1
        return super().read(*args, **kwargs)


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

    def status(self, probe: bool = True):
        if self.status_error is not None:
            raise self.status_error
        return SimpleNamespace(
            running=self.running,
            ready=self.ready,
            pid=4321 if self.running else None,
            port=self.state_port or self.config.port,
        )


class SupervisorTimelineApiTest(unittest.TestCase):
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
        # 预期内的 503/502 会打 warning；静音避免污染测试输出。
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

    def message_page(self, **overrides) -> dict:
        payload = {
            "items": [
                {
                    "seq": 12,
                    "role": "assistant",
                    "text": "已收到",
                    "at": "2026-11-04T10:00:00+08:00",
                    "turn": 3,
                    "human": False,
                    "source": "supervisor",
                }
            ],
            "next_after": 12,
            "has_more": True,
            "status": "running",
            "session_id": "sess-1",
            "internal_debug": "must-not-leak",
        }
        payload.update(overrides)
        return payload

    @staticmethod
    def page_fields(payload: dict) -> dict:
        return {key: payload[key] for key in bp_module.SUPERVISOR_PAGE_KEYS}

    # -- GET /messages：tail / before / after -------------------------
    def test_messages_tail_returns_latest_page_without_cursor(self) -> None:
        upstream = self.message_page()
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(MESSAGES_PATH)

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data, self.page_fields(upstream))
        self.assertNotIn("internal_debug", data)
        # items 原样透传：单条消息的新字段（human/source）不裁剪。
        self.assertEqual(data["items"], upstream["items"])
        self.assertIs(data["items"][0]["human"], False)
        self.assertEqual(data["items"][0]["source"], "supervisor")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(
            mocked.call_args.args[0].full_url, f"{UPSTREAM_BASE}/messages?limit=100"
        )

    def test_messages_before_returns_history_page(self) -> None:
        upstream = self.message_page(
            items=[
                {"seq": 41, "role": "user", "text": "更早的一条", "human": True},
                {"seq": 42, "role": "assistant", "text": "更早的回复"},
            ],
            next_after=42,
            has_more=False,
        )
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(f"{MESSAGES_PATH}?before=50&limit=20")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], self.page_fields(upstream))
        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "GET")
        self.assertEqual(
            request_object.full_url,
            f"{UPSTREAM_BASE}/messages?before=50&limit=20",
        )
        self.assertEqual(mocked.call_args.kwargs["timeout"], 8.0)

    def test_messages_after_returns_incremental_page(self) -> None:
        upstream = self.message_page(
            items=[{"seq": 8, "role": "assistant", "text": "补拉"}],
            next_after=8,
            has_more=False,
        )
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(f"{MESSAGES_PATH}?after=7&limit=5")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], self.page_fields(upstream))
        self.assertEqual(
            mocked.call_args.args[0].full_url,
            f"{UPSTREAM_BASE}/messages?after=7&limit=5",
        )

    def test_messages_after_and_before_are_mutually_exclusive(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse(self.message_page()))

        for query in ("after=10&before=20", "before=20&after=10"):
            with self.subTest(query=query):
                response = self.client.get(f"{MESSAGES_PATH}?{query}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_page")
        mocked.assert_not_called()

    def test_messages_empty_cursors_are_treated_as_absent(self) -> None:
        # 前端可能带空串占位；空串 = 没给（不是 0，也不是互斥）。
        mocked = self.patch_urlopen(response=FakeResponse(self.message_page()))

        response = self.client.get(f"{MESSAGES_PATH}?after=&before=")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mocked.call_args.args[0].full_url, f"{UPSTREAM_BASE}/messages?limit=100"
        )

    def test_messages_rejects_invalid_limit(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for raw in ("0", "201", "-5", "abc", "1.5"):
            with self.subTest(limit=raw):
                response = self.client.get(f"{MESSAGES_PATH}?limit={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_limit")
                self.assertEqual(error["details"]["max"], 200)
                self.assertEqual(error["details"]["min"], 1)
        mocked.assert_not_called()

    def test_messages_accepts_limit_boundaries(self) -> None:
        for raw in ("1", "200"):
            with self.subTest(limit=raw):
                mocked = self.patch_urlopen(
                    response=FakeResponse(self.message_page(has_more=False))
                )
                response = self.client.get(f"{MESSAGES_PATH}?limit={raw}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    mocked.call_args.args[0].full_url,
                    f"{UPSTREAM_BASE}/messages?limit={raw}",
                )

    def test_messages_fallbacks_when_upstream_omits_paging_fields(self) -> None:
        # 旧上游没有 has_more/next_after：has_more 兜底 false，next_after 兜底当前游标。
        self.patch_urlopen(
            side_effect=[
                FakeResponse({"items": [], "status": "idle", "session_id": "sess-1"}),
                FakeResponse({"items": [], "status": "idle", "session_id": "sess-1"}),
            ]
        )

        response = self.client.get(f"{MESSAGES_PATH}?after=3")

        data = response.get_json()["data"]
        self.assertFalse(data["has_more"])
        self.assertEqual(data["next_after"], 3)
        self.assertEqual(data["status"], "idle")
        self.assertEqual(data["session_id"], "sess-1")

        response = self.client.get(f"{MESSAGES_PATH}?before=9")
        data = response.get_json()["data"]
        self.assertFalse(data["has_more"])
        self.assertEqual(data["next_after"], 0)  # 没有 after 游标时的安全默认值

    # -- GET /timeline：透传 ------------------------------------------
    def test_timeline_passthrough_mixed_items(self) -> None:
        upstream = {
            "items": [
                {
                    "seq": 3,
                    "time": "2026-11-04T10:00:00+08:00",
                    "at": "2026-11-04T10:00:00+08:00",
                    "type": "message",
                    "role": "user",
                    "text": "看下 000001",
                    "human": True,
                    "source": "desktop",
                },
                {
                    "seq": 4,
                    "time": "2026-11-04T10:00:01+08:00",
                    "at": "2026-11-04T10:00:01+08:00",
                    "type": "message",
                    "role": "assistant",
                    "text": "好的",
                    "reasoning": "先确认数据口径",
                    "human": False,
                },
                {
                    "seq": 5,
                    "time": "2026-11-04T10:00:02+08:00",
                    "at": "2026-11-04T10:00:02+08:00",
                    "type": "tool_call",
                    "name": "read_file",
                    "arguments": {"path": "data/kline.db"},
                    "call_id": "call-1",
                    "turn": 1,
                    "step": 2,
                },
                {
                    "seq": 6,
                    "time": "2026-11-04T10:00:03+08:00",
                    "at": "2026-11-04T10:00:03+08:00",
                    "type": "tool_result",
                    "name": "read_file",
                    "call_id": "call-1",
                    "output": "ok",
                    "is_error": False,
                    "turn": 1,
                    "step": 2,
                },
                {
                    "seq": 7,
                    "time": "2026-11-04T10:00:04+08:00",
                    "at": "2026-11-04T10:00:04+08:00",
                    "type": "turn",
                    "action": "end",
                    "turn": 1,
                    "step": 3,
                    "reason": "completed",
                },
                {
                    "seq": 8,
                    "time": "2026-11-04T10:00:05+08:00",
                    "at": "2026-11-04T10:00:05+08:00",
                    "type": "message",
                    "role": "assistant",
                    "text": "被中断的回复",
                    "interrupted": True,
                },
            ],
            "next_after": 8,
            "has_more": True,
            "status": "running",
            "session_id": "sess-1",
            "internal_debug": "must-not-leak",
        }
        mocked = self.patch_urlopen(response=FakeResponse(upstream))

        response = self.client.get(TIMELINE_PATH)

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data, self.page_fields(upstream))
        self.assertEqual(data["items"], upstream["items"])  # 不重排/不裁剪/不合并
        self.assertNotIn("internal_debug", data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "GET")
        self.assertEqual(
            request_object.full_url, f"{UPSTREAM_BASE}/timeline?limit=100"
        )
        self.assertEqual(mocked.call_args.kwargs["timeout"], 8.0)
        headers = self.upstream_headers(request_object)
        self.assertEqual(headers["x-orchestrator-request"], "1")
        self.assertNotIn("x-company-channel", headers)

    def test_timeline_forwards_before_and_after_cursors(self) -> None:
        for query, suffix in (
            ("before=90&limit=30", "before=90&limit=30"),
            ("after=4&limit=30", "after=4&limit=30"),
            ("after=0&limit=1", "after=0&limit=1"),
            ("limit=200", "limit=200"),
        ):
            with self.subTest(query=query):
                mocked = self.patch_urlopen(
                    response=FakeResponse(
                        {"items": [], "next_after": 0, "has_more": False}
                    )
                )
                response = self.client.get(f"{TIMELINE_PATH}?{query}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    mocked.call_args.args[0].full_url,
                    f"{UPSTREAM_BASE}/timeline?{suffix}",
                )

    def test_timeline_only_forwards_whitelisted_query(self) -> None:
        # 用户塞进来的其它 query 不能进上游 URL（也不转发浏览器 Cookie/通道头）。
        self.client.environ_base["HTTP_COOKIE"] = "session=SECRET-COOKIE"
        mocked = self.patch_urlopen(response=FakeResponse({"items": []}))

        response = self.client.get(
            f"{TIMELINE_PATH}?after=1&limit=5&admin=1&path=../state&before="
        )

        self.assertEqual(response.status_code, 200)
        request_object = mocked.call_args.args[0]
        self.assertEqual(
            request_object.full_url, f"{UPSTREAM_BASE}/timeline?after=1&limit=5"
        )
        headers = self.upstream_headers(request_object)
        self.assertNotIn("cookie", headers)
        self.assertNotIn("x-company-channel", headers)
        self.assertNotIn("SECRET-COOKIE", json.dumps(headers))

    def test_timeline_fallbacks_when_upstream_omits_paging_fields(self) -> None:
        self.patch_urlopen(
            response=FakeResponse({"items": [{"seq": 1, "type": "turn"}]})
        )

        response = self.client.get(f"{TIMELINE_PATH}?before=10")

        data = response.get_json()["data"]
        self.assertEqual(data["items"], [{"seq": 1, "type": "turn"}])
        self.assertFalse(data["has_more"])
        self.assertEqual(data["next_after"], 0)
        self.assertEqual(data["status"], "unknown")
        self.assertIsNone(data["session_id"])

    # -- 参数校验 -----------------------------------------------------
    def test_timeline_rejects_invalid_cursors(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for name, raw in (
            ("after", "-1"),
            ("after", "abc"),
            ("after", "1.5"),
            ("before", "-2"),
            ("before", "None"),
        ):
            with self.subTest(name=name, raw=raw):
                response = self.client.get(f"{TIMELINE_PATH}?{name}={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], f"invalid_{name}")
                self.assertEqual(error["details"]["min"], 0)
        mocked.assert_not_called()

    def test_timeline_after_and_before_are_mutually_exclusive(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({"items": []}))

        response = self.client.get(f"{TIMELINE_PATH}?after=1&before=2")

        error = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_page")
        mocked.assert_not_called()

    def test_timeline_rejects_invalid_limit(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({}))

        for raw in ("0", "201", "-1", "abc"):
            with self.subTest(limit=raw):
                response = self.client.get(f"{TIMELINE_PATH}?limit={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_limit")
                self.assertEqual(error["details"]["max"], 200)
        mocked.assert_not_called()

    # -- 闸门 / 方法 --------------------------------------------------
    def test_timeline_requires_desktop_channel(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({"items": []}))
        bare = self.app.test_client()

        response = bare.get(TIMELINE_PATH)

        self.assert_error(response, 400, "company_human_channel_required")
        mocked.assert_not_called()

    def test_timeline_rejects_non_local_remote_addr(self) -> None:
        mocked = self.patch_urlopen(response=FakeResponse({"items": []}))

        response = self.client.get(
            TIMELINE_PATH, environ_base={"REMOTE_ADDR": "10.0.0.9"}
        )

        self.assert_error(response, 403, "company_local_only")
        mocked.assert_not_called()

    def test_timeline_is_get_only(self) -> None:
        for method in ("post", "put", "delete", "patch"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(TIMELINE_PATH)
                self.assertEqual(response.status_code, 405)

    # -- 上游错误 -----------------------------------------------------
    def test_timeline_unreachable_returns_503(self) -> None:
        self.patch_urlopen(
            side_effect=[
                urllib.error.URLError("connection refused"),
                TimeoutError("timed out"),
            ]
        )

        for label in ("refused", "timeout"):
            with self.subTest(case=label):
                response = self.client.get(TIMELINE_PATH)
                error = self.assert_error(
                    response, 503, "agent_runtime_unavailable"
                )
                self.assertTrue(error["retriable"])
                self.assertEqual(error["details"]["hint"], "先启动运行时")

    def test_timeline_upstream_4xx_maps_to_502_without_echoing_body(self) -> None:
        secret = "SECRET-UPSTREAM-BODY 时间线原文"
        reader = TrackingReader(secret.encode("utf-8"))
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/timeline?limit=100",
            400,
            "Bad Request SECRET-REASON",
            None,
            reader,
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(TIMELINE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 400)
        self.assertFalse(body["retriable"])
        text = response.get_data(as_text=True)
        self.assertNotIn("SECRET-UPSTREAM-BODY", text)
        self.assertNotIn("SECRET-REASON", text)
        self.assertEqual(reader.read_calls, 0)  # 上游错误正文一个字节都没读

    def test_timeline_upstream_5xx_maps_to_retriable_502(self) -> None:
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/timeline?limit=100",
            500,
            "Internal Server Error",
            None,
            None,
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(TIMELINE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 500)
        self.assertTrue(body["retriable"])

    def test_timeline_invalid_json_maps_to_502(self) -> None:
        self.patch_urlopen(response=FakeResponse(b"{not-json", status=200))

        response = self.client.get(TIMELINE_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 200)


if __name__ == "__main__":
    unittest.main()
