# -*- coding: utf-8 -*-
"""agent_runtime blueprint — 量化虚拟公司运行时（dsh 子进程）的状态与生命周期.

只暴露进程级控制（status/health/watchdog/start/stop/logs/ensure_profile）、
只读的面板地址（panel）与多模型配置（models）。公司内部的 Trigger/Ticket/Decision
仍走运行时自己的管理 API（/orchestrator/api/*，带 x-orchestrator-request 头），
由桌面壳直接访问；本蓝图只代理「主管对话」这一条读/追加链路，见下。

主管对话代理（``/api/agent_runtime/supervisor/*``）::

    GET  /supervisor/state                      透传 /orchestrator/api/supervisor/state
    GET  /supervisor/messages?after=&before=&limit=
                                                分页读取主管消息（limit 1..200，默认 100）
    GET  /supervisor/timeline?after=&before=&limit=
                                                分页读取主管时间线（message/tool_call/
                                                tool_result/turn，参数同 messages）
    GET  /supervisor/stream?after=              逐块透传主管事件流（text/event-stream，after≥0）
    POST /supervisor/messages {text,mode?,attachments?}
                                                追加用户消息（text 1..4000，mode steer|queue，
                                                attachments 为 ≤20 个附件引用）
    POST /supervisor/interrupt                  透传中断（上游未实现时 501）
    POST /supervisor/attachments {kind,name?,mediaType?,data}
                                                上传附件（base64，正文 ≤25 MiB）
    GET  /supervisor/attachments/<attachmentId>?kind=image|file
                                                流式读取附件字节（不整体缓冲）

分页语义（messages 与 timeline 相同）：``after=N`` 取 ``seq > N`` 的最早一页（增量补拉），
``before=N`` 取 ``seq < N`` 的最新一页（向上翻历史），两个都不给 = 最新 ``limit`` 条；
``after`` 与 ``before`` 同时出现是 400 ``company_invalid_argument``（``details.reason =
invalid_page``）。两个端点都只透传白名单字段 ``items/next_after/has_more/status/session_id``：
``items`` 内的消息字段（含 ``human``/``source`` 等上游新增字段）原样转发，``has_more``
缺省补 ``false``。timeline 不重排、不裁剪、不合并上游条目，仅做参数校验 + 白名单透传。

所有端点都要求桌面通道头 ``X-Company-Channel: desktop`` + 本机回环
``request.remote_addr``。上游请求头 ``x-orchestrator-request: 1`` 只在服务端添加，
浏览器永远拿不到 DSH token/Cookie；对话正文不写日志/审计（最多记长度），
响应一律 ``Cache-Control: no-store``，上游错误正文不回显、不转述。事件流不做整体
缓冲：连上后按 ``read1(N)``（没有则 ``read``）搬运 SSE 字节（含 ``: ping`` 心跳），
不解析、不重组事件；上游连不上时在开始流之前返回 JSON 503。

附件代理（``/supervisor/attachments``）只搬运字节：本代理不落盘、不解码 base64、不缓存。

- 上传：先按 ``Content-Length`` 限制正文 25 MiB（超出 413
  ``company_payload_too_large``），再校验 ``kind ∈ {image,file}``、``data`` 为非空
  base64 字符串、图片 ``mediaType ∈ {image/png,image/jpeg,image/webp,image/gif}``、
  file 可选 ``name`` ≤255 字符；只把 ``kind/name/mediaType/data`` 白名单字段转给上游。
  上游 400 → 400 ``company_invalid_argument``（``details.reason`` 只取上游机器可读
  code：最多读 8 KiB 错误正文，且只认 ``[A-Za-z0-9_.:-]{1,64}``，绝不回显字节/路径/
  文件名）。日志只记 kind 与 base64 字符数。
- 读取：``attachmentId`` 只允许 ``[A-Za-z0-9._:-]{1,128}``，``kind`` 缺省 ``file``；
  上游字节按 ``read1(N)`` 逐块转发（图片/文件同样适用，超大附件也不整体缓冲），
  上游 ``Content-Type/Content-Length/Content-Disposition`` 白名单透传（只接受单行、
  ≤1024 字符的值，异常值丢弃），响应一律 ``Cache-Control: no-store``；
  上游 404 → 404 ``supervisor_attachment_missing``，不可达 503，其余 502。

``GET /panel`` 返回 DSH 对话面板 URL（含一次性会话 token），供本机驾驶舱 iframe 使用。
token 只出现在成功响应体里：只接受桌面通道（``X-Company-Channel: desktop``）+
本机回环 ``request.remote_addr``，且不写日志、不写公司审计（避免 token 落盘）。
主管消息同样是敏感内容：只出现在 supervisor 代理的响应体里，不缓存、不落日志/审计。

模型配置（API Key 多 provider，见 :mod:`backend.agent_runtime.model_config`）::

    GET  /api/agent_runtime/models          列出 provider（**绝不返回 apiKey**，只给 hasKey），
                                            附 vendor / capabilities / models 元数据 /
                                            routableProviders / 厂商预设
    PUT  /api/agent_runtime/models          保存配置 → 写 profile patch → 可选重启运行时
    POST /api/agent_runtime/models/test     探测一个 provider 的 /models（标准库 urllib，8s）
    POST /api/agent_runtime/models/sync     body {providerId} → 实时拉取厂商模型目录
                                            （vendor 适配层，见 provider_adapters）
    GET  /api/agent_runtime/models/balance?providerId=
                                            实时余额（仅 DeepSeek；其它厂商 400
                                            balance_unsupported）
    POST /api/agent_runtime/models/diagnostics
                                            body {providerId} → models + balance 诊断
                                            （状态/耗时/安全错误码；无 key 也能诊断）
    GET  /api/agent_runtime/models/usage?scope=supervisor|company
                                            代理运行时 supervisor 的用量汇总
                                            （未启动 503 agent_runtime_unavailable）

所有模型端点都要求桌面通道头 + 本机回环 ``request.remote_addr``，响应一律
``Cache-Control: no-store``。error code 风格：``company_*``（通道/参数）、
``agent_runtime_*``（运行时不可用）、``provider_*``（厂商/上游）。错误信息只含
安全机器码，**不回显 key、baseURL 凭据或上游原文**；写操作审计只记
provider id / vendor / 结果码，不记 key。
"""
from __future__ import annotations

import copy
import http.client
import json
import logging
import os
import re
import select
import socket
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

from flask import Blueprint, Response, request

from ..envelope import err, int_arg, ok

logger = logging.getLogger(__name__)

bp = Blueprint("agent_runtime", __name__, url_prefix="/api/agent_runtime")

#: 面板 URL 含一次性会话 token：只允许桌面客户端通道读取（MCP/agent 请求不带该头）。
HUMAN_CHANNEL_HEADER = "X-Company-Channel"
HUMAN_CHANNEL = "desktop"
#: 面板 URL 只允许本机回环地址读取（桌面壳/驾驶舱与后端同机）。
LOCAL_REMOTE_ADDRESSES = frozenset({"127.0.0.1", "::1"})

_MANAGER = None


def manager():
    """延迟构造并复用 RuntimeManager（默认配置指向开发期运行目录）。"""
    global _MANAGER
    if _MANAGER is None:
        from backend.agent_runtime import RuntimeConfig, RuntimeManager

        _MANAGER = RuntimeManager(RuntimeConfig())
    return _MANAGER


def _reset_manager_for_tests() -> None:
    global _MANAGER
    _MANAGER = None


def _desktop_channel_problem(message: str | None = None):
    """缺少桌面通道头时返回 400 响应，否则 None（与 company 层同一套约定）。"""
    channel = (request.headers.get(HUMAN_CHANNEL_HEADER) or "").strip().lower()
    if channel != HUMAN_CHANNEL:
        return err(
            400,
            "company_human_channel_required",
            message
            or (
                "面板 URL 含一次性会话 token，只能从桌面客户端通道读取"
                f"（缺少 {HUMAN_CHANNEL_HEADER}: {HUMAN_CHANNEL}）"
            ),
        )
    return None


def _remote_is_local() -> bool:
    """``request.remote_addr`` 是否为本机回环地址。

    只信任 WSGI 的 ``remote_addr``，**不读** ``X-Forwarded-For``（可伪造）；
    兼容双栈 socket 给出的 IPv4-mapped 形式 ``::ffff:127.0.0.1``。
    """
    raw = request.remote_addr
    address = raw.strip().lower() if isinstance(raw, str) else ""
    if address.startswith("::ffff:"):
        address = address[len("::ffff:") :]
    return address in LOCAL_REMOTE_ADDRESSES


def _status_dict(probe: bool = True, mgr=None) -> dict:
    runtime = mgr if mgr is not None else manager()
    status = runtime.status(probe=probe)
    return {
        "running": status.running,
        "ready": status.ready,
        "pid": status.pid,
        "port": status.port,
        "profile": runtime.config.profile,
        "started_at": status.started_at,
        "log": str(status.log_file),
        "detail": status.detail,
    }


@bp.route("/status")
def agent_runtime_status():
    """运行时状态（含一次管理 API 探测）。"""
    try:
        return ok(_status_dict())
    except Exception as exc:  # noqa: BLE001 - 进程层错误统一转信封
        return err(502, "agent_runtime_status_failed", str(exc), retriable=True)


@bp.route("/health")
def agent_runtime_health():
    """管理 API 健康摘要（setup 问题 / ready / 负载）。"""
    try:
        summary = manager().health_summary()
        if summary is None:
            return err(503, "agent_runtime_unreachable", "运行时未启动或管理 API 不可达", retriable=True)
        return ok(summary)
    except Exception as exc:  # noqa: BLE001
        return err(502, "agent_runtime_health_failed", str(exc), retriable=True)


@bp.route("/panel")
def agent_runtime_panel():
    """DSH 对话面板 URL（含一次性会话 token），供本机驾驶舱 iframe 嵌入。

    安全边界（三者缺一不可）：

    1. ``X-Company-Channel: desktop``，否则 400 ``company_human_channel_required``；
    2. ``request.remote_addr`` 为 ``127.0.0.1``/``::1``，否则 403
       ``company_local_only``；
    3. 运行时在跑且日志里有当前端口的 ``dsh web:`` 行，否则 503
       ``agent_runtime_not_running``（可重试，``error.details.hint`` 提示先启动运行时）。

    token 只出现在成功响应体里：不写日志、不写公司审计、不进错误信息。
    """
    problem = _desktop_channel_problem()
    if problem is not None:
        return problem
    if not _remote_is_local():
        return err(
            403,
            "company_local_only",
            "面板 URL 只允许本机回环地址（127.0.0.1/::1）读取",
        )
    try:
        panel = manager().panel_url()
    except Exception as exc:  # noqa: BLE001 - 不把异常文本（可能含 URL）回显
        return err(
            502,
            "agent_runtime_panel_failed",
            f"读取运行时面板地址失败（{type(exc).__name__}）",
            retriable=True,
        )
    if panel is None:
        return err(
            503,
            "agent_runtime_not_running",
            "运行时未运行，或日志里还没有可用的面板地址",
            retriable=True,
            details={"hint": "先启动运行时"},
        )
    # ready 表示“面板地址可用”，不代表管理 API 已 ready（前端可再查 /health）。
    response = ok({"url": panel["url"], "port": panel["port"], "ready": True})
    # token URL 不进任何缓存（浏览器/代理），降低会话 token 的暴露面。
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/watchdog")
def agent_runtime_watchdog():
    """看门狗只读状态（P1）：未安装 → installed=false；不碰 manager / 线程。"""
    try:
        from backend.agent_runtime.watchdog import watchdog_status

        return ok(watchdog_status())
    except Exception as exc:  # noqa: BLE001 - 只读快照失败也走信封
        return err(502, "agent_runtime_watchdog_failed", str(exc), retriable=True)


