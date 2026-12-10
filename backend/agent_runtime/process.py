"""平台进程工具：空闲端口、分离启动、进程树终止、存活检测。

Windows 优先：
- 启动用 ``CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW``，
  子进程脱离当前控制台，父进程退出不会带走运行时。
- 终止用 ``taskkill /PID <pid> /T /F`` 杀掉整棵进程树（Windows 没有 tmux）。
- 存活检测用 ``kernel32.OpenProcess + GetExitCodeProcess``（标准库 ctypes），
  避免依赖 ``tasklist`` 的本地化输出。

POSIX 作为次要路径：``start_new_session=True`` + ``SIGTERM``/``SIGKILL``。
"""

import ctypes
import functools
import logging
import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

logger = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_PORT_ATTEMPTS = 64
_POLL_INTERVAL = 0.1

#: 保活引用：Popen 对象被 GC 时会警告 "subprocess is still running"，
#: 这里持有到进程退出，并由下一次 spawn 顺手清理已结束的条目。
_LIVE: dict[int, "subprocess.Popen[bytes]"] = {}


def _track(proc: "subprocess.Popen[bytes]") -> None:
    _LIVE[int(proc.pid)] = proc
    if len(_LIVE) > 64:
        for pid, other in list(_LIVE.items()):
            if other.poll() is not None:
                _LIVE.pop(pid, None)


def _forget(pid: int) -> None:
    proc = _LIVE.pop(int(pid), None)
    if proc is not None:
        proc.poll()


class ProcessError(RuntimeError):
    """进程启动/终止失败。"""


@dataclass(slots=True)
class ProcessHandle:
    """已启动的子进程句柄；``pid`` 是唯一对外的稳定标识。"""

    pid: int
    cmd: tuple[str, ...]
    log_path: Path
    started_at: str
    _proc: "subprocess.Popen[bytes] | None" = field(default=None, repr=False, compare=False)

    def alive(self) -> bool:
        self.poll()
        return is_alive(self.pid)

    def poll(self) -> int | None:
        """在 POSIX 上顺手回收本进程启动的子进程，避免僵尸被误判为存活。"""
        if self._proc is None:
            return None
        return self._proc.poll()

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "cmd": list(self.cmd),
            "log_path": str(self.log_path),
            "started_at": self.started_at,
        }


def creation_flags() -> int:
    """子进程创建标志：Windows 分离且无窗口；其它平台为 0。"""
    if not IS_WINDOWS:
        return 0
    return CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW


