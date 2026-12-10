# -*- coding: utf-8 -*-
"""原生 Harness API（P0）。

前缀 ``/api/harness``：
    GET  /state                 引擎/会话状态
    GET  /messages?after=&limit= 已落库的对话消息
    POST /messages {text}        发给主管（异步；事件走 /stream）
    GET  /stream?after=          SSE 事件流（状态/增量/工具/消息/错误）
    POST /interrupt             中断当前回合
    POST /start /stop           引擎进程启停

安全：只接受桌面通道（``X-Company-Channel: desktop``）+ 本机回环。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Response, request, send_file
from werkzeug.utils import secure_filename

from ..envelope import err, ok
from ...native_harness.autonomy import CompanyAutonomy
from ...native_harness.changes import ChangeError, ChangeStore
from ...native_harness.manager import (
    HarnessCommandError,
    HarnessManager,
    HarnessUnavailable,
    get_manager,
)

bp = Blueprint("harness", __name__, url_prefix="/api/harness")
LOGGER = logging.getLogger(__name__)

CHANNEL_HEADER = "X-Company-Channel"
CHANNEL_DESKTOP = "desktop"
MAX_TEXT = 8000
MAX_MESSAGE_LIMIT = 200
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
ATTACHMENT_DIR = Path(__file__).resolve().parents[3] / "data" / "harness" / "attachments"
REPO_ROOT = Path(__file__).resolve().parents[3]
MAX_FILE_REFS = 8
FILE_DENY_PARTS = {
    ".git",
    "data",
    "node_modules",
    "__pycache__",
    "dist",
    ".venv",
    "backend/cache",
}


def _is_local() -> bool:
    return (request.remote_addr or "") in {"127.0.0.1", "::1", "localhost"}


def _channel_problem():
    if not _is_local():
        return _no_store(
            err(403, "company_local_only", "原生引擎接口只允许本机访问", retriable=False)
        )
    if request.headers.get(CHANNEL_HEADER, "").strip() != CHANNEL_DESKTOP:
        return _no_store(
            err(
                400,
                "company_human_channel_required",
                "原生引擎接口需要桌面通道",
                retriable=False,
            )
        )
    return None


def _no_store(response):
    """给成功 Response 或 ``(Response, status)`` 错误元组加 no-store。"""
    if isinstance(response, tuple):
        flask_response, status = response
        flask_response.headers["Cache-Control"] = "no-store"
        return flask_response, status
    response.headers["Cache-Control"] = "no-store"
    return response


def _manager() -> HarnessManager:
    return get_manager()


_AUTONOMY: CompanyAutonomy | None = None


def _autonomy() -> CompanyAutonomy:
    global _AUTONOMY
    if _AUTONOMY is None:
        _AUTONOMY = CompanyAutonomy(lambda: _manager())
    return _AUTONOMY


def start_autonomy_if_configured() -> None:
    """恢复上次开启的自主运行；SC_COMPANY_AUTONOMY=1 可强制开启。"""
    try:
        service = _autonomy()
        env_on = os.environ.get("SC_COMPANY_AUTONOMY", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if env_on or service.snapshot().get("enabled"):
            service.start()
    except Exception as exc:  # noqa: BLE001 - 自主运行失败不影响 API
        LOGGER.warning("公司自主运行启动失败: %s", exc)


def _failure(exc: Exception):
    if isinstance(exc, HarnessUnavailable):
        return _no_store(
            err(
                503,
                "harness_unavailable",
                "原生引擎未启动或已退出",
                retriable=True,
                details={"hint": "请检查 harness 引擎进程与 Node 环境"},
            )
        )
    if isinstance(exc, HarnessCommandError):
        busy = exc.code in ("harness_busy", "group_busy")
        status = 409 if busy else 400
        return _no_store(err(status, exc.code, str(exc), retriable=busy))
    return _no_store(
        err(502, "harness_error", f"原生引擎错误：{type(exc).__name__}", retriable=True)
    )


def _messages_query():
    raw_after = request.args.get("after", "0").strip()
    raw_before = request.args.get("before", "0").strip()
    raw_limit = request.args.get("limit", "100").strip()
    try:
        after = int(raw_after)
        before = int(raw_before)
        limit = int(raw_limit)
    except ValueError:
        return None, None, None, _no_store(
            err(400, "company_invalid_argument", "after/before/limit 必须是整数", details={"reason": "invalid_page"})
        )
    if after < 0:
        return None, None, None, _no_store(
            err(400, "company_invalid_argument", "after 不能为负数", details={"reason": "invalid_after"})
        )
    if before < 0:
        return None, None, None, _no_store(
            err(400, "company_invalid_argument", "before 不能为负数", details={"reason": "invalid_before"})
        )
    if limit < 1 or limit > MAX_MESSAGE_LIMIT:
        return None, None, None, _no_store(
            err(
                400,
                "company_invalid_argument",
                f"limit 必须在 1..{MAX_MESSAGE_LIMIT}",
                details={"reason": "invalid_limit", "min": 1, "max": MAX_MESSAGE_LIMIT},
            )
        )
    return after, before, limit, None


@bp.route("/state", methods=["GET"])
def harness_state():
    problem = _channel_problem()
    if problem is not None:
        return problem
    manager = _manager()
    # state 不隐式拉起进程：未启动时返回 stopped，前端可显式 /start；
    # messages/prompt 仍按需懒启动，避免用户点开页面后进程被空转。
    if not manager.alive:
        return _no_store(
            ok({"status": "stopped", "runtime": {"alive": False}})
        )
    try:
        state = manager.state()
    except Exception as exc:  # noqa: BLE001 - 统一映射为安全错误
        return _failure(exc)
    return _no_store(ok({**state, "runtime": {"alive": True}}))


def _attachment_meta_path(attachment_id: str) -> Path:
    if not attachment_id or any(ch in attachment_id for ch in "/\\..") or len(attachment_id) > 64:
        raise ValueError("invalid_attachment_id")
    return ATTACHMENT_DIR / f"{attachment_id}.json"


def _attachment_meta(attachment_id: str) -> dict | None:
    try:
        path = _attachment_meta_path(attachment_id)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _repo_relative_file(raw: str) -> str | None:
    """校验 @文件 引用：仓库内相对路径、文件存在、非受保护目录。"""
    text = (raw or "").strip().replace("\\", "/")
    if not text or len(text) > 300 or text.startswith("/"):
        return None
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    if any(part in FILE_DENY_PARTS or part.startswith(".") for part in parts[:-1]):
        return None
    full = (REPO_ROOT / text).resolve()
    try:
        full.relative_to(REPO_ROOT)
    except ValueError:
        return None
    if not full.is_file():
        return None
    return text


@bp.route("/files", methods=["GET"])
def harness_files():
    """@文件 搜索：只返回仓库内可引用的相对路径（不读内容）。"""
    problem = _channel_problem()
    if problem is not None:
        return problem
    query = (request.args.get("q") or "").strip().lower()
    if not query:
        return _no_store(ok({"items": []}))
    items: list[dict] = []
    for base, dirs, names in os.walk(REPO_ROOT):
        dirs[:] = [
            name
            for name in dirs
            if name not in FILE_DENY_PARTS and not name.startswith(".") and name != "cache"
        ]
        for name in names:
            path = Path(base) / name
            try:
                rel = path.relative_to(REPO_ROOT).as_posix()
            except ValueError:
                continue
            if query not in rel.lower():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            items.append({"path": rel, "size": size})
            if len(items) >= 30:
                break
        if len(items) >= 30:
            break
    items.sort(key=lambda item: (len(item["path"]), item["path"]))
    return _no_store(ok({"items": items, "count": len(items)}))


@bp.route("/attachments", methods=["POST"])
def harness_attachment_upload():
    problem = _channel_problem()
    if problem is not None:
        return problem
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _no_store(
            err(400, "company_invalid_argument", "缺少 file", details={"reason": "missing_file"})
        )
    raw = upload.read(MAX_ATTACHMENT_BYTES + 1)
    if len(raw) > MAX_ATTACHMENT_BYTES:
        return _no_store(
            err(413, "company_invalid_argument", "附件不能超过 10MB", details={"reason": "file_too_large"})
        )
    if not raw:
        return _no_store(
            err(400, "company_invalid_argument", "附件为空", details={"reason": "empty_file"})
        )
    attachment_id = uuid.uuid4().hex
    name = secure_filename(upload.filename) or "attachment"
    media_type = upload.mimetype or "application/octet-stream"
    kind = "image" if media_type.startswith("image/") else "file"
    try:
        ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
        (ATTACHMENT_DIR / f"{attachment_id}.bin").write_bytes(raw)
        meta = {
            "id": attachment_id,
            "name": name,
            "media_type": media_type,
            "size": len(raw),
            "kind": kind,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        (ATTACHMENT_DIR / f"{attachment_id}.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        return _no_store(err(500, "attachment_store_error", f"附件保存失败：{type(exc).__name__}"))
    return _no_store(ok(meta))


@bp.route("/attachments/<attachment_id>", methods=["GET"])
def harness_attachment_get(attachment_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    meta = _attachment_meta(attachment_id)
    if meta is None:
        return _no_store(err(404, "attachment_not_found", "附件不存在"))
    path = ATTACHMENT_DIR / f"{attachment_id}.bin"
    if not path.is_file():
        return _no_store(err(404, "attachment_not_found", "附件不存在"))
    response = send_file(
        path,
        mimetype=str(meta.get("media_type") or "application/octet-stream"),
        download_name=str(meta.get("name") or "attachment"),
        as_attachment=False,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/sessions", methods=["GET"])
def harness_sessions():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().sessions()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/sessions", methods=["POST"])
def harness_session_create():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    action = body.get("action") or "new"
    try:
        if action == "new":
            data = _manager().new_session()
        elif action == "switch":
            session_id = body.get("session_id")
            if not isinstance(session_id, str) or not session_id.strip():
                return _no_store(
                    err(400, "company_invalid_argument", "session_id 不合法", details={"reason": "invalid_session_id"})
                )
            data = _manager().switch_session(session_id.strip())
        elif action == "branch":
            before_seq = body.get("before_seq")
            if not isinstance(before_seq, int) or before_seq <= 0:
                return _no_store(
                    err(400, "company_invalid_argument", "before_seq 不合法", details={"reason": "invalid_before_seq"})
                )
            data = _manager().branch_session(before_seq)
        elif action == "rename":
            session_id = body.get("session_id")
            name = body.get("name")
            if not isinstance(session_id, str) or not session_id.strip():
                return _no_store(
                    err(400, "company_invalid_argument", "session_id 不合法", details={"reason": "invalid_session_id"})
                )
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
                return _no_store(
                    err(400, "company_invalid_argument", "name 需为 1..40 字", details={"reason": "invalid_name"})
                )
            data = _manager().rename_session(session_id.strip(), name.strip())
        elif action == "delete":
            session_id = body.get("session_id")
            if not isinstance(session_id, str) or not session_id.strip():
                return _no_store(
                    err(400, "company_invalid_argument", "session_id 不合法", details={"reason": "invalid_session_id"})
                )
            data = _manager().delete_session(session_id.strip())
        else:
            return _no_store(
                err(400, "company_invalid_argument", "action 必须是 new/switch/branch/rename/delete", details={"reason": "invalid_action"})
            )
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/sessions/<session_id>/export", methods=["GET"])
def harness_session_export(session_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().export_session(session_id)
    except FileNotFoundError:
        return _no_store(err(404, "session_not_found", "会话不存在"))
    except ValueError as exc:
        return _no_store(err(400, "company_invalid_argument", str(exc)))
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/sessions/import", methods=["POST"])
def harness_session_import():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    events = body.get("events")
    if not isinstance(events, list) or not events or len(events) > 5000:
        return _no_store(
            err(400, "company_invalid_argument", "events 不合法", details={"reason": "invalid_events"})
        )
    name = body.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if len(name) > 40:
        return _no_store(
            err(400, "company_invalid_argument", "name 过长", details={"reason": "invalid_name"})
        )
    try:
        data = _manager().import_session(name, events)
    except ValueError as exc:
        return _no_store(err(400, "company_invalid_argument", str(exc)))
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group", methods=["GET"])
def harness_group_state():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().group_state()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/export", methods=["GET"])
def harness_group_export():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        manager = _manager()
        state = manager.group_state()
        page = manager.group_messages(0, 500)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(
        ok(
            {
                "format": "stock-classroom-group-chat/v1",
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "state": state,
                "messages": page.get("items") or [],
            }
        )
    )


@bp.route("/group/messages", methods=["GET"])
def harness_group_messages():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        after = max(0, int(request.args.get("after") or 0))
        limit = min(max(int(request.args.get("limit") or 100), 1), 500)
    except ValueError:
        return _no_store(
            err(400, "company_invalid_argument", "after/limit 不合法", details={"reason": "invalid_pagination"})
        )
    try:
        data = _manager().group_messages(after, limit)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/messages", methods=["POST"])
def harness_group_prompt():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return _no_store(
            err(400, "company_invalid_argument", "text 不能为空", details={"reason": "empty_text"})
        )
    if len(text.strip()) > 8000:
        return _no_store(
            err(400, "company_invalid_argument", "text 不能超过 8000 字", details={"reason": "text_too_long"})
        )
    raw_mentions = body.get("mentions") or []
    if not isinstance(raw_mentions, list) or len(raw_mentions) > 9:
        return _no_store(
            err(400, "company_invalid_argument", "mentions 不合法", details={"reason": "invalid_mentions"})
        )
    mentions = [item.strip() for item in raw_mentions if isinstance(item, str) and item.strip()]
    try:
        data = _manager().group_prompt(text.strip(), mentions)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/interrupt", methods=["POST"])
def harness_group_interrupt():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().group_interrupt()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/backups", methods=["GET"])
def harness_group_backups():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().group_backups()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/backups/<backup_name>", methods=["DELETE"])
def harness_group_backup_delete(backup_name: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    if not backup_name.strip():
        return _no_store(
            err(400, "company_invalid_argument", "backup 不合法", details={"reason": "invalid_backup"})
        )
    try:
        data = _manager().group_backup_delete(backup_name.strip())
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/retention", methods=["POST"])
def harness_group_retention():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    days = body.get("days")
    keep_last = body.get("keep_last")
    interval_ms = body.get("interval_ms")
    if not isinstance(days, int) or days < 0 or days > 3650:
        return _no_store(
            err(400, "company_invalid_argument", "days 必须在 0..3650", details={"reason": "invalid_days"})
        )
    if not isinstance(keep_last, int) or keep_last < 0 or keep_last > 500:
        return _no_store(
            err(400, "company_invalid_argument", "keep_last 必须在 0..500", details={"reason": "invalid_keep_last"})
        )
    if not isinstance(interval_ms, int) or interval_ms < 1000:
        return _no_store(
            err(400, "company_invalid_argument", "interval_ms 必须 >= 1000", details={"reason": "invalid_interval"})
        )
    try:
        data = _manager().group_configure_retention(days, keep_last, interval_ms)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


EMPLOYEE_NAMES = {
    "data": "数据部",
    "research": "研究部",
    "model": "量化模型部",
    "strategy": "策略部",
    "factor": "因子挖掘部",
    "risk": "风控部",
    "trading-ops": "交易运营部",
    "engineering": "工程部",
}
EMPLOYEE_IDS = set(EMPLOYEE_NAMES)


@bp.route("/employees/<employee_id>/team", methods=["GET"])
def harness_employee_team(employee_id: str):
    """员工 main-agent 的 Agent Team 投影：Lead + 子 agent roster + 任务板。

    当前子 agent 是 TaskRunner 的一次性任务，持久化在 tasks.json；
    这里按 DSH Agent Teams 的 roster/task board 形状做只读投影。
    """
    problem = _channel_problem()
    if problem is not None:
        return problem
    if employee_id not in EMPLOYEE_NAMES:
        return _no_store(
            err(404, "employee_not_found", "员工不存在", details={"reason": "unknown_employee"})
        )
    try:
        raw_tasks = _manager().tasks().get("tasks", [])
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    tasks = [
        task
        for task in raw_tasks
        if isinstance(task, dict) and task.get("owner_main_agent") == employee_id
    ]

    def member_status(task: dict) -> str:
        return {
            "running": "running",
            "queued": "provisioning",
            "failed": "failed",
        }.get(str(task.get("status")), "inactive")

    projection: dict = {}
    try:
        candidate = _manager().employee_team(employee_id)
        if isinstance(candidate, dict):
            projection = candidate
    except Exception:  # noqa: BLE001 - 旧引擎/无 team 时回退任务投影
        projection = {}

    lead = projection.get("lead") or {
        "id": employee_id,
        "name": EMPLOYEE_NAMES[employee_id],
        "role": "lead",
        "status": "active",
        "current": True,
        "session_id": f"employee-{employee_id}",
    }
    roster = [lead]
    seen_members = {str(lead.get("id"))}
    for member in projection.get("roster") or []:
        if not isinstance(member, dict) or member.get("role") != "teammate":
            continue
        roster.append(member)
        seen_members.add(str(member.get("id")))
    for task in tasks:
        if str(task.get("id")) in seen_members:
            continue
        # team_message 的执行任务属于已有具名 teammate，不再重复成 roster 成员
        if str(task.get("title") or "").startswith("团队消息 → "):
            continue
        roster.append(
            {
                "id": task.get("id"),
                "name": str(task.get("title") or task.get("id")),
                "role": "teammate",
                "status": member_status(task),
                "task_status": task.get("status"),
                "model": task.get("model") or "",
                "session_id": task.get("session_id") or "",
                "created_at": task.get("created_at") or "",
                "task_id": task.get("id"),
            }
        )

    board = [dict(task) for task in projection.get("tasks") or [] if isinstance(task, dict)]
    board_ids = {str(task.get("id")) for task in board}
    for task in tasks:
        if str(task.get("id")) in board_ids:
            continue
        status = str(task.get("status") or "queued")
        board.append(
            {
                "id": task.get("id"),
                "title": task.get("title") or "",
                "description": str(task.get("instruction") or "")[:500],
                "owner": task.get("department_name") or EMPLOYEE_NAMES[employee_id],
                "owner_id": task.get("owner_main_agent") or employee_id,
                "status": status,
                "ready": status == "queued",
                "dependencies": [],
                "write_scopes": [],
                "created_at": task.get("created_at") or "",
                "updated_at": task.get("updated_at") or "",
            }
        )

    return _no_store(
        ok(
            {
                "employee_id": employee_id,
                "lead": lead,
                "roster": roster,
                "tasks": board,
                "messages": projection.get("messages") or [],
                "counts": {
                    "members": len(roster) - 1,
                    "tasks": len(board),
                    "active_tasks": sum(
                        1 for task in board if task["status"] in ("queued", "running")
                    ),
                },
            }
        )
    )


@bp.route("/employees/<employee_id>/team/op", methods=["POST"])
def harness_employee_team_op(employee_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    if employee_id not in EMPLOYEE_NAMES:
        return _no_store(
            err(404, "employee_not_found", "员工不存在", details={"reason": "unknown_employee"})
        )
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    action = body.get("action")
    if action not in ("spawn", "remove", "interrupt", "task_update"):
        return _no_store(
            err(400, "company_invalid_argument", "action 不合法", details={"reason": "invalid_action"})
        )
    try:
        data = _manager().employee_team_op(
            employee_id,
            str(action),
            name=str(body.get("name") or ""),
            title=str(body.get("title") or ""),
            task_id=str(body.get("task_id") or ""),
            revision=int(body.get("revision") or 0),
            status=str(body.get("status") or ""),
            owner=str(body.get("owner") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/employees/<employee_id>/prompt", methods=["POST"])
def harness_employee_prompt(employee_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    if employee_id not in EMPLOYEE_IDS:
        return _no_store(
            err(404, "employee_not_found", "员工不存在", details={"reason": "unknown_employee"})
        )
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return _no_store(
            err(400, "company_invalid_argument", "text 不能为空", details={"reason": "empty_text"})
        )
    if len(text.strip()) > 8000:
        return _no_store(
            err(400, "company_invalid_argument", "text 不能超过 8000 字", details={"reason": "text_too_long"})
        )
    try:
        data = _manager().employee_prompt(employee_id, text.strip())
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/company/autonomy", methods=["GET", "POST"])
def harness_company_autonomy():
    problem = _channel_problem()
    if problem is not None:
        return problem
    service = _autonomy()
    if request.method == "GET":
        return _no_store(ok(service.snapshot()))
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    action = str(body.get("action") or "").strip()
    try:
        if action == "start":
            state = service.start()
        elif action == "stop":
            state = service.stop()
        elif action == "run_now":
            state = service.run_once(force=True)
        elif action == "update":
            state = service.update(
                interval_seconds=body.get("interval_seconds"),
                max_runs_per_day=body.get("max_runs_per_day"),
                agenda=body.get("agenda"),
            )
        else:
            return _no_store(
                err(400, "company_invalid_argument", "action 必须是 start/stop/run_now/update", details={"reason": "invalid_action"})
            )
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(state))


@bp.route("/group/backup-keep", methods=["POST"])
def harness_group_backup_keep():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("keep"), int):
        return _no_store(
            err(400, "company_invalid_argument", "keep 必须是整数", details={"reason": "invalid_keep"})
        )
    keep = body["keep"]
    if keep < 0 or keep > 500:
        return _no_store(
            err(400, "company_invalid_argument", "keep 必须在 0..500", details={"reason": "invalid_keep"})
        )
    try:
        data = _manager().group_set_backup_keep(keep)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/audit", methods=["GET"])
def harness_group_audit():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        limit = max(1, min(int(request.args.get("limit") or 50), 200))
    except ValueError:
        return _no_store(
            err(400, "company_invalid_argument", "limit 不合法", details={"reason": "invalid_limit"})
        )
    try:
        data = _manager().group_audit(limit)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/import", methods=["POST"])
def harness_group_import():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > 500:
        return _no_store(
            err(400, "company_invalid_argument", "messages 必须是 1..500 条数组", details={"reason": "invalid_messages"})
        )
    try:
        data = _manager().group_import(messages)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/restore", methods=["POST"])
def harness_group_restore():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    backup_name = body.get("backup")
    if not isinstance(backup_name, str) or not backup_name.strip():
        return _no_store(
            err(400, "company_invalid_argument", "backup 不合法", details={"reason": "invalid_backup"})
        )
    try:
        data = _manager().group_restore(backup_name.strip())
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/group/prune", methods=["POST"])
def harness_group_prune():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    before = body.get("before")
    if not isinstance(before, str) or not before.strip():
        return _no_store(
            err(400, "company_invalid_argument", "before 必须是 ISO 时间", details={"reason": "invalid_before"})
        )
    keep_last = body.get("keep_last", 50)
    if not isinstance(keep_last, int) or keep_last < 0 or keep_last > 500:
        return _no_store(
            err(400, "company_invalid_argument", "keep_last 必须是 0..500", details={"reason": "invalid_keep_last"})
        )
    try:
        data = _manager().group_prune(before.strip(), keep_last)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/provider/models", methods=["GET"])
def harness_provider_models():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().provider_models()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/provider/balance", methods=["GET"])
def harness_provider_balance():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().provider_balance()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/stats", methods=["GET"])
def harness_stats():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().stats()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/reasoning", methods=["POST"])
def harness_reasoning():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    effort = body.get("effort")
    if not isinstance(effort, str) or effort.strip().lower() not in {"", "auto", "off", "low", "high", "max"}:
        return _no_store(
            err(400, "company_invalid_argument", "effort 必须是 auto/off/low/high/max", details={"reason": "invalid_effort"})
        )
    normalized = effort.strip().lower() or "auto"
    try:
        data = _manager().configure_reasoning(normalized)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/permissions", methods=["GET"])
def harness_permissions():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().permissions()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


def _model_options() -> list[str]:
    raw = (os.environ.get("SC_HARNESS_MODEL_OPTIONS") or "deepseek-flash,deepseek-v4-pro").strip()
    options = [item.strip() for item in raw.split(",") if item.strip()]
    current = _manager().model
    if current and current not in options:
        options.insert(0, current)
    return options[:12]


@bp.route("/model", methods=["GET"])
def harness_model():
    problem = _channel_problem()
    if problem is not None:
        return problem
    manager = _manager()
    current = manager.info().get("model") if manager.alive else manager.model
    return _no_store(ok({"model": current or manager.model, "options": _model_options()}))


@bp.route("/model", methods=["POST"])
def harness_model_configure():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        return _no_store(
            err(400, "company_invalid_argument", "model 不合法", details={"reason": "invalid_model"})
        )
    model = model.strip()
    if len(model) > 120 or not all(ch.isalnum() or ch in "._:/-" for ch in model):
        return _no_store(
            err(400, "company_invalid_argument", "model 不合法", details={"reason": "invalid_model"})
        )
    try:
        data = _manager().configure_model(model)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok({"model": data.get("model", model), "options": _model_options()}))


@bp.route("/messages", methods=["GET"])
def harness_messages():
    problem = _channel_problem()
    if problem is not None:
        return problem
    after, before, limit, problem = _messages_query()
    if problem is not None:
        return problem
    try:
        data = _manager().messages(
            after=after or 0,
            limit=limit or 100,
            **({"before": before} if before and before > 0 else {}),
        )
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/messages", methods=["POST"])
def harness_send():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    raw_attachments = body.get("attachments")
    if raw_attachments is None:
        raw_attachments = []
    if not isinstance(raw_attachments, list):
        return _no_store(
            err(400, "company_invalid_argument", "attachments 必须是数组", details={"reason": "invalid_attachments"})
        )
    if len(raw_attachments) > 8:
        return _no_store(
            err(400, "company_invalid_argument", "一次最多 8 个附件", details={"reason": "too_many_attachments"})
        )
    attachment_meta: list[dict] = []
    for item in raw_attachments:
        attachment_id = item.get("id") if isinstance(item, dict) else item
        if not isinstance(attachment_id, str):
            return _no_store(
                err(400, "company_invalid_argument", "附件 id 不合法", details={"reason": "invalid_attachment"})
            )
        meta = _attachment_meta(attachment_id.strip())
        if meta is None:
            return _no_store(
                err(400, "company_invalid_argument", "附件不存在", details={"reason": "attachment_not_found"})
            )
        attachment_meta.append(meta)

    raw_file_refs = body.get("file_refs")
    if raw_file_refs is None:
        raw_file_refs = []
    if not isinstance(raw_file_refs, list) or len(raw_file_refs) > MAX_FILE_REFS:
        return _no_store(
            err(400, "company_invalid_argument", "file_refs 必须是数组（最多 8 个）", details={"reason": "invalid_file_refs"})
        )
    file_refs: list[str] = []
    for item in raw_file_refs:
        path = item.get("path") if isinstance(item, dict) else item
        valid = _repo_relative_file(path) if isinstance(path, str) else None
        if valid is None:
            return _no_store(
                err(400, "company_invalid_argument", "文件引用不合法", details={"reason": "invalid_file_ref"})
            )
        if valid not in file_refs:
            file_refs.append(valid)

    raw_text = body.get("text")
    if raw_text is None and (attachment_meta or file_refs):
        raw_text = ""
    if not isinstance(raw_text, str):
        return _no_store(
            err(400, "company_invalid_argument", "text 必须是字符串", details={"reason": "invalid_text"})
        )
    text = raw_text.strip()
    if not text and not attachment_meta and not file_refs:
        return _no_store(
            err(400, "company_invalid_argument", "text 不能为空", details={"reason": "empty_text"})
        )
    if len(text) > MAX_TEXT:
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                f"text 不能超过 {MAX_TEXT} 字",
                details={"reason": "text_too_long", "max": MAX_TEXT},
            )
        )
    if attachment_meta:
        lines = [
            f"- {meta.get('name')}（id={meta.get('id')}，{meta.get('kind')}，{meta.get('size')}B）"
            for meta in attachment_meta
        ]
        text = f"{text}\n\n[附件]\n" + "\n".join(lines) + "\n需要时用 attachment_read 读取附件内容。"
    if file_refs:
        text = (
            f"{text}\n\n[引用文件]\n"
            + "\n".join(f"- {path}" for path in file_refs)
            + "\n需要时用 repo_read 读取这些文件。"
        )
    prompt_images: list[dict] = []
    for meta in attachment_meta:
        if meta.get("kind") != "image":
            continue
        path = ATTACHMENT_DIR / f"{meta.get('id')}.bin"
        try:
            raw = path.read_bytes()
        except OSError:
            return _no_store(err(400, "company_invalid_argument", "图片附件读取失败", details={"reason": "invalid_image"}))
        media_type = str(meta.get("media_type") or "image/png")
        if media_type not in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
            return _no_store(
                err(400, "company_invalid_argument", "图片格式必须是 JPEG/PNG/GIF/WebP", details={"reason": "invalid_image_type"})
            )
        prompt_images.append(
            {
                "media_type": media_type,
                "data": base64.b64encode(raw).decode("ascii"),
                "filename": str(meta.get("name") or "image"),
            }
        )
    if prompt_images:
        current_model = str(getattr(_manager(), "model", "") or "")
        # 官方文档：仅 deepseek-flash 支持图像理解；v4-pro 不支持。
        if not current_model.startswith("deepseek-flash"):
            return _no_store(
                err(
                    400,
                    "company_invalid_argument",
                    "当前模型不支持图像理解，请切换到 deepseek-flash",
                    details={"reason": "vision_model_unsupported", "model": current_model},
                )
            )
    try:
        data = _manager().prompt(text, attachment_meta, prompt_images)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/diagnostics", methods=["GET"])
def harness_diagnostics():
    problem = _channel_problem()
    if problem is not None:
        return problem
    manager = _manager()
    engine_info: dict = {}
    state: dict = {}
    approvals: list = []
    tasks: list = []
    try:
        engine_info = manager.info() if manager.alive else {}
        state = manager.state() if manager.alive else {}
        approvals = manager.approvals() if manager.alive else []
        tasks = (manager.tasks().get("tasks") or []) if manager.alive else []
    except Exception:  # noqa: BLE001 - 诊断接口尽力返回已知信息
        pass
    try:
        changes = _changes().list(200)
    except Exception:  # noqa: BLE001
        changes = []
    try:
        attachment_count = (
            len(list(ATTACHMENT_DIR.glob("*.json"))) if ATTACHMENT_DIR.is_dir() else 0
        )
    except OSError:
        attachment_count = 0
    return _no_store(
        ok(
            {
                "runtime": {"alive": manager.alive},
                "engine": {
                    "status": state.get("status"),
                    "model": engine_info.get("model") or state.get("model"),
                    "preset": engine_info.get("preset") or "standard",
                    "tools": len(engine_info.get("tools") or state.get("tools") or []),
                    "skills": state.get("skills") or engine_info.get("skills") or [],
                    "mcp": engine_info.get("mcp"),
                },
                "approvals": {"count": len(approvals)},
                "tasks": {
                    "total": len(tasks),
                    "running": sum(1 for item in tasks if item.get("status") == "running"),
                },
                "changes": {
                    "count": len(changes),
                    "proposed": sum(1 for item in changes if item.get("status") == "proposed"),
                },
                "attachments": {"count": attachment_count, "dir": str(ATTACHMENT_DIR)},
                "legacy_dsh_runtime": {
                    "url": "http://127.0.0.1:3082",
                    "required_by_harness": False,
                },
            }
        )
    )


_change_store: ChangeStore | None = None


def _changes() -> ChangeStore:
    global _change_store
    if _change_store is None:
        _change_store = ChangeStore()
    return _change_store


@bp.route("/changes", methods=["GET"])
def harness_changes():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        items = _changes().list(50)
    except Exception as exc:  # noqa: BLE001
        return _no_store(err(500, "change_store_error", f"读取变更失败：{type(exc).__name__}"))
    return _no_store(ok({"items": items, "count": len(items)}))


@bp.route("/changes/<change_id>", methods=["GET"])
def harness_change_detail(change_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        record = _changes().get(change_id)
    except Exception as exc:  # noqa: BLE001
        return _no_store(err(500, "change_store_error", f"读取变更失败：{type(exc).__name__}"))
    if record is None:
        return _no_store(err(404, "change_not_found", "变更提案不存在"))
    return _no_store(ok(record))


def _change_action(change_id: str, action: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        store = _changes()
        if action == "apply":
            record = store.apply(change_id)
        elif action == "reject":
            record = store.reject(change_id)
        elif action == "rollback":
            record = store.rollback(change_id)
        else:  # pragma: no cover - 路由固定
            return _no_store(err(404, "change_action_unknown", "未知操作"))
    except ChangeError as exc:
        return _no_store(err(409, "change_action_failed", str(exc)))
    except Exception as exc:  # noqa: BLE001
        return _no_store(err(500, "change_store_error", f"变更操作失败：{type(exc).__name__}"))
    return _no_store(ok(record))


@bp.route("/changes/<change_id>/apply", methods=["POST"])
def harness_change_apply(change_id: str):
    return _change_action(change_id, "apply")


@bp.route("/changes/<change_id>/reject", methods=["POST"])
def harness_change_reject(change_id: str):
    return _change_action(change_id, "reject")


@bp.route("/changes/<change_id>/rollback", methods=["POST"])
def harness_change_rollback(change_id: str):
    return _change_action(change_id, "rollback")


@bp.route("/tasks", methods=["GET"])
def harness_tasks():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().tasks()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/tasks/<task_id>", methods=["GET"])
def harness_task_detail(task_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 120:
        return _no_store(
            err(400, "company_invalid_argument", "task_id 不合法", details={"reason": "invalid_task_id"})
        )
    try:
        data = _manager().task_detail(task_id.strip())
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/tasks/<task_id>/cancel", methods=["POST"])
def harness_task_cancel(task_id: str):
    problem = _channel_problem()
    if problem is not None:
        return problem
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 120:
        return _no_store(
            err(400, "company_invalid_argument", "task_id 不合法", details={"reason": "invalid_task_id"})
        )
    try:
        data = _manager().cancel_task(task_id.strip())
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/approvals", methods=["GET"])
def harness_approvals():
    problem = _channel_problem()
    if problem is not None:
        return problem
    manager = _manager()
    try:
        items = manager.approvals() if manager.alive else []
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok({"items": items, "count": len(items)}))


@bp.route("/approvals", methods=["POST"])
def harness_approval_decide():
    problem = _channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(400, "company_invalid_argument", "请求体必须是 JSON 对象", details={"reason": "invalid_payload"})
        )
    approval_id = body.get("approval_id")
    approved = body.get("approved")
    if not isinstance(approval_id, str) or not approval_id.strip():
        return _no_store(
            err(400, "company_invalid_argument", "approval_id 不合法", details={"reason": "invalid_approval_id"})
        )
    if not isinstance(approved, bool):
        return _no_store(
            err(400, "company_invalid_argument", "approved 必须是布尔值", details={"reason": "invalid_approved"})
        )
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        reason = ""
    try:
        data = _manager().resolve_approval(approval_id.strip(), approved, (reason or "")[:500])
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/interrupt", methods=["POST"])
def harness_interrupt():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        data = _manager().interrupt()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok(data))


@bp.route("/start", methods=["POST"])
def harness_start():
    problem = _channel_problem()
    if problem is not None:
        return problem
    try:
        info = _manager().start()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return _no_store(ok({"started": True, "engine": info}))


@bp.route("/stop", methods=["POST"])
def harness_stop():
    problem = _channel_problem()
    if problem is not None:
        return problem
    _manager().stop()
    return _no_store(ok({"stopped": True}))


@bp.route("/stream", methods=["GET"])
def harness_stream():
    problem = _channel_problem()
    if problem is not None:
        return problem
    after, _before, _limit, problem = (
        _messages_query() if request.args.get("after") else (0, 0, 100, None)
    )
    if problem is not None:
        return problem
    manager = _manager()
    try:
        manager.ensure_started()
        state = manager.state()
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    subscriber = manager.subscribe()

    def generate():
        try:
            yield "data: %s\n\n" % json.dumps({"type": "state", "state": state}, ensure_ascii=False)
            while True:
                try:
                    event = subscriber.get(timeout=15.0)
                except Exception:  # noqa: BLE001 - queue.Empty
                    yield ": ping\n\n"
                    continue
                yield "data: %s\n\n" % json.dumps(event, ensure_ascii=False, default=str)
        finally:
            manager.unsubscribe(subscriber)

    response = Response(generate(), mimetype="text/event-stream")
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )
    return response
