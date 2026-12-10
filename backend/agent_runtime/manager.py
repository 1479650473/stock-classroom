"""RuntimeManager：dsh 运行时子进程的生命周期与 profile 配置管理。

对外能力：``status`` / ``start`` / ``stop`` / ``restart`` / ``wait_ready`` /
``ensure_profile`` / ``health_summary`` / ``tail_log``，以及 Q5 的
``backup_state`` / ``upgrade`` / ``rollback``（状态库备份、升级编排、回滚）。

约定：
- 状态写 ``<state_dir>/runtime.json``，只含 ``pid/port/started_at/profile/dsh_home``，
  不写任何密钥、也不写子进程环境变量。
- 模型凭据默认从**本运行时 home** 的 ``.credentials.yaml`` 读取（与桌面发行版
  DSH 的 ``~/.dsh`` 隔离；首次启动只读复制其中的 ``DEEPSEEK_API_KEY``），只作为
  环境变量注入子进程；不落日志、不落状态文件、不进异常信息。本产品只用 API Key，
  不登录、不使用账户；运行时会清理本 home 内残留的账户授权记录
  （见 :mod:`.credential_cleanup`），**绝不修改**用户桌面的 DSH 凭据。
- ``start()`` 立即返回（返回时 usually 还未就绪），需要就绪请调用 ``wait_ready()``。
- 升级/回滚只编排三件事：备份状态库 → 调用外部命令/回调 → 写 ``upgrades.jsonl``
  审计；替换运行时二进制由 ``scripts/build_agent_runtime.py`` 负责（原子换目录），
  本模块只负责状态库的备份与回滚。
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import health, process
from .config import CredentialError, REPO_ROOT, RuntimeConfig, read_model_key
from .credential_cleanup import purge_account_credentials
from .model_config import ModelSettings, env_for_providers, load_settings

logger = logging.getLogger(__name__)

#: `dsh plugin add link:` 的超时（秒）：首次安装会跑 pnpm，冷缓存下较慢。
_BUNDLE_INSTALL_TIMEOUT = 300.0

#: dsh 启动时打印的 Web UI 地址带一次性会话 token；日志对外展示前必须脱敏。
_TOKEN_RE = re.compile(r"(token=)[A-Za-z0-9_\-]+")

#: dsh 启动日志里的 Web 面板地址（带一次性会话 token）。
#: ``panel_url()`` 只做只读提取、保留完整 token；对外展示仍必须脱敏。
_PANEL_LINE_MARKER = "dsh web:"
_PANEL_URL_RE = re.compile(
    r"dsh web:\s+http://(?P<host>[^/\s:]+):(?P<port>\d{1,5})/\?token=(?P<token>\S+)\s*$"
)
_PANEL_HOST = "127.0.0.1"
_PANEL_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]+")
#: 面板地址只会出现在启动日志末尾；尾窗上限 256KB，避免整文件读入内存。
_PANEL_TAIL_BYTES = 256 * 1024

#: dsh-superagent 的 orchestrator 状态库文件名（位于 ``state_dir``）。
DATABASE_FILENAME = "orchestrator.sqlite"
#: 状态库备份目录（位于 ``state_dir`` 下）。
BACKUP_DIRNAME = "backups"
#: 升级/回滚审计文件（JSON Lines，每行一条）。
AUDIT_FILENAME = "upgrades.jsonl"
#: 升级默认超时（秒）：整包复制 + 校验在冷盘上可能较慢。
DEFAULT_UPGRADE_TIMEOUT = 1800.0



def _redact(text: str) -> str:
    """把日志里的会话 token 换成 ``token=***``；不改变其余内容。"""
    return _TOKEN_RE.sub(r"\1***", text)

#: profile patch 里被本模块托管的两个“来源”插件：本地模式禁用。
DISABLED_SOURCES: tuple[str, ...] = ("dsh-superagent-github", "dsh-superagent-feishu")

_PATCH_COMMENTS: tuple[str, ...] = (
    "# quant-company 运行时配置（由 backend/agent_runtime 生成）：",
    "# - webserver 固定本机回环 host/port（port 每次启动自动对齐）",
    "# - dsh-superagent.stateDir 指向运行状态目录（数据库/锁/worker/git 配置）",
    "# - 本地部署：禁用 GitHub / Feishu 两个来源",
)
_EMPTY_YAML_TOKENS = ("[]", "null", "~")
_PROBE_TIMEOUT = 2.0
_STATUS_PROBE_TIMEOUT = 0.75
_READY_POLL_INTERVAL = 0.25
_APP_ARGS: tuple[str, ...] = ("--no-open",)


class ManagerError(RuntimeError):
    """运行时管理操作失败。"""


class ProfileError(ManagerError):
    """profile 的创建/配置写入失败。"""


class BackupError(ManagerError):
    """运行时状态库备份失败（库不存在、损坏或写不进去）。"""


class RollbackError(ManagerError):
    """回滚失败（备份缺失/损坏、运行时停不下来或数据库无法替换）。"""


class UpgradeError(ManagerError):
    """升级失败；:attr:`result` 携带备份路径与已完成的审计信息。"""

    def __init__(self, message: str, result: "UpgradeResult | None" = None) -> None:
        super().__init__(message)
        self.result = result


def _unlink_quietly(path: Path) -> None:
    """删除文件；不存在或删不掉都不抛（临时文件清理用）。"""
    try:
        path.unlink()
    except OSError:
        pass


def _integrity_problem(path: Path) -> str | None:
    """只读执行 ``PRAGMA integrity_check``；通过返回 ``None``，否则返回问题描述。

    备份文件是独立快照（不含 ``-wal``/``-shm``），因此用 ``immutable=1`` 打开：
    既不创建边车文件、也不会让 SQLite 尝试恢复日志。
    """
    resolved = Path(path).resolve()
    try:
        conn = sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as exc:
        return f"无法打开：{exc}"
    try:
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error as exc:
            return f"无法校验：{exc}"
    finally:
        conn.close()
    if not row:
        return "integrity_check 无结果"
    text = str(row[0]).strip()
    return None if text.lower() == "ok" else text


def _normalize_runtime_source(source: Path) -> Path:
    """把 ``runtime_source`` 归一到含 ``lib/bin.js`` 的 dsh 包目录。

    接受三种写法：dsh 包目录、便携运行时的 ``dsh`` 子目录、便携运行时根目录
    （``<root>/dsh/lib/bin.js``）。都不匹配时抛 :class:`UpgradeError`。
    """
    path = Path(source).expanduser()
    if not path.is_dir():
        raise UpgradeError(f"运行时来源不是目录：{path}")
    for candidate in (path, path / "dsh", path / "node_modules" / "@deepseek-ai" / "dsh"):
        if (candidate / "lib" / "bin.js").is_file():
            return candidate
    raise UpgradeError(f"运行时来源里没有 lib/bin.js：{path}")


@dataclass(slots=True)
class RuntimeStatus:
    """运行时状态快照。"""

    running: bool
    pid: int | None
    port: int
    ready: bool
    detail: str | None
    log_file: Path
    started_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self.pid,
            "port": self.port,
            "ready": self.ready,
            "detail": self.detail,
            "log_file": str(self.log_file),
            "started_at": self.started_at,
        }


@dataclass(slots=True)
class UpgradeResult:
    """一次升级尝试的结果（成功与失败都带备份路径与审计文件）。"""

    ok: bool
    runtime_source: str | None
    backup_path: Path | None
    audit_file: Path
    returncode: int | None = None
    detail: str | None = None
    rolled_back: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "runtime_source": self.runtime_source,
            "backup_path": None if self.backup_path is None else str(self.backup_path),
            "audit_file": str(self.audit_file),
            "returncode": self.returncode,
            "detail": self.detail,
            "rolled_back": self.rolled_back,
        }


# ---------------------------------------------------------------------------
# profile patch（cordis.patch.yml）文本工具：零第三方 YAML 依赖的定点编辑
# ---------------------------------------------------------------------------
def _split_patch_entries(text: str) -> tuple[list[str], list[list[str]]]:
    """把 patch 文本拆成（文件头注释, 顶层条目块列表）。"""
    prefix: list[str] = []
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("- "):
            if current is not None:
                blocks.append(current)
            current = [line]
        elif current is None:
            prefix.append(line)
        else:
            current.append(line)
    if current is not None:
        blocks.append(current)
    return prefix, blocks


def _entry_id(block: Sequence[str]) -> str | None:
    for line in block[:4]:
        match = re.match(r"^- id:\s*(\S+)\s*$", line)
        if match is not None:
            return match.group(1)
    return None


def _yaml_scalar(value: object) -> str:
    text = str(value)
    if not text or any(char in text for char in ":#'\"") or text[0] in "-?&*!|>%@`":
        return "'" + text.replace("'", "''") + "'"
    return text


def _insertion_index(block: Sequence[str]) -> int:
    """追加键值时插在尾部注释/空行之前。"""
    index = len(block)
    while index > 1:
        line = block[index - 1]
        if line.strip() and not line.lstrip().startswith("#"):
            break
        index -= 1
    return index


def _upsert_nested(block: list[str], section: str, key: str, value: str) -> None:
    """在 ``- id: x`` 条目内更新 ``section.key``（不存在则补 section 与键）。"""
    id_index = next(
        (index for index, line in enumerate(block) if re.match(r"^- id:", line)), 0
    )
    section_line = f"  {section}:"
    start = next(
        (index for index, line in enumerate(block) if line.rstrip() == section_line),
        None,
    )
    if start is None:
        block[id_index + 1 : id_index + 1] = [section_line, f"    {key}: {value}"]
        return

    end = len(block)
    for index in range(start + 1, len(block)):
        line = block[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= 2:
            end = index
            break

    pattern = re.compile(rf"^    {re.escape(key)}\s*:")
    for index in range(start + 1, end):
        if pattern.match(block[index]):
            block[index] = f"    {key}: {value}"
            return
    block.insert(end, f"    {key}: {value}")


def _upsert_top(block: list[str], key: str, value: str) -> None:
    pattern = re.compile(rf"^  {re.escape(key)}\s*:")
    for index, line in enumerate(block):
        if pattern.match(line):
            block[index] = f"  {key}: {value}"
            return
    block.insert(_insertion_index(block), f"  {key}: {value}")


def _webserver_block(host: str, port: int) -> list[str]:
    return [
        "- id: webserver",
        "  config:",
        f"    host: {_yaml_scalar(host)}",
        f"    port: {int(port)}",
    ]


def _superagent_block(state_dir: str) -> list[str]:
    return ["- id: dsh-superagent", "  config:", f"    stateDir: {_yaml_scalar(state_dir)}"]


def _disabled_block(source: str) -> list[str]:
    return [f"- id: {source}", "  disabled: true"]


#: 引擎账户插件安全禁用：本产品只用 API Key，不登录、不使用账户。
#: DSH base profile 内含这些账户插件，patch 只能 ``disabled: true``，不能删除。
DISABLED_ACCOUNT_ENTRIES: tuple[str, ...] = (
    "deepseek-account",
    "llm-deepseek-account",
    # 账户路由禁用后 account-controller 仍等待 deepseekAccount 服务，持续 pending 噪音；一并禁用。
    "account-controller",
)
#: 内置 provider（deepseek-api）落在 DSH 的直连 Messages 条目上。
DEEPSEEK_ENTRY_ID = "llm-deepseek"
#: DSH 引擎内置 DeepSeek API provider 的**路由 id**（插件硬编码 ``deepseek-official``）。
#: 本产品对用户展示/配置的 id 是 ``deepseek-api``；写 patch 的默认模型时必须映射成
#: 引擎 id，否则 ``agent-default-model`` 找不到路由。
DEEPSEEK_ENGINE_PROVIDER_ID = "deepseek-official"
#: 自定义 provider 落在多提供方适配器条目上。
PI_AI_ENTRY_ID = "llm-pi-ai"
#: 默认模型条目。
DEFAULT_MODEL_ENTRY_ID = "agent-default-model"
#: profile patch 的备份文件名（只保留 1 份）。
PATCH_BACKUP_SUFFIX = ".bak"


#: profile patch 里由本模块托管的领域 MCP 客户端行。
MCP_ENTRY_ID = "mcp-stock-classroom"


def _mcp_block(config: RuntimeConfig) -> list[str] | None:
    """领域 MCP 服务器的 ``mcp-client`` 行；未配置命令时返回 None（不写这一行）。

    注意：profile 的 web 模板没有 ``mcp-client`` 行，**新增**行必须放进 ``insert:`` 列表；
    写成顶层 ``- id: ... name: ...`` 会被 dsh 当成对未知条目的覆盖（patch: entry not found）。
    """
    command = list(config.mcp_server_command or [])
    if not command:
        return None
    block = [
        "- insert:",
        f"    - id: {MCP_ENTRY_ID}",
        "      name: '@deepseek-ai/dsh-mcp-client'",
        "      config:",
        f"        serverName: {_yaml_scalar(config.mcp_server_name)}",
        "        transport: stdio",
        f"        command: {_yaml_scalar(command[0])}",
    ]
    if len(command) > 1:
        block.append("        args:")
        block.extend(f"          - {_yaml_scalar(argument)}" for argument in command[1:])
    if config.mcp_server_cwd is not None:
        block.append(f"        cwd: {_yaml_scalar(Path(config.mcp_server_cwd).as_posix())}")
    block.append("        toolCallTimeoutMs: 120000")
    if config.mcp_server_env:
        block.append("        env:")
        for name in sorted(config.mcp_server_env):
            block.append(f"          {name}: {_yaml_scalar(config.mcp_server_env[name])}")
    return block


def _is_mcp_block(block: Sequence[str]) -> bool:
    """True when this patch entry is (or already carries) the managed MCP row."""
    return any(MCP_ENTRY_ID in line for line in block)


def _render_patch(prefix: Sequence[str], blocks: Sequence[Sequence[str]]) -> str:
    body = "\n\n".join("\n".join(block).rstrip("\n") for block in blocks)
    head = "\n".join(prefix).strip("\n")
    text = "\n\n".join(part for part in (head, body) if part)
    return text.rstrip("\n") + "\n"


def _merge_patch(text: str, *, host: str, port: int, state_dir: str, mcp_block: Sequence[str] | None = None) -> str:
    """在既有 patch 上更新 host/port/stateDir、两个来源的禁用项与 MCP 行，其余原样保留。"""
    prefix, blocks = _split_patch_entries(text)
    prefix = [line for line in prefix if line.strip() not in _EMPTY_YAML_TOKENS]
    present = {_entry_id(block) for block in blocks}
    has_mcp = any(_is_mcp_block(block) for block in blocks)

    for index, block in enumerate(blocks):
        entry = _entry_id(block)
        if entry == "webserver":
            _upsert_nested(block, "config", "host", _yaml_scalar(host))
            _upsert_nested(block, "config", "port", str(int(port)))
        elif entry == "dsh-superagent":
            _upsert_nested(block, "config", "stateDir", _yaml_scalar(state_dir))
        elif entry in DISABLED_SOURCES:
            _upsert_top(block, "disabled", "true")
        elif _is_mcp_block(block) and mcp_block is not None:
            # 整块替换：insert 列表的嵌套结构不适合逐行 upsert。
            blocks[index] = list(mcp_block)

    if "webserver" not in present:
        blocks.append(_webserver_block(host, port))
    if "dsh-superagent" not in present:
        blocks.append(_superagent_block(state_dir))
    for source in DISABLED_SOURCES:
        if source not in present:
            blocks.append(_disabled_block(source))
    if mcp_block is not None and not has_mcp:
        blocks.append(list(mcp_block))

    if not prefix:
        prefix = list(_PATCH_COMMENTS) + [""]
    return _render_patch(prefix, blocks)


# ---------------------------------------------------------------------------
# 模型配置 → profile patch（API Key 多 provider）
# ---------------------------------------------------------------------------
def _section_bounds(block: Sequence[str], section: str) -> tuple[int, int] | None:
    """``section:`` 的块式写法边界 ``(行索引, 子行结束索引)``；不存在/非块式返回 None。"""
    section_line = f"  {section}:"
    start = next(
        (index for index, line in enumerate(block) if line.rstrip() == section_line),
        None,
    )
    if start is None:
        return None
    end = len(block)
    for index in range(start + 1, len(block)):
        line = block[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= 2:
            end = index
            break
    # 尾部空行/注释不属于本节，插入点要留在它们之前。
    while end > start + 1 and (
        not block[end - 1].strip() or block[end - 1].lstrip().startswith("#")
    ):
        end -= 1
    return start, end


def _ensure_section(block: list[str], section: str) -> tuple[int, int]:
    """拿到 ``section:`` 的块式边界；缺失时补一行，流式写法（``config: {...}``）转块式。"""
    bounds = _section_bounds(block, section)
    if bounds is not None:
        return bounds

    id_index = next(
        (index for index, line in enumerate(block) if re.match(r"^- id:", line)), 0
    )
    pattern = re.compile(rf"^  {re.escape(section)}\s*:")
    for index, line in enumerate(block):
        if pattern.match(line):
            # `config: {...}` / `config: null`：改成块式（值由后续 upsert 重建）。
            block[index] = f"  {section}:"
            return index, index + 1
    block[id_index + 1 : id_index + 1] = [f"  {section}:"]
    return id_index + 1, id_index + 2


def _nested_value_bounds(
    block: Sequence[str], start: int, end: int, key: str
) -> tuple[int, int] | None:
    """``section`` 内某个 4 空格键的整段值边界（含块列表/映射的续行）。"""
    pattern = re.compile(rf"^    {re.escape(key)}\s*:")
    for index in range(start + 1, end):
        if not pattern.match(block[index]):
            continue
        stop = index + 1
        while stop < end:
            candidate = block[stop]
            if not candidate.strip():
                break
            indent = len(candidate) - len(candidate.lstrip(" "))
            if indent <= 4:
                break
            stop += 1
        return index, stop
    return None


def _upsert_nested_block(
    block: list[str], section: str, key: str, lines: Sequence[str]
) -> None:
    """把 ``section.key`` 的整段值替换成 ``lines``（``lines[0]`` 含 ``    key:``）。"""
    start, end = _ensure_section(block, section)
    span = _nested_value_bounds(block, start, end, key)
    if span is None:
        block[end:end] = list(lines)
        return
    block[span[0] : span[1]] = list(lines)


def _remove_nested_block(block: list[str], section: str, key: str) -> None:
    """删掉 ``section.key`` 整段值；section 或键不存在时什么都不做。"""
    bounds = _section_bounds(block, section)
    if bounds is None:
        return
    span = _nested_value_bounds(block, bounds[0], bounds[1], key)
    if span is not None:
        del block[span[0] : span[1]]


def _models_yaml(provider) -> str:
    """models 目录的 YAML flow 值（JSON 是合法 YAML，单行且转义由 json 负责）。"""
    entries: list[dict[str, object]] = []
    for model in provider.models:
        item: dict[str, object] = {"id": model.id}
        if model.name:
            item["name"] = model.name
        if model.context_window:
            item["contextWindow"] = int(model.context_window)
        entries.append(item)
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


def _deepseek_config_lines(provider) -> list[str]:
    lines = [f"    apiKeyEnv: {_yaml_scalar(provider.api_key_env)}"]
    if provider.base_url:
        lines.append(f"    baseURL: {_yaml_scalar(provider.base_url)}")
    if provider.models:
        lines.append(f"    models: {_models_yaml(provider)}")
    return lines


def _pi_ai_provider_lines(provider) -> list[str]:
    lines = [f"      {provider.id}:"]
    if provider.display_name:
        lines.append(f"        displayName: {_yaml_scalar(provider.display_name)}")
    lines.append(f"        api: {_yaml_scalar(provider.api)}")
    if provider.base_url:
        lines.append(f"        baseURL: {_yaml_scalar(provider.base_url)}")
    if provider.api_key_env:
        lines.append(f"        apiKeyEnv: {_yaml_scalar(provider.api_key_env)}")
    if provider.models:
        lines.append(f"        models: {_models_yaml(provider)}")
    return lines


def _merge_model_settings(text: str, settings: ModelSettings) -> str:
    """把模型配置合并进 patch 文本（纯函数，幂等）。

    四步（按交付契约）：

    1. 引擎账户插件（``deepseek-account`` / ``llm-deepseek-account`` /
       ``account-controller``）写 ``disabled: true``：本产品只用 API Key，
       不登录、不使用账户，保留条目里的其它内容；
    2. 内置 provider → ``llm-deepseek`` 的 ``config.apiKeyEnv / baseURL / models``，
       只在 settings 里 baseURL 非空时写 baseURL，否则删掉旧值；
    3. 非内置 provider → ``llm-pi-ai`` 的 ``config.providers``（内置不写入）；
       没有自定义 provider 时整条移除；
    4. ``agent-default-model`` → ``config.provider / config.model``。
    """
    prefix, blocks = _split_patch_entries(text)
    prefix = [line for line in prefix if line.strip() not in _EMPTY_YAML_TOKENS]
    blocks = [list(block) for block in blocks]

    builtin = next((provider for provider in settings.providers if provider.builtin), None)
    custom = [provider for provider in settings.providers if not provider.builtin]
    # 本产品对用户展示的内置 provider id (deepseek-api) ≠ DSH 引擎路由 id
    # (deepseek-official)。写进 patch 的默认模型必须用引擎 id，否则运行时找不到路由。
    engine_default_provider = settings.default_provider
    if builtin is not None and settings.default_provider == builtin.id:
        engine_default_provider = DEEPSEEK_ENGINE_PROVIDER_ID

    # 1) 引擎账户插件安全禁用（保留条目其它内容）。
    for entry in DISABLED_ACCOUNT_ENTRIES:
        index = next(
            (i for i, block in enumerate(blocks) if _entry_id(block) == entry), None
        )
        if index is None:
            blocks.append([f"- id: {entry}", "  disabled: true"])
        else:
            _upsert_top(blocks[index], "disabled", "true")

    # 2) 内置 provider：直连 DeepSeek 条目。
    if builtin is not None:
        index = next(
            (
                i
                for i, block in enumerate(blocks)
                if _entry_id(block) == DEEPSEEK_ENTRY_ID
            ),
            None,
        )
        if index is None:
            blocks.append(
                [f"- id: {DEEPSEEK_ENTRY_ID}", "  config:", *_deepseek_config_lines(builtin)]
            )
        else:
            block = blocks[index]
            _upsert_nested_block(
                block,
                "config",
                "apiKeyEnv",
                [f"    apiKeyEnv: {_yaml_scalar(builtin.api_key_env)}"],
            )
            if builtin.base_url:
                _upsert_nested_block(
                    block,
                    "config",
                    "baseURL",
                    [f"    baseURL: {_yaml_scalar(builtin.base_url)}"],
                )
            else:
                _remove_nested_block(block, "config", "baseURL")
            if builtin.models:
                _upsert_nested_block(
                    block, "config", "models", [f"    models: {_models_yaml(builtin)}"]
                )
            else:
                _remove_nested_block(block, "config", "models")

    # 3) 自定义 provider：多提供方适配器条目。
    index = next(
        (i for i, block in enumerate(blocks) if _entry_id(block) == PI_AI_ENTRY_ID), None
    )
    if custom:
        provider_lines: list[str] = ["    providers:"]
        for provider in custom:
            provider_lines.extend(_pi_ai_provider_lines(provider))
        if index is None:
            blocks.append(
                [f"- id: {PI_AI_ENTRY_ID}", "  config:", *provider_lines]
            )
        else:
            _upsert_nested_block(blocks[index], "config", "providers", provider_lines)
    elif index is not None:
        del blocks[index]

    # 4) 默认模型。
    index = next(
        (
            i
            for i, block in enumerate(blocks)
            if _entry_id(block) == DEFAULT_MODEL_ENTRY_ID
        ),
        None,
    )
    if index is None:
        blocks.append(
            [
                f"- id: {DEFAULT_MODEL_ENTRY_ID}",
                "  config:",
                f"    provider: {_yaml_scalar(engine_default_provider)}",
                f"    model: {_yaml_scalar(settings.default_model)}",
            ]
        )
    else:
        block = blocks[index]
        _upsert_nested_block(
            block,
            "config",
            "provider",
            [f"    provider: {_yaml_scalar(engine_default_provider)}"],
        )
        _upsert_nested_block(
            block,
            "config",
            "model",
            [f"    model: {_yaml_scalar(settings.default_model)}"],
        )

    if not prefix:
        prefix = list(_PATCH_COMMENTS) + [""]
    return _render_patch(prefix, blocks)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _summary_detail(summary: Mapping[str, Any]) -> str | None:
    detail = summary.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    state = summary.get("runtime_state")
    if state:
        return f"runtime: {state}"
    return None


class RuntimeManager:
    """管理一个 dsh 运行时子进程（幂等、单实例假设）。"""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self._handle: process.ProcessHandle | None = None

    # -- 状态 -------------------------------------------------------------
    def status(self, probe: bool = True) -> RuntimeStatus:
        """读取状态文件 + 存活检测（可选探管理 API）；不创建任何目录。"""
        state = self._read_state() or {}
        pid = _as_int(state.get("pid"))
        port = _as_int(state.get("port")) or self.config.port
        started_at = state.get("started_at")
        if not isinstance(started_at, str):
            started_at = None

        if pid is not None and self._handle is not None and self._handle.pid == pid:
            self._handle.poll()

        running = pid is not None and process.is_alive(pid)
        ready = False
        detail: str | None = None

        if running:
            if probe:
                errors: list[str] = []
                summary = self._try_health(
                    port=port, timeout=_STATUS_PROBE_TIMEOUT, errors=errors
                )
                if summary is None:
                    detail = "进程存活，但管理 API 不可用"
                    if errors:
                        detail = f"{detail}：{errors[0]}"
                else:
                    ready = bool(summary.get("ready"))
                    detail = None if ready else _summary_detail(summary)
        else:
            detail = (
                f"状态文件中的进程 {pid} 已不存在"
                if pid is not None
                else "未启动（无 runtime.json）"
            )
            if probe:
                summary = self._try_health(
                    port=self.config.port if pid is None else port,
                    timeout=_STATUS_PROBE_TIMEOUT,
                )
                if summary is not None:
                    running = True
                    pid = None  # 不是本状态文件记录的进程（可能由外部启动）
                    ready = bool(summary.get("ready"))
                    detail = "管理 API 可达，但状态文件缺失或进程已不存在（可能由外部启动）"

        return RuntimeStatus(
            running=running,
            pid=pid,
            port=port,
            ready=ready,
            detail=detail,
            log_file=self.config.log_file,
            started_at=started_at,
        )

    def health_summary(self, timeout: float | None = None) -> dict[str, Any]:
        """直接读管理 API 并返回摘要（失败时抛 :class:`health.HealthError`）。"""
        return health.summary(health.get_state(self.config, timeout=timeout))

    # -- 日志整理（轮转 + 落盘脱敏）--------------------------------------
    def log_housekeeping(self, *, rotate: bool = True, mask: bool = True) -> None:
        """轮转超限日志并脱敏落盘；任何 IO 失败只记 warning，不影响启停。

        - 轮转在 :meth:`start` 前执行（旧进程已退出，文件可安全改名）；
        - 脱敏在 :meth:`stop` 后执行（dsh 启动时打印的 Web UI token 不再长期明文留盘）。
        """
        path = self.config.log_file
        try:
            if mask:
                self.mask_log()
            if rotate:
                self._rotate_log()
        except OSError as exc:  # noqa: PERF203 - 整理失败不能影响主流程
            logger.warning("日志整理失败：%s（%s）", path, type(exc).__name__)

    def mask_log(self) -> bool:
        """把日志文件里的会话 token 脱敏落盘；文件不存在/无需改动返回 ``False``。"""
        path = self.config.log_file
        if not path.is_file():
            return False
        data = path.read_text(encoding="utf-8", errors="replace")
        masked = _redact(data)
        if masked == data:
            return False
        temporary = path.with_name(path.name + ".mask-tmp")
        temporary.write_text(masked, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
        return True

    def _rotate_log(self) -> list[Path]:
        """超过 ``log_max_mb`` 时把日志滚成 ``.1``…``.N``；保留 ``log_keep`` 份。"""
        keep = max(int(self.config.log_keep), 0)
        path = self.config.log_file
        if keep <= 0 or not path.is_file():
            return []
        limit = max(float(self.config.log_max_mb), 0.0) * 1024 * 1024
        if limit > 0 and path.stat().st_size <= limit:
            return []
        for index in range(keep - 1, 0, -1):
            older = path.with_name(f"{path.name}.{index}")
            if older.is_file():
                os.replace(older, path.with_name(f"{path.name}.{index + 1}"))
        newest = path.with_name(f"{path.name}.1")
        os.replace(path, newest)
        extra = path.with_name(f"{path.name}.{keep + 1}")
        if extra.is_file():
            extra.unlink()
        return [newest]

    def tail_log(self, lines: int = 100) -> list[str]:
        """返回日志文件最后 ``lines`` 行；文件不存在返回空列表。"""
        try:
            count = max(int(lines), 0)
        except (TypeError, ValueError):
            count = 100
        if count == 0:
            return []
        path = self.config.log_file
        if not path.is_file():
            return []
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                back = min(size, 256 * 1024)
                stream.seek(size - back)
                data = stream.read()
        except OSError as exc:
            logger.warning("读取日志失败：%s（%s）", path, type(exc).__name__)
            return []
        text = _redact(data.decode("utf-8", errors="replace"))
        content = text.splitlines()
        if back < size and content:
            content = content[1:]  # 丢掉被截断的首行
        return content[-count:]

    def panel_url(self) -> dict | None:
        """从运行时日志提取最新 DSH Web 面板 URL（含一次性会话 token）。

        只读 :attr:`RuntimeConfig.log_file` 的最后 256KB，按行倒序取最后一条
        ``dsh web: http://127.0.0.1:<port>/?token=<token>``；host 必须是
        ``127.0.0.1``、端口必须等于 :attr:`RuntimeConfig.port`、token 只允许
        ``[A-Za-z0-9_-]``。文件不存在、进程未运行、没有该行或任一校验不通过时
        返回 ``None``（不抛异常）。

        返回的 URL **保留完整 token**，仅供本机桌面通道读取并注入驾驶舱 iframe；
        不得写日志/审计，也不得转给 agent/MCP。日志落盘脱敏仍由 :meth:`mask_log`
        在 stop 后负责，本方法不改变既有脱敏行为。
        """
        # 进程不在跑时，日志里的 token 必然属于已失效/已脱敏的旧会话。
        if not self.status(probe=False).running:
            return None

        path = self.config.log_file
        if not path.is_file():
            return None
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                start = max(size - _PANEL_TAIL_BYTES, 0)
                stream.seek(start)
                data = stream.read(_PANEL_TAIL_BYTES)
        except OSError as exc:
            logger.warning("读取运行时日志失败：%s（%s）", path, type(exc).__name__)
            return None

        lines = data.decode("utf-8", errors="replace").splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # 丢掉被尾窗截断的首行

        for line in reversed(lines):
            if _PANEL_LINE_MARKER not in line:
                continue
            match = _PANEL_URL_RE.search(line)
            if match is None:
                return None
            host = match.group("host")
            token = match.group("token")
            if host != _PANEL_HOST:
                return None
            try:
                port = int(match.group("port"))
            except ValueError:
                return None
            if port != int(self.config.port):
                return None
            if _PANEL_TOKEN_RE.fullmatch(token) is None:
                return None
            return {
                # 用校验过的字段重建，避免把日志行里的其它内容带进 URL。
                "url": f"http://{_PANEL_HOST}:{port}/?token={token}",
                "port": port,
                "path": str(path),
            }
        return None

    # -- 生命周期 ---------------------------------------------------------
    def mark_manual_stop(self) -> Path:
        """写 ``<state_dir>/manual-stop``：向看门狗表达“用户手动停止”的意图。

        即使当前没有进程在跑也要写，否则看门狗会把运行时重新拉起来。
        写失败只告警，不让停止流程失败。
        """
        path = self.config.manual_stop_file
        state = self._read_state() or {}
        pid = state.get("pid")
        lines = [
            f"manual stop at {datetime.now().astimezone().isoformat(timespec='seconds')}",
            f"profile={self.config.profile}",
            f"pid={pid if pid is not None else '-'}",
            "",
        ]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines), encoding="utf-8")
            logger.info("已写手动停止标记：%s", path)
        except OSError as exc:
            logger.warning("写手动停止标记失败：%s（%s）", path, type(exc).__name__)
        return path

    def clear_manual_stop(self) -> bool:
        """删除手动停止标记（幂等）；返回是否真的删除了文件。"""
        path = self.config.manual_stop_file
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.warning("删除手动停止标记失败：%s（%s）", path, type(exc).__name__)
            return False
        logger.info("已清除手动停止标记：%s", path)
        return True

    @property
    def manual_stop(self) -> bool:
        """是否处于“用户手动停止”状态（看门狗据此跳过自动启动）。"""
        return self.config.manual_stop_file.exists()

    def health_ok(self) -> bool:
        """运行时进程存活且管理 API 已就绪（复用 :meth:`status` 的探测逻辑）。"""
        status = self.status(probe=True)
        return bool(status.running and status.ready)

    def start(self, force: bool = False) -> RuntimeStatus:
        """启动运行时并写状态文件；立即返回，就绪判定用 :meth:`wait_ready`。

        已在运行（含由外部启动、没有 runtime.json 的实例）时拒绝重复启动，
        避免两个 orchestrator 共享同一个 stateDir。启动成功（含幂等的“已在运行”）
        会删除 ``manual-stop`` 标记，表示用户重新接管自动启动。

        :param force: 已在运行时先停掉再启动；停不掉则抛 :class:`ManagerError`
        """
        current = self.status(probe=True)
        if current.running:
            if not force:
                logger.info("运行时已在运行 pid=%s，未重复启动", current.pid)
                self.clear_manual_stop()
                return replace(current, detail="已在运行，未重复启动")
            if current.pid is None:
                raise ManagerError(
                    "检测到由外部启动的运行时（状态文件里没有对应 pid），"
                    "无法安全停止；请先手动停止占用端口的进程后再 start"
                )
            if not self.stop(manual=False):
                raise ManagerError("已有运行时无法停止，放弃本次启动")

        self.config.ensure_dirs()
        self.log_housekeeping(rotate=True, mask=True)
        if current.pid is not None and not current.running:
            # 上一个实例已死：清掉状态文件与可能残留的锁目录，否则新实例会撞锁。
            self._clear_state()
            self._clear_stale_lock()
        port = process.find_free_port(self.config.host, self.config.port)
        if port != self.config.port:
            logger.info("端口 %s 被占用，改用 %s", self.config.port, port)
            self.config.port = port
        self.ensure_profile()
        missing_bundles = self.missing_bundles()

        command = [*self.config.launcher, self.config.profile, *_APP_ARGS]
        env = self._build_env(include_model_key=True)
        handle = process.spawn(command, env, self.config.dsh_home, self.config.log_file)
        try:
            self._write_state(handle.pid, self.config.port, handle.started_at)
        except OSError:
            logger.error("写状态文件失败，回滚已启动的进程 pid=%s", handle.pid)
            process.terminate_tree(handle.pid, timeout=10.0)
            raise

        self._handle = handle
        # 真正启动成功：清除“手动停止”意图，看门狗恢复自动守护。
        self.clear_manual_stop()
        logger.info(
            "运行时已启动 pid=%s port=%s profile=%s",
            handle.pid,
            self.config.port,
            self.config.profile,
        )
        detail = "已启动，等待管理 API 就绪"
        if missing_bundles:
            detail = (
                "已启动，但 profile 缺少 bundle："
                + ", ".join(missing_bundles)
                + "（管理 API 可能不存在，见日志）"
            )
        return RuntimeStatus(
            running=True,
            pid=handle.pid,
            port=self.config.port,
            ready=False,
            detail=detail,
            log_file=self.config.log_file,
            started_at=handle.started_at,
        )

    def stop(self, timeout: float | None = None, manual: bool = True) -> bool:
        """停止运行时（整棵进程树）并清理状态文件；没有可停的进程返回 ``False``。

        :param manual: 是否为**用户/API 显式**停止。``True`` 时先写
            ``<state_dir>/manual-stop``（即使当前没有进程也写），看门狗看到标记
            就不会再把运行时自动拉起来；``restart()`` / ``upgrade()`` 等内部
            调用必须传 ``False``，否则会留下“手动停止”假象。
        """
        limit = self.config.timeout if timeout is None else float(timeout)
        if manual:
            self.mark_manual_stop()
        state = self._read_state() or {}
        pid = _as_int(state.get("pid"))
        if pid is None:
            if self.config.state_file.exists():
                self._clear_state()
            logger.info("停止：没有记录在案的 pid")
            return False
        if not process.is_alive(pid):
            logger.info("停止：pid=%s 已不存在，清理状态文件", pid)
            self._clear_state()
            self.mask_log()
            return False
        if not process.started_at_matches(pid, state.get("started_at")):
            logger.warning(
                "pid %s 的进程创建时间与状态文件记录的启动时间不符（可能已发生 pid 复用），"
                "拒绝终止并清理状态文件",
                pid,
            )
            self._clear_state()
            return False

        stopped = process.terminate_tree(pid, timeout=limit)
        if stopped:
            self._clear_state()
            self._clear_stale_lock()
            self.mask_log()
            logger.info("运行时已停止 pid=%s", pid)
        else:
            logger.warning("运行时 pid=%s 在 %gs 内未能结束", pid, limit)
        return stopped

    def restart(self, timeout: float | None = None) -> RuntimeStatus:
        """先停（失败不阻塞）再启；内部停止不写 manual-stop 标记。"""
        self.stop(timeout=timeout, manual=False)
        return self.start()

    def wait_ready(self, timeout: float | None = None) -> bool:
        """轮询管理 API 直到 ``ready``；超时或进程退出返回 ``False``。"""
        limit = self.config.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + max(limit, 0.0)
        while True:
            summary = self._try_health(timeout=min(_PROBE_TIMEOUT, max(limit, 0.1)))
            if summary is not None and summary.get("ready"):
                return True
            if time.monotonic() >= deadline:
                return False
            if not self.status(probe=False).running:
                logger.warning("等待就绪期间运行时进程已退出")
                return False
            time.sleep(_READY_POLL_INTERVAL)

    # -- profile ----------------------------------------------------------
    def ensure_profile(self) -> bool:
        """确保 ``$DSH_HOME/profiles/<profile>/cordis.patch.yml`` 存在且已对齐配置。

        首次（profile 目录不存在）用
        ``dsh <profile> --from-default-profile <template> --dump-config`` 生成，
        然后写入 patch；已存在时只更新 host/port、stateDir 与两个来源的禁用项，
        其它条目原样保留。随后 :meth:`apply_model_settings` 按
        ``model_providers.json`` 写模型配置：禁用引擎账户插件（本产品只用 API Key）、
        内置 provider 写 ``llm-deepseek``、自定义 provider 写 ``llm-pi-ai``、
        默认模型写 ``agent-default-model``。

        启动前还会：
        1. 若本运行时 home 下缺少凭据文件，从用户桌面 DSH 的 ``~/.dsh`` 里
           **只读**取出 ``DEEPSEEK_API_KEY`` 复制到本 home（绝不修改用户文件）；
        2. 对本 home 内的凭据文件做幂等去账户化
           （:func:`.credential_cleanup.purge_account_credentials`）；
        两者失败都只记 warning，不影响启动。

        ``web`` 模板不含 ``dsh-superagent`` bundle，patch 里的 ``dsh-superagent*``
        条目会被 dsh 当作未知 id 忽略。配置了 :attr:`RuntimeConfig.bundle_link` 时，
        这里会执行 ``dsh plugin --profile <profile> add link:<dir>`` 把它装进 profile，
        再校验 :meth:`missing_bundles`；没有 bundle_link 才只告警。

        :return: 本次是否新建了 profile
        """
        self.config.dsh_home.mkdir(parents=True, exist_ok=True)
        self._ensure_runtime_credentials()
        self._purge_account_credentials()
        created = False
        if not self.config.profile_dir.is_dir():
            self._provision_profile()
            created = True
        elif not (self.config.profile_dir / "package.json").is_file():
            logger.warning(
                "profile 目录存在但缺少 package.json，可能不完整：%s",
                self.config.profile_dir,
            )
        self._update_patch()
        self.apply_model_settings()

        missing = self._install_bundles()
        if missing:
            logger.warning(
                "profile %s 未声明 bundle：%s；patch 中对应条目会被 dsh 忽略，"
                "管理 API 不会出现。请先用 `dsh plugin --profile %s add <包>` 安装"
                "（或设置 SC_AGENT_RUNTIME_BUNDLE 指向本地 bundle 目录）。",
                self.config.profile,
                ", ".join(missing),
                self.config.profile,
            )
        return created

    @staticmethod
    def _legacy_user_credentials() -> Path:
        """用户桌面发行版 DSH 的凭据文件（**只读**，绝不写）。"""
        return Path.home() / ".dsh" / ".credentials.yaml"

    def _ensure_runtime_credentials(self) -> None:
        """在本运行时 home 下建立独立凭据文件：只复制 ``DEEPSEEK_API_KEY``。

        - 目标路径不在 ``config.dsh_home`` 下（例如测试/外部显式配置）→ 跳过；
        - 目标已存在 → 不动；
        - 从用户 ``~/.dsh/.credentials.yaml`` **只读**读 key，写入
          ``<dsh_home>/.credentials.yaml``（内容只有 version/refs，不含账户记录）；
        - 绝不反写用户文件；失败只告警。
        """
        target = self.config.model_key_file
        try:
            target.relative_to(self.config.dsh_home)
        except ValueError:
            return
        if target.is_file():
            return
        legacy = self._legacy_user_credentials()
        if not legacy.is_file():
            return
        try:
            key = read_model_key(legacy)
        except CredentialError:
            return
        if not key:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                f"version: 1\nrefs:\n  DEEPSEEK_API_KEY: {key}\n",
                encoding="utf-8",
                newline="\n",
            )
            try:
                target.chmod(0o600)
            except OSError:
                pass
            logger.info("已复制模型 API Key 到运行时 home（值不落日志）")
        except OSError as exc:  # noqa: BLE001 - 凭据复制失败不能拖垮启动
            logger.warning("复制模型 API Key 失败：%s（%s）", type(exc).__name__, target)

    def _purge_account_credentials(self) -> None:
        """清除**项目运行时自己的 home** 里残留的账户授权记录。

        **安全边界（重要）**：桌面发行版 DSH 的 ``~/.dsh/.credentials.yaml`` 同时
        承载用户自己的登录状态，本产品只允许读取其中的 ``DEEPSEEK_API_KEY``，
        **绝不修改**该文件；因此这里只在凭据文件确实位于
        ``config.dsh_home`` 之下时才执行清理，否则直接跳过（不写、不备份、不告警）。
        """
        path = self.config.model_key_file
        try:
            path.relative_to(self.config.dsh_home)
        except ValueError:
            # 默认/共享凭据（例如桌面 DSH 的 ~/.dsh）属于用户环境，只读不改。
            return
        try:
            result = purge_account_credentials(path)
        except Exception as exc:  # noqa: BLE001 - 清理失败不能拖垮启动
            logger.warning("清理账户授权凭据失败：%s（%s）", path, type(exc).__name__)
            return
        error = result.get("error")
        if error:
            logger.warning("清理账户授权凭据跳过（%s）：%s", error, path)
            return
        if result.get("changed"):
            logger.info(
                "已清除账户授权凭据：records=%d refs=%d（本产品只用 API Key，不登录）",
                len(result.get("removed_records") or []),
                len(result.get("removed_refs") or []),
            )

    def _install_bundles(self) -> list[str]:
        """把 ``bundle_link`` 用 ``dsh plugin add link:`` 装进 profile；返回仍缺的 bundle。"""
        missing = self.missing_bundles()
        link = self.config.bundle_link
        if not missing or link is None:
            return missing
        if not Path(link).is_dir():
            logger.warning("bundle_link 不是目录，跳过安装：%s", link)
            return missing
        command = [
            *self.config.launcher,
            "plugin",
            "--profile",
            self.config.profile,
            "add",
            f"link:{Path(link).resolve()}",
        ]
        logger.info("安装 bundle：%s", " ".join(command))
        try:
            done = subprocess.run(
                command,
                cwd=str(self.config.dsh_home),
                env=self._build_env(include_model_key=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_BUNDLE_INSTALL_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("安装 bundle 失败：%s", exc)
            return missing
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()[-5:]
            logger.warning("安装 bundle 退出码 %s：%s", done.returncode, " | ".join(tail))
            return self.missing_bundles()
        remaining = self.missing_bundles()
        if remaining:
            logger.warning("安装后仍缺 bundle：%s", ", ".join(remaining))
        else:
            logger.info("bundle 已安装：%s", link)
        return remaining

    def profile_bundles(self) -> list[str]:
        """读取 profile ``package.json`` 里 ``dsh.profile.bundles`` 的 bundle 列表。"""
        manifest = self.config.profile_dir / "package.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        profile = data.get("dsh")
        if not isinstance(profile, dict):
            return []
        profile = profile.get("profile")
        if not isinstance(profile, dict):
            return []
        bundles = profile.get("bundles")
        if not isinstance(bundles, list):
            return []
        return [bundle for bundle in bundles if isinstance(bundle, str)]

    def missing_bundles(self) -> list[str]:
        """patch 需要、但 profile 未在 bundles 或 dependencies 里声明的 bundle。"""
        manifest = self.config.profile_dir / "package.json"
        declared = set(self.profile_bundles())
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("dependencies"), dict):
            declared.update(str(name) for name in data["dependencies"])
        return [bundle for bundle in self.config.required_bundles if bundle not in declared]

    def _provision_profile(self) -> None:
        command = [
            *self.config.launcher,
            self.config.profile,
            "--from-default-profile",
            self.config.profile_template,
            "--dump-config",
        ]
        env = self._build_env(include_model_key=False)
        env.pop("DEEPSEEK_API_KEY", None)
        logger.info(
            "创建 profile %s（模板 %s）", self.config.profile, self.config.profile_template
        )
        try:
            result = subprocess.run(
                command,
                cwd=str(self.config.dsh_home),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.timeout,
                creationflags=process.creation_flags(),
                check=False,
            )
        except OSError as exc:
            raise ProfileError(f"无法执行 dsh 命令：{exc}") from exc
        except subprocess.TimeoutExpired:
            raise ProfileError(
                f"创建 profile 超时（>{self.config.timeout:g}s）"
            ) from None
        if result.returncode != 0:
            tail_lines = (result.stderr or "").strip().splitlines()[-8:]
            tail = "\n".join(tail_lines)
            raise ProfileError(
                f"创建 profile 失败（exit {result.returncode}）：{tail}"
            )
        if not self.config.profile_dir.is_dir():
            raise ProfileError(
                f"dsh 返回成功但未生成 profile 目录：{self.config.profile_dir}"
            )

    def _update_patch(self) -> None:
        path = self.config.patch_file
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError as exc:
            raise ProfileError(
                f"无法读取 profile 配置：{path}（{type(exc).__name__}）"
            ) from exc

        state_dir = self.config.state_dir.as_posix()
        mcp_block = _mcp_block(self.config)
        _, blocks = _split_patch_entries(text)
        if blocks:
            rendered = _merge_patch(
                text,
                host=self.config.host,
                port=self.config.port,
                state_dir=state_dir,
                mcp_block=mcp_block,
            )
        else:
            managed = [
                _webserver_block(self.config.host, self.config.port),
                _superagent_block(state_dir),
                *(_disabled_block(source) for source in DISABLED_SOURCES),
                *([mcp_block] if mcp_block is not None else []),
            ]
            rendered = _render_patch(list(_PATCH_COMMENTS) + [""], managed)
        try:
            path.write_text(rendered, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise ProfileError(
                f"无法写入 profile 配置：{path}（{type(exc).__name__}）"
            ) from exc
        logger.info("已写入 profile 配置：%s", path)

    def apply_model_settings(self, settings: ModelSettings | None = None) -> bool:
        """把多模型配置写进 profile patch（禁用引擎账户插件、接入 provider、默认模型）。

        - ``settings`` 为 ``None`` 时从 :attr:`RuntimeConfig.model_config_path` 读取；
          文件缺失/损坏时用内置默认（``deepseek-api``），不抛异常。
        - 写前备份 ``cordis.patch.yml.bak``（覆盖式，只保留 1 份）；内容没变化时
          不写盘、不更新备份（重复调用幂等，返回 ``False``）。
        - 密钥不进 patch：patch 里只有 ``apiKeyEnv`` 引用，key 由启动环境注入。

        :return: 本次是否改写了 patch
        :raises ProfileError: 读/写 patch 失败
        """
        path = self.config.patch_file
        if settings is None:
            settings = load_settings(self.config.model_config_path)
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError as exc:
            raise ProfileError(
                f"无法读取 profile 配置：{path}（{type(exc).__name__}）"
            ) from exc

        rendered = _merge_model_settings(text, settings)
        if rendered == text:
            return False
        self._backup_patch(path)
        self._write_patch(path, rendered)
        logger.info(
            "已写入模型配置：providers=%s default=%s/%s",
            ",".join(provider.id for provider in settings.providers) or "-",
            settings.default_provider,
            settings.default_model,
        )
        return True

    def _backup_patch(self, path: Path) -> None:
        """写前备份 patch（``.bak`` 覆盖式保留 1 份）；文件不存在时跳过。"""
        if not path.is_file():
            return
        backup = path.with_name(path.name + PATCH_BACKUP_SUFFIX)
        try:
            shutil.copy2(path, backup)
        except OSError as exc:
            raise ProfileError(
                f"无法备份 profile 配置：{backup}（{type(exc).__name__}）"
            ) from exc

    def _write_patch(self, path: Path, text: str) -> None:
        """原子写 patch：同目录临时文件 → ``os.replace``。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        try:
            temporary.write_text(text, encoding="utf-8", newline="\n")
            os.replace(temporary, path)
        except OSError as exc:
            raise ProfileError(
                f"无法写入 profile 配置：{path}（{type(exc).__name__}）"
            ) from exc
        finally:
            _unlink_quietly(temporary)

    # -- 环境与凭据（密钥绝不落日志/状态文件） ----------------------------
    def _build_env(self, *, include_model_key: bool) -> dict[str, str]:
        """子进程环境（``_child_env`` 的等价实现）。

        层次（后者覆盖前者）：

        1. 父进程环境（兜底）；
        2. ``DSH_HOME`` 与 :attr:`RuntimeConfig.env` 的显式覆盖；
        3. 凭据文件里的 ``DEEPSEEK_API_KEY``；
        4. 多模型配置里各 provider 的 ``apiKeyEnv -> apiKey``（内置与自定义都算）。

        显式 ``config.env`` 里的同名变量不会被覆盖；空 key 不写（沿用环境/凭证文件）。
        """
        env = {str(key): str(value) for key, value in os.environ.items()}
        env.pop("DEEPSEEK_API_KEY", None)
        env["DSH_HOME"] = str(self.config.dsh_home)
        env.update(self.config.env)
        if include_model_key and not self.config.env.get("DEEPSEEK_API_KEY"):
            key = self._resolve_model_key()
            if key:
                env["DEEPSEEK_API_KEY"] = key
        if include_model_key:
            env.update(self._provider_env(explicit=self.config.env))
        return env

    def _provider_env(self, *, explicit: Mapping[str, str] | None = None) -> dict[str, str]:
        """多模型配置里的 ``apiKeyEnv`` 注入值；读取失败只告警，不阻断启动。"""
        try:
            settings = load_settings(self.config.model_config_path)
        except Exception as exc:  # noqa: BLE001 - 配置坏了也不能拖垮启动
            logger.warning("读取模型配置失败，跳过 provider 环境变量注入（%s）", type(exc).__name__)
            return {}
        resolved = env_for_providers(settings)
        protected = {str(name) for name in (explicit or {})}
        return {
            name: value
            for name, value in resolved.items()
            if str(value).strip() and name not in protected
        }

    def _resolve_model_key(self) -> str | None:
        try:
            key = read_model_key(self.config.model_key_file)
        except CredentialError as exc:
            logger.warning("模型凭据不可用：%s", exc)
            fallback = os.environ.get("DEEPSEEK_API_KEY", "").strip()
            if fallback:
                logger.warning("降级使用父进程环境变量里的 DEEPSEEK_API_KEY")
                return fallback
            logger.warning("运行时将在没有模型凭据的情况下启动（模型调用会失败）")
            return None
        logger.info("已从凭据文件读取模型 key（值不落日志）")
        return key

    # -- 状态文件 ---------------------------------------------------------
    def _read_state(self) -> dict[str, Any] | None:
        path = self.config.state_file
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("读取状态文件失败：%s（%s）", path, type(exc).__name__)
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("状态文件不是合法 JSON，按未运行处理：%s", path)
            return None
        return data if isinstance(data, dict) else None

    def _write_state(self, pid: int, port: int, started_at: str | None) -> None:
        payload = {
            "pid": int(pid),
            "port": int(port),
            "started_at": started_at
            or datetime.now().astimezone().isoformat(timespec="seconds"),
            "profile": self.config.profile,
            "dsh_home": str(self.config.dsh_home),
        }
        path = self.config.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temp, path)

    def _clear_state(self) -> None:
        try:
            self.config.state_file.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning(
                "删除状态文件失败：%s（%s）", self.config.state_file, type(exc).__name__
            )

    def _clear_stale_lock(self) -> None:
        """清理 dsh-superagent 的 proper-lockfile 锁目录（``<state_dir>.lock``）。

        强制终止（taskkill /F）不会让插件释放锁，紧接着的启动会报
        “Lock file is already being held”，管理 API 因此 404。只在确认进程树已死
        之后调用；锁目录非空或删不掉时只告警，不影响返回。
        """
        if not self.config.clean_lock_on_stop:
            return
        lock_dir = self.config.lock_dir
        if lock_dir is None or not lock_dir.is_dir():
            return
        try:
            lock_dir.rmdir()  # 只删空目录：非空说明不是残留锁
        except OSError as exc:
            logger.warning(
                "未能清理运行时锁目录：%s（%s）", lock_dir, type(exc).__name__
            )
        else:
            logger.info("已清理运行时锁目录：%s", lock_dir)

    # -- 健康探测 ---------------------------------------------------------
    def _try_health(
        self,
        port: int | None = None,
        timeout: float | None = None,
        errors: list[str] | None = None,
    ) -> dict[str, Any] | None:
        config = self.config
        if port is not None and port != config.port:
            config = replace(config, port=port)
        try:
            return health.summary(health.get_state(config, timeout=timeout))
        except health.HealthError as exc:
            logger.debug("健康探测失败：%s", exc)
            if errors is not None:
                errors.append(str(exc))
            return None

    # -- 升级 / 回滚（Q5） -------------------------------------------------
    @property
    def database_file(self) -> Path:
        """dsh-superagent 的状态库路径：``<state_dir>/orchestrator.sqlite``。"""
        return self.config.state_dir / DATABASE_FILENAME

    @property
    def backup_dir(self) -> Path:
        """备份目录：``<state_dir>/backups``。"""
        return self.config.state_dir / BACKUP_DIRNAME

    @property
    def audit_file(self) -> Path:
        """升级/回滚审计（JSON Lines）：``<state_dir>/upgrades.jsonl``。"""
        return self.config.state_dir / AUDIT_FILENAME

    def backup_state(self, tag: str = "manual") -> Path:
        """把状态库复制到 ``<state_dir>/backups/orchestrator-<ts>-<tag>.sqlite``。

        - 不移动、不修改原库；WAL 模式下先 ``wal_checkpoint(TRUNCATE)``（失败时
          退化为纯 backup API，仍是一致快照），再用 sqlite3 的 backup API 写出副本。
        - 原子性：先写同目录临时文件，``integrity_check`` 通过后才 ``os.replace``
          到最终名字；失败会删掉临时文件，备份目录里不会出现半截 ``.sqlite``。
        - 文件名带秒级时间戳；同一秒内重复备份自动追加 ``-2``/``-3`` 后缀。

        :param tag: 备份标签（非法文件名字符会被替换成 ``-``）
        :return: 备份文件路径
        :raises BackupError: 状态库不存在、损坏或复制失败
        """
        db = self.database_file
        if not db.is_file():
            raise BackupError(
                f"没有可备份的运行时数据库：{db}（先启动一次运行时生成 orchestrator.sqlite）"
            )
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        target = self._next_backup_path(tag)
        temp = self.backup_dir / f".{target.stem}.tmp-{os.getpid()}"
        try:
            self._dump_database(db, temp)
            os.replace(temp, target)
        except BackupError:
            raise
        except OSError as exc:
            raise BackupError(
                f"写备份失败：{target}（{type(exc).__name__}: {exc}）"
            ) from exc
        finally:
            _unlink_quietly(temp)
        logger.info("已备份运行时数据库：%s -> %s", db, target)
        return target

    def _next_backup_path(self, tag: str) -> Path:
        """备份文件名：``orchestrator-<timestamp>-<sanitised tag>.sqlite``（唯一）。"""
        safe = re.sub(r"[^0-9A-Za-z_.-]+", "-", str(tag or "")).strip("-._") or "backup"
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        candidate = self.backup_dir / f"orchestrator-{stamp}-{safe}.sqlite"
        index = 2
        while candidate.exists():
            candidate = self.backup_dir / f"orchestrator-{stamp}-{safe}-{index}.sqlite"
            index += 1
        return candidate

    def _dump_database(self, source: Path, target: Path) -> None:
        """用 sqlite3 backup API 把 ``source`` 写成独立快照 ``target`` 并校验。"""
        _unlink_quietly(target)
        try:
            source_conn = sqlite3.connect(str(source), timeout=5.0)
        except sqlite3.Error as exc:
            raise BackupError(f"无法打开运行时数据库：{source}（{exc}）") from exc
        try:
            try:
                source_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                # 库被运行时占用时 checkpoint 可能失败；backup API 仍能拿到一致快照。
                logger.warning("WAL checkpoint 失败，改用 backup API：%s", exc)
            try:
                dest_conn = sqlite3.connect(str(target))
            except sqlite3.Error as exc:
                raise BackupError(f"无法创建备份文件：{target}（{exc}）") from exc
            try:
                try:
                    source_conn.backup(dest_conn)
                except sqlite3.Error as exc:
                    raise BackupError(
                        f"复制运行时数据库失败：{source}（{exc}）"
                    ) from exc
                try:
                    row = dest_conn.execute("PRAGMA integrity_check").fetchone()
                except sqlite3.Error as exc:
                    raise BackupError(f"备份校验失败：{target}（{exc}）") from exc
                if not row or str(row[0]).strip().lower() != "ok":
                    detail = "空结果" if not row else str(row[0])
                    raise BackupError(f"备份未通过完整性校验：{target}（{detail}）")
            finally:
                dest_conn.close()
        finally:
            source_conn.close()

    def rollback(self, backup_path: str | Path) -> Path:
        """用备份替换状态库（先停止运行时），并写审计。

        - 校验备份存在且 ``PRAGMA integrity_check`` 通过；
        - 运行时若在跑，先 ``stop()``；停不下来则拒绝替换（不冒险写坏库）；
        - 复制到同目录临时文件 → 二次校验 → 清掉旧 ``-wal``/``-shm`` →
          ``os.replace`` 覆盖，保证不会出现“半个库”；
        - 成功/失败都追加一行 ``upgrades.jsonl`` 审计。

        :return: 被恢复的状态库路径
        :raises RollbackError: 备份缺失/损坏、运行时停不下来或替换失败
        """
        source = Path(backup_path).expanduser()
        stopped = False
        try:
            self._validate_backup(source)
            stopped = self._stop_for_swap()
            live = self._replace_database(source)
        except RollbackError as exc:
            self._audit(
                action="rollback",
                status="failed",
                backup=source,
                detail=str(exc),
                rolled_back=False,
            )
            raise
        except OSError as exc:
            message = (
                f"回滚失败：{source} → {self.database_file}"
                f"（{type(exc).__name__}: {exc}）"
            )
            self._audit(
                action="rollback", status="failed", backup=source, detail=message
            )
            raise RollbackError(message) from exc
        self._audit(
            action="rollback",
            status="ok",
            backup=source,
            detail=f"已恢复状态库（回滚前停止运行时={stopped}）",
            rolled_back=True,
        )
        logger.info("已回滚运行时数据库：%s -> %s", source, live)
        return live

    def _validate_backup(self, source: Path) -> None:
        if not source.is_file():
            raise RollbackError(f"备份不存在：{source}")
        problem = _integrity_problem(source)
        if problem is not None:
            raise RollbackError(f"备份未通过 integrity_check：{source}（{problem}）")

    def _stop_for_swap(self) -> bool:
        """替换状态库前停止运行时；仍在运行则拒绝（返回是否真的停过）。"""
        if not self.status(probe=False).running:
            return False
        logger.info("替换状态库前停止运行时")
        try:
            self.stop(manual=False)
        except Exception as exc:  # noqa: BLE001 - 统一转成 RollbackError
            raise RollbackError(
                f"停止运行时失败：{type(exc).__name__}: {exc}"
            ) from exc
        if self.status(probe=False).running:
            raise RollbackError("运行时仍在运行，拒绝替换状态库")
        return True

    def _replace_database(self, source: Path) -> Path:
        """把备份复制到临时文件 → 校验 → 清边车 → 原子替换状态库。"""
        live = self.database_file
        live.parent.mkdir(parents=True, exist_ok=True)
        temp = live.with_name(live.name + ".restore-tmp")
        try:
            shutil.copy2(source, temp)
            problem = _integrity_problem(temp)
            if problem is not None:
                raise RollbackError(f"恢复副本未通过 integrity_check：{problem}")
            self._clear_sidecars(live)
            os.replace(temp, live)
        finally:
            _unlink_quietly(temp)
        return live

    @staticmethod
    def _clear_sidecars(live: Path) -> None:
        """删掉旧库的 ``-wal``/``-shm``：否则新库会套用旧 WAL，等于写坏。"""
        for suffix in ("-wal", "-shm"):
            sidecar = live.with_name(live.name + suffix)
            if not sidecar.exists():
                continue
            try:
                sidecar.unlink()
            except OSError as exc:
                raise RollbackError(
                    f"无法清理旧 WAL 文件：{sidecar}（{type(exc).__name__}）——"
                    "运行时可能仍占用数据库"
                ) from exc

    def upgrade(
        self,
        runtime_source: str | Path,
        *,
        command: Sequence[str] | None = None,
        runner: Callable[[Path], int | None] | None = None,
        timeout: float = DEFAULT_UPGRADE_TIMEOUT,
        verify: bool = True,
        tag: str = "upgrade",
    ) -> UpgradeResult:
        """升级编排：备份状态库 → 调用替换动作 → 写审计；失败自动回滚状态库。

        替换动作三选一（优先级从高到低）：

        1. ``runner``：进程内回调，参数是归一后的 dsh 包目录，返回非 0 视为失败；
        2. ``command``：外部命令 argv，``runtime_source`` 会作为最后一个参数追加；
        3. 默认：``python scripts/build_agent_runtime.py --force --source <dir>``，
           随后再跑 ``--verify-only``（``verify=False`` 可跳过），由打包脚本自己
           完成“临时目录 → 校验 → 原子换名”。

        :param runtime_source: 新运行时来源（dsh 包目录 / 便携运行时的 ``dsh``
            子目录 / 便携运行时根目录）
        :param tag: 备份与审计标签（默认 ``upgrade``）
        :raises UpgradeError: 来源非法、备份失败或替换动作失败（失败时已尝试回滚）
        """
        source = Path(runtime_source).expanduser()
        audit_file = self.audit_file
        try:
            source = _normalize_runtime_source(source)
        except UpgradeError as exc:
            result = UpgradeResult(
                ok=False,
                runtime_source=str(source),
                backup_path=None,
                audit_file=audit_file,
                detail=str(exc),
            )
            self._audit(
                action="upgrade",
                status="failed",
                stage="validate",
                tag=tag,
                runtime_source=source,
                detail=str(exc),
                rolled_back=False,
            )
            raise UpgradeError(str(exc), result=result) from exc

        try:
            backup = self.backup_state(tag=tag)
        except BackupError as exc:
            detail = f"状态库备份失败：{exc}"
            result = UpgradeResult(
                ok=False,
                runtime_source=str(source),
                backup_path=None,
                audit_file=audit_file,
                detail=detail,
            )
            self._audit(
                action="upgrade",
                status="failed",
                stage="backup",
                tag=tag,
                runtime_source=source,
                detail=detail,
                rolled_back=False,
            )
            raise UpgradeError(f"升级中止：{detail}", result=result) from exc

        try:
            returncode = self._execute_upgrade(
                source, command=command, runner=runner, timeout=timeout, verify=verify
            )
        except Exception as exc:  # noqa: BLE001 - 任何失败都要回滚并审计
            detail = f"{type(exc).__name__}: {exc}"
            rolled_back, rollback_detail = self._rollback_after_failure(backup)
            result = UpgradeResult(
                ok=False,
                runtime_source=str(source),
                backup_path=backup,
                audit_file=audit_file,
                detail=detail,
                rolled_back=rolled_back,
            )
            self._audit(
                action="upgrade",
                status="failed",
                stage="apply",
                tag=tag,
                runtime_source=source,
                backup=backup,
                detail=detail + f"；回滚：{rollback_detail}",
                rolled_back=rolled_back,
            )
            message = f"升级失败：{detail}"
            message += "；状态库已回滚" if rolled_back else "；状态库回滚未完成（见审计）"
            raise UpgradeError(message, result=result) from exc

        result = UpgradeResult(
            ok=True,
            runtime_source=str(source),
            backup_path=backup,
            audit_file=audit_file,
            returncode=returncode,
            detail="升级完成",
        )
        self._audit(
            action="upgrade",
            status="ok",
            stage="apply",
            tag=tag,
            runtime_source=source,
            backup=backup,
            returncode=returncode,
            detail="升级完成",
            rolled_back=False,
        )
        logger.info("升级完成：来源=%s 备份=%s", source, backup)
        return result

    def _execute_upgrade(
        self,
        source: Path,
        *,
        command: Sequence[str] | None,
        runner: Callable[[Path], int | None] | None,
        timeout: float,
        verify: bool,
    ) -> int:
        """执行替换动作，返回最后一条命令的退出码（成功时 0）。"""
        if runner is not None:
            outcome = runner(source)
            code = 0 if outcome is None else int(outcome)
            if code != 0:
                raise UpgradeError(f"升级回调返回 {code}")
            return code

        if command is not None:
            commands = [[str(part) for part in command] + [str(source)]]
        else:
            commands = self._default_upgrade_commands(source, verify=verify)

        code = 0
        for argv in commands:
            logger.info("执行升级命令：%s", " ".join(argv))
            try:
                done = subprocess.run(
                    argv,
                    cwd=str(REPO_ROOT),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=float(timeout),
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise UpgradeError(
                    f"升级命令无法执行：{argv[0]}（{type(exc).__name__}: {exc}）"
                ) from exc
            code = int(done.returncode)
            if code != 0:
                tail = (done.stderr or done.stdout or "").strip().splitlines()[-8:]
                raise UpgradeError(
                    f"升级命令退出码 {code}：{' | '.join(tail)[:600]}"
                )
        return code

    @staticmethod
    def _default_upgrade_commands(source: Path, *, verify: bool = True) -> list[list[str]]:
        """默认替换动作：调仓库里的打包脚本（复制 → 校验 → 原子换目录）。"""
        script = REPO_ROOT / "scripts" / "build_agent_runtime.py"
        if not script.is_file():
            raise UpgradeError(f"缺少打包脚本：{script}")
        commands = [[sys.executable, str(script), "--force", "--source", str(source)]]
        if verify:
            commands.append([sys.executable, str(script), "--verify-only"])
        return commands

    def _rollback_after_failure(self, backup: Path) -> tuple[bool, str]:
        """升级动作失败后用备份恢复状态库；返回 (是否成功, 说明)。"""
        try:
            self.rollback(backup)
        except RollbackError as exc:
            logger.error("升级失败后的自动回滚未完成：%s", exc)
            return False, str(exc)
        return True, "已按备份恢复状态库"

    def _audit(
        self,
        *,
        action: str,
        status: str,
        stage: str | None = None,
        tag: str | None = None,
        runtime_source: str | Path | None = None,
        backup: str | Path | None = None,
        returncode: int | None = None,
        detail: str | None = None,
        rolled_back: bool = False,
    ) -> None:
        """追加一行 JSON Lines 审计；写不进去只告警，不掩盖原始错误。"""
        entry: dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": action,
            "status": status,
            "stage": stage,
            "tag": tag,
            "runtime_source": None if runtime_source is None else str(runtime_source),
            "backup": None if backup is None else str(backup),
            "returncode": None if returncode is None else int(returncode),
            "rolled_back": bool(rolled_back),
            "detail": detail,
        }
        path = self.audit_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("写升级审计失败：%s（%s）", path, type(exc).__name__)

