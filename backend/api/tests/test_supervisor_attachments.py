# -*- coding: utf-8 -*-
"""主管附件代理接口测试（不连接真实 5000/3082）.

覆盖：上传（桌面通道/本机闸门、kind/data/mediaType/name 校验、25 MiB 正文上限 413、
上游 400 → 400 且只取安全 reason、503/502、日志不落 base64/文件名）、
读取（attachmentId 形状、kind 缺省 file/规范化、字节与 Content-Type/Length/
Disposition 透传、404/503/502、no-store、read1 分块与 read 回退、提前关闭释放上游）、
messages 附件引用（≤20、形状校验、白名单透传）。上游一律由
``urllib.request.urlopen`` 的 mock 提供，二进制流用 Flask test client ``buffered=False``。
"""
from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend.api.blueprints import agent_runtime as bp_module

UPLOAD_PATH = "/api/agent_runtime/supervisor/attachments"
DOWNLOAD_PATH = "/api/agent_runtime/supervisor/attachments/att-1"
MESSAGES_PATH = "/api/agent_runtime/supervisor/messages"
UPSTREAM_BASE = "http://127.0.0.1:3082/orchestrator/api/supervisor"
UPSTREAM_ATTACHMENTS = f"{UPSTREAM_BASE}/attachments"
#: 一段最小的“图片字节”（只用于 base64 形状，不参与解码）。
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")


class FakeJsonResponse:
    """urlopen 的 JSON 响应替身（上下文管理器 + status + read）。"""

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

    def __enter__(self) -> "FakeJsonResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeBinaryResponse:
    """附件字节响应替身：按预置 chunk 分块 ``read1``/``read``，记录分块/关闭/头。

    ``error`` 在缓冲 chunk 读完后抛出，用于模拟上游传输中断；
    ``sock`` 非 None 时伪造 ``fp.raw._sock``，用于断言读超时被放宽。
    """

    def __init__(
        self,
        chunks,
        *,
        status: int = 200,
        headers: dict | None = None,
        error=None,
        sock=None,
    ) -> None:
        self.status = status
        self.headers = dict(headers or {})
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


class FakeLegacyBinaryResponse(FakeBinaryResponse):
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
    """记录 read 参数的错误正文替身（断言读取上限、没有整段转述）。"""

    def __init__(self, payload: bytes) -> None:
        super().__init__(payload)
        self.read_calls: list = []

    def read(self, *args, **kwargs) -> bytes:
        self.read_calls.append(args[0] if args else None)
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


