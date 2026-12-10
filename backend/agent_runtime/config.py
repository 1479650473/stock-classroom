"""运行时配置：路径、端口、启动器与模型凭据的解析。

设计约束：
- 只用标准库；所有路径用 :class:`pathlib.Path`，Windows 优先。
- 默认值全部可被环境变量覆盖，方便测试与联调时把目录指到临时位置。
- 本模块不读取/打印任何密钥内容，只负责从凭据文件里取出 ``DEEPSEEK_API_KEY``
  的值交给调用方注入子进程环境变量。
"""

import json
import os
import sys
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: 开发期根目录：其下 ``dsh_home/`` 与 ``state/`` 是运行时目录。
DEFAULT_DEV_ROOT = Path(r"D:\小光工作区\quant-company-dev")
DEFAULT_PROFILE = "quant-company"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3082
DEFAULT_PROFILE_TEMPLATE = "web"
DEFAULT_TIMEOUT = 60.0
DEFAULT_MODEL_KEY_NAME = "DEEPSEEK_API_KEY"

#: 多模型（多 provider）配置文件名；位置由 ``SC_AGENT_MODEL_CONFIG`` 覆盖，
#: 默认落在运行状态根目录（:attr:`RuntimeConfig.model_config_path`）。
MODEL_CONFIG_FILENAME = "model_providers.json"

#: patch 里托管的 dsh-superagent 条目要求 profile 声明这个 bundle；
#: 从 web 模板新建的 profile 默认不含它，必须另行安装/声明，否则条目被忽略。
DEFAULT_REQUIRED_BUNDLES: tuple[str, ...] = ("dsh-superagent",)

#: ``%APPDATA%`` 下 npm 全局安装的 dsh 入口（比 PATH 里的 ``dsh.cmd`` 更稳）。
_NPM_DSH_BIN = Path("npm") / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"

_KEY_LINE_RE = re.compile(r"^\s*" + DEFAULT_MODEL_KEY_NAME + r"\s*:\s*(?P<value>.+?)\s*$")
_ENV_LAUNCHER = "SC_AGENT_RUNTIME_LAUNCHER"
_ENV_DSH_BIN = "SC_AGENT_RUNTIME_DSH_BIN"
_ENV_ROOT = "SC_AGENT_RUNTIME_HOME"
_ENV_BUNDLE = "SC_AGENT_RUNTIME_BUNDLE"
_ENV_MCP_COMMAND = "SC_AGENT_RUNTIME_MCP_COMMAND"
_ENV_MCP_CWD = "SC_AGENT_RUNTIME_MCP_CWD"
_ENV_MCP_DISABLE = "SC_AGENT_RUNTIME_MCP_DISABLE"
#: 便携运行时根目录覆盖（默认 ``<repo>/build/agent-runtime``，见 Q5 交付件）。
_ENV_PORTABLE_DIR = "SC_AGENT_RUNTIME_PORTABLE_DIR"
#: 多模型配置文件路径覆盖（与 ``model_config.DEFAULT_CONFIG_ENV`` 同名）。
_ENV_MODEL_CONFIG = "SC_AGENT_MODEL_CONFIG"

#: 自动启动 / 看门狗（P0-2）。默认全部关闭，只在桌面壳显式注入时开启。
_ENV_AUTO_START = "SC_AGENT_RUNTIME_AUTO_START"
_ENV_WATCHDOG = "SC_AGENT_RUNTIME_WATCHDOG"
_ENV_WATCHDOG_INTERVAL = "SC_AGENT_RUNTIME_WATCHDOG_INTERVAL"
_ENV_WATCHDOG_FAILURES = "SC_AGENT_RUNTIME_WATCHDOG_FAILURES"
_ENV_WATCHDOG_MAX_RESTARTS = "SC_AGENT_RUNTIME_WATCHDOG_MAX_RESTARTS"
_ENV_WATCHDOG_GRACE = "SC_AGENT_RUNTIME_WATCHDOG_GRACE"

#: 手动停止标记文件名：``<state_dir>/manual-stop``。
#: 存在时看门狗不自动启动运行时；``RuntimeManager.start()`` 成功时删除。
MANUAL_STOP_FILENAME = "manual-stop"

#: 布尔环境变量的可接受取值（大小写不敏感，去首尾空白）。
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})

