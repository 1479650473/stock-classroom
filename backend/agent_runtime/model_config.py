# -*- coding: utf-8 -*-
"""多模型 API 接入：模型提供方配置的存储、校验与环境变量映射。

本模块只负责**配置数据**，不做三件事：

- 不生成 profile patch（在 :mod:`backend.agent_runtime.manager` 里）；
- 不发网络请求（``/models/test`` 的探测在蓝图里）；
- 不启动/重启运行时。

存储与安全约束：

- 默认路径 ``<data root>/model_providers.json``；``SC_AGENT_MODEL_CONFIG`` 可覆盖。
  ``data root`` 取 ``SC_AGENT_RUNTIME_STATE_DIR``，否则与 :mod:`.config` 同一套
  开发期根目录（``DEFAULT_DEV_ROOT/state``）。
- 写文件用「同目录临时文件 + :func:`os.replace`」原子替换；临时文件权限尽力收到
  ``0o600``（Windows 上只是尽力而为，真正的边界见 README 的安全说明）。
- **api_key 绝不出现在日志、异常文本、审计或摘要里**；对外结构由
  :func:`public_settings` 统一裁剪（只给 ``hasKey`` 布尔）。
- 文件损坏（不是合法 JSON / 字段不合法）时 :func:`load_settings` 回退到内置默认值
  并只记 warning（消息里只有路径与原因，没有内容）。
- provider 的 ``vendor`` 决定厂商适配（模型目录/余额/诊断端点），显式值优先，
  否则按 ``api`` 推断（见 :mod:`backend.agent_runtime.provider_adapters`）；
  ``capabilities``（models/balance/usage）是只读派生，不落盘。
- 历史 id ``deepseek-official`` 自动迁移成 ``deepseek-api``（默认模型同步迁移；
  读到时尽力回写文件，写/读两侧都保证旧 id 不再出现）。

数据结构（写入文件时用 camelCase，与 API 的 GET/PUT body 一致）::

    {
      "version": 1,
      "default": {"provider": "deepseek-api", "model": "deepseek-flash"},
      "providers": [
        {"id": "deepseek-api", "displayName": "DeepSeek API",
         "api": "deepseek-messages", "vendor": "deepseek",
         "baseURL": "", "apiKeyEnv": "DEEPSEEK_API_KEY",
         "apiKey": "", "builtin": true,
         "models": [{"id": "deepseek-flash", "name": "DeepSeek Flash",
                     "contextWindow": 131072, "maxOutputTokens": 65536,
                     "inputModalities": ["text"], "outputModalities": ["text"],
                     "effortLevels": ["low", "high", "max"], "ownedBy": "deepseek"}]}
      ],
      "updatedAt": "2026-11-04T18:00:00+08:00"
    }
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import (
    DEFAULT_DEV_ROOT,
    DEFAULT_MODEL_KEY_NAME,
    MODEL_CONFIG_FILENAME,
    CredentialError,
    read_model_key,
)
from .provider_adapters import (
    ALLOWED_EFFORT_LEVELS,
    ALLOWED_MODALITIES,
    Vendor,
    capabilities_for,
    preset_for,
    resolve_vendor,
    vendor_presets,
)

logger = logging.getLogger(__name__)

#: 覆盖配置文件路径的环境变量。
DEFAULT_CONFIG_ENV = "SC_AGENT_MODEL_CONFIG"
#: 配置文件默认文件名（与 :mod:`.config` 的常量保持一致）。
CONFIG_FILENAME = MODEL_CONFIG_FILENAME
#: 写操作审计文件（JSON Lines，与配置文件同目录）；只记 id/数量/是否含 key。
AUDIT_FILENAME = "model_providers_audit.jsonl"

#: 内置 provider：直接走 DSH 的 ``llm-deepseek``（Messages 网关）路由。
BUILTIN_PROVIDER_ID = "deepseek-api"
BUILTIN_DISPLAY_NAME = "DeepSeek API"
BUILTIN_API = "deepseek-messages"
#: 历史内置 id → 现 id。``deepseek-official`` 是账户时代遗留的 id，
#: 读到/收到时自动迁移（避免旧配置文件与旧前端继续传播账户语义）。
LEGACY_PROVIDER_IDS: dict[str, str] = {"deepseek-official": BUILTIN_PROVIDER_ID}
#: 自定义 provider 可用的网关协议（``llm-pi-ai`` 支持的三类）。
GATEWAY_APIS: tuple[str, ...] = (
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
)
SUPPORTED_APIS: frozenset[str] = frozenset({BUILTIN_API, *GATEWAY_APIS})

MAX_PROVIDERS = 12
MAX_MODELS_PER_PROVIDER = 200
MAX_API_KEY_LENGTH = 8192
MAX_BASE_URL_LENGTH = 2048
MAX_DISPLAY_NAME = 64
MAX_MODEL_ID = 128
MAX_OWNED_BY = 64
MAX_CONTEXT_WINDOW = 10_000_000
MAX_OUTPUT_TOKENS = 10_000_000
#: 单个模型的模态/推理强度列表上限（防异常长列表）。
MAX_METADATA_ITEMS = 16

#: provider id 规则：小写字母开头，允许数字与连字符，2..32 字符。
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: 审计脱敏时按字段名丢弃的键（防御性：调用方即使误传也不会落盘）。
_SECRET_FIELD_NAMES = frozenset(
    {"apikey", "api_key", "key", "token", "secret", "authorization", "password"}
)


class ModelConfigError(RuntimeError):
    """模型配置无法写入（磁盘/权限问题）；消息只含路径与异常类型。"""


class ValidationError(ValueError):
    """模型配置不合法。

    ``detail["reason"]`` 是稳定、机器可读的原因（蓝图映射成
    ``company_invalid_argument`` 的 ``error.details.reason``）；消息里绝不带
    api_key 的值。
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_provider",
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.field = field

    @property
    def detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"reason": self.reason}
        if self.field:
            payload["field"] = self.field
        return payload


