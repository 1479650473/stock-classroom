# -*- coding: utf-8 -*-
"""原生 Harness 引擎的 Python 管理器。

- 启动本仓库 ``harness/src/main.ts`` 为 Node 子进程（Node 24 原生类型剥离，无需构建）；
- 通过 stdin/stdout 换行 JSON 协议通信（不开放网络端口、不落 token）；
- 提供状态 / 消息 / 对话 / 中断 / 事件订阅，供 Flask API 与前端使用。

设计约束（P16）：
- 引擎源码在 stock-classroom 内，不依赖外部 DSH 运行时/插件；
- API Key 只注入子进程环境，不写日志、不落引擎状态文件；
- 项目运行时凭据只读；绝不写用户桌面 DSH 的 ``~/.dsh``。
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Deque, Iterable

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENTRY = REPO_ROOT / "harness" / "src" / "main.ts"
DEFAULT_HOME = REPO_ROOT / "data" / "harness"
START_TIMEOUT = 20.0
COMMAND_TIMEOUT = 15.0
EVENT_BUFFER = 5000


class HarnessError(RuntimeError):
    """Native harness 基础错误。"""


class HarnessUnavailable(HarnessError):
    """引擎未启动或进程已退出。"""


class HarnessCommandError(HarnessError):
    """引擎以 ``ok: false`` 拒绝了命令。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _env_text(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _default_node() -> str:
    explicit = _env_text("SC_HARNESS_NODE")
    if explicit:
        return explicit
    found = shutil.which("node")
    if found:
        return found
    if sys.platform == "win32" and (Path(r"C:\nvm4w\nodejs\node.exe").is_file()):
        return r"C:\nvm4w\nodejs\node.exe"
    return "node"


def _default_entry() -> Path:
    explicit = _env_text("SC_HARNESS_ENTRY")
    return Path(explicit).expanduser() if explicit else DEFAULT_ENTRY


def _default_home() -> Path:
    explicit = _env_text("SC_HARNESS_HOME")
    return Path(explicit).expanduser() if explicit else DEFAULT_HOME


def resolve_api_key() -> str:
    """解析模型 API Key（只读）：显式 env → 项目运行时凭据文件。

    不读取/不修改用户桌面 DSH 的 ``~/.dsh``。项目运行时 home 由
    ``SC_AGENT_RUNTIME_HOME``（或 ``SC_HARNESS_CREDENTIALS``）指定。
    """
    for name in ("SC_HARNESS_API_KEY", "DEEPSEEK_API_KEY"):
        value = _env_text(name)
        if value:
            return value
    from ..agent_runtime.config import CredentialError, read_model_key

    candidates: list[Path] = []
    explicit = _env_text("SC_HARNESS_CREDENTIALS")
    if explicit:
        candidates.append(Path(explicit).expanduser())
    runtime_home = _env_text("SC_AGENT_RUNTIME_HOME")
    if runtime_home:
        candidates.append(Path(runtime_home).expanduser() / "dsh_home" / ".credentials.yaml")
    for path in candidates:
        try:
            key = read_model_key(path)
        except CredentialError:
            continue
        except OSError:
            continue
        if key:
            return key
    return ""


class HarnessManager:
    """一个原生 harness 子进程的生命周期与 IPC。"""

    def __init__(
        self,
        *,
        command: Iterable[str] | None = None,
        home: Path | None = None,
        node: str | None = None,
        entry: Path | None = None,
        model: str | None = None,
        api_key: str | None = None,
        start_timeout: float = START_TIMEOUT,
    ) -> None:
        self.home = Path(home).expanduser() if home is not None else _default_home()
        self.node = node or _default_node()
        self.entry = Path(entry).expanduser() if entry is not None else _default_entry()
        self.model = model or _env_text("SC_HARNESS_MODEL") or "deepseek-flash"
        self._command_override = list(command) if command is not None else None
        self._api_key = api_key if api_key is not None else None
        self.start_timeout = start_timeout

        self._lock = threading.RLock()
        self._process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._next_id = 0
        self._ready = threading.Event()
        self._ready_info: dict[str, Any] = {}
        self._events: Deque[dict[str, Any]] = deque(maxlen=EVENT_BUFFER)
        self._approvals: dict[str, dict[str, Any]] = {}
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._closed = False
        self._stderr_tail: Deque[str] = deque(maxlen=40)

    # -- lifecycle ---------------------------------------------------------
    @property
    def alive(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    def info(self) -> dict[str, Any]:
        """引擎 ready 摘要（模型/preset/工具/技能/MCP 状态）。"""
        return dict(self._ready_info)

    def command(self) -> list[str]:
        if self._command_override is not None:
            return list(self._command_override)
        return [
            self.node,
            str(self.entry),
            f"--state-dir={self.home}",
            f"--model={self.model}",
        ]

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self.alive:
                return dict(self._ready_info)
            self._closed = False
            self._ready.clear()
            self._ready_info = {}
            self.home.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            env["HARNESS_STATE_DIR"] = str(self.home)
            env["HARNESS_MODEL"] = self.model
            # MCP 公司工具：引擎内部用当前 Python 启动 backend.mcp_server。
            env["HARNESS_PYTHON"] = sys.executable
            env["HARNESS_ATTACHMENTS_DIR"] = str(REPO_ROOT / "data" / "harness" / "attachments")
            env.setdefault("SC_COMPANY_DB", str(REPO_ROOT / "data" / "company.db"))
            key = self._resolve_api_key()
            if key:
                env["HARNESS_API_KEY"] = key
            command = self.command()
            creationflags = 0
            if sys.platform == "win32":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                process = subprocess.Popen(
                    command,
                    cwd=str(REPO_ROOT),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    creationflags=creationflags,
                )
            except OSError as exc:
                raise HarnessUnavailable(f"无法启动原生引擎：{type(exc).__name__}") from None
            self._process = process
            self._reader = threading.Thread(
                target=self._read_stdout,
                name="native-harness-stdout",
                daemon=True,
            )
            self._reader.start()
            self._stderr_reader = threading.Thread(
                target=self._read_stderr,
                name="native-harness-stderr",
                daemon=True,
            )
            self._stderr_reader.start()
        if not self._ready.wait(self.start_timeout):
            self.stop()
            raise HarnessUnavailable("原生引擎启动超时")
        return dict(self._ready_info)

    def ensure_started(self) -> dict[str, Any]:
        if not self.alive:
            return self.start()
        return dict(self._ready_info)

    def stop(self) -> None:
        process = self._process
        self._closed = True
        if process is not None and process.poll() is None:
            try:
                self.send("shutdown", timeout=3.0)
            except Exception:  # noqa: BLE001 - 关闭失败继续强杀
                pass
            try:
                process.terminate()
                process.wait(timeout=5.0)
            except Exception:  # noqa: BLE001
                try:
                    process.kill()
                except OSError:
                    pass
        self._process = None
        with self._lock:
            for waiter in list(self._pending.values()):
                waiter["done"].set()
            self._pending.clear()
        for subscriber in list(self._subscribers):
            try:
                subscriber.put_nowait({"type": "engine_stopped", "at": _now()})
            except queue.Full:
                pass

    # -- IPC ---------------------------------------------------------------
    def _next_request_id(self) -> str:
        with self._lock:
            self._next_id += 1
            return f"req-{self._next_id}"

    def send(self, cmd: str, timeout: float = COMMAND_TIMEOUT, **payload: Any) -> dict[str, Any]:
        process = self._process
        if process is None or process.poll() is not None:
            raise HarnessUnavailable("原生引擎未运行")
        request_id = self._next_request_id()
        waiter: dict[str, Any] = {"done": threading.Event(), "ok": False, "data": None, "error": None}
        with self._lock:
            self._pending[request_id] = waiter
        record = {"id": request_id, "cmd": cmd, **payload}
        try:
            assert process.stdin is not None
            process.stdin.write(json.dumps(record, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            raise HarnessUnavailable(f"原生引擎写入失败：{type(exc).__name__}") from None
        if not waiter["done"].wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise HarnessUnavailable("原生引擎响应超时")
        error = waiter.get("error")
        if error:
            raise HarnessCommandError(str(error.get("code") or "harness_error"), str(error.get("message") or "命令失败"))
        return waiter.get("data") or {}

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        for raw in process.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("原生引擎输出非 JSON 行（已忽略）")
                continue
            kind = record.get("type")
            if kind == "ready":
                self._ready_info = {
                    "engine": record.get("engine"),
                    "version": record.get("version"),
                    "model": record.get("model"),
                    "preset": record.get("preset") or "standard",
                    "session_id": record.get("sessionId"),
                    "state_dir": record.get("stateDir"),
                    "tools": record.get("tools") or [],
                    "skills": record.get("skills") or [],
                    "api_key_configured": bool(record.get("apiKeyConfigured")),
                }
                self._ready.set()
            elif kind == "ack":
                request_id = record.get("id")
                with self._lock:
                    waiter = self._pending.pop(request_id, None) if isinstance(request_id, str) else None
                if waiter is None:
                    continue
                waiter["ok"] = bool(record.get("ok"))
                waiter["data"] = record.get("data")
                waiter["error"] = record.get("error")
                waiter["done"].set()
            elif kind == "event":
                event = record.get("event")
                if isinstance(event, dict):
                    self._fanout(event)
            else:
                logger.debug("原生引擎未知记录类型：%s", kind)
        with self._lock:
            for waiter in list(self._pending.values()):
                waiter["error"] = {"code": "harness_process_exited", "message": "原生引擎进程已退出"}
                waiter["done"].set()
            self._pending.clear()

    def _read_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for raw in process.stderr:
            line = raw.rstrip()
            if not line:
                continue
            self._stderr_tail.append(line)
            logger.debug("native-harness: %s", line)

    def _fanout(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        with self._lock:
            self._events.append(event)
            if kind == "approval_request" and isinstance(event.get("approval_id"), str):
                self._approvals[event["approval_id"]] = {
                    "approval_id": event["approval_id"],
                    "call_id": event.get("call_id"),
                    "name": event.get("name"),
                    "arguments": event.get("arguments"),
                    "reason": event.get("reason"),
                    "task_id": event.get("task_id"),
                    "at": event.get("at"),
                }
            elif kind == "approval_resolved":
                approval_id = event.get("approval_id")
                if isinstance(approval_id, str):
                    self._approvals.pop(approval_id, None)
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                pass

    # -- typed operations --------------------------------------------------
    def state(self) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("state")
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            return {}
        state.setdefault("skills", list(self._ready_info.get("skills") or []))
        return state

    def messages(self, after: int = 0, limit: int = 100, before: int = 0) -> dict[str, Any]:
        self.ensure_started()
        payload: dict[str, Any] = {"after": after, "limit": limit}
        if before > 0:
            payload["before"] = before
        data = self.send("messages", **payload)
        return data if isinstance(data, dict) else {}

    def configure_model(self, model: str) -> dict[str, Any]:
        """运行时切换主管模型（不重启引擎；新会话/新回合生效）。"""
        self.ensure_started()
        data = self.send("configure", model=model)
        self.model = model
        return data if isinstance(data, dict) else {}

    def _provider_base(self) -> str:
        raw = (
            os.environ.get("SC_HARNESS_BASE_URL")
            or os.environ.get("HARNESS_BASE_URL")
            or os.environ.get("DEEPSEEK_BASE_URL")
            or "https://api.deepseek.com"
        ).strip()
        return raw.rstrip("/")

    def _provider_get(self, path: str) -> dict[str, Any]:
        key = self._resolve_api_key()
        if not key:
            raise RuntimeError("provider_api_key_missing")
        request = urllib.request.Request(
            f"{self._provider_base()}{path}",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"provider_http_{exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("provider_unreachable") from exc
        return data if isinstance(data, dict) else {}

    def provider_models(self) -> dict[str, Any]:
        """GET /models（官方模型目录，含上下文/模态/effort 能力）。"""
        return self._provider_get("/models")

    def provider_balance(self) -> dict[str, Any]:
        """GET /user/balance（账户余额）。"""
        return self._provider_get("/user/balance")

    def group_state(self) -> dict[str, Any]:
        """公司群聊状态：成员、当前轮次、运行中的 main-agent。"""
        self.ensure_started()
        data = self.send("group_state")
        return data if isinstance(data, dict) else {}

    def group_messages(self, after: int = 0, limit: int = 100) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_messages", after=max(0, int(after)), limit=max(1, int(limit)))
        return data if isinstance(data, dict) else {}

    def group_prompt(self, text: str, mentions: list[str] | None = None) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_prompt", text=text, mentions=mentions or [])
        return data if isinstance(data, dict) else {}

    def group_interrupt(self) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_interrupt")
        return data if isinstance(data, dict) else {}

    def group_backups(self) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_backups")
        return data if isinstance(data, dict) else {}

    def group_restore(self, backup_name: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_restore", backup_name=backup_name)
        return data if isinstance(data, dict) else {}

    def group_backup_delete(self, backup_name: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_backup_delete", backup_name=backup_name)
        return data if isinstance(data, dict) else {}

    def group_audit(self, limit: int = 50) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_audit", limit=max(1, min(int(limit), 200)))
        return data if isinstance(data, dict) else {}

    def group_import(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("group_import", messages=messages)
        return data if isinstance(data, dict) else {}

    def employee_prompt(self, employee_id: str, text: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("employee_prompt", employee_id=employee_id, text=text)
        return data if isinstance(data, dict) else {}

    def employee_team(self, employee_id: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("team_state", employee_id=employee_id)
        return data if isinstance(data, dict) else {}

    def employee_team_op(
        self,
        employee_id: str,
        team_action: str,
        *,
        name: str = "",
        title: str = "",
        task_id: str = "",
        revision: int = 0,
        status: str = "",
        owner: str = "",
    ) -> dict[str, Any]:
        self.ensure_started()
        data = self.send(
            "team_op",
            employee_id=employee_id,
            team_action=team_action,
            teammate_name=name,
            team_title=title,
            task_id=task_id,
            revision=revision,
            task_status=status,
            task_owner=owner,
        )
        return data if isinstance(data, dict) else {}

    def group_set_backup_keep(self, backup_keep: int) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("configure_backup_keep", backup_keep=backup_keep)
        return data if isinstance(data, dict) else {}

    def group_configure_retention(
        self, days: int, keep_last: int, interval_ms: int
    ) -> dict[str, Any]:
        self.ensure_started()
        data = self.send(
            "configure_retention",
            retention_days=days,
            retention_keep_last=keep_last,
            retention_interval_ms=interval_ms,
        )
        return data if isinstance(data, dict) else {}

    def group_prune(self, before_iso: str, keep_last: int = 50) -> dict[str, Any]:
        """手动归档清理群消息：先备份，再删除 before 之前且不在最近 N 条内。"""
        self.ensure_started()
        data = self.send(
            "group_prune",
            before_iso=before_iso,
            keep_last=max(0, min(int(keep_last), 500)),
        )
        return data if isinstance(data, dict) else {}

    def stats(self) -> dict[str, Any]:
        """会话统计 + 上下文占用 + 思考强度。"""
        self.ensure_started()
        data = self.send("stats")
        return data if isinstance(data, dict) else {}

    def configure_reasoning(self, effort: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("configure_reasoning", reasoning_effort=effort)
        return data if isinstance(data, dict) else {}

    def permissions(self) -> dict[str, Any]:
        """工具策略快照：工具名/说明/是否需要审批 + preset。"""
        self.ensure_started()
        data = self.send("tools_meta")
        return data if isinstance(data, dict) else {}

    def sessions(self) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("sessions")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _valid_session_id(session_id: str) -> bool:
        return bool(session_id) and len(session_id) <= 80 and all(
            ch.isalnum() or ch in "._-" for ch in session_id
        )

    def export_session(self, session_id: str) -> dict[str, Any]:
        """导出原始会话事件（JSONL 转 JSON 数组），不启动引擎。"""
        if not self._valid_session_id(session_id):
            raise ValueError("invalid_session_id")
        path = self.home / "sessions" / f"{session_id}.events.jsonl"
        if not path.is_file():
            raise FileNotFoundError("session_not_found")
        events: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    event = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
        name = ""
        meta_path = self.home / "sessions" / f"{session_id}.meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                name = str(meta.get("name") or "")
        except (OSError, json.JSONDecodeError):
            pass
        return {
            "format": "stock-classroom-harness-session/v1",
            "session": {"id": session_id, "name": name},
            "event_count": len(events),
            "events": events,
        }

    def import_session(self, name: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        """把导出的会话事件写入新会话；随后由前端 switch_session 激活。"""
        if not events:
            raise ValueError("empty_events")
        if len(events) > 5000:
            raise ValueError("too_many_events")
        session_id = f"native-import-{int(time.time() * 1000):x}"
        sessions_dir = self.home / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for index, event in enumerate(events, start=1):
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("invalid_event")
            record = dict(event)
            record.setdefault("seq", index)
            record.setdefault("at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            record.setdefault("data", {})
            if not isinstance(record["data"], dict):
                raise ValueError("invalid_event")
            lines.append(json.dumps(record, ensure_ascii=False))
        (sessions_dir / f"{session_id}.events.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        clean_name = str(name or "").strip()[:40]
        if clean_name:
            (sessions_dir / f"{session_id}.meta.json").write_text(
                json.dumps({"name": clean_name}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return {"session_id": session_id, "name": clean_name, "event_count": len(lines)}

    def new_session(self) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("new_session")
        return data if isinstance(data, dict) else {}

    def switch_session(self, session_id: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("switch_session", session_id=session_id)
        return data if isinstance(data, dict) else {}

    def branch_session(self, before_seq: int) -> dict[str, Any]:
        """从 before_seq 之前分叉出新会话（用于编辑重发/重新生成）。"""
        self.ensure_started()
        data = self.send("branch", before_seq=int(before_seq))
        return data if isinstance(data, dict) else {}

    def rename_session(self, session_id: str, name: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("rename_session", session_id=session_id, name=name)
        return data if isinstance(data, dict) else {}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        self.ensure_started()
        data = self.send("delete_session", session_id=session_id)
        return data if isinstance(data, dict) else {}

    def prompt(
        self,
        text: str,
        attachments: list[dict[str, Any]] | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.ensure_started()
        data = self.send(
            "prompt",
            text=text,
            attachments=attachments or [],
            images=images or [],
        )
        return data if isinstance(data, dict) else {}

    def interrupt(self) -> dict[str, Any]:
        return self.send("interrupt")

    def tasks(self) -> dict[str, Any]:
        """内部任务/部门列表（引擎侧任务板）。"""
        self.ensure_started()
        data = self.send("tasks")
        return data if isinstance(data, dict) else {}

    def task_detail(self, task_id: str) -> dict[str, Any]:
        """任务记录 + 部门 worker 工作轨迹。"""
        self.ensure_started()
        data = self.send("task_detail", task_id=task_id)
        return data if isinstance(data, dict) else {}

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """取消进行中的部门任务。"""
        self.ensure_started()
        data = self.send("task_cancel", task_id=task_id)
        return data if isinstance(data, dict) else {}

    def approvals(self) -> list[dict[str, Any]]:
        """向引擎查询当前 pending 审批（宿主重启后仍能恢复）。"""
        if self.alive:
            try:
                data = self.send("approvals")
                items = data.get("items") if isinstance(data, dict) else None
                if isinstance(items, list):
                    with self._lock:
                        self._approvals = {
                            str(item["approval_id"]): item
                            for item in items
                            if isinstance(item, dict) and isinstance(item.get("approval_id"), str)
                        }
                    return items
            except Exception:  # noqa: BLE001 - 引擎忙/重启时回退缓存
                pass
        with self._lock:
            return list(self._approvals.values())

    def resolve_approval(
        self, approval_id: str, approved: bool, reason: str = ""
    ) -> dict[str, Any]:
        self.ensure_started()
        data = self.send(
            "approval",
            approvalId=approval_id,
            approved=bool(approved),
            reason=reason,
        )
        return data if isinstance(data, dict) else {}

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1000)
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def recent_events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)[-limit:]

    def stderr_tail(self, limit: int = 10) -> list[str]:
        return list(self._stderr_tail)[-limit:]

    def _resolve_api_key(self) -> str:
        if self._api_key is not None:
            return self._api_key.strip()
        return resolve_api_key()


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# -- singleton ------------------------------------------------------------
_manager_lock = threading.Lock()
_manager: HarnessManager | None = None


def get_manager() -> HarnessManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = HarnessManager()
        return _manager


@atexit.register
def _stop_singleton_at_exit() -> None:
    manager = _manager
    if manager is not None:
        try:
            manager.stop()
        except Exception:  # noqa: BLE001 - 退出阶段尽力而为
            pass


def set_manager_for_tests(manager: HarnessManager | None) -> None:
    global _manager
    with _manager_lock:
        _manager = manager