@bp.route("/start", methods=["POST"])
def agent_runtime_start():
    """确保 profile 并对齐后启动；?force=1 允许重启已运行实例。"""
    force = request.args.get("force") in ("1", "true", "yes")
    try:
        mgr = manager()
        created = mgr.ensure_profile()
        status = mgr.start(force=force)
        return ok({**_status_dict(probe=False), "profile_created": created,
                   "running": status.running, "detail": status.detail})
    except Exception as exc:  # noqa: BLE001
        return err(502, "agent_runtime_start_failed", str(exc), retriable=True)


@bp.route("/stop", methods=["POST"])
def agent_runtime_stop():
    """停止运行时进程树。"""
    try:
        stopped = manager().stop()
        return ok({"stopped": stopped, "status": _status_dict(probe=False)})
    except Exception as exc:  # noqa: BLE001
        return err(502, "agent_runtime_stop_failed", str(exc), retriable=True)


@bp.route("/ensure-profile", methods=["POST"])
def agent_runtime_ensure_profile():
    """确保 profile 存在、patch 对齐、缺失 bundle 自动安装。"""
    try:
        created = manager().ensure_profile()
        return ok({"created": created, "missing_bundles": manager().missing_bundles()})
    except Exception as exc:  # noqa: BLE001
        return err(502, "agent_runtime_profile_failed", str(exc), retriable=True)


@bp.route("/logs")
def agent_runtime_logs():
    """运行时日志尾部。?lines=80"""
    lines = int_arg(request.args.get("lines"), 80, 1, 2000)
    try:
        return ok({"lines": manager().tail_log(lines)})
    except Exception as exc:  # noqa: BLE001
        return err(502, "agent_runtime_logs_failed", str(exc), retriable=True)


# ── 模型配置（API Key 多 provider） ────────────────────────────────────────
#: ``/models/test`` 的 HTTP 超时（秒）。
MODEL_TEST_TIMEOUT = 8.0
#: 适配层实时端点（sync/balance/diagnostics）的单步超时（秒）。
PROVIDER_SYNC_TIMEOUT = 10.0
#: 读取 provider ``/models`` 响应的上限（防异常大响应占内存）。
MODEL_TEST_MAX_BYTES = 1_000_000
#: 测试结果里最多列出的模型 id 数量。
MODEL_TEST_MAX_MODELS = 500
#: 用量代理读取上游的超时（秒）与 scope 白名单。
MODEL_USAGE_TIMEOUT = 8.0
MODEL_USAGE_SCOPES = ("supervisor", "company")
MODEL_USAGE_DEFAULT_SCOPE = "supervisor"
_TRUTHY_TOKENS = frozenset({"1", "true", "yes", "on"})


def _model_config():
    """延迟导入模型配置模块（``create_app`` 时不为它加载整个运行时包）。"""
    from backend.agent_runtime import model_config

    return model_config


def _provider_adapters():
    """延迟导入厂商适配层（不发网络请求，只取常量/函数）。"""
    from backend.agent_runtime import provider_adapters

    return provider_adapters


def _models_channel_problem(*, local_required: bool = True):
    """模型端点闸门：桌面通道（全部）+ 本机回环（默认全部）。"""
    problem = _desktop_channel_problem(
        "模型配置含 API Key，只能从桌面客户端通道读写"
        f"（缺少 {HUMAN_CHANNEL_HEADER}: {HUMAN_CHANNEL}）"
    )
    if problem is not None:
        return problem
    if local_required and not _remote_is_local():
        return err(
            403,
            "company_local_only",
            "模型配置只允许本机回环地址（127.0.0.1/::1）读写",
        )
    return None


def _load_model_settings(mgr):
    return _model_config().load_settings(mgr.config.model_config_path)


def _effective_key(provider, mgr) -> str:
    """provider 的可用 key：配置 → 同名环境变量 → 凭证文件 refs → 内置路由凭据。"""
    from backend.agent_runtime.config import (
        DEFAULT_MODEL_KEY_NAME,
        CredentialError,
        read_model_key,
    )

    key = str(getattr(provider, "api_key", "") or "").strip()
    if key:
        return key
    name = str(getattr(provider, "api_key_env", "") or "").strip()
    if name:
        candidate = (os.environ.get(name) or "").strip()
        if candidate:
            return candidate
        # 凭据文件的 refs 段（如 DEEPSEEK_API_KEY / LOCAL_API_KEY / 自定义名）。
        key_file = getattr(getattr(mgr, "config", None), "model_key_file", None)
        if key_file is not None:
            try:
                from backend.agent_runtime.credential_cleanup import read_credential_refs

                refs = read_credential_refs(Path(key_file))
            except Exception:  # noqa: BLE001 - 读凭据失败按“没有 key”处理
                refs = {}
            candidate = str(refs.get(name) or "").strip()
            if candidate:
                return candidate
    if bool(getattr(provider, "builtin", False)) or name == DEFAULT_MODEL_KEY_NAME:
        try:
            return read_model_key(Path(mgr.config.model_key_file)).strip()
        except (CredentialError, OSError, AttributeError):
            return ""
    return ""


def _find_provider(settings, provider_id: str):
    """按 id 查已保存的 provider；找不到返回 ``None``。"""
    return next(
        (item for item in settings.providers if item.id == provider_id), None
    )


def _provider_vendor(provider) -> str:
    """provider 的解析后 vendor 值（字符串，供响应/审计）。"""
    adapters = _provider_adapters()
    return adapters.resolve_vendor(
        vendor=getattr(provider, "vendor", ""),
        api=getattr(provider, "api", ""),
    ).value


def _request_provider_id(payload: dict) -> str:
    """从 JSON body 里取 providerId（兼容 provider_id / id）。"""
    for name in ("providerId", "provider_id", "id"):
        raw = payload.get(name)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _audit_provider_action(
    mgr,
    action: str,
    *,
    provider_id: str | None = None,
    vendor: str | None = None,
    result: str,
    scope: str | None = None,
) -> None:
    """本地 JSONL 审计：只记 provider id / vendor / 结果码（不记 key、不记上游正文）。"""
    if mgr is None:
        return
    try:
        config_module = _model_config()
        payload: dict = {"result": result}
        if provider_id:
            payload["provider"] = provider_id
        if vendor:
            payload["vendor"] = vendor
        if scope:
            payload["scope"] = scope
        audit_file = Path(mgr.config.model_config_path).expanduser().parent / (
            config_module.AUDIT_FILENAME
        )
        config_module.append_audit(action, payload, path=audit_file)
    except Exception as exc:  # noqa: BLE001 - 审计失败不能影响读取
        logger.warning("模型配置审计写入失败（%s）", type(exc).__name__)


def _adapter_failure(exc, *, provider_id: str, vendor: str):
    """把适配层异常映射成信封：缺 key/不支持 → 400，其余上游问题 → 502。"""
    adapters = _provider_adapters()
    code = str(getattr(exc, "code", "") or "provider_error")
    details: dict = {"code": code, "provider": provider_id, "vendor": vendor}
    status = getattr(exc, "status", None)
    if status is not None:
        details["status"] = int(status)
    message = str(getattr(exc, "safe_message", "") or "模型服务调用失败")
    if code == adapters.MissingKeyError.code:
        return err(400, "provider_key_missing", message, details=details)
    if code == adapters.UnsupportedVendorError.code:
        return err(400, "provider_unsupported", message, details=details)
    retriable = code in (
        adapters.ProviderTimeoutError.code,
        adapters.ProviderRateLimitError.code,
        adapters.ProviderNetworkError.code,
    ) or (status is not None and int(status) >= 500)
    return err(502, "provider_upstream_error", message, retriable=retriable, details=details)


def _redact(text: str, key: str) -> str:
    """错误信息里万一混进 key 就替换掉（防御性，正常路径不会带）。"""
    return text.replace(key, "***") if key and key in text else text


def _models_url(base_url: str) -> str:
    """``{baseURL}/models``：baseURL 以 ``/v1`` 结尾时不重复拼接。"""
    return str(base_url).rstrip("/") + "/models"


def _auth_headers(provider, key: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "stock-classroom-agent-runtime",
    }
    if str(getattr(provider, "api", "")) == "anthropic-messages":
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _model_ids(payload) -> list[str]:
    """从 ``{"data": [...]}`` / ``{"models": {...}}`` / 裸列表里取模型 id。"""
    items: list = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for name in ("data", "models"):
            source = payload.get(name)
            if isinstance(source, list):
                items = source
                break
            if isinstance(source, dict):
                # 富信息写法：map 的键就是请求 id。
                items = list(source.keys())
                break
    ids: list[str] = []
    for item in items:
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, dict):
            raw = item.get("id")
            if not isinstance(raw, str):
                raw = item.get("name")
            candidate = raw if isinstance(raw, str) else ""
        else:
            candidate = ""
        candidate = candidate.strip()
        if candidate and candidate not in ids:
            ids.append(candidate)
        if len(ids) >= MODEL_TEST_MAX_MODELS:
            break
    return ids


def _probe_models(provider, key: str) -> dict:
    """对自定义 provider 发 ``GET {baseURL}/models``；结果与错误信息都不含 key。"""
    url = _models_url(provider.base_url)
    request_object = urllib.request.Request(
        url, headers=_auth_headers(provider, key), method="GET"
    )
    try:
        with urllib.request.urlopen(
            request_object, timeout=MODEL_TEST_TIMEOUT
        ) as response:
            status = int(getattr(response, "status", None) or 200)
            body = response.read(MODEL_TEST_MAX_BYTES)
    except urllib.error.HTTPError as exc:
        reason = _redact(str(exc.reason or ""), key)[:200]
        return {
            "ok": False,
            "status": int(exc.code),
            "error": f"HTTP {exc.code} {reason}".strip(),
            "models": [],
        }
    except urllib.error.URLError as exc:
        reason = _redact(str(exc.reason or ""), key)[:200]
        return {"ok": False, "error": f"无法连接：{reason}", "models": []}
    except (TimeoutError, OSError, ValueError) as exc:
        return {
            "ok": False,
            "error": f"请求失败：{type(exc).__name__}",
            "models": [],
        }
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": status,
            "error": "响应不是合法 JSON",
            "models": [],
        }
    return {"ok": True, "status": status, "models": _model_ids(payload)}


def _runtime_state(mgr) -> dict:
    """当前运行时状态（读状态文件，不做管理 API 探测）。"""
    try:
        return _status_dict(probe=False, mgr=mgr)
    except Exception as exc:  # noqa: BLE001 - 状态读不到不影响保存结果
        logger.warning("读取运行时状态失败（%s）", type(exc).__name__)
        return {
            "running": False,
            "ready": False,
            "pid": None,
            "port": int(getattr(mgr.config, "port", 0) or 0),
            "profile": str(getattr(mgr.config, "profile", "")),
            "started_at": None,
            "log": "",
            "detail": "状态不可用",
        }


def _restart_requested(payload: dict) -> bool:
    """``?restart=1`` 或 body ``restart: true``。"""
    raw = request.args.get("restart")
    if raw is not None:
        return str(raw).strip().lower() in _TRUTHY_TOKENS
    value = payload.get("restart")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_TOKENS
    return False