@dataclass(slots=True)
class ModelEntry:
    """provider 目录里的一个模型（含可选的上游元数据，供 UI 展示）。

    元数据只用于展示/诊断，不写进 profile patch（DSH 侧仍只认 id/name/contextWindow）。
    """

    id: str
    name: str = ""
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    effort_levels: tuple[str, ...] = ()
    owned_by: str = ""

    def as_dict(self) -> dict[str, Any]:
        """对外（GET / PUT / 文件）的 camelCase 视图；空值不写。"""
        payload: dict[str, Any] = {"id": self.id}
        if self.name:
            payload["name"] = self.name
        if self.owned_by:
            payload["ownedBy"] = self.owned_by
        if self.context_window:
            payload["contextWindow"] = int(self.context_window)
        if self.max_output_tokens:
            payload["maxOutputTokens"] = int(self.max_output_tokens)
        if self.input_modalities:
            payload["inputModalities"] = list(self.input_modalities)
        if self.output_modalities:
            payload["outputModalities"] = list(self.output_modalities)
        if self.effort_levels:
            payload["effortLevels"] = list(self.effort_levels)
        return payload


@dataclass(slots=True)
class ModelProvider:
    """一个模型提供方（内置 DeepSeek API 或自定义网关）。

    ``api_key`` 是唯一允许保存密钥的字段；它绝不进入 repr / 日志 / 摘要
    （``repr=False`` 只是第一道保险，对外结构另外由 :func:`public_settings` 裁剪）。

    ``vendor`` 决定厂商适配行为（模型目录/余额/诊断端点），保存的是**解析后**的值；
    ``capabilities`` 是只读派生（models/balance/usage）。
    """

    id: str
    display_name: str = ""
    api: str = "openai-completions"
    vendor: str = ""
    base_url: str = ""
    api_key_env: str = ""
    api_key: str = field(default="", repr=False)
    models: list[ModelEntry] = field(default_factory=list)
    builtin: bool = False

    @property
    def model_ids(self) -> list[str]:
        return [entry.id for entry in self.models]

    @property
    def vendor_value(self) -> Vendor:
        """解析后的厂商枚举（显式 vendor 优先，否则按 api 推断）。"""
        return resolve_vendor(vendor=self.vendor, api=self.api)

    @property
    def capabilities(self) -> dict[str, bool]:
        """只读能力派生：``models`` / ``balance`` / ``usage``。"""
        return capabilities_for(self.vendor_value)


@dataclass(slots=True)
class ModelSettings:
    """完整的模型配置：默认模型 + 全部 provider。"""

    default_provider: str = BUILTIN_PROVIDER_ID
    default_model: str = "deepseek-flash"
    providers: list[ModelProvider] = field(default_factory=list)
    updated_at: str = ""


# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _text(
    value: object,
    *,
    field_name: str,
    reason: str,
    max_length: int = 0,
    allow_empty: bool = True,
) -> str:
    """读取一个可选文本字段：非字符串/超长/（不允许时）空串都抛 ValidationError。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(
            f"{field_name} 必须是字符串", reason=reason, field=field_name
        )
    text = value.strip()
    if not text:
        if allow_empty:
            return ""
        raise ValidationError(
            f"{field_name} 不能为空", reason=reason, field=field_name
        )
    if max_length and len(text) > max_length:
        raise ValidationError(
            f"{field_name} 过长（>{max_length} 字符）", reason=reason, field=field_name
        )
    return text


def _positive_int(value: object, *, field_name: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{field_name} 必须是正整数", reason="invalid_model", field=field_name
        )
    if value <= 0 or value > maximum:
        raise ValidationError(
            f"{field_name} 超出范围（1..{maximum}）",
            reason="invalid_model",
            field=field_name,
        )
    return int(value)


def _pick(payload: Mapping[str, Any], *names: str) -> Any:
    """按顺序取第一个存在的键（兼容 camelCase 与 snake_case）。"""
    for name in names:
        if name in payload:
            return payload[name]
    return None


def _metadata_tokens(
    value: object,
    *,
    field_name: str,
    allowed: Sequence[str],
    max_items: int = MAX_METADATA_ITEMS,
) -> tuple[str, ...]:
    """校验模态/推理强度列表：只允许已知标记（大小写不敏感、去重、保序）。"""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ValidationError(
            f"{field_name} 必须是字符串列表", reason="invalid_model", field=field_name
        )
    if len(value) > max_items:
        raise ValidationError(
            f"{field_name} 最多 {max_items} 项",
            reason="invalid_model",
            field=field_name,
        )
    tokens: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValidationError(
                f"{field_name} 只能是字符串",
                reason="invalid_model",
                field=field_name,
            )
        token = item.strip().lower()
        if not token:
            continue
        if token not in allowed:
            raise ValidationError(
                f"{field_name} 含未知取值：{token[:16]}",
                reason="invalid_model",
                field=field_name,
            )
        if token not in tokens:
            tokens.append(token)
    return tuple(tokens)


def _optional_positive_int(
    value: object, *, field_name: str, maximum: int
) -> int | None:
    if value is None:
        return None
    return _positive_int(value, field_name=field_name, maximum=maximum)


def default_env_name(provider_id: str) -> str:
    """由 provider id 推导默认的 apiKeyEnv，例如 ``acme`` → ``ACME_API_KEY``。"""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", str(provider_id or "")).strip("_").upper()
    return f"{cleaned or 'PROVIDER'}_API_KEY"


# ---------------------------------------------------------------------------
# 默认值 / 路径
# ---------------------------------------------------------------------------
def default_settings() -> ModelSettings:
    """内置默认：一个 ``deepseek-api`` provider + ``deepseek-flash``。

    与 DSH 当前版本的 ``llm-deepseek`` 内置目录一致（``deepseek-flash`` /
    ``deepseek-v4-pro``）；``models`` 与内置目录相等时 dsh 视为「未自定义」，
    仍会跟随官方 ``/models`` 列表。
    """
    builtin = ModelProvider(
        id=BUILTIN_PROVIDER_ID,
        display_name=BUILTIN_DISPLAY_NAME,
        api=BUILTIN_API,
        vendor=Vendor.DEEPSEEK.value,
        base_url="",
        api_key_env=DEFAULT_MODEL_KEY_NAME,
        api_key="",
        models=[
            ModelEntry(id="deepseek-flash", name="DeepSeek Flash"),
            ModelEntry(id="deepseek-v4-pro", name="DeepSeek V4 Pro"),
        ],
        builtin=True,
    )
    return ModelSettings(
        default_provider=BUILTIN_PROVIDER_ID,
        default_model="deepseek-flash",
        providers=[builtin],
        updated_at="",
    )


def migrate_provider_id(value: object) -> str:
    """把历史 provider id 迁到现 id（``deepseek-official`` → ``deepseek-api``）。"""
    text = str(value or "").strip()
    return LEGACY_PROVIDER_IDS.get(text, text)


def _default_data_root() -> Path:
    raw = (os.environ.get("SC_AGENT_RUNTIME_STATE_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_DEV_ROOT / "state"


def settings_path(data_root: Path | str | None = None) -> Path:
    """配置文件路径：``SC_AGENT_MODEL_CONFIG`` → 显式 ``data_root`` → 默认数据根。"""
    override = (os.environ.get(DEFAULT_CONFIG_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    base = Path(data_root).expanduser() if data_root is not None else _default_data_root()
    return base / CONFIG_FILENAME


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def _validate_base_url(value: object, *, required: bool) -> str:
    """校验 baseURL：http(s)、无凭据/查询串/片段；错误消息不回显 URL 本身。"""
    text = _text(
        value,
        field_name="baseURL",
        reason="invalid_base_url",
        max_length=MAX_BASE_URL_LENGTH,
        allow_empty=True,
    )
    if not text:
        if required:
            raise ValidationError(
                "自定义 provider 必须填写 baseURL",
                reason="missing_base_url",
                field="baseURL",
            )
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValidationError(
            "baseURL 不是合法 URL", reason="invalid_base_url", field="baseURL"
        ) from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValidationError(
            "baseURL 必须是 http(s) 且带主机名",
            reason="invalid_base_url",
            field="baseURL",
        )
    if parts.username is not None or parts.password is not None:
        raise ValidationError(
            "baseURL 不能内嵌用户名/密码",
            reason="invalid_base_url",
            field="baseURL",
        )
    if parts.query or parts.fragment:
        raise ValidationError(
            "baseURL 不能带查询串或片段",
            reason="invalid_base_url",
            field="baseURL",
        )
    return text


def _parse_models(raw: object, *, provider_id: str, required: bool) -> list[ModelEntry]:
    if raw is None:
        raw = []
    if not isinstance(raw, (list, tuple)):
        raise ValidationError(
            "models 必须是列表", reason="invalid_model", field="models"
        )
    if len(raw) > MAX_MODELS_PER_PROVIDER:
        raise ValidationError(
            f"每个 provider 最多 {MAX_MODELS_PER_PROVIDER} 个模型",
            reason="too_many_models",
            field="models",
        )
    if required and not raw:
        raise ValidationError(
            f"自定义 provider {provider_id} 至少需要 1 个模型",
            reason="missing_models",
            field="models",
        )
    entries: list[ModelEntry] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValidationError(
                f"models[{index}] 必须是对象",
                reason="invalid_model",
                field="models",
            )
        model_id = _text(
            _pick(item, "id"),
            field_name="models[].id",
            reason="invalid_model",
            max_length=MAX_MODEL_ID,
            allow_empty=False,
        )
        if model_id in seen:
            raise ValidationError(
                f"模型 id 重复：{model_id}",
                reason="duplicate_model_id",
                field="models",
            )
        seen.add(model_id)
        name = _text(
            _pick(item, "name"),
            field_name="models[].name",
            reason="invalid_model",
            max_length=MAX_DISPLAY_NAME,
        )
        window = _optional_positive_int(
            _pick(item, "contextWindow", "context_window"),
            field_name="models[].contextWindow",
            maximum=MAX_CONTEXT_WINDOW,
        )
        max_output = _optional_positive_int(
            _pick(item, "maxOutputTokens", "max_output_tokens"),
            field_name="models[].maxOutputTokens",
            maximum=MAX_OUTPUT_TOKENS,
        )
        owned_by = _text(
            _pick(item, "ownedBy", "owned_by"),
            field_name="models[].ownedBy",
            reason="invalid_model",
            max_length=MAX_OWNED_BY,
        )
        entries.append(
            ModelEntry(
                id=model_id,
                name=name,
                context_window=window,
                max_output_tokens=max_output,
                input_modalities=_metadata_tokens(
                    _pick(item, "inputModalities", "input_modalities"),
                    field_name="models[].inputModalities",
                    allowed=ALLOWED_MODALITIES,
                ),
                output_modalities=_metadata_tokens(
                    _pick(item, "outputModalities", "output_modalities"),
                    field_name="models[].outputModalities",
                    allowed=ALLOWED_MODALITIES,
                ),
                effort_levels=_metadata_tokens(
                    _pick(item, "effortLevels", "effort_levels"),
                    field_name="models[].effortLevels",
                    allowed=ALLOWED_EFFORT_LEVELS,
                ),
                owned_by=owned_by,
            )
        )
    return entries


def validate_provider(payload: object) -> ModelProvider:
    """校验单个 provider 对象（PUT 的 providers[i] 与 ``/models/test`` 共用）。"""
    if not isinstance(payload, Mapping):
        raise ValidationError("provider 必须是对象", reason="invalid_provider")

    raw_provider_id = _text(
        _pick(payload, "id"),
        field_name="id",
        reason="invalid_provider_id",
        max_length=32,
        allow_empty=False,
    )
    # 历史 id 迁移：deepseek-official → deepseek-api（账户时代遗留）。
    provider_id = migrate_provider_id(raw_provider_id)
    if _PROVIDER_ID_RE.fullmatch(provider_id) is None:
        raise ValidationError(
            "provider id 必须匹配 ^[a-z][a-z0-9-]{1,31}$",
            reason="invalid_provider_id",
            field="id",
        )

    builtin = bool(
        payload.get("builtin", provider_id == BUILTIN_PROVIDER_ID)
    )
    if builtin and provider_id != BUILTIN_PROVIDER_ID:
        raise ValidationError(
            f"内置 provider 只能是 {BUILTIN_PROVIDER_ID}",
            reason="builtin_not_allowed",
            field="builtin",
        )
    if builtin is False and provider_id == BUILTIN_PROVIDER_ID:
        # 内置 provider 的身份由路由决定，不接受把它降级成自定义 provider。
        raise ValidationError(
            f"{BUILTIN_PROVIDER_ID} 是内置 provider，不能关闭 builtin",
            reason="builtin_not_allowed",
            field="builtin",
        )

    api = _text(
        _pick(payload, "api"),
        field_name="api",
        reason="invalid_api",
        max_length=64,
        allow_empty=False,
    )
    if api not in SUPPORTED_APIS:
        raise ValidationError(
            "api 必须是 " + " / ".join(sorted(SUPPORTED_APIS)),
            reason="invalid_api",
            field="api",
        )
    if builtin and api != BUILTIN_API:
        raise ValidationError(
            f"内置 provider 必须使用 {BUILTIN_API}",
            reason="invalid_api",
            field="api",
        )
    if not builtin and api == BUILTIN_API:
        raise ValidationError(
            "自定义 provider 必须使用网关协议"
            "（openai-completions / openai-responses / anthropic-messages）",
            reason="invalid_api",
            field="api",
        )

    raw_vendor = _text(
        _pick(payload, "vendor"),
        field_name="vendor",
        reason="invalid_vendor",
        max_length=32,
    )
    if raw_vendor:
        parsed_vendor = Vendor.parse(raw_vendor)
        if parsed_vendor is None:
            raise ValidationError(
                "vendor 必须是 " + " / ".join(vendor.value for vendor in Vendor),
                reason="invalid_vendor",
                field="vendor",
            )
        vendor = parsed_vendor.value
    else:
        vendor = resolve_vendor(api=api).value
    if builtin and vendor != Vendor.DEEPSEEK.value:
        raise ValidationError(
            "内置 provider 必须 vendor=deepseek",
            reason="invalid_vendor",
            field="vendor",
        )

    display_name = _text(
        _pick(payload, "displayName", "display_name"),
        field_name="displayName",
        reason="invalid_provider",
        max_length=MAX_DISPLAY_NAME,
    )
    if builtin and provider_id != raw_provider_id:
        # 旧 id 迁移时把「官方」文案一并换成 API 语义（保留用户自定义的其它名字）。
        lowered = display_name.lower()
        if not display_name or "官方" in display_name or "official" in lowered:
            display_name = BUILTIN_DISPLAY_NAME
    base_url = _validate_base_url(
        _pick(payload, "baseURL", "base_url"),
        # 厂商预设自带 baseURL（openai/anthropic/deepseek）时可留空；
        # openai-compatible / custom 必须显式填写。
        required=not builtin and preset_for(vendor).requires_base_url,
    )

    api_key_env = _text(
        _pick(payload, "apiKeyEnv", "api_key_env"),
        field_name="apiKeyEnv",
        reason="invalid_api_key_env",
        max_length=64,
    )
    if not api_key_env:
        api_key_env = DEFAULT_MODEL_KEY_NAME if builtin else default_env_name(provider_id)
    if _ENV_NAME_RE.fullmatch(api_key_env) is None:
        raise ValidationError(
            "apiKeyEnv 必须是合法的环境变量名",
            reason="invalid_api_key_env",
            field="apiKeyEnv",
        )

    api_key = payload.get("apiKey", payload.get("api_key"))
    if api_key is None:
        api_key = ""
    if not isinstance(api_key, str):
        raise ValidationError(
            "apiKey 必须是字符串", reason="invalid_api_key", field="apiKey"
        )
    api_key = api_key.strip()
    if len(api_key) > MAX_API_KEY_LENGTH:
        raise ValidationError(
            f"apiKey 过长（>{MAX_API_KEY_LENGTH} 字符）",
            reason="invalid_api_key",
            field="apiKey",
        )
    if "\r" in api_key or "\n" in api_key:
        raise ValidationError(
            "apiKey 不能包含换行", reason="invalid_api_key", field="apiKey"
        )

    models = _parse_models(
        _pick(payload, "models"), provider_id=provider_id, required=not builtin
    )
    return ModelProvider(
        id=provider_id,
        display_name=display_name,
        api=api,
        vendor=vendor,
        base_url=base_url,
        api_key_env=api_key_env,
        api_key=api_key,
        models=models,
        builtin=builtin,
    )


def validate_settings(payload: object) -> ModelSettings:
    """把 PUT body / 文件内容校验成 :class:`ModelSettings`（纯函数）。

    :raises ValidationError: 任一字段不合法（``detail.reason`` 稳定可读）
    """
    if not isinstance(payload, Mapping):
        raise ValidationError("模型配置必须是对象", reason="invalid_payload")

    raw_providers = payload.get("providers")
    if raw_providers is None:
        raw_providers = []
    if not isinstance(raw_providers, (list, tuple)):
        raise ValidationError(
            "providers 必须是列表", reason="invalid_providers", field="providers"
        )
    if len(raw_providers) > MAX_PROVIDERS:
        raise ValidationError(
            f"最多 {MAX_PROVIDERS} 个 provider",
            reason="too_many_providers",
            field="providers",
        )

    providers: list[ModelProvider] = []
    seen: set[str] = set()
    for item in raw_providers:
        provider = validate_provider(item)
        if provider.id in seen:
            raise ValidationError(
                f"provider id 重复：{provider.id}",
                reason="duplicate_provider_id",
                field="providers",
            )
        seen.add(provider.id)
        providers.append(provider)

    default = payload.get("default")
    if default is None:
        default = {
            "provider": _pick(payload, "defaultProvider", "default_provider"),
            "model": _pick(payload, "defaultModel", "default_model"),
        }
    if not isinstance(default, Mapping):
        raise ValidationError(
            "default 必须是 {provider, model} 对象",
            reason="invalid_default",
            field="default",
        )
    default_provider = migrate_provider_id(
        _text(
            _pick(default, "provider"),
            field_name="default.provider",
            reason="invalid_default_provider",
            allow_empty=False,
        )
    )
    default_model = _text(
        _pick(default, "model"),
        field_name="default.model",
        reason="invalid_default_model",
        allow_empty=False,
    )
    target = next((provider for provider in providers if provider.id == default_provider), None)
    if target is None:
        raise ValidationError(
            f"default.provider 指向不存在的 provider：{default_provider}",
            reason="invalid_default_provider",
            field="default.provider",
        )
    if default_model not in target.model_ids:
        raise ValidationError(
            f"default.model 不在 {default_provider} 的 models 里：{default_model}",
            reason="invalid_default_model",
            field="default.model",
        )

    updated_at = _text(
        _pick(payload, "updatedAt", "updated_at"),
        field_name="updatedAt",
        reason="invalid_payload",
        max_length=64,
    ) or _now_iso()

    return ModelSettings(
        default_provider=default_provider,
        default_model=default_model,
        providers=providers,
        updated_at=updated_at,
    )


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------
def _provider_payload(provider: ModelProvider) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": provider.id,
        "displayName": provider.display_name,
        "api": provider.api,
        "vendor": provider.vendor,
        "baseURL": provider.base_url,
        "apiKeyEnv": provider.api_key_env,
        "builtin": bool(provider.builtin),
        "models": [entry.as_dict() for entry in provider.models],
    }
    if provider.api_key:
        item["apiKey"] = provider.api_key
    return item


def _to_payload(settings: ModelSettings, *, updated_at: str | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "default": {
            "provider": settings.default_provider,
            "model": settings.default_model,
        },
        "providers": [_provider_payload(provider) for provider in settings.providers],
        "updatedAt": updated_at or settings.updated_at or _now_iso(),
    }


def _payload_needs_migration(payload: Mapping[str, Any]) -> bool:
    """读到的原始 payload 里是否还有历史 provider id（需要回写迁移）。"""
    if not LEGACY_PROVIDER_IDS:
        return False
    default = payload.get("default")
    if isinstance(default, Mapping):
        if str(default.get("provider") or "") in LEGACY_PROVIDER_IDS:
            return True
    elif str(
        payload.get("defaultProvider") or payload.get("default_provider") or ""
    ) in LEGACY_PROVIDER_IDS:
        return True
    providers = payload.get("providers")
    if isinstance(providers, (list, tuple)):
        for item in providers:
            if isinstance(item, Mapping) and str(item.get("id") or "") in LEGACY_PROVIDER_IDS:
                return True
    return False


def _write_payload(payload: Mapping[str, Any], target: Path) -> None:
    """把完整 payload 原子写入 ``target``（父目录按需创建，权限尽力 0600）。"""
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(text, encoding="utf-8", newline="\n")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, target)
    except OSError as exc:
        raise ModelConfigError(
            f"无法写入模型配置：{target}（{type(exc).__name__}）"
        ) from exc
    finally:
        _unlink_quietly(temporary)


def load_settings(
    path: Path | str | None = None, *, migrate: bool = True
) -> ModelSettings:
    """读取配置；文件不存在/不可读/损坏时回退 :func:`default_settings`。

    回退只记 warning（路径 + 原因），不会尝试覆盖或删除坏文件，也不会打印内容。

    历史 id 迁移：读到 ``deepseek-official`` 时内存结构改成 ``deepseek-api``，
    并在 ``migrate=True``（默认）时尽力把迁移结果原子回写文件（失败只 warning），
    保证旧 id 不会继续出现在磁盘上。``migrate=False`` 只改内存视图。
    """
    target = settings_path() if path is None else Path(path).expanduser()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_settings()
    except OSError as exc:
        logger.warning("读取模型配置失败：%s（%s）", target, type(exc).__name__)
        return default_settings()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("模型配置不是合法 JSON，回退默认：%s", target)
        return default_settings()
    if not isinstance(payload, Mapping):
        logger.warning("模型配置不是 JSON 对象，回退默认：%s", target)
        return default_settings()
    try:
        settings = validate_settings(payload)
    except ValidationError as exc:
        logger.warning(
            "模型配置校验失败（%s），回退默认：%s", exc.reason, target
        )
        return default_settings()
    if migrate and _payload_needs_migration(payload):
        try:
            _write_payload(_to_payload(settings), target)
        except ModelConfigError as exc:
            logger.warning("%s", exc)
        else:
            logger.info("模型配置已迁移历史 provider id：%s", target)
    return settings


def save_settings(
    settings: ModelSettings, path: Path | str | None = None
) -> dict[str, Any]:
    """原子写入配置，返回**不含 key** 的摘要。

    写入流程：创建父目录 → 同目录临时文件 → 尽力 ``chmod 0o600`` →
    :func:`os.replace`。失败抛 :class:`ModelConfigError`（消息只含路径/异常类型）。
    """
    target = settings_path() if path is None else Path(path).expanduser()
    timestamp = _now_iso()
    _write_payload(_to_payload(settings, updated_at=timestamp), target)

    return {
        "path": str(target),
        "default": {
            "provider": settings.default_provider,
            "model": settings.default_model,
        },
        "providers": [
            {
                "id": provider.id,
                "builtin": bool(provider.builtin),
                "modelCount": len(provider.models),
                "hasKey": bool(provider.api_key),
            }
            for provider in settings.providers
        ],
        "providerCount": len(settings.providers),
        "updatedAt": timestamp,
    }


# ---------------------------------------------------------------------------
# 对外视图 / 环境变量映射 / 凭据来源
# ---------------------------------------------------------------------------
def env_for_providers(settings: ModelSettings) -> dict[str, str]:
    """``apiKeyEnv -> api_key``；空 key 不注入（沿用环境/凭证文件）。

    同名环境变量以最后一个 provider 为准（配置校验保证 provider id 唯一，
    apiKeyEnv 允许重复，例如两个网关共用一个 key 变量）。
    """
    resolved: dict[str, str] = {}
    for provider in settings.providers:
        name = str(provider.api_key_env or "").strip()
        key = str(provider.api_key or "").strip()
        if name and key:
            resolved[name] = key
    return resolved


def _credential_file_has_key(key_file: Path | str | None) -> bool:
    if key_file is None:
        return False
    try:
        read_model_key(Path(key_file))
    except CredentialError:
        return False
    except OSError:
        return False
    return True


def provider_has_key(
    provider: ModelProvider,
    *,
    environ: Mapping[str, str] | None = None,
    credential_file_has_key: bool = False,
) -> bool:
    """provider 是否有可用 key：配置里的 key → 同名环境变量 → 内置的路由凭据文件。"""
    if str(provider.api_key or "").strip():
        return True
    env = os.environ if environ is None else environ
    if provider.api_key_env and str(env.get(provider.api_key_env) or "").strip():
        return True
    if credential_file_has_key and (
        provider.builtin or provider.api_key_env == DEFAULT_MODEL_KEY_NAME
    ):
        return True
    return False


def credentials_source(
    settings: ModelSettings,
    *,
    key_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """有效凭据来源（不含值）：``settings`` / ``credentials_file`` / ``environment`` / ``none``。"""
    env = os.environ if environ is None else environ
    if any(str(provider.api_key or "").strip() for provider in settings.providers):
        return {"source": "settings"}
    if _credential_file_has_key(key_file):
        return {"source": "credentials_file"}
    for provider in settings.providers:
        name = str(provider.api_key_env or "").strip()
        if name and str(env.get(name) or "").strip():
            return {"source": "environment"}
    return {"source": "none"}


def public_settings(
    settings: ModelSettings,
    *,
    key_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """GET/PUT 响应用的视图：**绝不包含 apiKey**，只给 ``hasKey``。

    除了 provider 的基本字段，还给设置页/驾驶舱需要的派生信息：

    - ``vendor``：解析后的厂商（deepseek/openai/anthropic/openai-compatible/custom）；
    - ``capabilities``：``{models, balance, usage}`` 只读布尔；
    - ``models``：含 contextWindow / maxOutputTokens / 模态 / 推理强度等元数据；
    - ``routableProviders``：有 key 且至少 1 个模型的 provider id（可直接发起对话）；
    - ``vendors``：厂商预设（默认 baseURL / apiKeyEnv / 能力），供"设置可调"。
    """
    env = os.environ if environ is None else environ
    credential_ok = _credential_file_has_key(key_file)
    providers: list[dict[str, Any]] = []
    routable: list[str] = []
    for provider in settings.providers:
        has_key = provider_has_key(
            provider,
            environ=env,
            credential_file_has_key=credential_ok,
        )
        models = [entry.as_dict() for entry in provider.models]
        providers.append(
            {
                "id": provider.id,
                "displayName": provider.display_name,
                "api": provider.api,
                "vendor": provider.vendor_value.value,
                "baseURL": provider.base_url,
                "apiKeyEnv": provider.api_key_env,
                "builtin": bool(provider.builtin),
                "models": models,
                "capabilities": provider.capabilities,
                "hasKey": has_key,
            }
        )
        if has_key and models:
            routable.append(provider.id)
    return {
        "default": {
            "provider": settings.default_provider,
            "model": settings.default_model,
        },
        "providers": providers,
        "routableProviders": routable,
        "vendors": [preset.as_dict() for preset in vendor_presets()],
        "updatedAt": settings.updated_at,
        "credentials": credentials_source(
            settings, key_file=key_file, environ=env
        ),
    }


# ---------------------------------------------------------------------------
# 审计（只记 provider id / 数量 / 是否含 key）
# ---------------------------------------------------------------------------
def _sanitize(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, Mapping):
        return {
            str(name): _sanitize(item, secrets)
            for name, item in value.items()
            if str(name).strip().lower() not in _SECRET_FIELD_NAMES
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, str):
        text = value
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, "***")
        return text
    return value


def audit_path(path: Path | str | None = None) -> Path:
    """审计文件路径：默认与配置文件同目录；``path`` 显式覆盖时按文件处理。"""
    if path is not None:
        return Path(path).expanduser()
    return settings_path().parent / AUDIT_FILENAME


def append_audit(
    action: str,
    payload: Mapping[str, Any],
    *,
    path: Path | str | None = None,
    secrets: Sequence[str] = (),
) -> bool:
    """追加一行 JSON Lines 审计；失败只告警（不影响保存结果）。

    调用方应只传 id/数量/布尔标记；``secrets`` 是额外保险——payload 里出现的
    密钥值会被替换成 ``***``，名字像密钥的字段直接丢弃。
    """
    target = audit_path(path)
    entry = {
        "ts": _now_iso(),
        "action": str(action),
        "payload": _sanitize(dict(payload), [str(item) for item in secrets if item]),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except OSError as exc:
        logger.warning("写模型配置审计失败：%s（%s）", target, type(exc).__name__)
        return False


__all__ = [
    "DEFAULT_CONFIG_ENV",
    "CONFIG_FILENAME",
    "AUDIT_FILENAME",
    "BUILTIN_PROVIDER_ID",
    "BUILTIN_DISPLAY_NAME",
    "BUILTIN_API",
    "LEGACY_PROVIDER_IDS",
    "GATEWAY_APIS",
    "SUPPORTED_APIS",
    "MAX_PROVIDERS",
    "MAX_MODELS_PER_PROVIDER",
    "MAX_CONTEXT_WINDOW",
    "MAX_OUTPUT_TOKENS",
    "ModelConfigError",
    "ValidationError",
    "ModelEntry",
    "ModelProvider",
    "ModelSettings",
    "default_settings",
    "default_env_name",
    "migrate_provider_id",
    "settings_path",
    "validate_provider",
    "validate_settings",
    "load_settings",
    "save_settings",
    "env_for_providers",
    "provider_has_key",
    "credentials_source",
    "public_settings",
    "audit_path",
    "append_audit",
]