class SupervisorAttachmentApiTest(unittest.TestCase):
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
        # 默认吞掉预期内的 warning（503/502/400 用例），避免污染测试输出；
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

    def http_error(self, code: int, body: bytes = b"", *, path: str = UPLOAD_PATH):
        """构造带可追踪正文的 HTTPError，并登记清理。"""
        reader = TrackingReader(body)
        error = urllib.error.HTTPError(
            f"{UPSTREAM_BASE}{path}", code, "error-reason", None, reader
        )
        self.addCleanup(error.close)
        return error, reader

    def upstream_body(self, request_object) -> dict:
        return json.loads(request_object.data.decode("utf-8"))

    def assert_error(self, response, status: int, code: str) -> dict:
        self.assertEqual(response.status_code, status)
        body = response.get_json()
        self.assertEqual(body["code"], status)
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], code)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return body["error"]

    def read_stream(self, path: str):
        """``buffered=False`` 读取完整二进制流，返回 (response, chunks)。"""
        response = self.client.get(path, buffered=False)
        chunks = list(response.response)
        response.close()
        return response, chunks

    # -- 闸门 ---------------------------------------------------------
    def test_upload_and_download_require_desktop_channel(self) -> None:
        mocked = self.patch_urlopen(response=FakeJsonResponse({"attachment": {}}))
        bare = self.app.test_client()

        upload = bare.post(
            UPLOAD_PATH,
            json={"kind": "image", "mediaType": "image/png", "data": PNG_B64},
        )
        download = bare.get(DOWNLOAD_PATH)

        self.assert_error(upload, 400, "company_human_channel_required")
        self.assert_error(download, 400, "company_human_channel_required")
        mocked.assert_not_called()

    def test_upload_and_download_reject_non_local_remote_addr(self) -> None:
        mocked = self.patch_urlopen(response=FakeJsonResponse({"attachment": {}}))

        upload = self.client.post(
            UPLOAD_PATH,
            json={"kind": "image", "mediaType": "image/png", "data": PNG_B64},
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        download = self.client.get(
            DOWNLOAD_PATH, environ_base={"REMOTE_ADDR": "10.0.0.9"}
        )

        self.assert_error(upload, 403, "company_local_only")
        self.assert_error(download, 403, "company_local_only")
        mocked.assert_not_called()

    def test_attachment_routes_enforce_http_methods(self) -> None:
        self.assertEqual(self.client.get(UPLOAD_PATH).status_code, 405)
        self.assertEqual(self.client.post(DOWNLOAD_PATH).status_code, 405)

    # -- 上传：成功透传 -----------------------------------------------
    def test_upload_passthrough_forwards_whitelisted_fields(self) -> None:
        reference = {
            "id": "att-1",
            "kind": "image",
            "mediaType": "image/png",
            "size": len(PNG_BYTES),
        }
        mocked = self.patch_urlopen(
            response=FakeJsonResponse(
                {"attachment": reference, "internal_debug": "must-not-leak"}
            )
        )

        response = self.client.post(
            UPLOAD_PATH,
            json={
                "kind": "image",
                "mediaType": "image/png",
                "data": PNG_B64,
                "name": "ignored-for-image.png",
                "extra": "must-not-forward",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {"attachment": reference})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "POST")
        self.assertEqual(request_object.full_url, UPSTREAM_ATTACHMENTS)
        self.assertEqual(mocked.call_args.kwargs["timeout"], 15.0)
        headers = {
            name.lower(): value for name, value in request_object.headers.items()
        }
        self.assertEqual(headers["x-orchestrator-request"], "1")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn("x-company-channel", headers)
        self.assertEqual(
            self.upstream_body(request_object),
            {"kind": "image", "mediaType": "image/png", "data": PNG_B64},
        )

    def test_upload_file_forwards_optional_name_and_media_type(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-2"}})
        )

        response = self.client.post(
            UPLOAD_PATH,
            json={
                "kind": "FILE",
                "name": "  季度报告.pdf  ",
                "mediaType": "application/pdf",
                "data": base64.b64encode(b"%PDF-1.4").decode("ascii"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.upstream_body(mocked.call_args.args[0]),
            {
                "kind": "file",
                "mediaType": "application/pdf",
                "data": base64.b64encode(b"%PDF-1.4").decode("ascii"),
                "name": "季度报告.pdf",
            },
        )

    def test_upload_response_without_attachment_reference_is_502(self) -> None:
        self.patch_urlopen(
            response=FakeJsonResponse({"ok": True, "attachment": "not-an-object"})
        )

        response = self.client.post(
            UPLOAD_PATH,
            json={"kind": "image", "mediaType": "image/png", "data": PNG_B64},
        )

        error = self.assert_error(response, 502, "supervisor_upstream_error")
        self.assertEqual(error["details"]["upstream_status"], 200)

    # -- 上传：字段校验 -----------------------------------------------
    def test_upload_rejects_missing_or_invalid_kind_and_data(self) -> None:
        mocked = self.patch_urlopen(response=FakeJsonResponse({"attachment": {}}))

        cases = (
            ({}, "invalid_kind"),
            ({"kind": "video", "data": PNG_B64}, "invalid_kind"),
            ({"kind": 1, "data": PNG_B64}, "invalid_kind"),
            ({"kind": None, "data": PNG_B64}, "invalid_kind"),
            ({"kind": "file"}, "invalid_data"),
            ({"kind": "file", "data": ""}, "invalid_data"),
            ({"kind": "file", "data": "   \n\t "}, "invalid_data"),
            ({"kind": "file", "data": 123}, "invalid_data"),
        )
        for payload, reason in cases:
            with self.subTest(payload=payload, reason=reason):
                response = self.client.post(UPLOAD_PATH, json=payload)
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], reason)
        mocked.assert_not_called()

    def test_upload_image_requires_allowed_media_type(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )

        for media_type in (None, "", "  ", "text/plain", "image/svg+xml", 5):
            with self.subTest(media_type=media_type):
                payload = {"kind": "image", "data": PNG_B64}
                if media_type is not None:
                    payload["mediaType"] = media_type
                response = self.client.post(UPLOAD_PATH, json=payload)
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_media_type")
                self.assertEqual(
                    error["details"]["allowed"],
                    ["image/gif", "image/jpeg", "image/png", "image/webp"],
                )
        mocked.assert_not_called()

        for media_type in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            with self.subTest(accepted=media_type):
                response = self.client.post(
                    UPLOAD_PATH,
                    json={
                        "kind": "image",
                        "mediaType": media_type,
                        "data": PNG_B64,
                    },
                )
                self.assertEqual(response.status_code, 200)
        self.assertEqual(mocked.call_count, 4)

    def test_upload_file_name_length_limit(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )
        limit = bp_module.SUPERVISOR_ATTACHMENT_NAME_MAX

        response = self.client.post(
            UPLOAD_PATH, json={"kind": "file", "name": "x" * limit, "data": PNG_B64}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(self.upstream_body(mocked.call_args.args[0])["name"]), limit
        )

        for name, reason in (
            ("x" * (limit + 1), "invalid_name"),
            (123, "invalid_name"),
            (["a"], "invalid_name"),
        ):
            with self.subTest(name_size=len(name) if isinstance(name, str) else name):
                response = self.client.post(
                    UPLOAD_PATH,
                    json={"kind": "file", "name": name, "data": PNG_B64},
                )
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], reason)
                if isinstance(name, str):
                    self.assertEqual(error["details"]["max_length"], limit)
                    self.assertEqual(error["details"]["length"], len(name))

        # 空白 name 视作未提供：不校验、不转发。
        response = self.client.post(
            UPLOAD_PATH, json={"kind": "file", "name": "   ", "data": PNG_B64}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("name", self.upstream_body(mocked.call_args.args[0]))

    # -- 上传：正文上限与错误映射 -------------------------------------
    def test_upload_content_length_over_limit_returns_413(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )
        limit = bp_module.SUPERVISOR_ATTACHMENT_MAX_BYTES

        response = self.client.post(
            UPLOAD_PATH,
            json={"kind": "image", "mediaType": "image/png", "data": PNG_B64},
            environ_overrides={"CONTENT_LENGTH": str(limit + 1)},
        )

        error = self.assert_error(response, 413, "company_payload_too_large")
        self.assertEqual(error["details"]["max_bytes"], limit)
        self.assertEqual(error["details"]["content_length"], limit + 1)
        self.assertFalse(error["retriable"])
        mocked.assert_not_called()

    def test_upload_rejects_non_object_payload(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )

        not_json = self.client.post(
            UPLOAD_PATH, data="not-json", content_type="application/json"
        )
        error = self.assert_error(not_json, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_payload")

        list_body = self.client.post(UPLOAD_PATH, json=[1, 2])
        error = self.assert_error(list_body, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_payload")

        mocked.assert_not_called()

    def test_upload_without_content_length_reads_capped_body(self) -> None:
        payload = {"kind": "file", "data": "QUJD"}
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )

        response = self.client.post(
            UPLOAD_PATH,
            data=json.dumps(payload).encode("utf-8"),
            content_type="application/json",
            environ_overrides={
                "CONTENT_LENGTH": None,
                "wsgi.input_terminated": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.upstream_body(mocked.call_args.args[0]),
            {"kind": "file", "data": "QUJD"},
        )

        # 分块传输没有 Content-Length：同样按上限截断 → 413（临时调小上限免造 25 MiB）。
        with mock.patch.object(bp_module, "SUPERVISOR_ATTACHMENT_MAX_BYTES", 8):
            response = self.client.post(
                UPLOAD_PATH,
                data=b'{"kind":"file","data":"QUJD"}',
                content_type="application/json",
                environ_overrides={
                    "CONTENT_LENGTH": None,
                    "wsgi.input_terminated": True,
                },
            )
        error = self.assert_error(response, 413, "company_payload_too_large")
        self.assertEqual(error["details"]["max_bytes"], 8)
        self.assertEqual(error["details"]["content_length"], 9)  # 上限 + 1 字节

    def test_upload_upstream_400_uses_only_safe_reason(self) -> None:
        cases = (
            (
                json.dumps(
                    {
                        "code": 400,
                        "error": {
                            "code": "too_large",
                            "message": "SECRET-UPSTREAM 用户原文 /etc/passwd",
                        },
                    }
                ).encode("utf-8"),
                "too_large",
            ),
            (
                json.dumps(
                    {"error": {"code": "bad", "details": {"reason": "invalid_base64"}}}
                ).encode("utf-8"),
                "invalid_base64",
            ),
            (b"not-json SECRET-BODY", "invalid_attachment"),
            (
                json.dumps({"error": {"code": "<script>alert(1)</script>"}}).encode(
                    "utf-8"
                ),
                "invalid_attachment",
            ),
        )
        for body, expected in cases:
            with self.subTest(reason=expected):
                error, reader = self.http_error(400, body)
                self.patch_urlopen(side_effect=error)

                response = self.client.post(
                    UPLOAD_PATH,
                    json={
                        "kind": "image",
                        "mediaType": "image/png",
                        "data": PNG_B64,
                    },
                )

                payload = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(payload["details"]["reason"], expected)
                # 只读上限内的错误正文，且一个字节都不回显。
                self.assertEqual(
                    reader.read_calls, [bp_module.SUPERVISOR_ATTACHMENT_ERROR_BYTES]
                )
                text = response.get_data(as_text=True)
                self.assertNotIn("SECRET", text)
                self.assertNotIn("/etc/passwd", text)
                self.assertNotIn("<script>", text)

    def test_upload_unreachable_and_upstream_errors(self) -> None:
        self.patch_urlopen(side_effect=urllib.error.URLError("connection refused"))
        response = self.client.post(
            UPLOAD_PATH, json={"kind": "file", "data": PNG_B64}
        )
        error = self.assert_error(response, 503, "agent_runtime_unavailable")
        self.assertTrue(error["retriable"])
        self.assertEqual(error["details"]["hint"], "先启动运行时")

        self.patch_urlopen(side_effect=TimeoutError("timed out"))
        response = self.client.post(
            UPLOAD_PATH, json={"kind": "file", "data": PNG_B64}
        )
        self.assert_error(response, 503, "agent_runtime_unavailable")

        for status, retriable in ((500, True), (409, False)):
            with self.subTest(upstream_status=status):
                error, reader = self.http_error(status, b"SECRET-UPSTREAM-BODY")
                self.patch_urlopen(side_effect=error)
                response = self.client.post(
                    UPLOAD_PATH, json={"kind": "file", "data": PNG_B64}
                )
                payload = self.assert_error(
                    response, 502, "supervisor_upstream_error"
                )
                self.assertEqual(payload["details"]["upstream_status"], status)
                self.assertEqual(payload["retriable"], retriable)
                # 非 400 不读上游错误正文（更不回显）。
                self.assertEqual(reader.read_calls, [])
                self.assertNotIn("SECRET-UPSTREAM-BODY", response.get_data(as_text=True))

    def test_upload_does_not_log_base64_or_name(self) -> None:
        self.patch_urlopen(
            response=FakeJsonResponse({"attachment": {"id": "att-1"}})
        )
        secret_bytes = b"SECRET-ATTACHMENT-BYTES-998877"
        secret_b64 = base64.b64encode(secret_bytes).decode("ascii")
        secret_name = "绝密文件名-XYZ.pdf"

        with mock.patch.object(bp_module, "logger") as fake_logger:
            response = self.client.post(
                UPLOAD_PATH,
                json={
                    "kind": "file",
                    "name": secret_name,
                    "data": secret_b64,
                },
            )

        self.assertEqual(response.status_code, 200)
        calls = repr(fake_logger.mock_calls)
        self.assertNotIn(secret_b64, calls)
        self.assertNotIn(secret_name, calls)
        self.assertNotIn(secret_b64, response.get_data(as_text=True))
        # 只记 kind 与 base64 字符数（可观测但不敏感）。
        debug_calls = fake_logger.debug.call_args_list
        self.assertTrue(
            any(
                len(call.args) >= 3
                and call.args[1] == "file"
                and call.args[2] == len(secret_b64)
                for call in debug_calls
            ),
            debug_calls,
        )

    # -- 读取：参数校验 -----------------------------------------------
    def test_download_rejects_invalid_attachment_id(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeBinaryResponse([b"x"], headers={"Content-Type": "image/png"})
        )

        invalid_ids = (
            "a" * 129,
            "bad$id",
            "has space",
            'quote"id',
            "..",
            ".",
            "中文id",
        )
        for attachment_id in invalid_ids:
            with self.subTest(attachment_id=attachment_id):
                response = self.client.get(
                    f"/api/agent_runtime/supervisor/attachments/{attachment_id}"
                )
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(
                    error["details"]["reason"], "invalid_attachment_id"
                )
        mocked.assert_not_called()

        # 边界：128 个合法字符可以通过形状校验。
        longest = "a" * 128
        response = self.client.get(
            f"/api/agent_runtime/supervisor/attachments/{longest}?kind=file"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            mocked.call_args.args[0].full_url.startswith(
                f"{UPSTREAM_ATTACHMENTS}/{longest}?kind=file"
            )
        )

    def test_download_kind_defaults_and_normalizes(self) -> None:
        for query, expected in (
            ("", "kind=file"),
            ("?kind=", "kind=file"),
            ("?kind=%20IMAGE%20", "kind=image"),
            ("?kind=file", "kind=file"),
        ):
            with self.subTest(query=query):
                mocked = self.patch_urlopen(
                    response=FakeBinaryResponse(
                        [b"data"], headers={"Content-Type": "image/png"}
                    )
                )
                response, _ = self.read_stream(f"{DOWNLOAD_PATH}{query}")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    mocked.call_args.args[0].full_url.endswith(expected)
                )

        mocked = self.patch_urlopen(
            response=FakeBinaryResponse([b"data"], headers={"Content-Type": "image/png"})
        )
        response = self.client.get(f"{DOWNLOAD_PATH}?kind=video")
        error = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_kind")
        self.assertEqual(error["details"]["allowed"], ["image", "file"])
        self.assertEqual(error["details"]["default"], "file")
        mocked.assert_not_called()

    # -- 读取：字节与响应头 -------------------------------------------
    def test_download_streams_bytes_and_passes_through_headers(self) -> None:
        chunks = [PNG_BYTES[:8], PNG_BYTES[8:], b"\x00" * 5]
        total = sum(len(chunk) for chunk in chunks)
        headers = {
            "Content-Type": "image/png",
            "Content-Length": str(total),
            "Content-Disposition": 'inline; filename="chart.png"',
        }
        fake = FakeBinaryResponse(chunks, headers=headers)
        mocked = self.patch_urlopen(response=fake)
        self.client.environ_base["HTTP_COOKIE"] = "session=SECRET-COOKIE"

        response, received = self.read_stream(f"{DOWNLOAD_PATH}?kind=image")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertEqual(response.headers["Content-Length"], str(total))
        self.assertEqual(
            response.headers["Content-Disposition"],
            'inline; filename="chart.png"',
        )
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(received, chunks)
        self.assertEqual(b"".join(received), PNG_BYTES + b"\x00" * 5)
        # 逐块 read1（没有整体 read(-1)），结束后关闭上游。
        self.assertEqual(
            set(fake.read1_calls), {bp_module.SUPERVISOR_ATTACHMENT_CHUNK_BYTES}
        )
        self.assertEqual(fake.read_calls, [])
        self.assertGreaterEqual(fake.close_calls, 1)

        request_object = mocked.call_args.args[0]
        self.assertEqual(request_object.get_method(), "GET")
        self.assertEqual(
            request_object.full_url, f"{UPSTREAM_ATTACHMENTS}/att-1?kind=image"
        )
        self.assertEqual(
            mocked.call_args.kwargs["timeout"],
            bp_module.SUPERVISOR_ATTACHMENT_CONNECT_TIMEOUT,
        )
        upstream_headers = {
            name.lower(): value for name, value in request_object.headers.items()
        }
        self.assertEqual(upstream_headers["x-orchestrator-request"], "1")
        self.assertNotIn("x-company-channel", upstream_headers)
        self.assertNotIn("cookie", upstream_headers)
        self.assertNotIn("SECRET-COOKIE", json.dumps(upstream_headers))

    def test_download_falls_back_to_read_and_relaxes_timeout(self) -> None:
        legacy = FakeLegacyBinaryResponse([b"abc", b"def"])
        self.assertIsNone(legacy.read1)
        self.patch_urlopen(response=legacy)

        response, received = self.read_stream(DOWNLOAD_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, [b"abc", b"def"])
        self.assertEqual(
            set(legacy.read_calls), {bp_module.SUPERVISOR_ATTACHMENT_CHUNK_BYTES}
        )

        sock = FakeSocket()
        fake = FakeBinaryResponse([b"abc"], sock=sock)
        self.patch_urlopen(response=fake)
        self.read_stream(DOWNLOAD_PATH)
        self.assertEqual(sock.set_calls, [None])
        self.assertIsNone(sock.timeout)

    def test_download_drops_unsafe_or_missing_upstream_headers(self) -> None:
        unsafe = FakeBinaryResponse(
            [b"hello"],
            headers={
                "Content-Type": "text/html\r\nInjected: 1",
                "Content-Length": "5abc",
                "Content-Disposition": 'inline\r\nInjected: 1; filename="x.bin"',
            },
        )
        self.patch_urlopen(response=unsafe)

        response, received = self.read_stream(DOWNLOAD_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Content-Type"], "application/octet-stream"
        )
        self.assertNotIn("Content-Length", response.headers)
        self.assertNotIn("Content-Disposition", response.headers)
        self.assertNotIn("Injected", json.dumps(dict(response.headers)))
        self.assertEqual(received, [b"hello"])

        empty = FakeBinaryResponse([b"hi"], headers={})
        self.patch_urlopen(response=empty)
        response, _ = self.read_stream(DOWNLOAD_PATH)
        self.assertEqual(
            response.headers["Content-Type"], "application/octet-stream"
        )
        self.assertNotIn("Content-Disposition", response.headers)

    # -- 读取：错误映射与释放 -----------------------------------------
    def test_download_404_maps_to_attachment_missing_without_reading_body(self) -> None:
        error, reader = self.http_error(
            404, b"SECRET-UPSTREAM /tmp/attachment.bin", path="/attachments/att-1"
        )
        self.patch_urlopen(side_effect=error)

        response = self.client.get(DOWNLOAD_PATH)

        payload = self.assert_error(
            response, 404, "supervisor_attachment_missing"
        )
        self.assertFalse(payload["retriable"])
        text = response.get_data(as_text=True)
        self.assertNotIn("SECRET-UPSTREAM", text)
        self.assertNotIn("attachment.bin", text)
        self.assertEqual(reader.read_calls, [])  # 上游错误正文一个字节都没读

    def test_download_unreachable_and_upstream_errors(self) -> None:
        self.patch_urlopen(side_effect=urllib.error.URLError("refused"))
        response = self.client.get(DOWNLOAD_PATH)
        error = self.assert_error(response, 503, "agent_runtime_unavailable")
        self.assertTrue(error["retriable"])
        self.assertEqual(error["details"]["hint"], "先启动运行时")

        self.patch_urlopen(side_effect=TimeoutError("timed out"))
        self.assert_error(
            self.client.get(DOWNLOAD_PATH), 503, "agent_runtime_unavailable"
        )

        for status, retriable in ((500, True), (400, False), (403, False)):
            with self.subTest(upstream_status=status):
                error, _ = self.http_error(status, path="/attachments/att-1")
                self.patch_urlopen(side_effect=error)
                payload = self.assert_error(
                    self.client.get(DOWNLOAD_PATH), 502, "supervisor_upstream_error"
                )
                self.assertEqual(payload["details"]["upstream_status"], status)
                self.assertEqual(payload["retriable"], retriable)

    def test_download_generator_close_releases_upstream(self) -> None:
        fake = FakeBinaryResponse([b"first", b"second"])
        stream = bp_module._supervisor_attachment_chunks(fake)

        self.assertEqual(next(stream), b"first")
        stream.close()  # 模拟 GeneratorExit：不得抛异常

        self.assertGreaterEqual(fake.close_calls, 1)

    def test_download_response_close_midstream_releases_upstream(self) -> None:
        fake = FakeBinaryResponse([b"first", b"second"])
        self.patch_urlopen(response=fake)

        response = self.client.get(DOWNLOAD_PATH, buffered=False)
        iterator = iter(response.response)
        self.assertEqual(next(iterator), b"first")
        response.close()

        self.assertGreaterEqual(fake.close_calls, 1)

    def test_download_midstream_read_error_adds_no_extra_bytes(self) -> None:
        first = PNG_BYTES[:8]
        fake = FakeBinaryResponse([first], error=OSError("connection reset"))
        self.patch_urlopen(response=fake)

        response, received = self.read_stream(DOWNLOAD_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, [first])  # 二进制流不补任何“错误事件”字节
        self.assertGreaterEqual(fake.close_calls, 1)

    # -- messages 附件引用 --------------------------------------------
    def test_messages_attachments_passthrough_without_base64(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"accepted": True, "status": "running"})
        )

        response = self.client.post(
            MESSAGES_PATH,
            json={
                "text": "  看看这两张图  ",
                "mode": "queue",
                "attachments": [
                    {
                        "kind": "IMAGE",
                        "attachmentId": "att-1",
                        "name": "chart.png",
                        "data": PNG_B64,
                        "extra": "must-not-forward",
                    },
                    {"kind": "file", "attachmentId": "att-2"},
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"], {"accepted": True, "status": "running"}
        )
        self.assertEqual(
            self.upstream_body(mocked.call_args.args[0]),
            {
                "text": "看看这两张图",
                "mode": "queue",
                "attachments": [
                    {"kind": "image", "attachmentId": "att-1", "name": "chart.png"},
                    {"kind": "file", "attachmentId": "att-2"},
                ],
            },
        )

    def test_messages_full_attachment_metadata_is_forwarded(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"accepted": True, "status": "running"})
        )
        ref = {
            "kind": "image",
            "attachmentId": "att-full",
            "mediaType": "image/png",
            "name": "chart.png",
            "bytes": 1234,
            "width": 640,
            "height": 480,
        }

        response = self.client.post(
            MESSAGES_PATH, json={"text": "看图", "attachments": [ref]}
        )

        self.assertEqual(response.status_code, 200)
        # fork 需要完整 ref 才能构造 content blocks：元数据必须保留，字节字段不转发。
        self.assertEqual(
            self.upstream_body(mocked.call_args.args[0])["attachments"], [ref]
        )

    def test_messages_pure_attachment_with_empty_text_is_allowed(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"accepted": True, "status": "running"})
        )

        response = self.client.post(
            MESSAGES_PATH,
            json={
                "text": "   ",
                "attachments": [
                    {"kind": "file", "attachmentId": "att-1", "name": "a.txt", "bytes": 3}
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        body = self.upstream_body(mocked.call_args.args[0])
        self.assertEqual(body["text"], "")
        self.assertEqual(body["mode"], "steer")
        self.assertEqual(
            body["attachments"],
            [{"kind": "file", "attachmentId": "att-1", "name": "a.txt", "bytes": 3}],
        )

    def test_messages_still_requires_text_without_attachments(self) -> None:
        mocked = self.patch_urlopen(response=FakeJsonResponse({"accepted": True}))

        response = self.client.post(MESSAGES_PATH, json={"text": "   "})

        error = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "empty_text")
        mocked.assert_not_called()

    def test_messages_upstream_400_maps_to_client_400(self) -> None:
        error, reader = self.http_error(
            400,
            b'{"error":{"code":"supervisor_invalid_attachment"}}',
            path=MESSAGES_PATH,
        )
        self.patch_urlopen(side_effect=error)

        response = self.client.post(
            MESSAGES_PATH,
            json={
                "text": "看图",
                "attachments": [{"kind": "image", "attachmentId": "att-1"}],
            },
        )

        body = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(body["details"]["reason"], "supervisor_rejected")
        self.assertEqual(reader.read_calls, [])  # 上游 400 正文不读

    def test_messages_without_attachments_keeps_legacy_body(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"accepted": True, "status": "running"})
        )

        response = self.client.post(MESSAGES_PATH, json={"text": "你好"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.upstream_body(mocked.call_args.args[0]),
            {"text": "你好", "mode": "steer"},
        )

        response = self.client.post(
            MESSAGES_PATH, json={"text": "你好", "attachments": []}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("attachments", self.upstream_body(mocked.call_args.args[0]))

    def test_messages_attachment_limit_is_20(self) -> None:
        mocked = self.patch_urlopen(
            response=FakeJsonResponse({"accepted": True, "status": "running"})
        )
        limit = bp_module.SUPERVISOR_ATTACHMENT_REFS_MAX
        refs = [
            {"kind": "image", "attachmentId": f"att-{index}"}
            for index in range(limit)
        ]

        response = self.client.post(
            MESSAGES_PATH, json={"text": "看图", "attachments": refs}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(self.upstream_body(mocked.call_args.args[0])["attachments"]), limit
        )

        response = self.client.post(
            MESSAGES_PATH,
            json={
                "text": "看图",
                "attachments": refs + [{"kind": "file", "attachmentId": "att-20"}],
            },
        )
        error = self.assert_error(response, 400, "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "too_many_attachments")
        self.assertEqual(error["details"]["max_count"], limit)
        self.assertEqual(error["details"]["count"], limit + 1)

    def test_messages_attachment_shape_validation(self) -> None:
        mocked = self.patch_urlopen(response=FakeJsonResponse({"accepted": True}))
        invalid = (
            "not-a-list",
            {"kind": "image", "attachmentId": "att-1"},
            [1],
            [{"kind": "image"}],
            [{"attachmentId": "att-1"}],
            [{"kind": "video", "attachmentId": "att-1"}],
            [{"kind": "image", "attachmentId": "bad$id"}],
            [{"kind": "image", "attachmentId": "a" * 129}],
            [
                {"kind": "image", "attachmentId": "att-1"},
                {"kind": "file", "attachmentId": None},
            ],
        )
        for attachments in invalid:
            with self.subTest(attachments=attachments):
                response = self.client.post(
                    MESSAGES_PATH,
                    json={"text": "你好", "attachments": attachments},
                )
                error = self.assert_error(
                    response, 400, "company_invalid_argument"
                )
                self.assertEqual(error["details"]["reason"], "invalid_attachments")
        mocked.assert_not_called()