#: 开发期 fork 的本地路径；存在时才作为 bundle 自动安装的默认值。
DEFAULT_BUNDLE_LINK = Path(r"D:\小光工作区\github-projects\dsh\dsh-quant-company")

#: 仓库根：``backend/agent_runtime/config.py`` 的上两级。
REPO_ROOT = Path(__file__).resolve().parents[2]

#: 便携运行时布局：``<repo>/build/agent-runtime/{node.exe,dsh/lib/bin.js}``。
PORTABLE_RUNTIME_SUBDIR = Path("build") / "agent-runtime"


class ConfigError(RuntimeError):
    """配置无法解析（路径 / 端口 / 启动器不合法）。"""


class CredentialError(RuntimeError):
    """模型凭据不可用；异常文本只含文件路径，绝不含密钥内容。"""


def _env_text(name: str) -> str | None:
    """读取环境变量并去掉首尾空白；空串视作未设置。"""
    raw = os.environ.get(name)
    if raw is None:
        return None
    text = raw.strip()
    return text or None


def _env_path(name: str) -> Path | None:
    text = _env_text(name)
    return Path(text).expanduser() if text else None


def _env_float(name: str, default: float) -> float:
    """读取浮点环境变量；非法/未设置回退默认值。"""
    text = _env_text(name)
    if text is None:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    """读取整数环境变量；非法/未设置回退默认值。"""
    text = _env_text(name)
    if text is None:
        return default
    try:
        return int(text)
    except ValueError:
        return default


def _parse_bool(text: str) -> bool | None:
    """解析布尔文本：``1/true/yes/on`` → True，``0/false/no/off`` → False。

    大小写不敏感、忽略首尾空白；其余取值返回 ``None``（视为无法解析）。
    """
    lowered = text.strip().lower()
    if lowered in _TRUE_TOKENS:
        return True
    if lowered in _FALSE_TOKENS:
        return False
    return None


def _env_bool(name: str, default: bool) -> bool:
    """读取布尔环境变量；未设置或非法值回退 ``default``。"""
    text = _env_text(name)
    if text is None:
        return bool(default)
    parsed = _parse_bool(text)
    return bool(default) if parsed is None else parsed


def _watchdog_env_default() -> bool | None:
    """``SC_AGENT_RUNTIME_WATCHDOG`` 的默认值语义。

    - 未设置 → ``None``：交给 ``__post_init__`` 跟随 ``auto_start``；
    - 已设置但非法 → ``False``：按“非法值回退默认（False）”处理；
    - 合法 → 解析出的布尔值。
    """
    text = _env_text(_ENV_WATCHDOG)
    if text is None:
        return None
    parsed = _parse_bool(text)
    return False if parsed is None else parsed


def _default_root() -> Path:
    return _env_path(_ENV_ROOT) or DEFAULT_DEV_ROOT


def _default_dsh_home() -> Path:
    return _env_path("SC_AGENT_RUNTIME_DSH_HOME") or (_default_root() / "dsh_home")


def _resolve_bundle_link(value: Path | None) -> Path | None:
    """解析本地 bundle 目录：显式值 → ``SC_AGENT_RUNTIME_BUNDLE`` → 开发期 fork（存在才用）。"""
    if value is not None:
        return Path(value).expanduser()
    env = _env_path(_ENV_BUNDLE)
    if env is not None:
        return env
    return DEFAULT_BUNDLE_LINK if DEFAULT_BUNDLE_LINK.is_dir() else None


def _default_mcp_command() -> list[str] | None:
    """领域 MCP 服务器命令：默认用当前 Python 启动 ``backend.mcp_server``。

    ``SC_AGENT_RUNTIME_MCP_COMMAND`` 覆盖；非空 ``SC_AGENT_RUNTIME_MCP_DISABLE`` 关闭。
    """
    if _env_text(_ENV_MCP_DISABLE):
        return None
    raw = _env_text(_ENV_MCP_COMMAND)
    if raw:
        return _split_command(raw)
    if getattr(sys, "frozen", False):
        # 打包后的 sidecar 里 sys.executable 是 stock-api.exe；再用 ``-m backend.mcp_server``
        # 会变成"再起一个 Flask"（还会抢 5000）。同一个 exe 用 --mcp-server 进入 MCP stdio 模式。
        return [sys.executable, "--mcp-server"]
    return [sys.executable, "-m", "backend.mcp_server"]