def _preserve_api_keys(payload: dict, current) -> dict:
    """``apiKey`` 缺省 / ``"***"`` 保持原 key；``""`` 清空；其它值覆盖。"""
    data = copy.deepcopy(payload)
    config_module = _model_config()
    existing = {
        provider.id: provider.api_key
        for provider in current.providers
        if provider.api_key
    }
    providers = data.get("providers")
    if not isinstance(providers, list):
        return data
    for item in providers:
        if not isinstance(item, dict):
            continue
        provider_id = config_module.migrate_provider_id(
            str(item.get("id") or "").strip()
        )
        present = "apiKey" in item or "api_key" in item
        raw = item.get("apiKey", item.get("api_key"))
        if not present or raw == "***":
            item.pop("apiKey", None)
            item.pop("api_key", None)
            if provider_id in existing:
                item["apiKey"] = existing[provider_id]
    return data


def _warn(warnings: list[str], message: str) -> None:
    if message and message not in warnings:
        warnings.append(message)


def _audit_models(mgr, action: str, settings, *, restart: bool) -> None:
    """写操作审计：本地 JSONL 必写；公司审计可用时附带写（都只记 id/布尔）。"""
    config_module = _model_config()
    payload = {
        "providers": [provider.id for provider in settings.providers],
        "withKey": [
            provider.id for provider in settings.providers if provider.api_key
        ],
        "builtin": [
            provider.id for provider in settings.providers if provider.builtin
        ],
        "default": {
            "provider": settings.default_provider,
            "model": settings.default_model,
        },
        "restart": bool(restart),
    }
    secrets = [provider.api_key for provider in settings.providers if provider.api_key]
    audit_file = Path(mgr.config.model_config_path).expanduser().parent / (
        config_module.AUDIT_FILENAME
    )
    config_module.append_audit(action, payload, path=audit_file, secrets=secrets)
    _company_audit(action, payload)


def _company_audit(action: str, payload: dict) -> None:
    """尽力写公司审计（公司库未初始化/不可用则跳过）；payload 只含 id/布尔。"""
    try:
        from backend.api.blueprints import company as company_module
        from backend.company.audit import AuditLog

        AuditLog(company_module._db()).append(
            actor="desktop",
            action=action,
            object_type="agent_model_settings",
            object_id="model_providers",
            payload=payload,
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不能影响保存
        logger.warning("模型配置公司审计写入失败（%s）", type(exc).__name__)


@bp.route("/models")
def agent_runtime_models():
    """模型 provider 列表 + 默认模型 + 有效凭据来源（**绝不返回 apiKey**）。"""
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    try:
        mgr = manager()
        settings = _load_model_settings(mgr)
        view = _model_config().public_settings(
            settings, key_file=mgr.config.model_key_file
        )
        return _no_store(ok(view))
    except Exception as exc:  # noqa: BLE001 - 不回显异常文本（可能含路径）
        return _no_store(
            err(
                502,
                "agent_runtime_models_failed",
                f"读取模型配置失败（{type(exc).__name__}）",
                retriable=True,
            )
        )


@bp.route("/models", methods=["PUT"])
def agent_runtime_models_save():
    """保存模型配置 → 写 profile patch（ensure_profile）→ 可选重启运行时。"""
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "请求体必须是 JSON 对象",
                details={"reason": "invalid_payload"},
            )
        )
    config_module = _model_config()
    try:
        mgr = manager()
        current = _load_model_settings(mgr)
        prepared = _preserve_api_keys(payload, current)
        settings = config_module.validate_settings(prepared)
    except config_module.ValidationError as exc:
        return _no_store(
            err(400, "company_invalid_argument", str(exc), details=exc.detail)
        )
    except Exception as exc:  # noqa: BLE001 - 运行时配置不可用
        return _no_store(
            err(
                502,
                "agent_runtime_models_failed",
                f"运行时配置不可用（{type(exc).__name__}）",
                retriable=True,
            )
        )

    try:
        config_module.save_settings(settings, mgr.config.model_config_path)
    except config_module.ModelConfigError as exc:
        return _no_store(
            err(503, "agent_runtime_models_save_failed", str(exc), retriable=True)
        )

    warnings: list[str] = []
    try:
        mgr.ensure_profile()
    except Exception as exc:  # noqa: BLE001 - 配置已保存，profile 写入失败要告知
        _warn(warnings, f"配置已保存，但 profile 写入失败（{type(exc).__name__}）")

    restart = _restart_requested(payload)
    before = _runtime_state(mgr)
    restarted = False
    if restart:
        try:
            if before.get("running"):
                mgr.restart()
            else:
                mgr.start()
            restarted = True
        except Exception as exc:  # noqa: BLE001 - 保存已完成，重启失败只提示
            _warn(
                warnings,
                "配置已保存，但运行时"
                f"{'重启' if before.get('running') else '启动'}失败"
                f"（{type(exc).__name__}）",
            )

    runtime = _runtime_state(mgr)
    if not restarted:
        if runtime.get("running"):
            _warn(warnings, "运行时仍在用旧配置，重启后生效")
        else:
            _warn(warnings, "运行时未启动，模型配置将在下次启动时生效")
    builtin = next(
        (provider for provider in settings.providers if provider.builtin), None
    )
    if builtin is not None and not _effective_key(builtin, mgr):
        _warn(warnings, "内置 DeepSeek API 路由未检测到 API Key")

    _audit_models(mgr, "model_settings_saved", settings, restart=restart)
    return _no_store(
        ok(
            {
                "saved": True,
                "needs_restart": not restarted,
                "runtime": runtime,
                "warnings": warnings,
            }
        )
    )


@bp.route("/models/test", methods=["POST"])
def agent_runtime_models_test():
    """探测 provider 的 ``/models``：body ``{provider:{...}, model?}`` 或 ``{id}``。

    - 内置 provider 不联网，只校验凭据是否可用（``kind='credential'``）；
    - 自定义 provider 用标准库 urllib 发 ``GET {baseURL}/models``，超时 8s；
    - 响应里的 ``error`` 已脱敏，绝不包含 apiKey。
    """
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "请求体必须是 JSON 对象",
                details={"reason": "invalid_payload"},
            )
        )
    config_module = _model_config()
    try:
        mgr = manager()
        current = _load_model_settings(mgr)
    except Exception as exc:  # noqa: BLE001
        return _no_store(
            err(
                502,
                "agent_runtime_models_failed",
                f"运行时配置不可用（{type(exc).__name__}）",
                retriable=True,
            )
        )

    raw_provider = payload.get("provider")
    if raw_provider is None:
        raw_id = payload.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return _no_store(
                err(
                    400,
                    "company_invalid_argument",
                    "需要 provider 对象或已保存的 provider id",
                    details={"reason": "invalid_provider"},
                )
            )
        lookup_id = config_module.migrate_provider_id(raw_id.strip())
        provider = next(
            (item for item in current.providers if item.id == lookup_id), None
        )
        if provider is None:
            return _no_store(
                err(
                    400,
                    "company_invalid_argument",
                    "provider id 未保存",
                    details={"reason": "unknown_provider", "provider": lookup_id},
                )
            )
    else:
        try:
            provider = config_module.validate_provider(raw_provider)
        except config_module.ValidationError as exc:
            return _no_store(
                err(400, "company_invalid_argument", str(exc), details=exc.detail)
            )
        if str(provider.api_key or "") == "***":
            stored = next(
                (
                    item.api_key
                    for item in current.providers
                    if item.id == provider.id
                ),
                "",
            )
            provider = replace(provider, api_key=stored)

    model = payload.get("model")
    if model is not None and not isinstance(model, str):
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "model 必须是字符串",
                details={"reason": "invalid_model"},
            )
        )
    model_name = (model or "").strip()

    if provider.builtin:
        key = _effective_key(provider, mgr)
        result: dict = {"ok": bool(key), "kind": "credential", "models": []}
        if not key:
            result["error"] = "缺少 API Key（配置、环境与凭证文件里都没有）"
        if model_name:
            result["model"] = model_name
        return _no_store(ok(result))

    key = _effective_key(provider, mgr)
    result = _probe_models(provider, key)
    if model_name:
        result["model"] = model_name
        result["modelFound"] = model_name in (result.get("models") or [])
    return _no_store(ok(result))


# ── provider 厂商适配（实时模型目录 / 余额 / 诊断 / 用量） ─────────────────
def _provider_request_payload():
    """解析 POST body 并要求 ``providerId``；返回 ``(payload, provider_id, problem)``。"""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, "", _no_store(
            err(
                400,
                "company_invalid_argument",
                "请求体必须是 JSON 对象",
                details={"reason": "invalid_payload"},
            )
        )
    provider_id = _request_provider_id(payload)
    if not provider_id:
        return payload, "", _no_store(
            err(
                400,
                "company_invalid_argument",
                "需要 providerId",
                details={"reason": "invalid_provider"},
            )
        )
    return payload, provider_id, None


def _load_provider_for_request(provider_id: str):
    """读取已保存的 provider：返回 ``(mgr, provider, problem)``。"""
    config_module = _model_config()
    lookup_id = config_module.migrate_provider_id(provider_id)
    try:
        mgr = manager()
        settings = _load_model_settings(mgr)
    except Exception as exc:  # noqa: BLE001 - 不回显异常文本
        return None, None, _no_store(
            err(
                502,
                "agent_runtime_models_failed",
                f"运行时配置不可用（{type(exc).__name__}）",
                retriable=True,
            )
        )
    provider = _find_provider(settings, lookup_id)
    if provider is None:
        return mgr, None, _no_store(
            err(
                400,
                "provider_not_found",
                "provider 不存在（请先在设置里保存）",
                details={"reason": "provider_not_found", "provider": lookup_id},
            )
        )
    return mgr, provider, None


@bp.route("/models/sync", methods=["POST"])
def agent_runtime_models_sync():
    """实时拉取 provider 的模型目录（按 vendor 适配并返回完整元数据）。"""
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    _, provider_id, problem = _provider_request_payload()
    if problem is not None:
        return problem
    mgr, provider, problem = _load_provider_for_request(provider_id)
    if problem is not None:
        return problem
    assert provider is not None and mgr is not None

    adapters = _provider_adapters()
    vendor = _provider_vendor(provider)
    capabilities = adapters.capabilities_for(vendor)
    if not capabilities["models"]:
        _audit_provider_action(
            mgr, "model_sync", provider_id=provider.id, vendor=vendor, result="unsupported"
        )
        return _no_store(
            err(
                400,
                "provider_unsupported",
                "该厂商不支持模型目录",
                details={
                    "reason": "vendor_models_unsupported",
                    "provider": provider.id,
                    "vendor": vendor,
                },
            )
        )
    key = _effective_key(provider, mgr)
    if not key:
        _audit_provider_action(
            mgr, "model_sync", provider_id=provider.id, vendor=vendor, result="key_missing"
        )
        return _no_store(
            err(
                400,
                "provider_key_missing",
                "该 provider 没有可用的 API Key",
                details={
                    "reason": "provider_key_missing",
                    "provider": provider.id,
                    "vendor": vendor,
                },
            )
        )

    try:
        catalog = adapters.fetch_models(
            provider, key, timeout=PROVIDER_SYNC_TIMEOUT
        )
    except adapters.ProviderAdapterError as exc:
        _audit_provider_action(
            mgr, "model_sync", provider_id=provider.id, vendor=vendor, result=exc.code
        )
        return _no_store(_adapter_failure(exc, provider_id=provider.id, vendor=vendor))

    _audit_provider_action(
        mgr, "model_sync", provider_id=provider.id, vendor=vendor, result="ok"
    )
    return _no_store(
        ok(
            {
                "provider_id": provider.id,
                "vendor": vendor,
                "models": [model.as_dict() for model in catalog.models],
                "fetched_at": catalog.fetched_at,
                "latency_ms": catalog.latency_ms,
                "capabilities": capabilities,
            }
        )
    )


