"""agent 运行时进程管理（Q0/Q1 基础设施）。

对外暴露：

- :class:`RuntimeConfig`：路径、端口、启动器、凭据文件与多模型配置路径；
- :class:`RuntimeManager`：start / stop / status / wait_ready / ensure_profile /
  apply_model_settings；
- :class:`RuntimeStatus`：状态快照（dataclass）；
- 多模型配置：:class:`ModelSettings` / :class:`ModelProvider`，以及
  :func:`load_settings` / :func:`save_settings` / :func:`validate_settings` /
  :func:`env_for_providers`（模块 :mod:`backend.agent_runtime.model_config`）。

命令行入口：``python -m backend.agent_runtime.cli start|stop|status|health|logs``。
"""

from .config import RuntimeConfig
from .manager import RuntimeManager, RuntimeStatus
from .model_config import (
    ModelEntry,
    ModelProvider,
    ModelSettings,
    ModelConfigError,
    ValidationError,
    default_settings,
    env_for_providers,
    load_settings,
    public_settings,
    save_settings,
    settings_path,
    validate_settings,
)

__all__ = [
    "RuntimeConfig",
    "RuntimeManager",
    "RuntimeStatus",
    "ModelEntry",
    "ModelProvider",
    "ModelSettings",
    "ModelConfigError",
    "ValidationError",
    "default_settings",
    "env_for_providers",
    "load_settings",
    "public_settings",
    "save_settings",
    "settings_path",
    "validate_settings",
]