def _default_mcp_cwd() -> Path | None:
    env = _env_path(_ENV_MCP_CWD)
    return env if env is not None else REPO_ROOT


def _default_company_db() -> Path:
    """本安装的公司业务库路径：``SC_AGENT_RUNTIME_COMPANY_DB`` 覆盖，默认 ``<repo>/data/company.db``。"""
    env = _env_path("SC_AGENT_RUNTIME_COMPANY_DB")
    return env if env is not None else REPO_ROOT / "data" / "company.db"


def _default_mcp_env() -> dict[str, str]:
    """MCP 子进程默认环境：让它读写本安装的公司库，而不是仓库默认库。"""
    return {"SC_COMPANY_DB": str(_default_company_db())}


def _default_state_dir() -> Path:
    return _env_path("SC_AGENT_RUNTIME_STATE_DIR") or (_default_root() / "state")


def _default_port() -> int:
    text = _env_text("SC_AGENT_RUNTIME_PORT")
    if text is None:
        return DEFAULT_PORT
    try:
        return int(text)
    except ValueError as exc:
        raise ConfigError("SC_AGENT_RUNTIME_PORT 不是整数") from exc


def read_model_key(path: Path) -> str:
    """从 ``credentials.yaml`` 读取 ``DEEPSEEK_API_KEY``。

    只支持单行 ``DEEPSEEK_API_KEY: sk-...`` 形式。失败时抛出
    :class:`CredentialError`，消息里只出现文件路径，不包含文件内容或密钥片段。
    """
    key_file = Path(path)
    if not key_file.is_file():
        raise CredentialError(f"凭据文件不存在：{key_file}")
    try:
        text = key_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CredentialError(
            f"无法读取凭据文件：{key_file}（{type(exc).__name__}）"
        ) from None

    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _KEY_LINE_RE.match(line)
        if match is None:
            continue
        value = match.group("value").split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()
        if value:
            return value
        raise CredentialError(f"凭据文件中的 {DEFAULT_MODEL_KEY_NAME} 为空：{key_file}")

    raise CredentialError(
        f"凭据文件中没有 {DEFAULT_MODEL_KEY_NAME}：{key_file}"
    )


def _split_command(raw: str) -> list[str]:
    """把环境变量里的启动命令拆成 argv（支持 JSON 数组或带引号的字符串）。"""
    text = raw.strip()
    if not text:
        raise ConfigError("启动命令为空")
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError("启动命令不是合法 JSON 数组") from exc
        if not isinstance(parsed, list) or not all(isinstance(part, str) for part in parsed):
            raise ConfigError("启动命令必须是字符串数组")
        command = [part for part in parsed if part.strip()]
        if not command:
            raise ConfigError("启动命令为空")
        return command
    parts = shlex.split(text, posix=False) if os.name == "nt" else shlex.split(text)
    cleaned: list[str] = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
            part = part[1:-1]
        if part.strip():
            cleaned.append(part)
    if not cleaned:
        raise ConfigError("启动命令为空")
    return cleaned


def portable_runtime_dir() -> Path:
    """便携运行时根目录：``SC_AGENT_RUNTIME_PORTABLE_DIR`` → ``<repo>/build/agent-runtime``。"""
    env = _env_path(_ENV_PORTABLE_DIR)
    return env if env is not None else REPO_ROOT / PORTABLE_RUNTIME_SUBDIR


def portable_launcher(root: Path | None = None) -> list[str] | None:
    """便携运行时的启动器 ``[node.exe, dsh/lib/bin.js]``；两个文件不齐时返回 ``None``。

    便携运行时由 ``scripts/build_agent_runtime.py`` 组装，客户机不需要系统 Node。
    只有 ``node.exe`` 与 ``dsh/lib/bin.js`` **同时存在**才算可用，避免半成品目录
    把启动优先级带偏。
    """
    base = Path(root) if root is not None else portable_runtime_dir()
    node = base / "node.exe"
    script = base / "dsh" / "lib" / "bin.js"
    if node.is_file() and script.is_file():
        return [str(node), str(script)]
    return None


