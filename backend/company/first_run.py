# -*- coding: utf-8 -*-
"""首启自动写入 DSH 公司宪章 / sources 配置（P2）。

背景：``backend/company/bootstrap.py`` 只建公司库（三资金簿）；DSH 侧的
``company`` / ``policy`` / ``executor`` 设置块与 7 个 JSONL inbox Source 的
``inboxDir`` 一直依赖手工运行 ``scripts/quant_company_bootstrap.py``。本模块把
那份脚本里的常量搬进来，做成**单一事实源 + 可复用 API**，供三处共用：

- 桌面壳首启：``backend/api/server.py`` 的 daemon 线程（``SC_COMPANY_FIRST_RUN=1``）；
- 驾驶舱按钮：``POST /api/company/first-run``；
- 运维脚本：``scripts/quant_company_bootstrap.py``（薄封装）。

设计约束：

- 只用标准库；所有 HTTP 只打本机运行时管理 API（``127.0.0.1:<port>``）。
- **不写公司库**：公司库由 :mod:`backend.company.bootstrap` 负责；本模块只写
  DSH 运行时设置。**不下单、不碰行情库**。
- 幂等合并：规则按 id upsert（未知规则保留）、books/departments 按 id upsert
  （未知保留）、ruleRoles/requestRoles/rolePresets 合并、cadence 仅在为空时写
  默认表、policy.sources 只补/合并 acceptance 与 human-chat allowed。
- 与运行时的差异才写（deep compare），已配置的安装再次启动不会产生 PUT，
  避免每次启动都触发 DSH 插件重载。
- 失败语义：``GET /settings`` 失败 → ``runtime_unreachable``（不抛异常）；
  单个 PUT 失败 → 该 step ``failed``，继续其余 step，最终 ``applied=False``。

运行时管理 API（与 :mod:`backend.company.scheduler` 同口径）::

    GET  <base>/orchestrator/api/settings
    PUT  <base>/orchestrator/api/settings/<block>          body {value, revision}
    PUT  <base>/orchestrator/api/settings/source:<kind>    body {value:{enabled,config}, revision}
    GET  <base>/orchestrator/api/state                     （wait_and_apply 轮询 ready）

``base`` 解析：显式 config → ``SC_ORCHESTRATOR_URL`` → ``127.0.0.1:$SC_AGENT_RUNTIME_PORT``
（默认 3082）。所有请求带 ``x-orchestrator-request: 1``。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

LOGGER = logging.getLogger(__name__)

# ── 路径 / 环境变量 ────────────────────────────────────────────────
REPO_ROOT = Path(__file__).resolve().parents[2]
#: 默认 inbox 目录（``SC_COMPANY_INBOX`` 覆盖；与公司库 ``data/company.db`` 同根）。
DEFAULT_INBOX_DIR = REPO_ROOT / "data" / "company_inbox"
INBOX_ENV = "SC_COMPANY_INBOX"
RUNTIME_PORT_ENV = "SC_AGENT_RUNTIME_PORT"
RUNTIME_URL_ENV = "SC_ORCHESTRATOR_URL"
RUNTIME_HOST_ENV = "SC_AGENT_RUNTIME_HOST"
DEFAULT_RUNTIME_HOST = "127.0.0.1"
DEFAULT_RUNTIME_PORT = 3082

ORCHESTRATOR_API = "/orchestrator/api"
SETTINGS_PATH = ORCHESTRATOR_API + "/settings"
STATE_PATH = ORCHESTRATOR_API + "/state"
#: 管理 API 必需头（没有它 DSH 拒绝请求）。
REQUEST_HEADER = "x-orchestrator-request"
HEADERS = {
    REQUEST_HEADER: "1",
    "content-type": "application/json",
    "Accept": "application/json",
}
HTTP_TIMEOUT_SECONDS = 3.0
HTTP_MAX_BYTES = 4 * 1024 * 1024

# ── 宪章常量（单一事实源；与 bootstrap.py 的三资金簿 / Q2–Q4 验收一致）──
#: 三个资金簿。字段与 DSH ``CompanySchema.books`` 对齐（state ∈ paper/shadow/live）。
#: 限额口径与 ``backend/company/bootstrap.py::CHARTER_BOOKS`` 完全一致。
BOOKS: tuple[dict[str, Any], ...] = (
    {
        "id": "alpha-paper",
        "name": "Alpha 研究纸面簿",
        "state": "paper",
        "strategies": ["S-REV"],
        "capital": 1_000_000,
        "limits": {
            "maxDrawdown": 0.20,
            "maxExposure": 0.90,
            "maxSingleWeight": 0.30,
            "maxDailyTurnover": 2.00,
        },
    },
    {
        "id": "alpha-shadow",
        "name": "Alpha 影子实盘簿",
        "state": "shadow",
        "strategies": ["S-REV"],
        "capital": 1_000_000,
        "limits": {
            "maxDrawdown": 0.20,
            "maxExposure": 0.95,
            "maxSingleWeight": 0.10,
            "maxDailyTurnover": 1.00,
        },
    },
    {
        "id": "alpha-live",
        "name": "Alpha 实盘簿（人审）",
        "state": "live",
        "strategies": ["S-REV"],
        "capital": 500_000,
        "limits": {
            "maxDrawdown": 0.15,
            "maxExposure": 0.90,
            "maxSingleWeight": 0.20,
            "maxDailyTurnover": 1.00,
        },
    },
)

#: 七个部门（沿用 bootstrap 脚本，一字不改）。
DEPARTMENTS: tuple[dict[str, Any], ...] = (
    {"id": "research", "name": "研究部", "roles": ["researcher"]},
    {"id": "experiment", "name": "实验部", "roles": ["experimenter"]},
    {"id": "data", "name": "数据部", "roles": ["data-steward"]},
    {"id": "risk", "name": "风控部", "roles": ["risk-officer"]},
    {"id": "portfolio", "name": "投资部", "roles": ["portfolio-manager"]},
    {"id": "audit", "name": "审计部", "roles": ["auditor"]},
    {"id": "report", "name": "报告部", "roles": ["reporter"]},
)

#: 九条主动规则：Q2 五条 + Q3 三条 + Q4 一条（共 9）。
RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "market-session-review",
        "name": "行情时段复核",
        "enabled": True,
        "instruction": "行情时钟的盘前/收盘/周度/月度事件：接受为对应时段的复核工单，说明时段与需要复核的内容；不改代码、不发 PR。",
    },
    {
        "id": "data-quality-heal",
        "name": "数据质量自愈",
        "enabled": True,
        "instruction": "数据管线报告快照质量、新鲜度或构建异常：接受为数据部诊断工单，写明 dataset/snapshot 与必须核查的项。",
    },
    {
        "id": "research-backlog-process",
        "name": "研究待办处理",
        "enabled": True,
        "instruction": "研究待办出现新假设：接受为研究部工单，要求给出可执行实验计划与证伪标准，不直接给结论。",
    },
    {
        "id": "run-review",
        "name": "运行复核",
        "enabled": True,
        "instruction": "工作台运行完成/失败/回放不一致：接受为实验部复核工单，核对指标、可复现性、协议版本与 manifest。",
    },
    {
        "id": "human-request",
        "name": "人类请求",
        "enabled": True,
        "instruction": "人明确请求研究/实验/数据/风控工作时按其请求接受，不扩大范围；需要授权或资金的动作只产出建议。",
    },
    {
        "id": "risk-breach",
        "name": "风险越限复核",
        "enabled": True,
        "instruction": "风险监控报告越限事件时，接受为风控部复核工单：核对 metric/value/limit，产出一条供人决定的建议（降仓/暂停/继续），不得自行调仓或下单。",
    },
    {
        "id": "model-decay",
        "name": "模型衰减复核",
        "enabled": True,
        "instruction": "模型监控报告 IC 衰减/漂移/实盘-回测偏离时，接受为研究部复核工单：判断是数据问题、市场变化还是模型失效，给出下一步实验计划。",
    },
    {
        "id": "account-review",
        "name": "纸面账户核对",
        "enabled": True,
        "instruction": "纸面账户出现成交或日终事件时，接受为报告部记录工单：核对资金/持仓/费用与账本一致性，登记到证据或日报草稿。",
    },
    {
        "id": "live-trade-request",
        "name": "实盘提案（人审）",
        "enabled": True,
        "instruction": "人在对话中明确要求为 live book 提交实盘订单意向时，接受为投资部工单："
                       "只允许用 MCP 工具 sc_live_order_intent_submit 提交 pending 意向并报告 intent_id；"
                       "不得批准、拒绝、执行或登记成交，人审只能由人在系统里完成。",
    },
)

#: ruleRoles：规则被接受后写入 Mandate 的角色/资金簿。human-request 不映射。
#: 注意 book 用新三簿（alpha-paper），不是旧脚本的 alpha。
ROLE_ROLES: dict[str, dict[str, str]] = {
    "market-session-review": {"role": "researcher"},
    "data-quality-heal": {"role": "data-steward", "book": "alpha-paper"},
    "research-backlog-process": {"role": "researcher"},
    "run-review": {"role": "experimenter", "book": "alpha-paper"},
    "risk-breach": {"role": "risk-officer", "book": "alpha-paper"},
    "model-decay": {"role": "researcher"},
    "account-review": {"role": "reporter", "book": "alpha-paper"},
    "live-trade-request": {"role": "portfolio-manager"},
}

#: 显式请求按来源映射：人类对话默认进投资部（Q4 起）。
REQUEST_ROLES: dict[str, dict[str, str]] = {
    "human-chat": {"role": "portfolio-manager"},
}

#: 七个 JSONL inbox Source（顺序即 plan 顺序）。
INBOX_SOURCES: tuple[str, ...] = (
    "data-pipeline",
    "research-backlog",
    "workbench-runs",
    "human-chat",
    "risk-monitor",
    "account-paper",
    "model-monitor",
)

#: executor.rolePresets：7 个部门角色 → DSH profile 里的角色 preset。
ROLE_PRESETS: dict[str, str] = {
    "researcher": "quant-researcher",
    "experimenter": "quant-experimenter",
    "data-steward": "quant-data-steward",
    "risk-officer": "quant-risk-officer",
    "portfolio-manager": "quant-portfolio-manager",
    "auditor": "quant-auditor",
    "reporter": "quant-reporter",
}

#: 默认经营节奏（与 scheduler.DEFAULT_CADENCE 的时段一致；``rule`` 指向
#: ``market-session-review``，由它接受行情时钟事件）。
CADENCE: tuple[dict[str, Any], ...] = (
    {"id": "pre-open-check", "phase": "pre_open", "at": "08:30",
     "rule": "market-session-review", "enabled": True},
    {"id": "close-books", "phase": "close", "at": "15:05",
     "rule": "market-session-review", "enabled": True},
    {"id": "weekly-review", "phase": "weekly", "at": "15:30",
     "rule": "market-session-review", "enabled": True},
    {"id": "monthly-review", "phase": "monthly", "at": "15:30",
     "rule": "market-session-review", "enabled": True},
)

#: 七个 Source 共用的轮询配置（fork ``InboxConfigSchema`` 的 min 值）。
SOURCE_POLL_SECONDS = 15
SOURCE_FAILURES_BEFORE_ERROR = 3

RULE_IDS: frozenset[str] = frozenset(rule["id"] for rule in RULES)
BOOK_IDS: frozenset[str] = frozenset(book["id"] for book in BOOKS)

__all__ = [
    "BOOKS",
    "CADENCE",
    "DEFAULT_INBOX_DIR",
    "DEPARTMENTS",
    "HEADERS",
    "INBOX_ENV",
    "INBOX_SOURCES",
    "REQUEST_ROLES",
    "ROLE_PRESETS",
    "ROLE_ROLES",
    "RULES",
    "SOURCE_FAILURES_BEFORE_ERROR",
    "SOURCE_POLL_SECONDS",
    "apply_charter",
    "charter_status",
    "last_apply",
    "plan_charter",
    "record_apply",
    "reset_state_for_tests",
    "resolve_inbox_dir",
    "runtime_base",
    "wait_and_apply",
]

# ══════════════════════════════════════════════════════════════════
# 1) 运行时 base / HTTP / inbox 目录解析
# ══════════════════════════════════════════════════════════════════
def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _normalize_base(raw: object) -> str | None:
    """把 URL/``host:port`` 规范成 ``http://host:port``（去掉已知 endpoint 后缀）。"""
    text = _text(raw).rstrip("/")
    if not text:
        return None
    for suffix in (SETTINGS_PATH, STATE_PATH, ORCHESTRATOR_API):
        if text.endswith(suffix.rstrip("/")):
            text = text[: -len(suffix.rstrip("/"))].rstrip("/")
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    return text


