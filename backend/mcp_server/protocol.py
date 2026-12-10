# -*- coding: utf-8 -*-
"""JSON-RPC 2.0 / MCP stdio 协议的最小实现（只用标准库）。

本模块只负责消息的编解码、错误码和协议版本协商，不做任何 IO。
服务端循环在 :mod:`backend.mcp_server.server`，业务工具在
:mod:`backend.mcp_server.tools`。

MCP stdio 传输约定：stdin/stdout 上每行一个 UTF-8 JSON 对象（NDJSON），
stdout 只能出现协议消息；日志一律写 stderr。
"""
from __future__ import annotations

import json
import math
from typing import Any

JSONRPC_VERSION = "2.0"

# ── JSON-RPC 2.0 错误码 ──
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

#: 客户端未请求版本、或请求了未实现版本时的回退版本。
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

#: 本服务实际实现语义的 MCP 协议版本。新增版本前必须先核对规范差异。
SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)

SERVER_NAME = "stock-classroom-mcp"
SERVER_VERSION = "0.1.0"


class JsonRpcError(Exception):
    """带 JSON-RPC 错误码的协议层异常。

    工具执行失败**不**使用本异常（要返回 ``isError: true`` 的工具结果）；
    本异常只用于请求本身不合法：解析失败、未知方法、参数错误等。
    """

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data

    def as_error(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


def negotiate_protocol_version(requested: Any) -> str:
    """客户端请求的版本若受支持就沿用，否则回退到 2024-11-05。"""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def parse_line(line: str | bytes) -> dict[str, Any]:
    """把一行 NDJSON 解析成 JSON-RPC 对象。

    - 非法 UTF-8 / 非法 JSON → ``-32700``；
    - 合法 JSON 但不是对象（含 batch 数组）→ ``-32600``。
    """
    if isinstance(line, bytes):
        try:
            line = line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JsonRpcError(
                PARSE_ERROR, "Parse error", {"reason": f"invalid utf-8: {exc}"}
            ) from None

    text = line.strip().lstrip("\ufeff")
    try:
        message = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JsonRpcError(
            PARSE_ERROR, "Parse error", {"reason": str(exc)}
        ) from None

    if not isinstance(message, dict):
        raise JsonRpcError(
            INVALID_REQUEST,
            "Invalid Request",
            {"reason": "batch or non-object message is not supported"},
        )
    return message


def is_notification(message: dict[str, Any]) -> bool:
    """没有 ``id`` 成员即通知；``id: null`` 仍视为请求（规范允许 null id）。"""
    return "id" not in message


def request_id(message: dict[str, Any]) -> Any:
    return message.get("id")


def validate_envelope(message: dict[str, Any]) -> None:
    """校验 JSON-RPC 信封；不规范时抛 :class:`JsonRpcError`。"""
    if message.get("jsonrpc") != JSONRPC_VERSION:
        raise JsonRpcError(
            INVALID_REQUEST, "Invalid Request", {"reason": "jsonrpc must be '2.0'"}
        )

    method = message.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcError(
            INVALID_REQUEST,
            "Invalid Request",
            {"reason": "method must be a non-empty string"},
        )

    if "id" in message:
        rid = message["id"]
        if rid is not None and (
            isinstance(rid, bool) or not isinstance(rid, (str, int, float))
        ):
            raise JsonRpcError(
                INVALID_REQUEST,
                "Invalid Request",
                {"reason": "id must be a string, number or null"},
            )

    if (
        "params" in message
        and message["params"] is not None
        and not isinstance(message["params"], (dict, list))
    ):
        raise JsonRpcError(
            INVALID_PARAMS,
            "Invalid params",
            {"reason": "params must be an object or array"},
        )


def make_response(rid: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": rid, "result": result}


def make_error(
    rid: Any, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": rid, "error": error}


def error_response(exc: JsonRpcError, rid: Any) -> dict[str, Any]:
    return make_error(rid, exc.code, exc.message, exc.data)


def jsonable(value: Any) -> Any:
    """把工具返回值整理成严格 JSON 可编码的结构。

    - 非有限浮点（NaN/Inf）→ ``None``，避免输出非法 JSON；
    - ``Path`` 等非 JSON 对象 → 字符串；
    - dict 的 key 统一转成字符串。
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    return str(value)


def dumps(message: dict[str, Any]) -> str:
    """编码成**单行** JSON（NDJSON 要求），保留中文。"""
    return json.dumps(
        message, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