def resolve_launcher(portable_root: Path | None = None) -> list[str]:
    """解析 dsh 启动器前缀（不含 profile 与应用参数）。

    优先级（Q5 起为四级）：

    1. ``SC_AGENT_RUNTIME_LAUNCHER`` 显式覆盖（JSON 数组或带引号的命令）；
    2. 便携运行时：``<repo>/build/agent-runtime/node.exe`` +
       ``<repo>/build/agent-runtime/dsh/lib/bin.js`` 同时存在时用
       ``[node.exe, bin.js]``，客户机无需系统 Node；
    3. 全局 Node + npm 安装的 dsh（``SC_AGENT_RUNTIME_DSH_BIN`` →
       ``%APPDATA%/npm/node_modules/@deepseek-ai/dsh/lib/bin.js``）；
    4. PATH 里的 ``dsh`` / ``dsh.cmd``。

    :param portable_root: 便携运行时根目录（测试注入用）；默认 :func:`portable_runtime_dir`
    """
    raw = _env_text(_ENV_LAUNCHER)
    if raw:
        return _split_command(raw)

    portable = portable_launcher(portable_root)
    if portable is not None:
        return portable

    node = shutil.which("node")
    candidates: list[Path] = []
    env_bin = _env_path(_ENV_DSH_BIN)
    if env_bin is not None:
        candidates.append(env_bin)
    appdata = _env_path("APPDATA")
    if appdata is not None:
        candidates.append(appdata / _NPM_DSH_BIN)
    if node is not None:
        for candidate in candidates:
            if candidate.is_file():
                return [node, str(candidate)]

    dsh = shutil.which("dsh")
    if dsh is not None:
        return [dsh]

    raise ConfigError(
        "找不到 dsh 启动器：请设置 SC_AGENT_RUNTIME_LAUNCHER / "
        "SC_AGENT_RUNTIME_DSH_BIN（node + @deepseek-ai/dsh/lib/bin.js），"
        "或用 scripts/build_agent_runtime.py 生成便携运行时 build/agent-runtime"
    )