def runtime_base(config: object = None) -> str | None:
    """解析运行时基址（``http://127.0.0.1:<port>``）。

    :param config: ``None``（环境变量）／URL 字符串／``{base|url|host|port}``
        映射／带 ``host``/``port`` 属性的对象（如
        :class:`backend.agent_runtime.RuntimeConfig`）。
    :returns: 基址字符串；端口非法/缺失时 ``None``。
    """
    if config is not None:
        if isinstance(config, str):
            return _normalize_base(config)
        if isinstance(config, Mapping):
            explicit = config.get("base") or config.get("url")
            if explicit:
                return _normalize_base(explicit)
            host = _text(config.get("host")) or _text(os.environ.get(RUNTIME_HOST_ENV)) \
                or DEFAULT_RUNTIME_HOST
            port: object = config.get("port")
            if port in (None, ""):
                port = os.environ.get(RUNTIME_PORT_ENV) or DEFAULT_RUNTIME_PORT
        else:
            host = _text(getattr(config, "host", "")) or DEFAULT_RUNTIME_HOST
            port = getattr(config, "port", None)
            if port is None:
                port = os.environ.get(RUNTIME_PORT_ENV) or DEFAULT_RUNTIME_PORT
    else:
        explicit = os.environ.get(RUNTIME_URL_ENV)
        if explicit:
            return _normalize_base(explicit)
        host = _text(os.environ.get(RUNTIME_HOST_ENV)) or DEFAULT_RUNTIME_HOST
        port = os.environ.get(RUNTIME_PORT_ENV) or DEFAULT_RUNTIME_PORT

    try:
        number = int(port)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not 0 < number < 65536:
        return None
    return f"http://{host}:{number}"


