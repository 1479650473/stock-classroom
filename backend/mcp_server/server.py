# -*- coding: utf-8 -*-
"""stock-classroom MCP stdio 服务端：NDJSON 读 stdin，协议消息写 stdout。

运行（cwd = 仓库根）：

    C:\\Python314\\python.exe -m backend.mcp_server

设计要点：
- stdout **只**写 JSON-RPC 协议消息；所有日志/栈写 stderr；
- stdin EOF → 退出码 0；顶层未捕获异常 → 栈 + 非 0；
- 单个请求内的工具异常不会杀死进程，而是返回 ``isError: true`` 的工具结果。
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, BinaryIO

from . import protocol, tools


LOG_PREFIX = "[stock-classroom-mcp]"


def _log(message: str) -> None:
    print(f"{LOG_PREFIX} {message}", file=sys.stderr, flush=True)


class ClientGone(Exception):
    """stdout 已断开（客户端关闭管道）；按正常 EOF 退出。"""


class McpServer:
    def __init__(
        self,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        self._stdin = stdin if stdin is not None else sys.stdin.buffer
        self._stdout = stdout if stdout is not None else sys.stdout.buffer
        self._initialized = False
        self._protocol_version = protocol.DEFAULT_PROTOCOL_VERSION

    # ── 主循环 ────────────────────────────────────────────────────
    def run(self) -> int:
        try:
            for raw_line in self._stdin:
                if isinstance(raw_line, bytes):
                    if not raw_line.strip():
                        continue
                elif not str(raw_line).strip():
                    continue
                self.handle_line(raw_line)
        except ClientGone:
            _log("client closed stdout; exiting")
        return 0

    # ── 单行分发 ──────────────────────────────────────────────────
    def handle_line(self, raw_line: str | bytes) -> None:
        try:
            message = protocol.parse_line(raw_line)
        except protocol.JsonRpcError as exc:
            _log(f"parse error: {exc.message}")
            self._write(protocol.error_response(exc, None))
            return

        if protocol.is_notification(message):
            self._handle_notification(message)
            return
        self._handle_request(message)

    def _handle_notification(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method == "notifications/initialized":
            self._initialized = True
            _log("client initialized")
        elif isinstance(method, str) and method:
            _log(f"ignore notification: {method}")

    def _handle_request(self, message: dict[str, Any]) -> None:
        request_id = protocol.request_id(message)
        try:
            protocol.validate_envelope(message)
            params = message.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise protocol.JsonRpcError(
                    protocol.INVALID_PARAMS,
                    "Invalid params",
                    {"reason": "params must be an object for this server"},
                )
            result = self._dispatch(str(message["method"]), params)
            response = protocol.make_response(request_id, result)
        except protocol.JsonRpcError as exc:
            response = protocol.error_response(exc, request_id)
        except Exception as exc:  # 防御：dispatch 内的未知 bug 不应杀死服务端
            traceback.print_exc(file=sys.stderr)
            response = protocol.make_error(
                request_id,
                protocol.INTERNAL_ERROR,
                "Internal error",
                {"type": type(exc).__name__},
            )
        self._write(response)

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": tools.list_tools()}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "notifications/initialized":
            # 规范里它是通知；这里只是对“误带 id”的客户端保持宽容。
            self._initialized = True
            return {}
        raise protocol.JsonRpcError(
            protocol.METHOD_NOT_FOUND, f"Method not found: {method}"
        )

    # ── MCP 方法 ──────────────────────────────────────────────────
    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        negotiated = protocol.negotiate_protocol_version(requested)
        self._protocol_version = negotiated
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {}},
            "serverInfo": {
                "name": protocol.SERVER_NAME,
                "version": protocol.SERVER_VERSION,
            },
            "instructions": (
                "stock-classroom 量化研究工作台的领域工具（MCP stdio）。"
                "读工具只读：不写业务库、不提交运行、不读取凭据、不下单；"
                "写工具仅限公司账本 data/company.db（证据库、live 订单意向、投委会）："
                "幂等、每次写都由 company 层在同一事务内落审计。"
                "live 意向工具只能创建/查看 pending 意向，"
                "**没有** approve/reject/record_execution 工具，也没有任何下单、"
                "券商调用、行情库写入或凭据读取能力；人类审批只能在 Flask API 完成。"
                "投委会 chair 规则必须 actor_kind=human 才能 finalize。"
                "建议先用 sc_protocol_info 了解冻结口径，"
                "再用 sc_snapshot_describe / sc_data_quality_report 判断数据可用性。"
            ),
        }

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS,
                "Invalid params",
                {"reason": "tools/call 缺少非空 name"},
            )

        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS,
                "Invalid params",
                {"reason": "arguments 必须是 JSON 对象"},
            )

        tool = tools.get_tool(name)
        if tool is None:
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS,
                f"Unknown tool: {name}",
                {"available_tools": list(tools.TOOL_NAMES)},
            )

        errors = tools.validate_arguments(tool, arguments)
        if errors:
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS,
                "Invalid params",
                {"tool": name, "errors": errors},
            )

        try:
            data = tool["handler"](arguments)
        except tools.ToolError as exc:
            _log(f"tool {name} failed: {exc}")
            return self._tool_error(name, str(exc), exc)
        except Exception as exc:  # 工具 bug / 环境异常
            traceback.print_exc(file=sys.stderr)
            return self._tool_error(name, f"{type(exc).__name__}: {exc}")

        return self._tool_result(data)

    @staticmethod
    def _tool_result(data: Any) -> dict[str, Any]:
        if isinstance(data, str):
            text = data
        else:
            text = json.dumps(
                protocol.jsonable(data),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }

    @staticmethod
    def _tool_error(
        name: str, message: str, exc: tools.ToolError | None = None
    ) -> dict[str, Any]:
        """工具失败结果。

        带稳定错误码的 :class:`tools.ToolError`（Q3 写工具）返回
        ``{"ok": false, "error": {...}}`` JSON 文本；其余保持 Q2 的纯文本格式。
        """
        if exc is not None and exc.code:
            payload = exc.as_payload()
            payload["tool"] = name
            text = json.dumps(
                protocol.jsonable(payload),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        else:
            text = f"工具 {name} 执行失败：{message}"
        return {
            "content": [{"type": "text", "text": text}],
            "isError": True,
        }

    # ── 输出 ──────────────────────────────────────────────────────
    def _write(self, message: dict[str, Any]) -> None:
        payload = protocol.dumps(message).encode("utf-8") + b"\n"
        try:
            self._stdout.write(payload)
            self._stdout.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ClientGone(str(exc)) from None


def main() -> int:
    _log(
        f"{protocol.SERVER_NAME} {protocol.SERVER_VERSION} starting "
        f"(fallback protocol {protocol.DEFAULT_PROTOCOL_VERSION})"
    )
    try:
        return McpServer().run()
    except KeyboardInterrupt:
        _log("interrupted by user")
        return 130
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