@bp.route("/models/balance")
def agent_runtime_models_balance():
    """实时余额（仅 DeepSeek；其余厂商 400 ``balance_unsupported``）。"""
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    provider_id = (
        request.args.get("providerId")
        or request.args.get("provider_id")
        or ""
    ).strip()
    if not provider_id:
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "需要 providerId",
                details={"reason": "invalid_provider"},
            )
        )
    mgr, provider, problem = _load_provider_for_request(provider_id)
    if problem is not None:
        return problem
    assert provider is not None and mgr is not None

    adapters = _provider_adapters()
    vendor = _provider_vendor(provider)
    if not adapters.capabilities_for(vendor)["balance"]:
        _audit_provider_action(
            mgr,
            "model_balance",
            provider_id=provider.id,
            vendor=vendor,
            result="unsupported",
        )
        return _no_store(
            err(
                400,
                "balance_unsupported",
                "该厂商不支持余额查询",
                details={
                    "reason": adapters.unsupported_balance_reason(vendor),
                    "provider": provider.id,
                    "vendor": vendor,
                },
            )
        )
    key = _effective_key(provider, mgr)
    if not key:
        _audit_provider_action(
            mgr,
            "model_balance",
            provider_id=provider.id,
            vendor=vendor,
            result="key_missing",
        )
        return _no_store(
            err(
                400,
                "provider_key_missing",
                "该 provider 没有可用的 API Key",
                details={
                    "reason": "provider_key_missing",
                    "provider": provider.id,
                    "vendor": vendor,
                },
            )
        )

    try:
        balance = adapters.fetch_balance(
            provider, key, timeout=PROVIDER_SYNC_TIMEOUT
        )
    except adapters.ProviderAdapterError as exc:
        _audit_provider_action(
            mgr, "model_balance", provider_id=provider.id, vendor=vendor, result=exc.code
        )
        return _no_store(_adapter_failure(exc, provider_id=provider.id, vendor=vendor))
    if balance is None:
        return _no_store(
            err(
                400,
                "balance_unsupported",
                "该厂商不支持余额查询",
                details={
                    "reason": adapters.unsupported_balance_reason(vendor),
                    "provider": provider.id,
                    "vendor": vendor,
                },
            )
        )

    _audit_provider_action(
        mgr, "model_balance", provider_id=provider.id, vendor=vendor, result="ok"
    )
    payload = balance.as_dict()
    payload.update(
        {
            "provider_id": provider.id,
            "capabilities": adapters.capabilities_for(vendor),
        }
    )
    return _no_store(ok(payload))


@bp.route("/models/diagnostics", methods=["POST"])
def agent_runtime_models_diagnostics():
    """provider 诊断：models + balance 的状态/耗时/安全错误码（无 key 也能跑）。"""
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    _, provider_id, problem = _provider_request_payload()
    if problem is not None:
        return problem
    mgr, provider, problem = _load_provider_for_request(provider_id)
    if problem is not None:
        return problem
    assert provider is not None and mgr is not None

    adapters = _provider_adapters()
    vendor = _provider_vendor(provider)
    key = _effective_key(provider, mgr)
    try:
        diagnostics = adapters.diagnose(provider, key, timeout=PROVIDER_SYNC_TIMEOUT)
    except adapters.ProviderAdapterError as exc:  # pragma: no cover - diagnose 内部已兜住
        result = exc.code
        _audit_provider_action(
            mgr, "model_diagnostics", provider_id=provider.id, vendor=vendor, result=result
        )
        return _no_store(_adapter_failure(exc, provider_id=provider.id, vendor=vendor))

    failed = next(
        (step.code for step in diagnostics.steps if step.status == "error"), ""
    )
    _audit_provider_action(
        mgr,
        "model_diagnostics",
        provider_id=provider.id,
        vendor=vendor,
        result="ok" if diagnostics.ok else (failed or "error"),
    )
    payload = diagnostics.as_dict()
    payload["has_key"] = bool(key)
    return _no_store(ok(payload))