def resolve_inbox_dir(value: object = None) -> str | None:
    """解析 inbox 目录，返回**绝对路径**字符串；显式 ``""`` 表示禁用。

    优先级：显式参数 → ``SC_COMPANY_INBOX`` → :data:`DEFAULT_INBOX_DIR`。
    相对路径按当前工作目录规范为绝对路径（DSH ``InboxConfigSchema`` 要求
    绝对路径；这里先规范化，避免用户写 ``data/company_inbox`` 被运行时拒绝）。
    """
    if value is None:
        configured = os.environ.get(INBOX_ENV)
        value = configured if configured and configured.strip() else None
    text = _text(value)
    if not text:
        if value is not None and str(value) == "":
            # 显式空串 = 本次不配置 source（调用方明确要求跳过）。
            return None
        return str(DEFAULT_INBOX_DIR)
    path = Path(text).expanduser()
    if not path.is_absolute():
        # ``resolve()`` 返回绝对路径；不存在也照常返回。
        path = path.resolve()
    return str(path)


def _http_get_json(base: str, path: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> Mapping[str, Any]:
    """GET 管理 API；非 200 抛 ``RuntimeError``。"""
    url = base.rstrip("/") + path
    request = urllib.request.Request(url, method="GET", headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            raw = response.read(HTTP_MAX_BYTES)
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"HTTP {error.code}: {path}") from error
    if status != 200:
        raise RuntimeError(f"HTTP {status}: {path}")
    data = json.loads(raw.decode("utf-8", "replace"))
    if not isinstance(data, Mapping):
        raise RuntimeError(f"响应顶层不是 JSON 对象: {path}")
    return data


def _http_put_json(
    base: str,
    path: str,
    body: object,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> Any:
    """PUT 管理 API（``path`` 相对 ``/orchestrator/api``）。"""
    url = base.rstrip("/") + ORCHESTRATOR_API + "/" + path.lstrip("/")
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="PUT", headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            raw = response.read(HTTP_MAX_BYTES)
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {error.code}: {path}: {detail}") from error
    if status not in (200, 201, 204):
        raise RuntimeError(f"HTTP {status}: {path}")
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None


def _fetch_state(base: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> Mapping[str, Any]:
    return _http_get_json(base, STATE_PATH, timeout=timeout)


# ══════════════════════════════════════════════════════════════════
# 2) 幂等合并工具
# ══════════════════════════════════════════════════════════════════
def _blocks(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    blocks = settings.get("blocks")
    if isinstance(blocks, Mapping):
        return blocks
    # 宽容：也接受裸 block 映射（``{company: {value, revision}}``），便于测试/复用。
    if any(name in settings for name in ("eval", "executor", "company", "policy")):
        return settings
    return {}


def _value(settings: Mapping[str, Any], name: str) -> dict[str, Any]:
    block = _blocks(settings).get(name)
    if isinstance(block, Mapping):
        value = block.get("value")
        if isinstance(value, Mapping):
            return copy.deepcopy(dict(value))
    return {}


def _revision(settings: Mapping[str, Any], name: str) -> int:
    block = _blocks(settings).get(name)
    if isinstance(block, Mapping):
        try:
            return int(block.get("revision") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _sources_map(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    raw = settings.get("sources")
    if not isinstance(raw, (list, tuple)):
        return result
    for item in raw:
        if isinstance(item, Mapping) and item.get("id"):
            result[str(item["id"])] = dict(item)
    return result


def _source_value(instance: Mapping[str, Any]) -> Mapping[str, Any]:
    """Source 条目里的 ``{enabled, config}``。

    DSH ``GET /settings`` 把值包在 ``value`` 里
    （``{id, kind, installed, revision, value:{enabled,config}}``），而
    任务书/旧脚本里的注入夹具用扁平的 ``{enabled, config}``；两种都认。
    """
    value = instance.get("value")
    if isinstance(value, Mapping):
        return value
    return instance


def _upsert_by_id(
    existing: object,
    canonical: tuple[dict[str, Any], ...],
) -> list[Any]:
    """按 id upsert：已知 id 用 canonical 定义**整体替换**（schema 是 strict），
    未知 id 原样保留；canonical 里新 id 追加在末尾。"""
    canonical_by_id = {item["id"]: item for item in canonical}
    result: list[Any] = []
    seen: set[str] = set()
    if isinstance(existing, (list, tuple)):
        for item in existing:
            if not isinstance(item, Mapping):
                result.append(copy.deepcopy(item))
                continue
            identifier = str(item.get("id") or "")
            replacement = canonical_by_id.get(identifier)
            if replacement is None:
                result.append(copy.deepcopy(dict(item)))
            else:
                result.append(copy.deepcopy(replacement))
                seen.add(identifier)
    for item in canonical:
        if item["id"] not in seen:
            result.append(copy.deepcopy(item))
    return result


def _merge_rule_roles(existing: object) -> dict[str, Any]:
    merged = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    for key, value in ROLE_ROLES.items():
        merged[key] = copy.deepcopy(value)
    return merged


def _merge_request_roles(existing: object) -> dict[str, Any]:
    merged = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    for key, value in REQUEST_ROLES.items():
        merged[key] = copy.deepcopy(value)
    return merged


def _merge_role_presets(existing: object) -> dict[str, Any]:
    merged = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    # 已知 7 个角色以宪章为准；未知键保留（DSH schema 只允许 7 个枚举角色）。
    for key, value in ROLE_PRESETS.items():
        merged[key] = value
    return merged


def _merge_policy_sources(existing: object) -> dict[str, Any]:
    """7 个 inbox Source 的 policy part：补 admission，human-chat 首次写 pm。"""
    sources: dict[str, Any] = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    for kind in INBOX_SOURCES:
        entry = sources.get(kind)
        merged = copy.deepcopy(dict(entry)) if isinstance(entry, Mapping) else {}
        admission = merged.get("admission")
        admission_dict = copy.deepcopy(dict(admission)) if isinstance(admission, Mapping) else {}
        inbox_row = admission_dict.get("inbox")
        inbox_dict = copy.deepcopy(dict(inbox_row)) if isinstance(inbox_row, Mapping) else {}
        inbox_dict["unlistedUnaddressed"] = "inferred"
        admission_dict["inbox"] = inbox_dict
        merged["admission"] = admission_dict

        allowed = merged.get("allowed")
        has_allowed = isinstance(allowed, list) and bool(allowed)
        if kind == "human-chat":
            if not has_allowed:
                # 首个安装：人类对话默认进投资部（与 requestRoles 一致）。
                merged["allowed"] = [{"id": "pm", "name": "PM"}]
        elif not isinstance(allowed, list):
            merged["allowed"] = []
        sources[kind] = merged
    return sources


def _eval_value(
    existing: Mapping[str, Any], observe: bool, *, fresh: bool = False
) -> dict[str, Any]:
    value = copy.deepcopy(dict(existing))
    if observe:
        value["mode"] = "observe"
    elif fresh and value.get("mode") == "observe":
        # 全新 profile 的 DSH 默认 eval.mode=observe（只记录 wouldAccept、不执行）。
        # revision==0 说明用户从未写过 eval 设置，这是"全新安装"，必须改成 auto，
        # 否则公司 AI 永远不会接单（P6-1 封装首启实测踩到）。
        value["mode"] = "auto"
    elif value.get("mode") not in ("auto", "observe"):
        # 用户显式设的 observe 不被启动流程翻转。
        value["mode"] = "auto"
    return value


def _company_value(existing: Mapping[str, Any]) -> dict[str, Any]:
    value = copy.deepcopy(dict(existing))
    value["books"] = _upsert_by_id(value.get("books"), BOOKS)
    value["departments"] = _upsert_by_id(value.get("departments"), DEPARTMENTS)
    cadence = value.get("cadence")
    if not isinstance(cadence, (list, tuple)) or not cadence:
        # 仅在空时写默认节奏；用户/面板配过就保留。
        value["cadence"] = copy.deepcopy(list(CADENCE))
    value["ruleRoles"] = _merge_rule_roles(value.get("ruleRoles"))
    value["requestRoles"] = _merge_request_roles(value.get("requestRoles"))
    return value


def _policy_value(existing: Mapping[str, Any]) -> dict[str, Any]:
    value = copy.deepcopy(dict(existing))
    existing_rules = value.get("rules")
    rules: list[Any] = []
    if isinstance(existing_rules, (list, tuple)):
        for rule in existing_rules:
            if not isinstance(rule, Mapping):
                continue
            identifier = str(rule.get("id") or "")
            if identifier in RULE_IDS:
                continue  # 已知规则由 canonical RULES 统一 upsert
            rules.append(copy.deepcopy(dict(rule)))
    rules.extend(copy.deepcopy(list(RULES)))
    value["rules"] = rules
    value["sources"] = _merge_policy_sources(value.get("sources"))
    return value


def _source_config(existing_config: object, inbox_dir: str) -> dict[str, Any]:
    config = copy.deepcopy(dict(existing_config)) if isinstance(existing_config, Mapping) else {}
    # 只覆盖三个必填键，保留 fork 可能新增的 Channel 等配置。
    config["inboxDir"] = inbox_dir
    config["pollSeconds"] = SOURCE_POLL_SECONDS
    config["failuresBeforeError"] = SOURCE_FAILURES_BEFORE_ERROR
    return config


def _source_unchanged(instance: Mapping[str, Any], inbox_dir: str) -> bool:
    value = _source_value(instance)
    if value.get("enabled") is not True:
        return False
    config = value.get("config")
    if not isinstance(config, Mapping):
        return False
    return (
        config.get("inboxDir") == inbox_dir
        and config.get("pollSeconds") == SOURCE_POLL_SECONDS
        and config.get("failuresBeforeError") == SOURCE_FAILURES_BEFORE_ERROR
    )


# ══════════════════════════════════════════════════════════════════
# 3) plan / apply / status / wait
# ══════════════════════════════════════════════════════════════════
def plan_charter(
    existing: Mapping[str, Any] | None = None,
    *,
    inbox_dir: object = None,
    observe: bool = False,
) -> list[dict[str, Any]]:
    """计算宪章写入计划（幂等；只返回**与现有设置不同**的步骤）。

    :param existing: ``GET /settings`` 的响应；``None`` 视为空设置。
    :param inbox_dir: inbox 目录；``None`` → ``SC_COMPANY_INBOX``/默认目录；
        显式 ``""`` → 跳过 7 个 source 配置（在计划里以 ``body=None`` +
        ``skip="missing_inbox_dir"`` 报告）。
    :param observe: ``True`` 时 eval.mode 写 ``observe``。
    :returns: ``[{"path", "body", "kind"[, "skip"]}]``；``path`` 形如
        ``settings/company`` / ``settings/source:human-chat``，``body`` 是
        PUT 的 ``{value, revision}``。``kind`` ∈ eval/executor/company/policy/source。
    """
    settings: Mapping[str, Any] = existing if isinstance(existing, Mapping) else {}
    steps: list[dict[str, Any]] = []

    existing_eval = _value(settings, "eval")
    eval_value = _eval_value(existing_eval, observe, fresh=_revision(settings, "eval") == 0)
    if eval_value != existing_eval:
        steps.append({
            "path": "settings/eval",
            "body": {"value": eval_value, "revision": _revision(settings, "eval")},
            "kind": "eval",
        })

    existing_executor = _value(settings, "executor")
    executor_value = copy.deepcopy(dict(existing_executor))
    executor_value["rolePresets"] = _merge_role_presets(existing_executor.get("rolePresets"))
    if executor_value != existing_executor:
        steps.append({
            "path": "settings/executor",
            "body": {"value": executor_value, "revision": _revision(settings, "executor")},
            "kind": "executor",
        })

    existing_company = _value(settings, "company")
    company_value = _company_value(existing_company)
    if company_value != existing_company:
        steps.append({
            "path": "settings/company",
            "body": {"value": company_value, "revision": _revision(settings, "company")},
            "kind": "company",
        })

    existing_policy = _value(settings, "policy")
    policy_value = _policy_value(existing_policy)
    if policy_value != existing_policy:
        steps.append({
            "path": "settings/policy",
            "body": {"value": policy_value, "revision": _revision(settings, "policy")},
            "kind": "policy",
        })

    resolved_inbox = resolve_inbox_dir(inbox_dir)
    sources = _sources_map(settings)
    for kind in INBOX_SOURCES:
        path = f"settings/source:{kind}"
        if resolved_inbox is None:
            steps.append({
                "path": path,
                "body": None,
                "kind": "source",
                "skip": "missing_inbox_dir",
            })
            continue
        instance = sources.get(kind)
        if not isinstance(instance, Mapping):
            instance = {}
        if instance.get("installed") is False:
            steps.append({
                "path": path,
                "body": None,
                "kind": "source",
                "skip": "source_not_installed",
            })
            continue
        if _source_unchanged(instance, resolved_inbox):
            continue
        value = _source_value(instance)
        steps.append({
            "path": path,
            "body": {
                "value": {
                    "enabled": True,
                    "config": _source_config(value.get("config"), resolved_inbox),
                },
                "revision": instance.get("revision", 0) if instance else 0,
            },
            "kind": "source",
        })
    return steps


def _safe_plan(
    settings: Mapping[str, Any],
    *,
    inbox_dir: object,
    observe: bool,
) -> list[dict[str, Any]] | dict[str, str]:
    """``plan_charter`` 的兜底包装：异常时返回 ``{"error": ...}`` 而不是抛出。"""
    try:
        return plan_charter(settings, inbox_dir=inbox_dir, observe=observe)
    except Exception as exc:  # noqa: BLE001 - 计划失败也要给出可读结果
        LOGGER.warning("公司宪章计划计算失败：%s", exc)
        return {"error": str(exc)[:300]}


def _summary(steps: list[dict[str, Any]]) -> dict[str, int]:
    """宪章规模摘要（rules/books/sources 是**目标**数量，便于前端展示）。
    ``sources_applied``/``sources_skipped`` 才是本次实际写入/跳过的 source 数。
    """
    applied_sources = sum(
        1 for step in steps
        if step.get("kind") == "source"
        and step.get("status") in (None, "ok", "planned")
    )
    skipped_sources = sum(
        1 for step in steps
        if step.get("kind") == "source" and step.get("status") == "skipped"
    )
    return {
        "rules": len(RULES),
        "books": len(BOOKS),
        "departments": len(DEPARTMENTS),
        "sources": len(INBOX_SOURCES),
        "sources_applied": applied_sources,
        "sources_skipped": skipped_sources,
        "steps": len(steps),
    }


def _unreachable(reason: str, base: str | None, error: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "applied": False,
        "runtime_ready": False,
        "reason": reason,
        "runtime_base": base,
        "steps": [],
        "summary": {"rules": 0, "books": 0, "departments": 0,
                    "sources": 0, "sources_skipped": 0, "steps": 0},
    }
    if error:
        result["error"] = error
    return result


def apply_charter(
    config: object = None,
    *,
    fetch: Callable[[str], Mapping[str, Any]] | None = None,
    put: Callable[[str, object], Any] | None = None,
    inbox_dir: object = None,
    dry_run: bool = False,
    observe: bool = False,
) -> dict[str, Any]:
    """把宪章写进运行时（幂等合并；失败返回结果、不抛异常）。

    :param config: 运行时基址/配置（见 :func:`runtime_base`）。
    :param fetch: 注入的 GET（签名 ``fetch(path) -> mapping``；path 为
        ``/orchestrator/api/settings``）；默认 urllib。
    :param put: 注入的 PUT（签名 ``put(path, body)``；path 形如
        ``settings/company``）；默认 urllib。
    :param inbox_dir: inbox 目录；``None`` → env/默认；``""`` → 跳过 source。
    :param dry_run: 只计算并返回计划，不发 PUT。
    :param observe: eval.mode 写 ``observe``（脚本 ``--observe``）。
    :returns: ``{applied, runtime_ready, steps, summary, ...}``；
        运行时不可达 → ``reason="runtime_unreachable"``。
    """
    base = runtime_base(config)
    if base is None:
        return _unreachable("runtime_unreachable", None, "无法解析运行时端口")

    settings_fetch = fetch if fetch is not None else (lambda path: _http_get_json(base, path))
    settings_put = put if put is not None else (lambda path, body: _http_put_json(base, path, body))

    try:
        settings = settings_fetch(SETTINGS_PATH)
    except Exception as exc:  # noqa: BLE001 - 运行时未起是正常首启状态
        LOGGER.info("公司宪章：运行时不可达（%s）", exc)
        return _unreachable("runtime_unreachable", base, str(exc)[:300])
    if not isinstance(settings, Mapping):
        return _unreachable("runtime_unreachable", base, "settings 响应不是 JSON 对象")

    plan = _safe_plan(settings, inbox_dir=inbox_dir, observe=observe)
    if isinstance(plan, dict):  # 计划失败（异常形态的 existing）
        return {
            "applied": False,
            "runtime_ready": True,
            "runtime_base": base,
            "reason": "plan_failed",
            "error": plan.get("error"),
            "steps": [],
            "summary": _summary([]),
        }
    resolved = resolve_inbox_dir(inbox_dir)
    has_source_steps = any(
        item.get("kind") == "source" and item.get("body") is not None for item in plan
    )
    if not dry_run and resolved is not None and has_source_steps:
        # Source 首次轮询要求目录存在；写入前尽力创建（失败不阻塞 PUT）。
        try:
            Path(resolved).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOGGER.warning("无法创建 inbox 目录 %s: %s", resolved, exc)

    steps: list[dict[str, Any]] = []
    failed = 0
    for item in plan:
        path = str(item.get("path"))
        kind = str(item.get("kind") or "")
        body = item.get("body")
        if body is None:
            steps.append({
                "path": path,
                "kind": kind,
                "status": "skipped",
                "reason": item.get("skip") or "skipped",
            })
            continue
        if dry_run:
            steps.append({"path": path, "kind": kind, "status": "planned"})
            continue
        try:
            settings_put(path, body)
        except Exception as exc:  # noqa: BLE001 - 单步失败继续其余步骤
            failed += 1
            steps.append({"path": path, "kind": kind, "status": "failed",
                          "error": str(exc)[:300]})
            continue
        steps.append({"path": path, "kind": kind, "status": "ok"})

    summary = _summary(steps)
    result: dict[str, Any] = {
        "applied": (not dry_run) and failed == 0,
        "runtime_ready": True,
        "runtime_base": base,
        "steps": steps,
        "summary": summary,
    }
    if dry_run:
        result["dry_run"] = True
    if failed:
        result["reason"] = "steps_failed"
    return result


def charter_status(
    config: object = None,
    *,
    fetch: Callable[[str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """运行时可达 + 宪章关键配置齐全 → ``{configured, runtime_ready, missing, runtime_base}``。

    关键配置：9 条规则、3 个资金簿、7 个 source ``enabled``、cadence 非空。
    （rolePresets/roleRoles/departments 是 plan 的写入项，不作为"未配置"判据。）
    """
    base = runtime_base(config)
    if base is None:
        return {
            "configured": False,
            "runtime_ready": False,
            "missing": ["runtime_unreachable"],
            "runtime_base": None,
        }
    settings_fetch = fetch if fetch is not None else (lambda path: _http_get_json(base, path))
    try:
        settings = settings_fetch(SETTINGS_PATH)
    except Exception as exc:  # noqa: BLE001 - 未启动是可报告状态
        LOGGER.debug("公司宪章状态：运行时不可达（%s）", exc)
        return {
            "configured": False,
            "runtime_ready": False,
            "missing": ["runtime_unreachable"],
            "runtime_base": base,
        }
    if not isinstance(settings, Mapping):
        return {
            "configured": False,
            "runtime_ready": False,
            "missing": ["runtime_unreachable"],
            "runtime_base": base,
        }

    missing: list[str] = []
    policy = _value(settings, "policy")
    raw_rules = policy.get("rules")
    rule_ids = {
        str(rule.get("id"))
        for rule in raw_rules
        if isinstance(rule, Mapping)
    } if isinstance(raw_rules, (list, tuple)) else set()
    for rule_id in RULES:
        if rule_id["id"] not in rule_ids:
            missing.append(f"rules:{rule_id['id']}")

    company = _value(settings, "company")
    raw_books = company.get("books")
    book_ids = {
        str(book.get("id"))
        for book in raw_books
        if isinstance(book, Mapping)
    } if isinstance(raw_books, (list, tuple)) else set()
    for book in BOOKS:
        if book["id"] not in book_ids:
            missing.append(f"books:{book['id']}")

    sources = _sources_map(settings)
    for kind in INBOX_SOURCES:
        instance = sources.get(kind)
        if not isinstance(instance, Mapping):
            missing.append(f"sources:{kind}")
            continue
        # 面板读回的 source 条目把值包在 ``value`` 里（``{value:{enabled,config}}``），
        # 而 PUT body 用同名字段；两种形状都要认，否则刚同步完状态会误报未配置。
        value = _source_value(instance)
        if instance.get("installed") is False or value.get("enabled") is not True:
            missing.append(f"sources:{kind}")

    cadence = company.get("cadence")
    if not isinstance(cadence, (list, tuple)) or not cadence:
        missing.append("cadence")

    return {
        "configured": not missing,
        "runtime_ready": True,
        "missing": missing,
        "runtime_base": base,
    }


def _runtime_state_ready(state: object) -> bool:
    if not isinstance(state, Mapping):
        return False
    health = state.get("health")
    if not isinstance(health, Mapping):
        return False
    runtime = health.get("runtime")
    if not isinstance(runtime, Mapping):
        return False
    return runtime.get("state") == "ready"


def wait_and_apply(
    config: object = None,
    *,
    timeout: float = 180.0,
    interval: float = 3.0,
    apply: Callable[..., Mapping[str, Any]] | None = None,
    inbox_dir: object = None,
) -> dict[str, Any]:
    """轮询 ``/state`` 到 ``health.runtime.state == "ready"`` 后 apply。

    Flask 启动线程用：不阻塞 API 启动；超时返回 ``applied=False,
    reason="runtime_not_ready"``（不调用 apply）。结果同时写入进程内
    "最近一次 apply"状态供 ``GET /api/company/first-run`` 读取。

    ``apply`` 默认在调用时解析 :func:`apply_charter`（而不是绑定默认参数），
    便于测试/调用方替换模块级函数。
    """
    runner = apply if apply is not None else globals()["apply_charter"]
    base = runtime_base(config)
    if base is None:
        result = _unreachable("runtime_unreachable", None, "无法解析运行时端口")
        record_apply(result)
        return result

    deadline = time.monotonic() + max(float(timeout), 0.0)
    sleep_seconds = max(float(interval), 0.0)
    while True:
        try:
            state = _fetch_state(base)
        except Exception:  # noqa: BLE001 - 运行时还没起是预期状态
            state = None
        if _runtime_state_ready(state):
            break
        if time.monotonic() >= deadline:
            result = _unreachable("runtime_not_ready", base, "等待运行时 ready 超时")
            result["runtime_ready"] = False
            record_apply(result)
            return result
        time.sleep(sleep_seconds)

    if inbox_dir is None:
        result = dict(runner(config))
    else:
        result = dict(runner(config, inbox_dir=inbox_dir))
    record_apply(result)
    return result


# ══════════════════════════════════════════════════════════════════
# 4) 进程内"最近一次 apply"（供 Flask 端点读取）
# ══════════════════════════════════════════════════════════════════
_STATE_LOCK = threading.Lock()
_LAST_APPLY: dict[str, Any] | None = None


def record_apply(result: object) -> dict[str, Any]:
    """记录最近一次 apply 结果（深拷贝；供 GET first-run 展示）。"""
    global _LAST_APPLY
    if isinstance(result, Mapping):
        payload = copy.deepcopy(dict(result))
    else:
        payload = {"applied": False, "reason": "invalid_result"}
    with _STATE_LOCK:
        _LAST_APPLY = payload
    return copy.deepcopy(payload)


def last_apply() -> dict[str, Any] | None:
    """最近一次 apply 结果；进程内从未跑过 → ``None``。"""
    with _STATE_LOCK:
        return copy.deepcopy(_LAST_APPLY)


def reset_state_for_tests() -> None:
    """清空进程内状态（测试用）。"""
    global _LAST_APPLY
    with _STATE_LOCK:
        _LAST_APPLY = None
