# -*- coding: utf-8 -*-
"""主管对话 SSE 流式代理测试（不连接真实 5000/3082）.

覆盖：桌面通道/本机闸门、``after`` 校验、上游不可达 503（JSON）、上游 4xx/5xx
→ 502（流开始前）、多 chunk 逐块转发与响应头、上游错误正文不回读、客户端断开
（GeneratorExit）释放上游、流中途上游断流补 error 事件、读超时放宽、
``werkzeug.socket`` 断开探测、对话内容不落日志。上游一律由
``urllib.request.urlopen`` 的 mock 提供，流用 Flask test client ``buffered=False``。
"""
from __future__ import annotations

import io
import json
import socket
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend.api.blueprints import agent_runtime as bp_module

STREAM_PATH = "/api/agent_runtime/supervisor/stream"
UPSTREAM_BASE = "http://127.0.0.1:3082/orchestrator/api/supervisor"
ERROR_EVENT = b'data: {"type":"error","code":"agent_runtime_unavailable"}\n\n'


class FakeStreamResponse:
    """urlopen 的 SSE 响应替身：按预置 chunk 分块 ``read1``/``read``，记录分块/关闭。

    ``error`` 在缓冲 chunk 读完后抛出，用于模拟上游流中途断开。
    ``sock`` 非 None 时伪造 ``fp.raw._sock``，用于断言读超时被放宽。
    """

    def __init__(self, chunks, *, status: int = 200, error=None, sock=None) -> None:
        self.status = status
        self.chunks = [bytes(chunk) for chunk in chunks]
        self.read_calls: list[int] = []
        self.read1_calls: list[int] = []
        self.close_calls = 0
        self.error = error
        self.fp = (
            SimpleNamespace(raw=SimpleNamespace(_sock=sock))
            if sock is not None
            else None
        )

    def _next_chunk(self, size: int) -> bytes:
        if self.chunks:
            head = self.chunks[0]
            if size is None or size < 0 or len(head) <= size:
                self.chunks.pop(0)
                return head
            self.chunks[0] = head[size:]
            return head[:size]
        if self.error is not None:
            raise self.error
        return b""

    def read(self, size: int = -1) -> bytes:
        self.read_calls.append(size)
        return self._next_chunk(size)

    def read1(self, size: int = -1) -> bytes:
        self.read1_calls.append(size)
        return self._next_chunk(size)

    def close(self) -> None:
        self.close_calls += 1


class FakeLegacyStreamResponse(FakeStreamResponse):
    """没有 ``read1`` 的旧式 file-like：代理应回退到 ``read``。"""

    read1 = None


class FakeSocket:
    """只记录 ``settimeout`` 的 socket 替身。"""

    def __init__(self) -> None:
        self.timeout = 30.0
        self.set_calls: list = []

    def settimeout(self, value) -> None:
        self.timeout = value
        self.set_calls.append(value)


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


