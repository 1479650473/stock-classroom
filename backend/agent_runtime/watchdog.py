"""运行时看门狗 + 进程内自动启动装配（P0-2）。

背景：此前公司运行时（dsh 子进程）必须由用户在驾驶舱手动点「启动」；进程崩溃
或用户误关后不会自愈。本模块提供两层能力：

- :class:`RuntimeWatchdog`：后台 daemon 线程，按固定间隔检查运行时状态；
  进程在但管理 API 连续失败 N 次 → 重启；进程不在且允许自动启动 → 启动。
- :func:`install_watchdog`：进程内单例装配（Flask 启动钩子调用），
  按 ``SC_AGENT_RUNTIME_*`` 构造 manager，可选自动启动 + 启动看门狗线程。

设计约束（与需求一致）：

- **手动停止优先**：``<state_dir>/manual-stop`` 存在时永不自动启动/重启；
  标记由 :meth:`RuntimeManager.stop`（``manual=True``）写，``start()`` 成功时清。
- **不等待就绪**：只调用 ``manager.start()``（其设计为启动后立即返回），
  不轮询 ``wait_ready()``；首次 profile 供给等仍由 ``start()`` 内部完成。
- **保守重启**：健康连续失败 ``failures_before_restart`` 次才动，避免一次
  探活抖动就重启；重启按滑动 1 小时窗口限流，超限只记日志。
- **线程不死**：循环里捕获 ``Exception`` 只记日志，下一轮继续。
- **可观测**：:func:`watchdog_status` 返回只读快照，供
  ``GET /api/agent_runtime/watchdog`` 与驾驶舱诊断使用；动作（自动启动/重启/
  两者失败）best-effort 写进通知中心（``kind=company``），健康 ``none`` 不写。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import MANUAL_STOP_FILENAME, RuntimeConfig
from .manager import RuntimeManager

logger = logging.getLogger(__name__)

#: 重启限流的滑动窗口（秒）。
RESTART_WINDOW_SECONDS = 3600.0

#: 进程内单例（``install_watchdog`` 幂等）。
_INSTALL_LOCK = threading.Lock()
_WATCHDOG: "RuntimeWatchdog | None" = None

#: 看门狗写通知中心时使用的 kind（驾驶舱「公司告警」= notify kind=company）。
NOTIFY_KIND = "company"
#: ``extra.code``：让前端/排障按事件类型过滤，不依赖标题文案。
WATCHDOG_EVENT_CODE = "WATCHDOG_EVENT"

#: 需要通知的动作 → (level, 标题)。``none``/普通 ``skip`` 不在此表里，即不通知。
_WATCHDOG_EVENTS: dict[str, tuple[str, str]] = {
    "start": ("info", "看门狗已自动启动运行时"),
    "restart": ("warn", "看门狗已重启运行时"),
    "start_failed": ("error", "看门狗自动启动运行时失败"),
    "restart_failed": ("error", "看门狗重启运行时失败"),
}


def _event_for(action: str, reason: str) -> str | None:
    """判定一次 check 结果是否属于"需要人知道"的动作/失败；``None`` = 不通知。"""
    if action == "restart":
        return "restart"
    if action == "start":
        return "start"
    if reason.startswith("重启失败"):
        # 失败时 check_once 的 action 是 skip，这里按 reason 前缀区分（见 check_once）。
        return "restart_failed"
    if reason.startswith("自动启动失败"):
        return "start_failed"
    return None


def _push_watchdog_event(*, level: str, title: str, detail: str, event: str) -> None:
    """best-effort 把看门狗动作写进通知中心（延迟 import；异常吞掉）。

    通知存储损坏/磁盘只读都不应影响看门狗判定，所以这里不向上抛异常；
    ``key`` 按事件类型固定，``notify.push`` 自身还有 5 分钟节流兜底。
    """
    try:
        from backend import notify

        notify.push(
            NOTIFY_KIND,
            title,
            level=level,
            detail=detail,
            key=f"watchdog:{event}",
            extra={"code": WATCHDOG_EVENT_CODE, "action": event},
        )
    except Exception:  # noqa: BLE001 - 通知失败绝不影响看门狗
        logger.debug("看门狗通知写入失败（忽略）", exc_info=True)


def _manual_stop_path(config: Any) -> Path | None:
    """从配置里取手动停止标记路径；兼容只提供 ``state_dir`` 的假配置。"""
    path = getattr(config, "manual_stop_file", None)
    if isinstance(path, (str, os.PathLike)):
        return Path(path)
    state_dir = getattr(config, "state_dir", None)
    if isinstance(state_dir, (str, os.PathLike)):
        return Path(state_dir) / MANUAL_STOP_FILENAME
    return None


def _status_field(status: Any, name: str, default: Any = None) -> Any:
    """从 RuntimeStatus / 假状态对象里取字段（同时兼容 dict）。"""
    if isinstance(status, dict):
        return status.get(name, default)
    return getattr(status, name, default)


class RuntimeWatchdog:
    """运行时看门狗：状态检查 + 自动启动/重启 + 限流。

    :param manager: 具备 ``status(probe=)`` / ``start()`` / ``restart()`` 的 manager；
        测试可传 FakeManager。
    :param interval: 轮询间隔（秒，> 0）。
    :param failures_before_restart: 进程在但健康连续失败多少次才重启（>= 1）。
    :param max_restarts_per_hour: 滑动 1 小时内最多重启次数（>= 1）。
    :param auto_start: 进程不在时是否自动启动（``manual-stop`` 优先）。
    :param log: 日志器（测试可注入）。
    """

    def __init__(
        self,
        manager: RuntimeManager,
        *,
        interval: float = 30.0,
        failures_before_restart: int = 3,
        max_restarts_per_hour: int = 5,
        auto_start: bool = False,
        startup_grace: float = 60.0,
        log: logging.Logger = logger,
    ) -> None:
        try:
            delay = float(interval)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"interval 不是数字：{interval!r}") from exc
        if delay <= 0:
            raise ValueError("interval 必须大于 0")

        try:
            failures = int(failures_before_restart)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"failures_before_restart 不是整数：{failures_before_restart!r}"
            ) from exc
        if failures < 1:
            raise ValueError("failures_before_restart 必须大于等于 1")

        try:
            restarts = int(max_restarts_per_hour)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"max_restarts_per_hour 不是整数：{max_restarts_per_hour!r}"
            ) from exc
        if restarts < 1:
            raise ValueError("max_restarts_per_hour 必须大于等于 1")

        try:
            grace = float(startup_grace)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"startup_grace 不是数字：{startup_grace!r}") from exc
        if grace < 0:
            raise ValueError("startup_grace 不能小于 0")

        self.manager = manager
        self.interval = delay
        self.failures_before_restart = failures
        self.max_restarts_per_hour = restarts
        self.auto_start = bool(auto_start)
        self.startup_grace = grace
        self.log = log if log is not None else logger

        self._failures = 0
        #: 最近一次 start/restart 的 monotonic 时间；宽限期内不判健康失败。
        self._started_at = 0.0
        self._restart_times: deque[float] = deque()
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self._stopped.set()
        self._lock = threading.RLock()
        self.last_result: dict[str, Any] | None = None
        #: 最近一次真正动作（start/restart/失败）的时间（ISO）；仅诊断展示用。
        self._last_action_at: str | None = None
        #: 上一次记录过的 (action, reason)：稳态 skip 只记一次，避免每 30s 刷日志。
        self._last_logged: tuple[str, str] | None = None

    # -- 线程生命周期 -----------------------------------------------------
    @property
    def running(self) -> bool:
        """看门狗线程是否在跑。"""
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stopped.is_set()

    def start(self) -> bool:
        """启动后台 daemon 线程；已在运行返回 ``False``。"""
        with self._lock:
            if self.running:
                return False
            self._stopped = threading.Event()
            thread = threading.Thread(
                target=self._loop,
                args=(self._stopped,),
                name="agent-runtime-watchdog",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            self.log.info(
                "看门狗线程已启动 interval=%ss failures=%s max_restarts=%s auto_start=%s",
                self.interval,
                self.failures_before_restart,
                self.max_restarts_per_hour,
                self.auto_start,
            )
            return True

    def stop(self) -> None:
        """停止看门狗线程并等待其退出（幂等）。"""
        with self._lock:
            self._stopped.set()
            thread = self._thread
            self._thread = None
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout=5.0)
        if thread.is_alive():
            self.log.warning("看门狗线程在 5s 内未退出（manager 调用可能仍在阻塞）")
        else:
            self.log.info("看门狗线程已停止")

    def _loop(self, stop_event: threading.Event) -> None:
        """线程主循环：检查 → 等待 interval；任何异常都不让线程退出。

        ``stop_event`` 在 :meth:`start` 时按“本次运行”传入，避免 stop→start 后
        旧线程（极端情况下 join 超时）误用新事件继续循环。
        """
        while not stop_event.is_set():
            try:
                self.last_result = self.check_once()
            except Exception as exc:  # noqa: BLE001 - 线程必须活到 stop()
                self.log.exception(
                    "看门狗检查异常（线程继续运行）：%s: %s", type(exc).__name__, exc
                )
            stop_event.wait(self.interval)

    # -- 单次检查 ---------------------------------------------------------
    def check_once(self) -> dict[str, Any]:
        """执行一次判定，返回 ``{"action": ..., "reason": ..., ...}``。

        action 取值：``none``（无事）/ ``start``（自动启动）/ ``restart``（健康
        失败后重启）/ ``skip``（手动停止、未启用自动启动或限流）。
        """
        with self._lock:
            marker = self._manual_stop_path()
            if marker is not None and marker.exists():
                self._failures = 0
                return self._result(
                    "skip",
                    f"检测到手动停止标记 {marker}，不自动启动",
                    running=False,
                    ready=False,
                    manual_stop=True,
                )

            status = self.manager.status(probe=True)
            running = bool(_status_field(status, "running", False))
            ready = bool(_status_field(status, "ready", False))
            pid = _status_field(status, "pid")
            detail = _status_field(status, "detail")

            if running:
                if ready:
                    self._failures = 0
                    self._started_at = 0.0
                    return self._result(
                        "none",
                        "运行时运行正常（管理 API ready）",
                        running=True,
                        ready=True,
                        pid=pid,
                    )

                if self._in_startup_grace():
                    self._failures = 0
                    return self._result(
                        "none",
                        f"启动宽限期内（{self.startup_grace:g}s），暂不判定健康",
                        running=True,
                        ready=False,
                        pid=pid,
                        detail=detail,
                    )

                self._failures += 1
                if self._failures < self.failures_before_restart:
                    return self._result(
                        "none",
                        f"运行时进程在但健康检查失败 "
                        f"{self._failures}/{self.failures_before_restart} 次，暂不重启",
                        running=True,
                        ready=False,
                        pid=pid,
                        detail=detail,
                    )

                # 达到阈值后先复核手动停止标记（用户可能刚点了停止）。
                marker = self._manual_stop_path()
                if marker is not None and marker.exists():
                    self._failures = 0
                    return self._result(
                        "skip",
                        f"健康检查连续失败，但检测到手动停止标记 {marker}，跳过重启",
                        running=True,
                        ready=False,
                        pid=pid,
                    )

                if self._recent_restarts() >= self.max_restarts_per_hour:
                    return self._result(
                        "skip",
                        f"1 小时内重启次数已达上限 "
                        f"{self.max_restarts_per_hour} 次，下一小时恢复",
                        running=True,
                        ready=False,
                        pid=pid,
                    )

                self._restart_times.append(time.monotonic())
                self._started_at = time.monotonic()
                try:
                    self.manager.restart()
                except Exception as exc:  # noqa: BLE001 - 失败只记录，不杀线程
                    self._failures = 0
                    self.log.warning(
                        "看门狗重启失败：%s: %s", type(exc).__name__, exc
                    )
                    return self._result(
                        "skip",
                        f"重启失败：{type(exc).__name__}: {exc}",
                        running=True,
                        ready=False,
                        pid=pid,
                    )
                self._failures = 0
                return self._result(
                    "restart",
                    f"运行时进程在但健康连续失败 "
                    f"{self.failures_before_restart} 次，已重启",
                    running=False,
                    ready=False,
                    pid=pid,
                )

            # 进程不在：不累计健康失败；是否自动启动由 auto_start 决定。
            self._failures = 0
            if not self.auto_start:
                return self._result(
                    "skip",
                    "运行时不在运行，且未启用自动启动（SC_AGENT_RUNTIME_AUTO_START）",
                    running=False,
                    ready=False,
                )

            marker = self._manual_stop_path()
            if marker is not None and marker.exists():
                return self._result(
                    "skip",
                    f"运行时不在运行，但检测到手动停止标记 {marker}，不自动启动",
                    running=False,
                    ready=False,
                    manual_stop=True,
                )

            self._started_at = time.monotonic()
            try:
                self.manager.start()
            except Exception as exc:  # noqa: BLE001 - 失败只记录，不杀线程
                self.log.warning("看门狗自动启动失败：%s: %s", type(exc).__name__, exc)
                return self._result(
                    "skip",
                    f"自动启动失败：{type(exc).__name__}: {exc}",
                    running=False,
                    ready=False,
                )
            return self._result(
                "start",
                "运行时不在运行、未手动停止，已自动启动（等待管理 API 就绪）",
                running=True,
                ready=False,
            )

    # -- 内部工具 ---------------------------------------------------------
    def _in_startup_grace(self) -> bool:
        """最近一次启动/重启仍在宽限期内时返回 True（不把冷启动误判为故障）。"""
        if self.startup_grace <= 0 or self._started_at <= 0:
            return False
        return time.monotonic() - self._started_at < self.startup_grace

    def _manual_stop_path(self) -> Path | None:
        return _manual_stop_path(getattr(self.manager, "config", None))

    def _recent_restarts(self) -> int:
        """清理滑出窗口的重启时间戳，返回窗口内次数。"""
        now = time.monotonic()
        while (
            self._restart_times
            and now - self._restart_times[0] >= RESTART_WINDOW_SECONDS
        ):
            self._restart_times.popleft()
        return len(self._restart_times)

    def _result(
        self,
        action: str,
        reason: str,
        *,
        running: bool,
        ready: bool,
        pid: int | None = None,
        detail: str | None = None,
        manual_stop: bool = False,
    ) -> dict[str, Any]:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        if _event_for(action, reason) is not None:
            self._last_action_at = now
        result: dict[str, Any] = {
            "action": action,
            "reason": reason,
            "running": running,
            "ready": ready,
            "pid": pid,
            "failures": self._failures,
            "failures_before_restart": self.failures_before_restart,
            "restarts_last_hour": self._recent_restarts(),
            "auto_start": self.auto_start,
            "manual_stop": manual_stop,
            #: 本次判定的本地时间（ISO 8601 带时区）；驾驶舱显示"最近判定"用。
            "at": now,
            #: 最近一次真正动作（start/restart/失败）的时间；正常态沿用旧值。
            "last_action_at": self._last_action_at,
        }
        if detail:
            result["detail"] = detail
        if action == "none":
            self.log.debug("看门狗 action=none reason=%s", reason)
            self._last_logged = None
        else:
            key = (action, reason)
            if key != self._last_logged:
                self.log.info("看门狗 action=%s reason=%s", action, reason)
                # 只有"日志会真的打出来"的新事件才通知：稳态 skip/连续同样失败不刷屏。
                self._notify(result)
            self._last_logged = key
        return result

    def _notify(self, result: dict[str, Any]) -> None:
        """把需要人注意的动作/失败交给通知中心（``none`` 与普通 ``skip`` 不通知）。"""
        action = str(result.get("action") or "")
        reason = str(result.get("reason") or "")
        event = _event_for(action, reason)
        if event is None:
            return
        level, title = _WATCHDOG_EVENTS[event]
        _push_watchdog_event(level=level, title=title, detail=reason, event=event)


def install_watchdog(
    config: RuntimeConfig | None = None,
    manager: RuntimeManager | None = None,
) -> dict[str, Any]:
    """进程内单例装配：按需自动启动运行时 + 启动看门狗线程。

    - 重复调用直接返回 ``{"installed": False, "already_installed": True, ...}``；
    - ``config.auto_start`` 为真且没有 ``manual-stop`` 标记时调用一次 ``start()``
      （立即返回，不等待 ready）；失败只记 warning，不抛出；
    - ``config.watchdog`` 为真时启动后台线程；
    - 默认用 :class:`RuntimeConfig`（读取 ``SC_AGENT_RUNTIME_*`` 环境变量）。

    :return: 供测试/诊断用的状态 dict（含 installed / started / thread_started 等）。
    """
    global _WATCHDOG

    with _INSTALL_LOCK:
        if _WATCHDOG is not None:
            current = _WATCHDOG
            return {
                "installed": False,
                "already_installed": True,
                "already": True,
                "auto_start": current.auto_start,
                "watchdog": current.running,
                "started": False,
                "thread_started": False,
                "reason": "看门狗已安装（进程内单例）",
            }

        cfg = config
        if cfg is None:
            cfg = manager.config if manager is not None else RuntimeConfig()
        mgr = manager if manager is not None else RuntimeManager(cfg)

        watchdog = RuntimeWatchdog(
            mgr,
            interval=cfg.watchdog_interval,
            failures_before_restart=cfg.watchdog_failures,
            max_restarts_per_hour=cfg.watchdog_max_restarts,
            auto_start=bool(cfg.auto_start),
            startup_grace=cfg.watchdog_startup_grace,
        )

        marker = _manual_stop_path(cfg)
        manual_stop = marker is not None and marker.exists()
        started = False
        start_error: str | None = None
        if cfg.auto_start and not manual_stop:
            try:
                status = mgr.start()
                started = bool(_status_field(status, "running", True))
            except Exception as exc:  # noqa: BLE001 - 不阻塞后端启动
                start_error = f"{type(exc).__name__}: {exc}"
                logger.warning("运行时自动启动失败（后端继续启动）：%s", start_error)

        thread_started = False
        if cfg.watchdog:
            thread_started = watchdog.start()

        _WATCHDOG = watchdog
        result: dict[str, Any] = {
            "installed": True,
            "already_installed": False,
            "already": False,
            "auto_start": bool(cfg.auto_start),
            "watchdog": bool(cfg.watchdog),
            "started": started,
            "thread_started": thread_started,
            "manual_stop": manual_stop,
            "manual_stop_file": str(marker) if marker is not None else None,
            "start_error": start_error,
            "reason": "已安装",
        }
        logger.info(
            "运行时自动启动/看门狗已装配：auto_start=%s started=%s watchdog=%s thread=%s",
            result["auto_start"],
            started,
            result["watchdog"],
            thread_started,
        )
        return result


def _reset_watchdog_for_tests() -> None:
    """测试用：停掉并清空进程内单例（生产代码不调用）。"""
    global _WATCHDOG
    with _INSTALL_LOCK:
        watchdog = _WATCHDOG
        _WATCHDOG = None
    if watchdog is not None:
        watchdog.stop()


def _recent_restart_count(watchdog: Any) -> int:
    """取滑动窗口内重启次数；兼容只提供 ``_restart_times`` 的测试替身。"""
    counter = getattr(watchdog, "_recent_restarts", None)
    if callable(counter):
        try:
            return int(counter())
        except Exception:  # noqa: BLE001 - 只读快照不应因替身不全而报错
            pass
    times = getattr(watchdog, "_restart_times", None)
    try:
        return len(times)  # type: ignore[arg-type]
    except TypeError:
        return 0


def watchdog_status() -> dict[str, Any]:
    """看门狗只读快照（``GET /api/agent_runtime/watchdog`` / 驾驶舱「设置/诊断」）。

    - 未安装（进程内单例为 ``None``）→ ``{"installed": False}``；
    - 已安装：从单例与 ``manager.config`` 读取配置、最近一次判定与手动停止标记；
    - ``last_result`` 是 :meth:`RuntimeWatchdog.check_once` 的返回（含 ``at``
      判定时间与 ``last_action_at`` 最近动作时间），未跑过任何一轮时为 ``None``；
    - 本函数**只读**：不探活、不启动/停止线程、不写文件。
    """
    watchdog = _WATCHDOG
    if watchdog is None:
        return {"installed": False}

    manager = getattr(watchdog, "manager", None)
    config = getattr(manager, "config", None)
    marker = _manual_stop_path(config) if config is not None else None
    try:
        manual_stop = marker is not None and marker.exists()
    except OSError:
        manual_stop = False

    last_result = getattr(watchdog, "last_result", None)
    return {
        "installed": True,
        "running": bool(getattr(watchdog, "running", False)),
        "auto_start": bool(getattr(watchdog, "auto_start", False)),
        "interval": float(getattr(watchdog, "interval", 0.0)),
        "failures_before_restart": int(getattr(watchdog, "failures_before_restart", 0)),
        "max_restarts_per_hour": int(getattr(watchdog, "max_restarts_per_hour", 0)),
        "startup_grace": float(getattr(watchdog, "startup_grace", 0.0)),
        "last_result": dict(last_result) if isinstance(last_result, dict) else None,
        "recent_restarts_count": _recent_restart_count(watchdog),
        "manual_stop": bool(manual_stop),
    }