@dataclass(slots=True)
class RuntimeConfig:
    """agent 运行时（dsh 子进程）的配置。

    ``start_command`` 是**启动器前缀**，例如 ``["node", ".../lib/bin.js"]``
    或 ``["dsh.cmd"]``；manager 会在其后追加 ``<profile> --no-open``。

    ``env`` 只用于非敏感的环境变量覆盖（不参与 repr，避免误打日志造成泄漏）；
    模型密钥请放在 ``model_key_file`` 指向的凭据文件里。
    """

    dsh_home: Path = field(default_factory=_default_dsh_home)
    state_dir: Path = field(default_factory=_default_state_dir)
    profile: str = field(
        default_factory=lambda: _env_text("SC_AGENT_RUNTIME_PROFILE") or DEFAULT_PROFILE
    )
    host: str = field(
        default_factory=lambda: _env_text("SC_AGENT_RUNTIME_HOST") or DEFAULT_HOST
    )
    port: int = field(default_factory=_default_port)
    log_dir: Path | None = field(default_factory=lambda: _env_path("SC_AGENT_RUNTIME_LOG_DIR"))
    start_command: list[str] | None = None
    env: dict[str, str] = field(default_factory=dict, repr=False)
    #: 模型凭据文件：默认 ``<dsh_home>/.credentials.yaml``（在 ``__post_init__`` 里
    #: 按 ``dsh_home`` 解析），与桌面发行版 DSH 的 ``~/.dsh`` 完全隔离；含 API Key，
    #: ``repr=False`` 不参与日志。
    model_key_file: Path | None = field(default=None, repr=False)
    #: 多模型配置（``model_providers.json``）路径：显式值 → ``SC_AGENT_MODEL_CONFIG``
    #: → ``<state_dir>/model_providers.json``。含 API Key，``repr=False`` 不参与日志。
    model_config_path: Path | None = field(default=None, repr=False)
    profile_template: str = DEFAULT_PROFILE_TEMPLATE
    timeout: float = DEFAULT_TIMEOUT
    required_bundles: tuple[str, ...] = DEFAULT_REQUIRED_BUNDLES
    clean_lock_on_stop: bool = True
    #: profile 缺 ``required_bundles`` 时自动执行的 ``dsh plugin add link:<dir>`` 目标目录。
    bundle_link: Path | None = None
    #: 领域 MCP 服务器（stdio）：命令与工作目录写进 profile 的 ``mcp-client`` 行。
    #: 默认用当前 Python 启动 ``backend.mcp_server``，cwd 为仓库根。
    mcp_server_name: str = "sc"
    mcp_server_command: list[str] | None = field(default_factory=_default_mcp_command)
    mcp_server_cwd: Path | None = field(default_factory=_default_mcp_cwd)
    #: 传给 MCP 子进程的额外环境变量（如 ``SC_COMPANY_DB`` 指向本安装的公司库）。
    #: ``repr=False``：值里可能含路径，不参与日志/异常展示。
    mcp_server_env: dict[str, str] = field(default_factory=_default_mcp_env, repr=False)
    #: 运行时日志轮转：超过 ``log_max_mb`` 就在下次启动前轮转，最多保留 ``log_keep`` 份。
    #: 轮转/落盘脱敏在 start()（轮转）与 stop()（脱敏）时执行，避免 UI token 长期明文留盘。
    log_max_mb: float = field(default_factory=lambda: _env_float("SC_AGENT_RUNTIME_LOG_MAX_MB", 20.0))
    log_keep: int = field(default_factory=lambda: _env_int("SC_AGENT_RUNTIME_LOG_KEEP", 3))
    #: 进程启动时是否自动拉起运行时（默认 False，仅桌面壳注入 ``SC_AGENT_RUNTIME_AUTO_START=1``）。
    auto_start: bool = field(default_factory=lambda: _env_bool(_ENV_AUTO_START, False))
    #: 是否启动后台看门狗线程。``None`` 表示“未显式设置”，在 :meth:`__post_init__`
    #: 里解析为 ``auto_start``（即 auto_start=True 且未显式给 watchdog 时视为 True）；
    #: 显式 ``True/False`` 以显式值为准，环境变量非法值回退默认 ``False``。
    watchdog: bool | None = field(default_factory=_watchdog_env_default)
    #: 看门狗轮询间隔（秒），必须 > 0。
    watchdog_interval: float = field(
        default_factory=lambda: _env_float(_ENV_WATCHDOG_INTERVAL, 30.0)
    )
    #: 进程在但健康连续失败多少次才重启（>= 1）。
    watchdog_failures: int = field(
        default_factory=lambda: _env_int(_ENV_WATCHDOG_FAILURES, 3)
    )
    #: 滑动 1 小时窗口内最多重启次数（>= 1）。
    watchdog_max_restarts: int = field(
        default_factory=lambda: _env_int(_ENV_WATCHDOG_MAX_RESTARTS, 5)
    )
    #: 启动/重启后的宽限期（秒）：这段时间内管理 API 还没 ready 不算故障。
    #: 冷启动 dsh（profile 供给/MCP 子进程）经常超过 10-20 秒，没有宽限期会被看门狗误杀。
    watchdog_startup_grace: float = field(
        default_factory=lambda: _env_float(_ENV_WATCHDOG_GRACE, 60.0)
    )

    def __post_init__(self) -> None:
        self.dsh_home = Path(self.dsh_home).expanduser()
        self.state_dir = Path(self.state_dir).expanduser()
        if self.log_dir is not None:
            self.log_dir = Path(self.log_dir).expanduser()
        if self.model_key_file is None:
            # 项目运行时自己的 home，与用户桌面 DSH 的 ~/.dsh 隔离。
            self.model_key_file = self.dsh_home / ".credentials.yaml"
        else:
            self.model_key_file = Path(self.model_key_file).expanduser()
        if self.model_config_path is not None:
            self.model_config_path = Path(self.model_config_path).expanduser()
        else:
            override = _env_path(_ENV_MODEL_CONFIG)
            self.model_config_path = (
                override if override is not None else self.state_dir / MODEL_CONFIG_FILENAME
            )
        self.bundle_link = _resolve_bundle_link(self.bundle_link)
        if self.mcp_server_cwd is not None:
            self.mcp_server_cwd = Path(self.mcp_server_cwd).expanduser()

        self.profile = str(self.profile).strip()
        if not self.profile:
            raise ConfigError("profile 名称不能为空")

        self.host = str(self.host).strip() or DEFAULT_HOST

        try:
            self.port = int(self.port)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"端口不是整数：{self.port!r}") from exc
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"端口超出范围：{self.port}")

        try:
            self.timeout = float(self.timeout)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"timeout 不是数字：{self.timeout!r}") from exc
        if self.timeout <= 0:
            raise ConfigError("timeout 必须大于 0")

        self.profile_template = str(self.profile_template).strip()
        if not self.profile_template:
            raise ConfigError("profile_template 不能为空")

        bundles: list[str] = []
        for bundle in self.required_bundles or ():
            text = str(bundle).strip()
            if text and text not in bundles:
                bundles.append(text)
        self.required_bundles = tuple(bundles)

        self.clean_lock_on_stop = bool(self.clean_lock_on_stop)

        try:
            self.log_max_mb = max(float(self.log_max_mb), 0.0)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"log_max_mb 不是数字：{self.log_max_mb!r}") from exc
        try:
            self.log_keep = max(int(self.log_keep), 0)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"log_keep 不是整数：{self.log_keep!r}") from exc

        # -- 自动启动 / 看门狗 -------------------------------------------
        self.auto_start = bool(self.auto_start)
        # 未显式设置 watchdog（None）时跟随 auto_start；显式值优先。
        if self.watchdog is None:
            self.watchdog = self.auto_start
        else:
            self.watchdog = bool(self.watchdog)

        try:
            self.watchdog_interval = float(self.watchdog_interval)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"watchdog_interval 不是数字：{self.watchdog_interval!r}"
            ) from exc
        if self.watchdog_interval <= 0:
            raise ConfigError("watchdog_interval 必须大于 0")

        try:
            self.watchdog_failures = int(self.watchdog_failures)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"watchdog_failures 不是整数：{self.watchdog_failures!r}"
            ) from exc
        if self.watchdog_failures < 1:
            raise ConfigError("watchdog_failures 必须大于等于 1")

        try:
            self.watchdog_max_restarts = int(self.watchdog_max_restarts)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"watchdog_max_restarts 不是整数：{self.watchdog_max_restarts!r}"
            ) from exc
        if self.watchdog_max_restarts < 1:
            raise ConfigError("watchdog_max_restarts 必须大于等于 1")

        try:
            self.watchdog_startup_grace = float(self.watchdog_startup_grace)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"watchdog_startup_grace 不是数字：{self.watchdog_startup_grace!r}"
            ) from exc
        if self.watchdog_startup_grace < 0:
            raise ConfigError("watchdog_startup_grace 不能小于 0")

        self.env = {str(key): str(value) for key, value in dict(self.env or {}).items()}
        if self.start_command is not None:
            command = [str(part) for part in self.start_command if str(part).strip()]
            if not command:
                raise ConfigError("start_command 不能是空列表")
            self.start_command = command

    # -- 派生路径 ---------------------------------------------------------
    @property
    def profile_dir(self) -> Path:
        return self.dsh_home / "profiles" / self.profile

    @property
    def patch_file(self) -> Path:
        return self.profile_dir / "cordis.patch.yml"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "runtime.json"

    @property
    def manual_stop_file(self) -> Path:
        """用户手动停止标记：存在时看门狗不自动拉起运行时。"""
        return self.state_dir / MANUAL_STOP_FILENAME

    @property
    def lock_dir(self) -> Path | None:
        """dsh-superagent 用 proper-lockfile 在 ``<state_dir>.lock`` 上锁（强制终止会残留）。"""
        name = self.state_dir.name
        return self.state_dir.with_name(name + ".lock") if name else None

    @property
    def resolved_log_dir(self) -> Path:
        return self.log_dir if self.log_dir is not None else self.state_dir / "logs"

    @property
    def log_file(self) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_.-]+", "-", self.profile).strip("-") or "runtime"
        return self.resolved_log_dir / f"runtime-{safe}.log"

    @property
    def launcher(self) -> list[str]:
        """启动器 argv 前缀；未显式配置时按 node/dsh 顺序探测。"""
        if self.start_command:
            return list(self.start_command)
        return resolve_launcher()

    def ensure_dirs(self) -> None:
        """创建运行所需目录（不含 profile 目录，由 ensure_profile 负责）。"""
        for path in (self.dsh_home, self.state_dir, self.resolved_log_dir):
            path.mkdir(parents=True, exist_ok=True)