class SupervisorStreamApiTest(unittest.TestCase):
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

    def assert_error(self, response, status: int, code: str) -> dict:
        self.assertEqual(response.status_code, status)
        body = response.get_json()
        self.assertEqual(body["code"], status)
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], code)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return body["error"]

    def read_stream(self, path: str = STREAM_PATH):
        """``buffered=False`` 读取完整流，返回 (response, chunks)。"""
        response = self.client.get(path, buffered=False)
        chunks = list(response.response)
        response.close()
        return response, chunks

    # -- 闸门 ---------------------------------------------------------
    def test_requires_desktop_channel(self) -> None:
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))
        bare = self.app.test_client()

        response = bare.get(STREAM_PATH)

        self.assert_error(response, 400, "company_human_channel_required")
        mocked.assert_not_called()

    def test_rejects_non_local_remote_addr(self) -> None:
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))

        response = self.client.get(
            STREAM_PATH, environ_base={"REMOTE_ADDR": "10.0.0.9"}
        )

        self.assert_error(response, 403, "company_local_only")
        mocked.assert_not_called()

    def test_stream_is_get_only(self) -> None:
        self.assertEqual(self.client.post(STREAM_PATH).status_code, 405)

    # -- after 校验 ---------------------------------------------------
    def test_rejects_invalid_after(self) -> None:
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))

        for raw in ("-1", "abc", "1.5", "None"):
            with self.subTest(after=raw):
                response = self.client.get(f"{STREAM_PATH}?after={raw}")
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_after")
        mocked.assert_not_called()

    def test_after_defaults_to_zero_and_accepts_non_negative(self) -> None:
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))

        for path, expected in (
            (STREAM_PATH, "after=0"),
            (f"{STREAM_PATH}?after=0", "after=0"),
            (f"{STREAM_PATH}?after=987654", "after=987654"),
        ):
            with self.subTest(path=path):
                response, _ = self.read_stream(path)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    mocked.call_args.args[0].full_url.endswith(expected)
                )

    # -- 上游连接 -----------------------------------------------------
    def test_uses_actual_runtime_port(self) -> None:
        # 3082 被占用时 start() 会顺延端口并写进 runtime.json，流也要跟着走。
        self.manager.config.port = 3999
        self.manager.state_port = 3083
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))

        response, _ = self.read_stream()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            mocked.call_args.args[0].full_url.startswith(
                "http://127.0.0.1:3083/orchestrator/api/supervisor/stream"
            )
        )

    def test_unreachable_runtime_returns_json_503(self) -> None:
        mocked = self.patch_urlopen(
            side_effect=[
                urllib.error.URLError("connection refused"),
                TimeoutError("timed out"),
            ]
        )

        for label in ("refused", "timeout"):
            with self.subTest(case=label):
                response = self.client.get(STREAM_PATH)
                error = self.assert_error(
                    response, 503, "agent_runtime_unavailable"
                )
                self.assertTrue(error["retriable"])
                self.assertEqual(error["details"]["hint"], "先启动运行时")
                # 流还没开始：必须是 JSON，不是 text/event-stream。
                self.assertEqual(response.mimetype, "application/json")
        self.assertEqual(mocked.call_count, 2)

    def test_upstream_request_headers_are_minimal(self) -> None:
        self.client.environ_base["HTTP_COOKIE"] = "session=SECRET-COOKIE"
        mocked = self.patch_urlopen(response=FakeStreamResponse([b": ping\n\n"]))

        response, _ = self.read_stream(f"{STREAM_PATH}?after=42")

        self.assertEqual(response.status_code, 200)
        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "GET")
        self.assertEqual(
            request_object.full_url, f"{UPSTREAM_BASE}/stream?after=42"
        )
        headers = {
            name.lower(): value
            for name, value in request_object.headers.items()
        }
        self.assertEqual(headers["x-orchestrator-request"], "1")
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertNotIn("x-company-channel", headers)
        self.assertNotIn("cookie", headers)
        self.assertNotIn("SECRET-COOKIE", json.dumps(headers))
        self.assertEqual(
            mocked.call_args.kwargs["timeout"],
            bp_module.SUPERVISOR_STREAM_CONNECT_TIMEOUT,
        )

    def test_read_timeout_is_relaxed_after_connect(self) -> None:
        sock = FakeSocket()
        fake = FakeStreamResponse([b": ping\n\n"], sock=sock)
        self.patch_urlopen(response=fake)

        response, chunks = self.read_stream()

        self.assertEqual(chunks, [b": ping\n\n"])
        self.assertEqual(sock.set_calls, [None])
        self.assertIsNone(sock.timeout)

    # -- 流式转发 -----------------------------------------------------
    def test_stream_forwards_chunks_and_headers(self) -> None:
        chunks = [
            b'data: {"type":"state","status":"running"}\n\n',
            b": ping\n\n",
            b'data: {"type":"assistant_delta","text":"\\u4f60\\u597d"}\n\n',
            b'data: {"type":"turn","turn":1,"phase":"end"}\n\n',
        ]
        fake = FakeStreamResponse(chunks)
        self.patch_urlopen(response=fake)

        response, received = self.read_stream()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/event-stream")
        self.assertEqual(
            response.headers["Content-Type"],
            "text/event-stream; charset=utf-8",
        )
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Accel-Buffering"], "no")
        self.assertEqual(response.headers["Connection"], "keep-alive")
        # 生成器没有 Content-Length：一旦整体缓冲就会被算出来。
        self.assertNotIn("Content-Length", response.headers)
        # 逐块 yield（每块就是上游一次 read1），按序拼接内容不变。
        self.assertEqual(received, chunks)
        self.assertEqual(b"".join(received), b"".join(chunks))
        self.assertEqual(
            set(fake.read1_calls), {bp_module.SUPERVISOR_STREAM_CHUNK_BYTES}
        )
        self.assertEqual(fake.read_calls, [])
        self.assertNotIn(-1, fake.read1_calls)  # 没有整体 read(-1)
        self.assertGreaterEqual(fake.close_calls, 1)

    def test_stream_falls_back_to_read_without_read1(self) -> None:
        chunks = [b'data: {"type":"state"}\n\n', b": ping\n\n"]
        fake = FakeLegacyStreamResponse(chunks)
        self.assertIsNone(fake.read1)
        self.patch_urlopen(response=fake)

        response, received = self.read_stream()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, chunks)
        self.assertEqual(
            set(fake.read_calls), {bp_module.SUPERVISOR_STREAM_CHUNK_BYTES}
        )

    def test_read1_detection_is_not_fooled_by_mock_attributes(self) -> None:
        # Mock 会自动生成任意属性（包括 read1）；只认类型上真实存在的方法。
        upstream = mock.Mock()
        upstream.read.side_effect = [b"data: 1\n\n", b""]

        stream = bp_module._supervisor_stream_chunks(upstream)

        self.assertEqual(list(stream), [b"data: 1\n\n"])
        upstream.read1.assert_not_called()
        self.assertGreaterEqual(upstream.close.call_count, 1)

    def test_event_split_across_chunks_is_not_reassembled(self) -> None:
        part1 = b'data: {"type":"assistant_delta","text":"\\u4f'
        part2 = b'\\u597d"}\n\n'
        fake = FakeStreamResponse([part1, part2])
        self.patch_urlopen(response=fake)

        response, received = self.read_stream()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, [part1, part2])

    def test_message_event_human_and_source_pass_through(self) -> None:
        # message 事件新增 human/source：代理按字节搬运，不做字段白名单/改写。
        event = {
            "type": "message",
            "role": "assistant",
            "text": "好的",
            "seq": 9,
            "at": "2026-11-04T10:00:00+08:00",
            "human": False,
            "source": "supervisor",
        }
        chunk = (
            "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        ).encode("utf-8")
        fake = FakeStreamResponse([chunk])
        self.patch_urlopen(response=fake)

        response, received = self.read_stream(f"{STREAM_PATH}?after=8")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, [chunk])
        forwarded = json.loads(
            received[0].decode("utf-8")[len("data: ") :].strip()
        )
        self.assertIs(forwarded["human"], False)
        self.assertEqual(forwarded["source"], "supervisor")

    # -- 客户端断开 / 释放 --------------------------------------------
    def test_generator_close_on_disconnect_releases_upstream(self) -> None:
        first = b'data: {"type":"state","status":"running"}\n\n'
        upstream = FakeStreamResponse([first, b": ping\n\n"])
        stream = bp_module._supervisor_stream_chunks(upstream)

        self.assertEqual(next(stream), first)
        stream.close()  # 模拟 GeneratorExit：不得抛异常

        self.assertGreaterEqual(upstream.close_calls, 1)

    def test_response_close_mid_stream_releases_upstream(self) -> None:
        fake = FakeStreamResponse([b"data: 1\n\n", b"data: 2\n\n"])
        self.patch_urlopen(response=fake)

        response = self.client.get(STREAM_PATH, buffered=False)
        iterator = iter(response.response)
        self.assertEqual(next(iterator), b"data: 1\n\n")
        response.close()

        self.assertGreaterEqual(fake.close_calls, 1)

    def test_response_close_before_iteration_releases_upstream(self) -> None:
        fake = FakeStreamResponse([b"data: 1\n\n"])
        self.patch_urlopen(response=fake)

        response = self.client.get(STREAM_PATH, buffered=False)
        response.close()  # WSGI 服务器没迭代（HEAD/提前中断）时的兜底

        self.assertGreaterEqual(fake.close_calls, 1)

    def test_generator_stops_when_client_socket_is_closed(self) -> None:
        fake = FakeStreamResponse([b"data: 1\n\n", b"data: 2\n\n"])
        local, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(local.close)
        peer.close()

        stream = bp_module._supervisor_stream_chunks(
            fake, {"werkzeug.socket": local}
        )

        self.assertEqual(list(stream), [])  # 读上游之前就发现浏览器已断开
        self.assertEqual(fake.read1_calls, [])
        self.assertGreaterEqual(fake.close_calls, 1)

    def test_client_disconnected_probe_uses_werkzeug_socket(self) -> None:
        self.assertFalse(bp_module._client_disconnected(None))
        self.assertFalse(bp_module._client_disconnected({}))

        idle_local, idle_peer = socket.socketpair()
        self.addCleanup(idle_peer.close)
        self.addCleanup(idle_local.close)
        self.assertFalse(
            bp_module._client_disconnected({"werkzeug.socket": idle_local})
        )

        data_local, data_peer = socket.socketpair()
        self.addCleanup(data_peer.close)
        self.addCleanup(data_local.close)
        data_peer.sendall(b"unexpected")  # 有数据 ≠ 已断开
        self.assertFalse(
            bp_module._client_disconnected({"werkzeug.socket": data_local})
        )

        gone_local, gone_peer = socket.socketpair()
        self.addCleanup(gone_local.close)
        gone_peer.close()  # FIN → 可读且 recv 返回 b""
        self.assertTrue(
            bp_module._client_disconnected({"werkzeug.socket": gone_local})
        )

    # -- 上游错误 -----------------------------------------------------
    def test_upstream_4xx_returns_502_without_reading_body(self) -> None:
        secret = "SECRET-UPSTREAM-BODY 用户原文"
        reader = TrackingReader(secret.encode("utf-8"))
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/stream?after=0",
            400,
            "Bad Request SECRET-REASON",
            None,
            reader,
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(STREAM_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 400)
        self.assertFalse(body["retriable"])
        text = response.get_data(as_text=True)
        self.assertNotIn("SECRET-UPSTREAM-BODY", text)
        self.assertNotIn("SECRET-REASON", text)
        # 上游错误正文一个字节都没读（不转述、不落日志）。
        self.assertEqual(reader.read_calls, 0)

    def test_upstream_5xx_returns_retriable_502(self) -> None:
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}/stream?after=0",
            500,
            "Internal Server Error",
            None,
            None,
        )
        self.addCleanup(error.close)
        self.patch_urlopen(side_effect=error)

        response = self.client.get(STREAM_PATH)

        body = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(body["details"]["upstream_status"], 500)
        self.assertTrue(body["retriable"])

    def test_mid_stream_upstream_failure_emits_error_event(self) -> None:
        first = b'data: {"type":"assistant_delta","text":"\\u4f60"}\n\n'
        fake = FakeStreamResponse([first], error=OSError("connection reset"))
        self.patch_urlopen(response=fake)

        response, received = self.read_stream()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received[0], first)
        self.assertEqual(received[1], ERROR_EVENT)
        self.assertEqual(len(received), 2)
        payload = json.loads(received[1].decode("utf-8")[len("data: ") :])
        self.assertEqual(
            payload, {"type": "error", "code": "agent_runtime_unavailable"}
        )
        self.assertGreaterEqual(fake.close_calls, 1)

    # -- 日志 ---------------------------------------------------------
    def test_stream_content_is_not_logged(self) -> None:
        secret = "绝密对话-XYZ-998877"
        chunk = (
            'data: {"type":"assistant_delta","text":"%s"}\n\n' % secret
        ).encode("utf-8")
        fake = FakeStreamResponse([chunk])
        self.patch_urlopen(response=fake)

        with mock.patch.object(bp_module, "logger") as fake_logger:
            response, received = self.read_stream()

        self.assertEqual(b"".join(received), chunk)
        self.assertNotIn(secret, repr(fake_logger.mock_calls))
        self.assertNotIn(secret, str(dict(response.headers)))


if __name__ == "__main__":
    unittest.main()
