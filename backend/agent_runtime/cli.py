"""命令行入口：``python -m backend.agent_runtime.cli start|stop|status|health|logs``。

退出码：``0`` 正常、``1`` 失败、``2`` 未运行。

目录与端口可用环境变量重定向（测试/联调用）：
``SC_AGENT_RUNTIME_HOME`` / ``SC_AGENT_RUNTIME_DSH_HOME`` /
``SC_AGENT_RUNTIME_STATE_DIR`` / ``SC_AGENT_RUNTIME_LOG_DIR`` /
``SC_AGENT_RUNTIME_PROFILE`` / ``SC_AGENT_RUNTIME_HOST`` / ``SC_AGENT_RUNTIME_PORT``。
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .config import ConfigError, RuntimeConfig
from .health import HealthError
from .manager import ManagerError, RuntimeManager, RuntimeStatus

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_NOT_RUNNING = 2


def _emit(text: str) -> None:
    """打印一行；控制台编码不支持时退化为 ASCII 转义，避免 UnicodeEncodeError。"""
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def _emit_error(text: str) -> None:
    try:
        print(text, file=sys.stderr)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"), file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dsh-home", type=Path, default=None, help="DSH_HOME（profile 所在目录）")
    common.add_argument("--state-dir", type=Path, default=None, help="状态目录（runtime.json）")
    common.add_argument("--log-dir", type=Path, default=None, help="日志目录")
    common.add_argument("--profile", default=None, help="profile 名称（默认 quant-company）")
    common.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）")
    common.add_argument("--port", type=int, default=None, help="首选端口（默认 3082，被占用时递增）")
    common.add_argument("--timeout", type=float, default=None, help="启动/停止/就绪等待超时（秒）")
    common.add_argument("--json", action="store_true", help="以 JSON 输出")

    parser = argparse.ArgumentParser(
        prog="python -m backend.agent_runtime.cli",
        description="管理 dsh 量化虚拟公司运行时子进程",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start", parents=[common], help="启动运行时")
    start.add_argument("--force", action="store_true", help="已在运行时先停掉再启动")
    start.add_argument(
        "--wait", type=float, default=None, help="就绪等待秒数（默认取 timeout；0 表示不等待）"
    )

    stop = subparsers.add_parser("stop", parents=[common], help="停止运行时")
    stop.add_argument("--stop-timeout", type=float, default=None, help="停止超时秒数")

    subparsers.add_parser("status", parents=[common], help="查看状态")
    subparsers.add_parser("health", parents=[common], help="读管理 API 并输出摘要")

    logs = subparsers.add_parser("logs", parents=[common], help="查看运行时日志尾部")
    logs.add_argument("-n", "--lines", type=int, default=100, help="输出最后 N 行（默认 100）")

    return parser


def build_config(args: argparse.Namespace) -> RuntimeConfig:
    """命令行参数优先，未给出的字段回落到环境变量/默认值。"""
    overrides: dict[str, Any] = {}
    for name in ("dsh_home", "state_dir", "log_dir", "profile", "host", "port", "timeout"):
        value = getattr(args, name, None)
        if value is not None:
            overrides[name] = value
    return RuntimeConfig(**overrides)


def _status_payload(status: RuntimeStatus, config: RuntimeConfig) -> dict[str, Any]:
    payload = status.as_dict()
    payload["profile"] = config.profile
    return payload


def _print_status(status: RuntimeStatus, config: RuntimeConfig, as_json: bool) -> None:
    if as_json:
        _emit(json.dumps(_status_payload(status, config), ensure_ascii=False, indent=2))
        return
    _emit("运行时状态")
    _emit(f"  running : {status.running}")
    _emit(f"  ready   : {status.ready}")
    _emit(f"  pid     : {status.pid if status.pid is not None else '-'}")
    _emit(f"  port    : {status.port}")
    _emit(f"  profile : {config.profile}")
    _emit(f"  started : {status.started_at or '-'}")
    _emit(f"  log     : {status.log_file}")
    _emit(f"  detail  : {status.detail or '-'}")


def _cmd_start(manager: RuntimeManager, args: argparse.Namespace) -> int:
    status = manager.start(force=bool(args.force))
    pid_text = status.pid if status.pid is not None else "-"
    _emit(f"启动：pid={pid_text} port={status.port} log={status.log_file}")

    wait = manager.config.timeout if args.wait is None else float(args.wait)
    if wait > 0:
        ready = manager.wait_ready(wait)
        status = manager.status()
        _emit("就绪" if ready else f"等待 {wait:g}s 后仍未就绪")

    _print_status(status, manager.config, bool(args.json))
    if not status.running:
        return EXIT_FAIL
    if wait > 0 and not status.ready:
        return EXIT_FAIL
    return EXIT_OK


def _cmd_stop(manager: RuntimeManager, args: argparse.Namespace) -> int:
    stopped = manager.stop(timeout=args.stop_timeout)
    status = manager.status()
    _print_status(status, manager.config, bool(args.json))
    if stopped:
        _emit("已停止")
        return EXIT_OK
    if status.running:
        if status.pid is None:
            _emit_error(
                "运行时在运行，但状态文件里没有 pid（可能由外部启动），无法安全停止；"
                "请手动结束占用该端口的进程"
            )
        else:
            _emit_error("停止失败：进程仍在运行")
        return EXIT_FAIL
    _emit("未运行（没有可停止的进程）")
    return EXIT_NOT_RUNNING


def _cmd_status(manager: RuntimeManager, args: argparse.Namespace) -> int:
    status = manager.status()
    _print_status(status, manager.config, bool(args.json))
    if not status.running:
        return EXIT_NOT_RUNNING
    return EXIT_OK if status.ready else EXIT_FAIL


def _cmd_health(manager: RuntimeManager, args: argparse.Namespace) -> int:
    try:
        summary = manager.health_summary()
    except HealthError as exc:
        status = manager.status(probe=False)
        _emit_error(f"健康检查失败：{exc}")
        _print_status(status, manager.config, bool(args.json))
        return EXIT_FAIL if status.running else EXIT_NOT_RUNNING
    _emit(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK if summary.get("ready") else EXIT_FAIL


def _cmd_logs(manager: RuntimeManager, args: argparse.Namespace) -> int:
    log_file = manager.config.log_file
    lines = manager.tail_log(args.lines)
    if not lines and not log_file.is_file():
        _emit_error(f"日志文件不存在：{log_file}")
        return EXIT_NOT_RUNNING
    for line in lines:
        _emit(line)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = build_config(args)
    except ConfigError as exc:
        _emit_error(f"配置错误：{exc}")
        return EXIT_FAIL

    manager = RuntimeManager(config)
    try:
        if args.command == "start":
            return _cmd_start(manager, args)
        if args.command == "stop":
            return _cmd_stop(manager, args)
        if args.command == "status":
            return _cmd_status(manager, args)
        if args.command == "health":
            return _cmd_health(manager, args)
        if args.command == "logs":
            return _cmd_logs(manager, args)
    except (ConfigError, ManagerError, HealthError, OSError) as exc:
        _emit_error(f"失败：{exc}")
        return EXIT_FAIL
    _emit_error(f"未知命令：{args.command}")
    return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