def _port_is_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        # 不设 SO_REUSEADDR：Windows 上它会让“已被占用”的端口也能 bind，探测失效。
        sock.bind((host, port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def find_free_port(host: str = "127.0.0.1", preferred: int = 3082, attempts: int = _PORT_ATTEMPTS) -> int:
    """返回一个可绑定的端口：优先 ``preferred``，被占用时递增重试。"""
    try:
        start = int(preferred)
    except (TypeError, ValueError) as exc:
        raise ProcessError(f"preferred 端口不是整数：{preferred!r}") from exc
    if not 1 <= start <= 65535:
        raise ProcessError(f"preferred 端口超出范围：{start}")

    for offset in range(max(int(attempts), 1)):
        port = start + offset
        if port > 65535:
            break
        if _port_is_free(host, port):
            return port
    raise ProcessError(f"{host} 上 {start} 附近没有可用端口（尝试 {attempts} 个）")


def spawn(
    cmd: Sequence[str],
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    log_path: Path | str = Path("runtime.log"),
) -> ProcessHandle:
    """分离启动子进程，stdout/stderr 追加写入同一个日志文件。

    :param cmd: argv（第一项是程序，必须是可执行文件或 .cmd/.bat）
    :param env: 子进程环境变量；``None`` 表示继承当前进程
    :param cwd: 子进程工作目录
    :param log_path: 日志文件（append 模式，父目录自动创建）
    """
    args = [str(part) for part in cmd]
    if not args:
        raise ProcessError("启动命令为空")
    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    workdir = Path(cwd) if cwd is not None else None
    if workdir is not None and not workdir.is_dir():
        raise ProcessError(f"工作目录不存在：{workdir}")

    kwargs: dict[str, Any] = {
        "env": env,
        "cwd": str(workdir) if workdir is not None else None,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = creation_flags()
    else:
        kwargs["start_new_session"] = True

    try:
        with log_file.open("a", encoding="utf-8", errors="replace") as stream:
            proc = subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT, **kwargs)
    except OSError as exc:
        raise ProcessError(f"无法启动 {args[0]!r}：{exc}") from exc

    handle = ProcessHandle(
        pid=int(proc.pid),
        cmd=tuple(args),
        log_path=log_file,
        started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        _proc=proc,
    )
    _track(proc)
    logger.info("子进程已启动 pid=%s log=%s", handle.pid, log_file)
    return handle


@functools.cache
def _kernel32() -> "ctypes.WinDLL":  # pragma: no cover - 仅 Windows 走到
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _windows_is_alive(pid: int) -> bool:
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        # ERROR_ACCESS_DENIED 说明进程存在但不可查询（受保护进程）。
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _posix_is_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        stat = ""
    if stat:
        # /proc/<pid>/stat: "pid (comm) state ..."，comm 里可能有空格/括号。
        tail = stat.rsplit(")", 1)[-1].split()
        if tail and tail[0] == "Z":
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_alive(pid: int) -> bool:
    """判断 pid 是否仍存活；非法 pid / 已退出 / 僵尸进程返回 ``False``。"""
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if IS_WINDOWS:
        return _windows_is_alive(value)
    return _posix_is_alive(value)


def process_creation_time(pid: int) -> datetime | None:
    """返回进程创建时间（本地时区）；Windows 以外或查询失败返回 ``None``。"""
    if not IS_WINDOWS:
        return None
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
    if not handle:
        return None
    try:
        creation = ctypes.c_ulonglong()
        exit_time = ctypes.c_ulonglong()
        kernel_time = ctypes.c_ulonglong()
        user_time = ctypes.c_ulonglong()
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        )
        if not ok:
            return None
        # FILETIME：自 1601-01-01 起的 100ns 计数
        seconds = creation.value / 10_000_000 - 11_644_473_600
        return datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone()
    finally:
        kernel32.CloseHandle(handle)


def started_at_matches(pid: int, started_at: str | None, tolerance: float = 300.0) -> bool:
    """pid 的创建时间是否与记录的 ``started_at`` 吻合（防重启后 pid 复用误杀）。

    无法判定（非 Windows、查询失败、时间解析失败）时返回 ``True``，即放行。
    """
    if not IS_WINDOWS or not started_at:
        return True
    created = process_creation_time(pid)
    if created is None:
        return True
    try:
        recorded = datetime.fromisoformat(started_at)
    except (TypeError, ValueError):
        return True
    if recorded.tzinfo is None:
        recorded = recorded.astimezone()
    return abs((created - recorded).total_seconds()) <= max(float(tolerance), 0.0)


def wait_gone(pid: int, timeout: float = 10.0, interval: float = _POLL_INTERVAL) -> bool:
    """在 ``timeout`` 秒内等待进程退出；退出返回 ``True``。"""
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        if not is_alive(pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def _signal_posix_tree(pid: int, sig: int) -> None:
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    if pgid is not None and pgid == pid:
        try:
            os.killpg(pgid, sig)
            return
        except OSError:
            pass
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        logger.warning("无权向进程 %s 发送信号 %s", pid, sig)


def _taskkill(pid: int, timeout: float) -> None:
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(float(timeout), 5.0),
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("taskkill pid=%s 失败：%s", pid, exc)


def terminate_tree(pid: int, timeout: float = 10.0) -> bool:
    """终止 pid 及其子进程树；进程树已消失返回 ``True``。"""
    if not is_alive(pid):
        _forget(pid)
        return True
    if IS_WINDOWS:
        for attempt in range(2):
            _taskkill(pid, timeout)
            if wait_gone(pid, timeout if attempt == 0 else min(float(timeout), 5.0)):
                _forget(pid)
                return True
        return not is_alive(pid)

    _signal_posix_tree(pid, signal.SIGTERM)
    if wait_gone(pid, timeout):
        _forget(pid)
        return True
    logger.warning("进程 %s 在 %.1fs 内未响应 SIGTERM，改用 SIGKILL", pid, float(timeout))
    _signal_posix_tree(pid, signal.SIGKILL)
    stopped = wait_gone(pid, min(float(timeout), 5.0))
    if stopped:
        _forget(pid)
    return stopped