@bp.route("/models/usage")
def agent_runtime_models_usage():
    """代理运行时 supervisor 的用量汇总（只白名单透传）。

    上游（fork）契约：``GET /orchestrator/api/supervisor/usage?scope=...``。
    运行时不在时返回 503 ``agent_runtime_unavailable``；上游错误/未实现返回 502
    ``agent_runtime_upstream_error``（不回显上游正文）。
    """
    problem = _models_channel_problem(local_required=True)
    if problem is not None:
        return _no_store(problem)
    raw_scope = request.args.get("scope")
    scope = (
        str(raw_scope).strip().lower()
        if raw_scope is not None and str(raw_scope).strip()
        else MODEL_USAGE_DEFAULT_SCOPE
    )
    if scope not in MODEL_USAGE_SCOPES:
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "scope 必须是 supervisor 或 company",
                details={"reason": "invalid_scope", "allowed": list(MODEL_USAGE_SCOPES)},
            )
        )
    mgr = None
    try:
        mgr = manager()
        _status, upstream = _supervisor_request(
            "GET", f"/usage?scope={scope}", timeout=MODEL_USAGE_TIMEOUT
        )
    except SupervisorUnavailable as exc:
        _audit_provider_action(
            mgr, "model_usage", result="unavailable", scope=scope
        )
        logger.warning("用量代理不可达（%s）", type(exc).__name__)
        return _no_store(
            err(
                503,
                "agent_runtime_unavailable",
                "运行时不可达，无法读取用量",
                retriable=True,
                details={"hint": "先启动运行时"},
            )
        )
    except SupervisorUpstreamError as exc:
        _audit_provider_action(
            mgr, "model_usage", result="upstream_error", scope=scope
        )
        logger.warning("用量代理上游错误（HTTP %s）", getattr(exc, "upstream_status", None))
        details = (
            {"upstream_status": exc.upstream_status}
            if getattr(exc, "upstream_status", None) is not None
            else None
        )
        return _no_store(
            err(
                502,
                "agent_runtime_upstream_error",
                "运行时用量接口返回错误",
                retriable=True,
                details=details,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 端口/状态读取失败按运行时不可用处理
        logger.warning("用量代理失败（%s）", type(exc).__name__)
        return _no_store(
            err(
                503,
                "agent_runtime_unavailable",
                "运行时不可达，无法读取用量",
                retriable=True,
            )
        )

    data = _provider_adapters().sanitize_usage(upstream, scope=scope)
    _audit_provider_action(mgr, "model_usage", result="ok", scope=scope)
    return _no_store(ok(data))


# ── 主管对话代理（supervisor） ─────────────────────────────────────────────
#: 上游管理 API 前缀（fork 的 dsh 管理面，只监听 127.0.0.1）。
SUPERVISOR_UPSTREAM_PREFIX = "/orchestrator/api/supervisor"
#: 上游同源校验要求的请求头：只在服务端添加，绝不透传浏览器传入的同名头。
SUPERVISOR_REQUEST_HEADER = "x-orchestrator-request"
SUPERVISOR_REQUEST_VALUE = "1"
#: 列表/状态读取 8s；追加消息 15s（主管回合启动可能稍慢）。
SUPERVISOR_GET_TIMEOUT = 8.0
SUPERVISOR_POST_TIMEOUT = 15.0
#: 读取上游响应的上限（防异常大响应占内存）。
SUPERVISOR_MAX_RESPONSE_BYTES = 4_000_000
#: 用户消息正文上限（strip 后按字符计）。
SUPERVISOR_TEXT_MAX = 4000
#: 列表分页参数（默认与前端首屏 100 对齐；messages/timeline 共用）。
SUPERVISOR_LIMIT_DEFAULT = 100
SUPERVISOR_LIMIT_MIN = 1
SUPERVISOR_LIMIT_MAX = 200
#: 追加消息的模式：``steer``（立即介入）或 ``queue``（排队）。
SUPERVISOR_MODES = ("steer", "queue")
SUPERVISOR_MODE_DEFAULT = "steer"
#: 分页响应透传给浏览器的字段（白名单，避免上游内部字段外泄）。
#: ``has_more`` 是后加分页字段；``items`` 本身原样透传（不裁剪单条消息字段）。
SUPERVISOR_PAGE_KEYS = ("items", "next_after", "has_more", "status", "session_id")
#: 旧名（messages 历史命名）：messages 与 timeline 共用同一份白名单。
SUPERVISOR_MESSAGES_KEYS = SUPERVISOR_PAGE_KEYS
#: 上游这些状态码表示「中断接口未实现」，转成 501 而不是 502。
SUPERVISOR_UNSUPPORTED_STATUSES = frozenset({404, 405, 501})
#: 事件流连接上游的超时（与 GET 一致）；连上后清掉读超时，空闲由上游心跳保活。
SUPERVISOR_STREAM_CONNECT_TIMEOUT = 8.0
#: 单次 read 上限：只做分块搬运，不整体缓存，也不改变上游事件边界。
SUPERVISOR_STREAM_CHUNK_BYTES = 8192
#: 事件流的响应头（SSE：禁缓存、禁反代缓冲、保持长连接）。
SUPERVISOR_STREAM_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

# ── 主管附件代理（上传 / 读取） ────────────────────────────────────────────
#: 上传附件正文上限（25 MiB；base64 已膨胀，按请求 ``Content-Length`` 判，不先读全量）。
SUPERVISOR_ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024
#: 上游 400 时最多读取的错误正文（只取机器可读 code，绝不回显/记录）。
SUPERVISOR_ATTACHMENT_ERROR_BYTES = 8 * 1024
#: 附件类型（上游契约）与读取时缺省 kind。
SUPERVISOR_ATTACHMENT_KINDS = ("image", "file")
SUPERVISOR_ATTACHMENT_DEFAULT_KIND = "file"
#: 图片允许的 MIME（file 不限制 mediaType，由上游判定）。
SUPERVISOR_IMAGE_MEDIA_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)
#: 文件名长度上限（只校验长度，**不记录内容**）。
SUPERVISOR_ATTACHMENT_NAME_MAX = 255
#: attachmentId 形状：上游生成的不透明 id，只允许 URL 路径安全字符。
SUPERVISOR_ATTACHMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
#: 单条消息最多引用的附件数。
SUPERVISOR_ATTACHMENT_REFS_MAX = 20
#: 上游错误码白名单形状（作为 ``details.reason`` 回给前端，防注入任意文本）。
SUPERVISOR_ATTACHMENT_REASON_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
#: 附件字节搬运块大小（只搬运，不整体缓冲；与 SSE 的 read1 写法一致）。
SUPERVISOR_ATTACHMENT_CHUNK_BYTES = 65536
#: 上游附件读取的连接超时；连上后清掉读超时（大附件可能传很久）。
SUPERVISOR_ATTACHMENT_CONNECT_TIMEOUT = 8.0
#: 上游没给合法 Content-Type 时的兜底（二进制，浏览器按附件下载）。
SUPERVISOR_ATTACHMENT_DEFAULT_CONTENT_TYPE = "application/octet-stream"
#: 透传的上游响应头长度上限（单行、无控制字符才转发）。
SUPERVISOR_ATTACHMENT_HEADER_MAX = 1024


class SupervisorUnavailable(RuntimeError):
    """运行时管理 API 连不上（未启动 / 端口不通 / 超时）。"""


class SupervisorUpstreamError(RuntimeError):
    """管理 API 返回了非预期结果（HTTP 错误 / 非 JSON / 非对象）。

    ``upstream_status`` 只为 502 信封提供状态码，**不携带上游正文**。
    """

    def __init__(self, message: str, *, upstream_status: int | None = None) -> None:
        super().__init__(message)
        self.upstream_status = upstream_status


class SupervisorAttachmentRejected(SupervisorUpstreamError):
    """上游以 400 拒绝了附件（``reason`` 是上游的机器可读 AttachmentError code）。"""

    def __init__(self, reason: str, *, upstream_status: int = 400) -> None:
        super().__init__("管理 API 拒绝了附件", upstream_status=upstream_status)
        self.reason = reason


def _no_store(response):
    """成功/失败响应都加 ``Cache-Control: no-store``（对话内容不进缓存）。"""
    if isinstance(response, tuple):
        body, status = response[0], response[1]
        body.headers["Cache-Control"] = "no-store"
        return body, status
    response.headers["Cache-Control"] = "no-store"
    return response


def _supervisor_base_url() -> str:
    """``http://127.0.0.1:<port>/orchestrator/api/supervisor``。

    端口优先取运行时状态文件里的实际端口（3082 被占用时 start 会顺延），
    拿不到再回退到配置端口；host 保持配置值（默认 127.0.0.1）。
    """
    mgr = manager()
    config = getattr(mgr, "config", None)
    host = str(getattr(config, "host", "") or "").strip() or "127.0.0.1"
    port = 0
    try:
        snapshot = mgr.status(probe=False)  # 只读状态文件/存活检测，不发网络请求
        port = int(getattr(snapshot, "port", 0) or 0)
    except Exception:  # noqa: BLE001 - 状态不可读时回退配置端口
        port = 0
    if port <= 0:
        try:
            port = int(getattr(config, "port", 0) or 0)
        except (TypeError, ValueError):
            port = 0
    return f"http://{host}:{port}{SUPERVISOR_UPSTREAM_PREFIX}"


def _supervisor_request(
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    timeout: float | None = None,
) -> tuple[int, dict]:
    """调用运行时管理 API，返回 ``(http_status, payload_dict)``。

    - ``path`` 是相对 supervisor 前缀的固定路径（本模块内部构造，不来自用户）；
    - ``x-orchestrator-request: 1`` 只在这里添加；
    - 不读取、不记录请求正文；上游错误只保留 HTTP 状态码，**不读错误正文**，
      避免把可能含敏感信息的响应转述给浏览器或日志；
    - 连接失败/超时 → :class:`SupervisorUnavailable`；
      HTTP 4xx/5xx、非 JSON、非对象 → :class:`SupervisorUpstreamError`。

    :raises SupervisorUnavailable: 运行时未启动 / 端口不通 / 超时
    :raises SupervisorUpstreamError: 上游返回错误状态或非法响应
    """
    normalized = method.strip().upper()
    suffix = path if path.startswith("/") else f"/{path}"
    limit = (
        timeout
        if timeout is not None
        else (SUPERVISOR_GET_TIMEOUT if normalized == "GET" else SUPERVISOR_POST_TIMEOUT)
    )
    data = None
    headers = {
        "Accept": "application/json",
        "User-Agent": "stock-classroom-agent-runtime",
        SUPERVISOR_REQUEST_HEADER: SUPERVISOR_REQUEST_VALUE,
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request_object = urllib.request.Request(
        _supervisor_base_url() + suffix, data=data, headers=headers, method=normalized
    )
    try:
        with urllib.request.urlopen(request_object, timeout=limit) as response:
            status = int(getattr(response, "status", None) or 200)
            body = response.read(SUPERVISOR_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # 故意不调用 exc.read()：错误正文可能含用户对话/内部信息。
        raise SupervisorUpstreamError(
            "管理 API 返回错误状态",
            upstream_status=int(getattr(exc, "code", 0) or 0) or None,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SupervisorUnavailable(
            f"管理 API 不可达（{type(exc).__name__}）"
        ) from None

    if not body and status == 204:
        # 动作类端点（如 interrupt）可能无正文；204 是合法的“已执行”。
        return status, {}
    if len(body) > SUPERVISOR_MAX_RESPONSE_BYTES:
        raise SupervisorUpstreamError("管理 API 响应过大", upstream_status=status)
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        raise SupervisorUpstreamError(
            "管理 API 响应不是合法 JSON", upstream_status=status
        ) from None
    if not isinstance(parsed, dict):
        raise SupervisorUpstreamError(
            "管理 API 响应不是 JSON 对象", upstream_status=status
        )
    return status, parsed


def _supervisor_runtime_snapshot() -> dict:
    """本机进程快照（读状态文件，不探测管理 API）；失败时给安全默认值。"""
    try:
        status = manager().status(probe=False)
        return {
            "running": bool(getattr(status, "running", False)),
            "ready": bool(getattr(status, "ready", False)),
        }
    except Exception as exc:  # noqa: BLE001 - 快照失败不影响上游数据
        logger.debug("读取运行时快照失败（%s）", type(exc).__name__)
        return {"running": False, "ready": False}


def _supervisor_channel_problem():
    """桌面通道 + 本机回环双闸门；不满足时返回带 no-store 的错误响应。"""
    problem = _desktop_channel_problem(
        "主管对话只能从桌面客户端通道访问"
        f"（缺少 {HUMAN_CHANNEL_HEADER}: {HUMAN_CHANNEL}）"
    )
    if problem is not None:
        return _no_store(problem)
    if not _remote_is_local():
        return _no_store(
            err(
                403,
                "company_local_only",
                "主管对话只允许本机回环地址（127.0.0.1/::1）访问",
            )
        )
    return None


def _supervisor_failure_response(exc: Exception):
    """把上游异常转成信封：不可达 503，其余 502（均带 no-store）。"""
    if isinstance(exc, SupervisorUnavailable):
        logger.warning("主管代理不可达（%s）", type(exc).__name__)
        return _no_store(
            err(
                503,
                "agent_runtime_unavailable",
                "主管运行时不可达，请先启动运行时后重试",
                retriable=True,
                details={"hint": "先启动运行时"},
            )
        )
    upstream_status = getattr(exc, "upstream_status", None)
    logger.warning("主管代理上游错误（HTTP %s）", upstream_status)
    details = (
        {"upstream_status": upstream_status}
        if upstream_status is not None
        else None
    )
    return _no_store(
        err(
            502,
            "supervisor_upstream_error",
            "主管运行时返回错误，请稍后重试",
            retriable=upstream_status is None or upstream_status >= 500,
            details=details,
        )
    )


def _supervisor_query_int(
    name: str, default: int | None, *, minimum: int, maximum: int | None = None
):
    """严格解析 query 整数（缺省/空串用默认值；非法 → 400）。

    ``default=None`` 表示「缺省就保持 None」（分页游标 after/before：不给就不传上游，
    与 ``0``（从第一条开始）是两种语义）。
    """
    raw = request.args.get(name)
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return default, None
    try:
        value = int(text)
    except (TypeError, ValueError):
        value = None
    if value is None or value < minimum or (maximum is not None and value > maximum):
        details: dict = {"reason": f"invalid_{name}", "min": minimum}
        if maximum is not None:
            details["max"] = maximum
        message = f"{name} 必须是大于等于 {minimum} 的整数"
        if maximum is not None:
            message = f"{name} 必须是 {minimum}..{maximum} 的整数"
        return None, _no_store(err(400, "company_invalid_argument", message, details=details))
    return value, None


def _supervisor_page_problem():
    """解析 ``after``/``before``/``limit``，返回 ``(after, before, limit, problem)``。

    - 缺省/空串 → ``None``（两个游标都不给 = 最新 ``limit`` 条）；
    - ``after`` 与 ``before`` 互斥 → 400 ``company_invalid_argument``
      （``details.reason = invalid_page``），由代理直接拒绝，不打上游；
    - 校验顺序固定 after → before → 互斥 → limit，同一请求总是同一个错误。
    """
    after, after_problem = _supervisor_query_int("after", None, minimum=0)
    if after_problem is not None:
        return None, None, None, after_problem
    before, before_problem = _supervisor_query_int("before", None, minimum=0)
    if before_problem is not None:
        return None, None, None, before_problem
    if after is not None and before is not None:
        return None, None, None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "after 与 before 不能同时使用",
                details={"reason": "invalid_page"},
            )
        )
    limit, limit_problem = _supervisor_query_int(
        "limit",
        SUPERVISOR_LIMIT_DEFAULT,
        minimum=SUPERVISOR_LIMIT_MIN,
        maximum=SUPERVISOR_LIMIT_MAX,
    )
    if limit_problem is not None:
        return None, None, None, limit_problem
    return after, before, limit, None


def _supervisor_page_query(after: int | None, before: int | None, limit: int) -> str:
    """拼上游查询串：只含已校验的整数，顺序固定 after → before → limit。"""
    parts: list[str] = []
    if after is not None:
        parts.append(f"after={after}")
    if before is not None:
        parts.append(f"before={before}")
    parts.append(f"limit={limit}")
    return "&".join(parts)


def _supervisor_page_payload(data: dict, after: int | None) -> dict:
    """白名单透传分页响应，缺字段补安全默认值（``has_more`` 缺省 false）。"""
    payload = {key: data[key] for key in SUPERVISOR_PAGE_KEYS if key in data}
    payload.setdefault("items", [])
    payload.setdefault("next_after", after if after is not None else 0)
    payload.setdefault("has_more", False)
    payload.setdefault("status", "unknown")
    payload.setdefault("session_id", data.get("session_id"))
    return payload


def _supervisor_text_problem(raw):
    """校验用户消息正文（strip 后 1..4000 字符）。"""
    if not isinstance(raw, str):
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "text 必须是字符串",
                details={"reason": "invalid_text"},
            )
        )
    text = raw.strip()
    if not text:
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "对话内容不能为空",
                details={"reason": "empty_text"},
            )
        )
    if len(text) > SUPERVISOR_TEXT_MAX:
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                f"对话内容不能超过 {SUPERVISOR_TEXT_MAX} 字符",
                details={
                    "reason": "text_too_long",
                    "max_length": SUPERVISOR_TEXT_MAX,
                    "length": len(text),
                },
            )
        )
    return text, None


def _supervisor_mode_problem(raw):
    """校验 mode ∈ {steer, queue}；缺省 ``steer``，大小写/空白宽容。"""
    if raw is None:
        return SUPERVISOR_MODE_DEFAULT, None
    if not isinstance(raw, str):
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "mode 必须是 steer 或 queue",
                details={"reason": "invalid_mode", "allowed": list(SUPERVISOR_MODES)},
            )
        )
    mode = raw.strip().lower()
    if mode not in SUPERVISOR_MODES:
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "mode 必须是 steer 或 queue",
                details={"reason": "invalid_mode", "allowed": list(SUPERVISOR_MODES)},
            )
        )
    return mode, None


# ── 主管事件流（SSE：逐块透传，不缓冲） ────────────────────────────────────


def _open_supervisor_stream(after: int):
    """连接上游主管事件流，返回**尚未读取**的 urlopen 响应（调用方负责关闭）。

    - ``path`` 只由固定前缀 + 已校验的 ``after`` 整数拼成，不接收用户路径；
    - ``x-orchestrator-request: 1`` 只在这里添加；浏览器的 ``X-Company-Channel``、
      ``Cookie``、``Authorization`` 等一律不转发；
    - 上游 4xx/5xx 不读错误正文（可能含对话/内部信息），只把状态码带出去。

    :raises SupervisorUnavailable: 运行时未启动 / 端口不通 / 连接超时
    :raises SupervisorUpstreamError: 上游返回 4xx/5xx
    """
    request_object = urllib.request.Request(
        f"{_supervisor_base_url()}/stream?after={after}",
        headers={
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "User-Agent": "stock-classroom-agent-runtime",
            SUPERVISOR_REQUEST_HEADER: SUPERVISOR_REQUEST_VALUE,
        },
        method="GET",
    )
    try:
        response = urllib.request.urlopen(
            request_object, timeout=SUPERVISOR_STREAM_CONNECT_TIMEOUT
        )
    except urllib.error.HTTPError as exc:
        # 不读错误正文，但关掉连接，避免错误路径泄漏 fd。
        _close_supervisor_stream(exc)
        raise SupervisorUpstreamError(
            "管理 API 事件流返回错误状态",
            upstream_status=int(getattr(exc, "code", 0) or 0) or None,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SupervisorUnavailable(
            f"管理 API 事件流不可达（{type(exc).__name__}）"
        ) from None
    _relax_stream_read_timeout(response)
    return response


def _relax_stream_read_timeout(response) -> None:
    """连上上游后取消 socket 读超时（SSE 读空闲不算失败，靠上游心跳保活）。

    ``urlopen(timeout=...)`` 的超时同时作用于连接与后续 ``read()``；这里只在标准库
    ``http.client`` 的响应结构上尽力清掉它。拿不到底层 socket（测试替身/其它实现）
    时静默跳过，不影响转发。
    """
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        return
    try:
        sock.settimeout(None)
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def _close_supervisor_stream(stream) -> None:
    """关闭上游事件流（幂等：重复关闭/已断开都安全，不向 WSGI 服务器抛异常）。"""
    close = getattr(stream, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: BLE001 - 释放连接失败不能改变已发出的响应
        logger.debug("关闭主管事件流上游失败", exc_info=True)


def _client_disconnected(environ) -> bool:
    """尽力探测浏览器是否已断开（只对 Werkzeug 开发服务器有效）。

    WSGI 没有标准的断开通知：Werkzeug 会把客户端 socket 放进
    ``environ["werkzeug.socket"]``，零超时 ``select`` + ``MSG_PEEK`` 可以区分
    「FIN/RST」与「意外数据」。拿不到 socket（gunicorn/waitress/测试客户端）时
    返回 False；此时仍由「写响应失败 → WSGI 服务器关闭迭代器 → GeneratorExit」兜底。
    """
    sock = environ.get("werkzeug.socket") if environ else None
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (ConnectionResetError, ConnectionAbortedError):
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _sse_error_event(code: str) -> bytes:
    """流已开始后无法再改 HTTP 状态码：用一条 SSE 事件告知前端（不含对话内容）。"""
    payload = json.dumps(
        {"type": "error", "code": code}, ensure_ascii=False, separators=(",", ":")
    )
    return f"data: {payload}\n\n".encode("utf-8")


def _read_stream_chunk(upstream, size: int) -> bytes:
    """读一块上游字节：优先 ``read1``，没有时退回 ``read``。

    ``HTTPResponse.read(n)`` 底层是 ``BufferedReader``，会「凑满 n 字节或读到
    EOF」才返回——对 SSE 就是最多 n 字节的隐藏缓冲（实测上游写完事件后仍要等到
    下一个事件/EOF 才吐给浏览器）。``read1(n)`` 只做一次底层读，有数据就返回。

    只认**类型上真实存在**的 ``read1``（``getattr(type(upstream), ...)``），避免把
    ``Mock`` 自动生成的任意属性当成可调用方法，也兼容只实现 ``read`` 的替身。
    """
    if callable(getattr(type(upstream), "read1", None)):
        return upstream.read1(size)
    return upstream.read(size)


def _supervisor_stream_chunks(upstream, environ=None):
    """逐块 yield 上游 SSE 字节；结束 / 断开 / 出错时一定关闭上游连接。

    - 不整体 ``read()``、不解析也不重组事件：``data: ...\\n\\n`` 与 ``: ping\\n\\n``
      原样到达浏览器的 EventSource；
    - 上游中途断流 → 补一条 ``{"type":"error","code":"agent_runtime_unavailable"}``
      再结束（此时响应头已发出，改不了状态码）；
    - 客户端断开 → GeneratorExit 走 ``finally``，关闭上游并释放连接。
    """
    try:
        while not _client_disconnected(environ):
            try:
                chunk = _read_stream_chunk(upstream, SUPERVISOR_STREAM_CHUNK_BYTES)
            except (OSError, http.client.HTTPException) as exc:
                logger.warning("主管事件流上游读取中断（%s）", type(exc).__name__)
                yield _sse_error_event("agent_runtime_unavailable")
                return
            if not chunk:
                return
            yield chunk
    finally:
        _close_supervisor_stream(upstream)


# ── 主管附件：校验 / 转发（上传 JSON、读取字节流） ────────────────────────


def _supervisor_attachment_url(suffix: str = "") -> str:
    """``http://127.0.0.1:<port>/orchestrator/api/supervisor/attachments<后缀>``。"""
    return f"{_supervisor_base_url()}/attachments{suffix}"


def _supervisor_attachment_field_error(reason: str, message: str, **details):
    """400 ``company_invalid_argument``；``details.reason`` 用固定机器码（可断言）。"""
    payload: dict = {"reason": reason}
    payload.update(details)
    return _no_store(
        err(400, "company_invalid_argument", message, details=payload)
    )


def _supervisor_payload_too_large(content_length: int):
    """413 ``company_payload_too_large``：只回字节数，不回显任何正文。

    ``content_length`` 是请求头里的声明值；分块传输（无 Content-Length）时
    这里是实际读到的字节数（上限 + 1，足以判定超限）。
    """
    logger.warning(
        "主管附件上传正文超限：content_length=%d limit=%d",
        content_length,
        SUPERVISOR_ATTACHMENT_MAX_BYTES,
    )
    return _no_store(
        err(
            413,
            "company_payload_too_large",
            f"附件正文不能超过 {SUPERVISOR_ATTACHMENT_MAX_BYTES} 字节",
            details={
                "max_bytes": SUPERVISOR_ATTACHMENT_MAX_BYTES,
                "content_length": content_length,
            },
        )
    )


def _read_capped_body(limit: int) -> bytes:
    """从请求流最多读 ``limit + 1`` 字节（分块传输时也不会无界缓冲）。"""
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = request.stream.read(min(64 * 1024, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _supervisor_attachment_body():
    """读取附件上传的 JSON 对象；正文超限 → 413（先看 Content-Length，不读全量）。

    返回 ``(body, problem)``：``body`` 是 dict，``problem`` 是 Flask 响应。
    ``Content-Length`` 缺失（分块传输）时按 ``limit + 1`` 字节读到能判定超限为止。
    """
    limit = SUPERVISOR_ATTACHMENT_MAX_BYTES
    length = request.content_length
    if length is not None and length > limit:
        return None, _supervisor_payload_too_large(length)
    if length is None:
        raw = _read_capped_body(limit)
        if len(raw) > limit:
            return None, _supervisor_payload_too_large(len(raw))
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = None
    else:
        body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None, _no_store(
            err(
                400,
                "company_invalid_argument",
                "请求体必须是 JSON 对象",
                details={"reason": "invalid_payload"},
            )
        )
    return body, None


def _supervisor_attachment_kind_problem(raw):
    """``kind`` ∈ {image,file}（字符串、大小写/空白宽容）。"""
    if not isinstance(raw, str):
        return None, _supervisor_attachment_field_error(
            "invalid_kind",
            "kind 必须是 image 或 file",
            allowed=list(SUPERVISOR_ATTACHMENT_KINDS),
        )
    kind = raw.strip().lower()
    if kind not in SUPERVISOR_ATTACHMENT_KINDS:
        return None, _supervisor_attachment_field_error(
            "invalid_kind",
            "kind 必须是 image 或 file",
            allowed=list(SUPERVISOR_ATTACHMENT_KINDS),
        )
    return kind, None


def _supervisor_attachment_data_problem(raw):
    """``data``：非空 base64 字符串（只校验形状，不在这里解码）。"""
    if not isinstance(raw, str):
        return None, _supervisor_attachment_field_error(
            "invalid_data", "data 必须是 base64 字符串"
        )
    data = raw.strip()
    if not data:
        return None, _supervisor_attachment_field_error(
            "invalid_data", "data 不能为空"
        )
    return data, None


def _supervisor_attachment_media_problem(raw, *, kind: str):
    """图片 mediaType 必须在白名单内；file 可选（给了就必须是非空字符串）。"""
    if raw is None:
        if kind == "image":
            return None, _supervisor_attachment_field_error(
                "invalid_media_type",
                "图片必须带 mediaType",
                allowed=sorted(SUPERVISOR_IMAGE_MEDIA_TYPES),
            )
        return "", None
    if not isinstance(raw, str):
        return None, _supervisor_attachment_field_error(
            "invalid_media_type",
            "mediaType 必须是字符串",
            allowed=sorted(SUPERVISOR_IMAGE_MEDIA_TYPES),
        )
    media_type = raw.strip().lower()
    if not media_type:
        if kind == "image":
            return None, _supervisor_attachment_field_error(
                "invalid_media_type",
                "图片必须带 mediaType",
                allowed=sorted(SUPERVISOR_IMAGE_MEDIA_TYPES),
            )
        return "", None
    if kind == "image" and media_type not in SUPERVISOR_IMAGE_MEDIA_TYPES:
        return None, _supervisor_attachment_field_error(
            "invalid_media_type",
            "图片 mediaType 只支持 png/jpeg/webp/gif",
            allowed=sorted(SUPERVISOR_IMAGE_MEDIA_TYPES),
        )
    return media_type, None


def _supervisor_attachment_name_problem(raw):
    """file 的可选文件名：≤255 字符；空白视作未提供（转发时不带 name）。"""
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return None, _supervisor_attachment_field_error(
            "invalid_name",
            "name 必须是字符串",
            max_length=SUPERVISOR_ATTACHMENT_NAME_MAX,
        )
    name = raw.strip()
    if not name:
        return "", None
    if len(name) > SUPERVISOR_ATTACHMENT_NAME_MAX:
        return None, _supervisor_attachment_field_error(
            "invalid_name",
            f"name 不能超过 {SUPERVISOR_ATTACHMENT_NAME_MAX} 字符",
            max_length=SUPERVISOR_ATTACHMENT_NAME_MAX,
            length=len(name),
        )
    return name, None


def _supervisor_attachment_id_is_valid(value) -> bool:
    """attachmentId 形状：``[A-Za-z0-9._:-]{1,128}``，且不能全由点组成。

    “全点”（``.`` / ``..``）虽然匹配字符集，但会被 HTTP 服务器/代理做路径归一化，
    不是上游会生成的有效 id，直接拒绝（纵深防御，不用等上游 404）。
    """
    if not isinstance(value, str):
        return False
    return bool(SUPERVISOR_ATTACHMENT_ID_PATTERN.match(value)) and bool(
        set(value) - {"."}
    )


def _supervisor_attachment_id_problem(raw):
    """读取路径里的 attachmentId 校验（返回 400 或原值）。"""
    if not isinstance(raw, str) or not _supervisor_attachment_id_is_valid(raw):
        return None, _supervisor_attachment_field_error(
            "invalid_attachment_id",
            "attachmentId 格式不合法",
            pattern="[A-Za-z0-9._:-]{1,128}",
        )
    return raw, None


def _supervisor_attachment_refs_problem(raw):
    """消息里的附件引用：≤20 个 dict，**完整 ref 白名单**，绝不含 base64。

    上游 fork 的 ``POST supervisor/messages`` 需要完整引用（``kind``/``attachmentId``
    以及 ``mediaType``/``name``/``bytes``/``width``/``height`` 用于构造 content blocks），
    因此这里不能只转发 ``kind`` + ``attachmentId``；但只保留这些**元数据**键，
    ``data``（base64）等任何其它字段一律丢弃，代理不读取、不解码附件内容。
    """
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, _supervisor_attachment_field_error(
            "invalid_attachments", "attachments 必须是数组"
        )
    if len(raw) > SUPERVISOR_ATTACHMENT_REFS_MAX:
        return None, _supervisor_attachment_field_error(
            "too_many_attachments",
            f"attachments 不能超过 {SUPERVISOR_ATTACHMENT_REFS_MAX} 个",
            max_count=SUPERVISOR_ATTACHMENT_REFS_MAX,
            count=len(raw),
        )
    refs: list[dict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, _supervisor_attachment_field_error(
                "invalid_attachments",
                "attachments 元素必须是对象",
                index=index,
            )
        kind_raw = item.get("kind")
        kind = kind_raw.strip().lower() if isinstance(kind_raw, str) else ""
        attachment_id = item.get("attachmentId")
        if kind not in SUPERVISOR_ATTACHMENT_KINDS or not (
            _supervisor_attachment_id_is_valid(attachment_id)
        ):
            return None, _supervisor_attachment_field_error(
                "invalid_attachments",
                "attachments 元素需要合法的 kind 与 attachmentId",
                index=index,
            )
        ref: dict = {"kind": kind, "attachmentId": attachment_id}
        # 可选/必需元数据（fork 构造 content block 用）；只做形状与范围校验，
        # 不信任也不转发任何字节/未知字段。
        media_type = item.get("mediaType")
        if isinstance(media_type, str) and media_type.strip():
            if len(media_type.strip()) > 100:
                return None, _supervisor_attachment_field_error(
                    "invalid_attachments",
                    "attachments 元素的 mediaType 过长",
                    index=index,
                )
            ref["mediaType"] = media_type.strip()
        name = item.get("name")
        if name is not None:
            if not isinstance(name, str) or len(name.strip()) > SUPERVISOR_ATTACHMENT_NAME_MAX:
                return None, _supervisor_attachment_field_error(
                    "invalid_attachments",
                    "attachments 元素的 name 不合法",
                    index=index,
                    max_length=SUPERVISOR_ATTACHMENT_NAME_MAX,
                )
            if name.strip():
                ref["name"] = name.strip()
        for field, limit in (
            ("bytes", SUPERVISOR_ATTACHMENT_MAX_BYTES),
            ("width", 100000),
            ("height", 100000),
        ):
            value = item.get(field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > limit:
                return None, _supervisor_attachment_field_error(
                    "invalid_attachments",
                    f"attachments 元素的 {field} 不合法",
                    index=index,
                    max_value=limit,
                )
            ref[field] = value
        refs.append(ref)
    return refs, None


def _supervisor_attachment_error_reason(exc: urllib.error.HTTPError) -> str:
    """从上游 400 响应体取机器可读 code（最多 8 KiB，绝不回显/记录正文）。

    上游契约是 ``400 {error:{code:"supervisor_invalid_attachment",
    details:{reason:<AttachmentError code>}}}``：优先取 ``error.details.reason``
    （真正的 AttachmentError code），退而取 ``error.code``；code 必须匹配安全字符集，
    否则退回 ``invalid_attachment``（不把上游自由文本塞进 ``details.reason``）。
    """
    try:
        raw = exc.read(SUPERVISOR_ATTACHMENT_ERROR_BYTES)
    except Exception:  # noqa: BLE001 - 读不到错误正文时用兜底 code
        return "invalid_attachment"
    if not raw:
        return "invalid_attachment"
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "invalid_attachment"
    candidates: list = []
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            error_details = error.get("details")
            if isinstance(error_details, dict):
                candidates.append(error_details.get("reason"))
            candidates.append(error.get("code"))
        top_details = payload.get("details")
        if isinstance(top_details, dict):
            candidates.append(top_details.get("reason"))
        candidates.append(payload.get("code"))  # 信封顶层 code 通常是 HTTP 整数，会被跳过
    for candidate in candidates:
        if isinstance(candidate, str):
            text = candidate.strip()
            if SUPERVISOR_ATTACHMENT_REASON_PATTERN.match(text):
                return text
    return "invalid_attachment"


def _post_supervisor_attachment(payload: dict) -> dict:
    """把已校验的上传字段转给上游，返回上游 JSON 对象。

    - 只发 ``kind/name/mediaType/data`` 白名单字段（调用方负责构造）；
    - 上游 400 → :class:`SupervisorAttachmentRejected`（带安全 code）；
    - 连不上 → :class:`SupervisorUnavailable`；其它 HTTP/读取/JSON 错误 →
      :class:`SupervisorUpstreamError`（都不带上游正文）。
    """
    request_object = urllib.request.Request(
        _supervisor_attachment_url(),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "stock-classroom-agent-runtime",
            SUPERVISOR_REQUEST_HEADER: SUPERVISOR_REQUEST_VALUE,
        },
        method="POST",
    )
    try:
        response = urllib.request.urlopen(
            request_object, timeout=SUPERVISOR_POST_TIMEOUT
        )
    except urllib.error.HTTPError as exc:
        upstream_status = int(getattr(exc, "code", 0) or 0) or None
        # 只有 400 需要读错误正文拿 AttachmentError code（有上限、只取安全字符）；
        # 其它状态码一个字节都不读，避免把上游正文带进日志/响应。
        reason = (
            _supervisor_attachment_error_reason(exc)
            if upstream_status == 400
            else "invalid_attachment"
        )
        _close_supervisor_stream(exc)
        if upstream_status == 400:
            raise SupervisorAttachmentRejected(reason) from None
        raise SupervisorUpstreamError(
            "管理 API 拒绝附件上传", upstream_status=upstream_status
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SupervisorUnavailable(
            f"管理 API 不可达（{type(exc).__name__}）"
        ) from None

    try:
        with response:
            status = int(getattr(response, "status", None) or 200)
            body = response.read(SUPERVISOR_MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise SupervisorUpstreamError(
            "管理 API 附件响应读取失败", upstream_status=None
        ) from None
    if len(body) > SUPERVISOR_MAX_RESPONSE_BYTES:
        raise SupervisorUpstreamError("管理 API 响应过大", upstream_status=status)
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        raise SupervisorUpstreamError(
            "管理 API 响应不是合法 JSON", upstream_status=status
        ) from None
    if not isinstance(parsed, dict):
        raise SupervisorUpstreamError(
            "管理 API 响应不是 JSON 对象", upstream_status=status
        ) from None
    return parsed


def _supervisor_attachment_reference(data: dict) -> dict:
    """只取上游 ``{attachment:{...}}`` 的引用（其余字段不外泄）。"""
    reference = data.get("attachment")
    if not isinstance(reference, dict):
        raise SupervisorUpstreamError(
            "管理 API 附件响应缺少 attachment", upstream_status=200
        )
    return {"attachment": reference}


def _open_supervisor_attachment(attachment_id: str, kind: str):
    """连接上游附件读取接口，返回**尚未读取**的响应（调用方负责关闭）。

    ``attachment_id`` 已按 ``[A-Za-z0-9._:-]{1,128}`` 校验、``kind`` 已规范化，
    路径不接收其它用户输入；浏览器的 Cookie/通道头一律不转发。
    """
    request_object = urllib.request.Request(
        f"{_supervisor_attachment_url()}/{attachment_id}?kind={kind}",
        headers={
            "Accept": "*/*",
            "User-Agent": "stock-classroom-agent-runtime",
            SUPERVISOR_REQUEST_HEADER: SUPERVISOR_REQUEST_VALUE,
        },
        method="GET",
    )
    try:
        response = urllib.request.urlopen(
            request_object, timeout=SUPERVISOR_ATTACHMENT_CONNECT_TIMEOUT
        )
    except urllib.error.HTTPError as exc:
        # 不读错误正文（可能含路径/字节片段），但关掉连接避免泄漏 fd。
        _close_supervisor_stream(exc)
        raise SupervisorUpstreamError(
            "管理 API 附件读取返回错误状态",
            upstream_status=int(getattr(exc, "code", 0) or 0) or None,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SupervisorUnavailable(
            f"管理 API 附件读取不可达（{type(exc).__name__}）"
        ) from None
    _relax_stream_read_timeout(response)
    return response


def _supervisor_attachment_header_value(source, name: str) -> str:
    """从上游响应头取单值（``HTTPMessage`` 大小写不敏感；dict 替身兼容小写键）。"""
    if source is None:
        return ""
    for key in (name, name.lower()):
        try:
            raw = source.get(key)
        except Exception:  # noqa: BLE001 - 异常头对象按“没有该头”处理
            return ""
        if isinstance(raw, bytes):
            raw = raw.decode("latin-1", errors="replace")
        if isinstance(raw, str):
            return raw.strip()
    return ""


def _supervisor_attachment_header_is_safe(value: str) -> bool:
    """响应头值只允许单行可打印字符（防 CR/LF 注入，也保证 latin-1 可编码）。"""
    if not value or len(value) > SUPERVISOR_ATTACHMENT_HEADER_MAX:
        return False
    return all(0x20 <= ord(ch) <= 0xFF and ord(ch) != 0x7F for ch in value)


def _supervisor_attachment_headers(upstream) -> dict[str, str]:
    """透传上游 ``Content-Type/Content-Length/Content-Disposition``（白名单 + 形状校验）。

    异常/缺失值一律丢弃（Content-Type 兜底 ``application/octet-stream``）；
    不伪造任何头，响应禁缓存由调用方统一加。
    """
    source = getattr(upstream, "headers", None)
    content_type = _supervisor_attachment_header_value(source, "Content-Type")
    if not _supervisor_attachment_header_is_safe(content_type):
        content_type = SUPERVISOR_ATTACHMENT_DEFAULT_CONTENT_TYPE
    headers = {"Content-Type": content_type}
    length = _supervisor_attachment_header_value(source, "Content-Length")
    if length.isdigit() and len(length) <= 20:
        headers["Content-Length"] = length
    disposition = _supervisor_attachment_header_value(source, "Content-Disposition")
    if _supervisor_attachment_header_is_safe(disposition):
        headers["Content-Disposition"] = disposition
    return headers


def _supervisor_attachment_chunks(upstream, environ=None):
    """逐块 yield 上游附件字节；结束 / 断开 / 出错时一定关闭上游连接。

    与 SSE 转发同一套 ``read1`` 搬运写法：不整体 ``read()``、不解析、不补字节
    （二进制流里插入任何内容都会破坏附件）；读取中断只能静默结束（响应头已发出，
    改不了状态码），下游会看到短于 Content-Length 的正文。
    """
    try:
        while not _client_disconnected(environ):
            try:
                chunk = _read_stream_chunk(upstream, SUPERVISOR_ATTACHMENT_CHUNK_BYTES)
            except (OSError, http.client.HTTPException) as exc:
                logger.warning("主管附件读取中断（%s）", type(exc).__name__)
                return
            if not chunk:
                return
            yield chunk
    finally:
        _close_supervisor_stream(upstream)


def _supervisor_attachment_query_kind():
    """读取 ``?kind=``：缺省/空串 → ``file``；非法 → 400 ``invalid_kind``。"""
    raw = request.args.get("kind")
    text = raw.strip().lower() if isinstance(raw, str) else ""
    if not text:
        return SUPERVISOR_ATTACHMENT_DEFAULT_KIND, None
    if text not in SUPERVISOR_ATTACHMENT_KINDS:
        return None, _supervisor_attachment_field_error(
            "invalid_kind",
            "kind 必须是 image 或 file",
            allowed=list(SUPERVISOR_ATTACHMENT_KINDS),
            default=SUPERVISOR_ATTACHMENT_DEFAULT_KIND,
        )
    return text, None


@bp.route("/supervisor/state")
def agent_runtime_supervisor_state():
    """主管会话状态：透传上游 ``/supervisor/state``，附本机进程快照。"""
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    try:
        _, data = _supervisor_request(
            "GET", "/state", timeout=SUPERVISOR_GET_TIMEOUT
        )
    except (SupervisorUnavailable, SupervisorUpstreamError) as exc:
        return _supervisor_failure_response(exc)
    payload = dict(data)
    payload["runtime"] = _supervisor_runtime_snapshot()
    return _no_store(ok(payload))


@bp.route("/supervisor/messages")
def agent_runtime_supervisor_messages():
    """主管消息列表：``?after=&before=&limit=``（after/before 互斥），透传白名单字段。

    - 不给游标 = 最新 ``limit`` 条（首屏/尾部）；
    - ``after`` = ``seq > N`` 的最早一页（增量补拉）；``before`` = ``seq < N`` 的最新一页（翻历史）；
    - ``items`` 原样透传（单条消息里的 ``human``/``source`` 等字段不裁剪）。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    after, before, limit, page_problem = _supervisor_page_problem()
    if page_problem is not None:
        return page_problem
    query = _supervisor_page_query(after, before, limit)
    try:
        _, data = _supervisor_request(
            "GET",
            f"/messages?{query}",
            timeout=SUPERVISOR_GET_TIMEOUT,
        )
    except (SupervisorUnavailable, SupervisorUpstreamError) as exc:
        return _supervisor_failure_response(exc)
    return _no_store(ok(_supervisor_page_payload(data, after)))


@bp.route("/supervisor/timeline")
def agent_runtime_supervisor_timeline():
    """主管时间线：``?after=&before=&limit=``，分页规则与 messages 完全一致。

    上游把 message/tool_call/tool_result/turn 统一放进 ``items``（``type`` 区分），
    本代理只做参数校验 + 白名单透传：不重排、不裁剪、不合并、不补字段。
    上游不可达 → 503 ``agent_runtime_unavailable``；上游 4xx/5xx → 502
    ``supervisor_upstream_error``（不读、不转述错误正文）。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    after, before, limit, page_problem = _supervisor_page_problem()
    if page_problem is not None:
        return page_problem
    query = _supervisor_page_query(after, before, limit)
    try:
        _, data = _supervisor_request(
            "GET", f"/timeline?{query}", timeout=SUPERVISOR_GET_TIMEOUT
        )
    except (SupervisorUnavailable, SupervisorUpstreamError) as exc:
        return _supervisor_failure_response(exc)
    return _no_store(ok(_supervisor_page_payload(data, after)))


@bp.route("/supervisor/messages", methods=["POST"])
def agent_runtime_supervisor_send():
    """追加一条用户消息：``{text, mode?, attachments?}`` → 透传上游结果（202/200）。

    ``attachments`` 是**引用**数组（≤20 个，``{kind, attachmentId}``，不含 base64）：
    代理只校验形状并白名单转发，不读取附件内容；附件字节走 ``/supervisor/attachments``。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "请求体必须是 JSON 对象",
                details={"reason": "invalid_payload"},
            )
        )
    attachments, attachments_problem = _supervisor_attachment_refs_problem(
        body.get("attachments")
    )
    if attachments_problem is not None:
        return attachments_problem
    raw_text = body.get("text")
    # 纯附件消息：没有文字但至少一个附件时，text 允许为空（fork 契约支持）。
    if attachments and (
        raw_text is None
        or (isinstance(raw_text, str) and not raw_text.strip())
    ):
        text = ""
    else:
        text, text_problem = _supervisor_text_problem(raw_text)
        if text_problem is not None:
            return text_problem
    mode, mode_problem = _supervisor_mode_problem(body.get("mode"))
    if mode_problem is not None:
        return mode_problem
    # 只记长度/模式/附件个数，绝不把对话正文或附件内容写进日志。
    logger.debug(
        "主管对话转发：chars=%d mode=%s attachments=%d",
        len(text),
        mode,
        len(attachments),
    )
    payload: dict = {"text": text, "mode": mode}
    if attachments:
        payload["attachments"] = attachments
    try:
        _, data = _supervisor_request(
            "POST",
            "/messages",
            payload,
            timeout=SUPERVISOR_POST_TIMEOUT,
        )
    except SupervisorUpstreamError as exc:
        # 上游 400 = 消息本身被拒绝（如附件引用不合法/正文超限）：这是调用方参数
        # 错误而不是网关故障，保持 400 给前端可读原因；不读/不回显上游正文。
        if exc.upstream_status == 400:
            return _no_store(
                err(
                    400,
                    "company_invalid_argument",
                    "主管拒绝了这条消息（正文或附件引用不合法）",
                    details={"reason": "supervisor_rejected"},
                )
            )
        return _supervisor_failure_response(exc)
    except SupervisorUnavailable as exc:
        return _supervisor_failure_response(exc)
    return _no_store(ok(data))


@bp.route("/supervisor/interrupt", methods=["POST"])
def agent_runtime_supervisor_interrupt():
    """中断当前主管回合：透传上游；上游未实现（404/405/501）→ 501。"""
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    try:
        _, data = _supervisor_request(
            "POST", "/interrupt", {}, timeout=SUPERVISOR_POST_TIMEOUT
        )
    except SupervisorUpstreamError as exc:
        if exc.upstream_status in SUPERVISOR_UNSUPPORTED_STATUSES:
            return _no_store(
                err(
                    501,
                    "supervisor_not_supported",
                    "当前运行时未实现主管中断接口",
                    details={"upstream_status": exc.upstream_status},
                )
            )
        return _supervisor_failure_response(exc)
    except SupervisorUnavailable as exc:
        return _supervisor_failure_response(exc)
    return _no_store(ok(data))


@bp.route("/supervisor/stream")
def agent_runtime_supervisor_stream():
    """主管事件流：``GET /api/agent_runtime/supervisor/stream?after=<seq>``。

    桌面通道 + 本机回环双闸门；``after`` 与 messages 同规则（≥0 整数）。先连上游，
    连不上/上游错误就是 JSON（503/502），不会出现「200 已开始流才发现运行时没启动」。
    连接成功后逐块转发 SSE 字节：不整体读、不缓存、不解析事件、不记录对话内容；
    浏览器断开时由 WSGI 服务器关闭生成器（GeneratorExit）→ finally 释放上游。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    after, after_problem = _supervisor_query_int("after", 0, minimum=0)
    if after_problem is not None:
        return after_problem
    try:
        upstream = _open_supervisor_stream(after)
    except (SupervisorUnavailable, SupervisorUpstreamError) as exc:
        return _supervisor_failure_response(exc)
    logger.debug("主管事件流开始：after=%d", after)
    response = Response(
        _supervisor_stream_chunks(upstream, request.environ),
        mimetype="text/event-stream",
    )
    response.headers.update(SUPERVISOR_STREAM_HEADERS)
    # 兜底：WSGI 服务器若没迭代（HEAD/提前中断）而跳过生成器 finally，关闭响应时释放。
    response.call_on_close(lambda: _close_supervisor_stream(upstream))
    return response


# ── 主管附件路由（上传 / 读取） ────────────────────────────────────────────


@bp.route("/supervisor/attachments", methods=["POST"])
def agent_runtime_supervisor_attachment_upload():
    """上传附件：``{kind, name?, mediaType?, data}`` → 透传上游 ``{attachment}``。

    - 正文按 ``Content-Length`` 限制 25 MiB → 413 ``company_payload_too_large``；
    - 校验 kind / data / 图片 mediaType / file 文件名长度（400
      ``company_invalid_argument``，``details.reason`` 为固定机器码）；
    - 只转发白名单字段；上游 400 → 400（``details.reason`` 取上游安全 code），
      不可达 → 503 ``agent_runtime_unavailable``，其它 → 502
      ``supervisor_upstream_error``；
    - 日志只记 kind 与 base64 字符数，不记 base64/文件名内容。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    body, body_problem = _supervisor_attachment_body()
    if body_problem is not None:
        return body_problem
    kind, kind_problem = _supervisor_attachment_kind_problem(body.get("kind"))
    if kind_problem is not None:
        return kind_problem
    data, data_problem = _supervisor_attachment_data_problem(body.get("data"))
    if data_problem is not None:
        return data_problem
    media_type, media_problem = _supervisor_attachment_media_problem(
        body.get("mediaType"), kind=kind
    )
    if media_problem is not None:
        return media_problem
    payload: dict = {"kind": kind, "data": data}
    if media_type:
        payload["mediaType"] = media_type
    if kind == "file":
        name, name_problem = _supervisor_attachment_name_problem(body.get("name"))
        if name_problem is not None:
            return name_problem
        if name:
            payload["name"] = name
    # 只记类型与长度：base64/文件名/路径都不进日志。
    logger.debug(
        "主管附件上传转发：kind=%s base64=%d chars",
        kind,
        len(data),
    )
    try:
        upstream = _post_supervisor_attachment(payload)
    except SupervisorAttachmentRejected as exc:
        logger.warning("主管附件被上游拒绝（reason=%s）", exc.reason)
        return _no_store(
            err(
                400,
                "company_invalid_argument",
                "附件不合法（格式/大小/类型），请检查后重试",
                details={"reason": exc.reason},
            )
        )
    except (SupervisorUnavailable, SupervisorUpstreamError) as exc:
        return _supervisor_failure_response(exc)
    try:
        result = _supervisor_attachment_reference(upstream)
    except SupervisorUpstreamError as exc:
        return _supervisor_failure_response(exc)
    return _no_store(ok(result))


@bp.route("/supervisor/attachments/<attachment_id>")
def agent_runtime_supervisor_attachment_download(attachment_id: str):
    """读取附件字节：``GET /api/agent_runtime/supervisor/attachments/<id>?kind=``。

    桌面通道 + 本机回环双闸门；``attachmentId`` 只允许 ``[A-Za-z0-9._:-]{1,128}``，
    ``kind`` 缺省 ``file``。先连上游（404/503/502 在开始在流之前以 JSON 返回），
    连上后按 ``read1(N)`` 逐块搬运字节，图片/文件同样适用，不整体缓冲、不解析；
    透传 Content-Type/Content-Length/Content-Disposition（只接受安全单行值），
    响应 ``Cache-Control: no-store``。
    """
    problem = _supervisor_channel_problem()
    if problem is not None:
        return problem
    attachment_id, id_problem = _supervisor_attachment_id_problem(attachment_id)
    if id_problem is not None:
        return id_problem
    kind, kind_problem = _supervisor_attachment_query_kind()
    if kind_problem is not None:
        return kind_problem
    try:
        upstream = _open_supervisor_attachment(attachment_id, kind)
    except SupervisorUpstreamError as exc:
        if exc.upstream_status == 404:
            return _no_store(
                err(
                    404,
                    "supervisor_attachment_missing",
                    "附件不存在或已被清理",
                )
            )
        return _supervisor_failure_response(exc)
    except SupervisorUnavailable as exc:
        return _supervisor_failure_response(exc)
    headers = _supervisor_attachment_headers(upstream)
    logger.debug("主管附件读取转发：kind=%s", kind)
    response = Response(
        _supervisor_attachment_chunks(upstream, request.environ),
        status=200,
        headers=headers,
    )
    response.headers["Cache-Control"] = "no-store"
    # 兜底：WSGI 服务器若没迭代（HEAD/提前中断）而跳过生成器 finally，关闭响应时释放。
    response.call_on_close(lambda: _close_supervisor_stream(upstream))
    return response
