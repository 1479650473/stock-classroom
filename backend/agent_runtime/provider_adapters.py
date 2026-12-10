# -*- coding: utf-8 -*-
"""厂商适配层：模型目录、余额、诊断与用量契约（纯标准库，不发配置写盘）。

本模块只负责**一次实时上游调用**的适配，不读写 ``model_providers.json``、不碰
profile patch、也不启动/重启运行时（那些在 :mod:`.model_config` /
:mod:`.manager` / 蓝图里）。可以把它看成 provider 配置与厂商 HTTP 接口之间
的一层薄适配：

- :class:`Vendor` 枚举 + 厂商预设（baseURL / apiKeyEnv / 协议 / 能力）；
- :func:`fetch_models` → :class:`ModelCatalog`：``GET {base}/models``；
- :func:`fetch_balance` → :class:`BalanceInfo`：DeepSeek 专属
  ``GET {origin}/user/balance``，其它厂商返回 ``None``（能力不支持）；
- :func:`diagnose` → :class:`Diagnostics`：models + balance 两步，各自记录
  耗时、状态与**安全错误码**；
- 用量：本产品用量由运行时 supervisor 汇总，这里只提供白名单裁剪
  :func:`sanitize_usage`（与厂商无关）。

安全约束（硬性）：

- API Key 只出现在本次请求的请求头里（内存），不落日志、不进异常文本、
  不进返回值；本模块不打印任何请求/响应正文；
- 异常统一转成 :class:`ProviderAdapterError` 子类，消息只用固定的中文/机器码，
  **绝不携带 key、baseURL 凭据或上游原文**；``safe_message`` 即对外文案；
- 响应体最多读 :data:`MAX_RESPONSE_BYTES`（2 MiB），超限按非法响应处理；
- 超时固定（默认 :data:`DEFAULT_TIMEOUT` 秒）；baseURL 由配置层校验过是
  http(s) 且无内嵌用户名/密码，本模块只做 ``{base}/models`` 这类拼接，
  urllib 默认的重定向保持允许（仍是 http(s)）。

错误分类（``code``）：

``missing_key`` / ``auth`` / ``rate_limited`` / ``timeout`` / ``network`` /
``http_error`` / ``invalid_response`` / ``unsupported``。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

#: 单次上游请求的默认超时（秒）。
DEFAULT_TIMEOUT = 10.0
#: 读取上游响应体的上限（2 MiB）；超限按 ``invalid_response`` 处理。
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
#: 单次目录最多解析的模型数（防异常大目录）。
MAX_MODELS = 500
#: 请求头里的 User-Agent（不暴露内部路径/版本详情）。
USER_AGENT = "stock-classroom-provider-adapter"
#: Anthropic 协议要求的版本头。
ANTHROPIC_VERSION = "2023-06-01"

#: 模型元数据里允许的模态标记。
ALLOWED_MODALITIES: tuple[str, ...] = ("text", "image", "audio", "video", "file")
#: 模型元数据里允许的推理强度级别。
ALLOWED_EFFORT_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high", "max")
#: 用量端点的合法 scope。
USAGE_SCOPES: tuple[str, ...] = ("supervisor", "company")
#: 用量响应白名单（其余上游字段一律不透传）。
USAGE_FIELDS: tuple[str, ...] = (
    "scope",
    "totals",
    "by_provider_model",
    "sessions",
    "generated_at",
)


class Vendor(str, Enum):
    """模型厂商（决定端点形状与鉴权方式，不等于品牌名）。"""

    DEEPSEEK = "deepseek"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OPENAI_COMPATIBLE = "openai-compatible"
    CUSTOM = "custom"

    @classmethod
    def parse(cls, value: object) -> "Vendor | None":
        """把外部值解析成枚举；非法/空返回 ``None``（调用方决定回退）。"""
        if isinstance(value, Vendor):
            return value
        text = str(value or "").strip().lower()
        for member in cls:
            if member.value == text:
                return member
        return None


@dataclass(frozen=True, slots=True)
class VendorPreset:
    """厂商预设：仅描述**协议与默认值**，真实 key 永远来自配置/环境/凭据文件。"""

    vendor: Vendor
    display_name: str
    api: str
    base_url: str = ""
    api_key_env: str = ""
    anthropic_base_url: str = ""
    requires_base_url: bool = False

    @property
    def supports_balance(self) -> bool:
        return self.vendor is Vendor.DEEPSEEK

    @property
    def capabilities(self) -> dict[str, bool]:
        return capabilities_for(self.vendor)

    def as_dict(self) -> dict[str, Any]:
        """对外的预设视图（供设置页展示默认 baseURL/apiKeyEnv）。"""
        payload: dict[str, Any] = {
            "vendor": self.vendor.value,
            "displayName": self.display_name,
            "api": self.api,
            "baseURL": self.base_url,
            "apiKeyEnv": self.api_key_env,
            "requiresBaseURL": bool(self.requires_base_url),
            "capabilities": self.capabilities,
        }
        if self.anthropic_base_url:
            payload["anthropicBaseURL"] = self.anthropic_base_url
        return payload


#: 厂商预设表（顺序与 UI 展示顺序一致）。
PRESETS: dict[Vendor, VendorPreset] = {
    Vendor.DEEPSEEK: VendorPreset(
        vendor=Vendor.DEEPSEEK,
        display_name="DeepSeek API",
        api="deepseek-messages",
        base_url="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        anthropic_base_url="https://api.deepseek.com/anthropic",
    ),
    Vendor.OPENAI: VendorPreset(
        vendor=Vendor.OPENAI,
        display_name="OpenAI",
        api="openai-completions",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    ),
    Vendor.ANTHROPIC: VendorPreset(
        vendor=Vendor.ANTHROPIC,
        display_name="Anthropic",
        api="anthropic-messages",
        base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
    ),
    Vendor.OPENAI_COMPATIBLE: VendorPreset(
        vendor=Vendor.OPENAI_COMPATIBLE,
        display_name="OpenAI 兼容网关",
        api="openai-completions",
        requires_base_url=True,
    ),
    Vendor.CUSTOM: VendorPreset(
        vendor=Vendor.CUSTOM,
        display_name="自定义网关",
        api="openai-completions",
        requires_base_url=True,
    ),
}

#: 网关协议 → 默认厂商（没有显式 ``vendor`` 时的推断规则）。
API_VENDOR_MAP: dict[str, Vendor] = {
    "deepseek-messages": Vendor.DEEPSEEK,
    "anthropic-messages": Vendor.ANTHROPIC,
    "openai-completions": Vendor.OPENAI_COMPATIBLE,
    "openai-responses": Vendor.OPENAI_COMPATIBLE,
}


def vendor_presets() -> list[VendorPreset]:
    """全部厂商预设（列表顺序固定，供 GET /models 的设置页使用）。"""
    return list(PRESETS.values())


def preset_for(vendor: object) -> VendorPreset:
    """取厂商预设；未知 vendor 回退 :data:`Vendor.CUSTOM`。"""
    resolved = Vendor.parse(vendor) or Vendor.CUSTOM
    return PRESETS[resolved]


def vendor_from_api(api: object) -> Vendor:
    """按网关协议推断厂商；未知协议 → ``custom``。"""
    return API_VENDOR_MAP.get(str(api or "").strip(), Vendor.CUSTOM)


def resolve_vendor(*, vendor: object = "", api: object = "") -> Vendor:
    """解析 provider 的厂商：显式 ``vendor`` 优先，否则按 ``api`` 推断。"""
    parsed = Vendor.parse(vendor)
    if parsed is not None:
        return parsed
    return vendor_from_api(api)


def capabilities_for(vendor: object) -> dict[str, bool]:
    """provider 能力只读派生（``models`` / ``balance`` / ``usage``）。

    用量由运行时 supervisor 汇总（与厂商无关），因此 ``usage`` 恒为 True；
    ``balance`` 只有 DeepSeek 的账户余额端点（API Key 鉴权，不涉及登录）。
    """
    resolved = Vendor.parse(vendor) or Vendor.CUSTOM
    return {
        "models": True,
        "balance": resolved is Vendor.DEEPSEEK,
        "usage": True,
    }


# ---------------------------------------------------------------------------
# 异常：固定文案 + 机器可读 code（绝不带 key / URL / 上游原文）
# ---------------------------------------------------------------------------
class ProviderAdapterError(RuntimeError):
    """适配层错误基类；``str(exc)`` 只返回安全文案。

    :param status: 上游 HTTP 状态码（仅 :class:`ProviderHTTPError` 等会带）
    """

    code = "provider_error"
    default_message = "模型服务调用失败"

    def __init__(self, message: str | None = None, *, status: int | None = None) -> None:
        self._message = str(message or self.default_message)
        self.status = status
        super().__init__(self._message)

    @property
    def safe_message(self) -> str:
        """可安全展示/落审计的文案（不含 key、URL 凭据、上游原文）。"""
        return self._message

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.safe_message}
        if self.status is not None:
            payload["status"] = int(self.status)
        return payload


class MissingKeyError(ProviderAdapterError):
    """provider 没有可用的 API Key。"""

    code = "missing_key"
    default_message = "未配置该提供方的 API Key"


class ProviderAuthError(ProviderAdapterError):
    """401/403：key 无效、过期或无权限。"""

    code = "auth"
    default_message = "API Key 无效或已过期"


class ProviderRateLimitError(ProviderAdapterError):
    """429：被上游限流。"""

    code = "rate_limited"
    default_message = "请求被上游限流，请稍后重试"


class ProviderTimeoutError(ProviderAdapterError):
    """连接/读取超时。"""

    code = "timeout"
    default_message = "请求上游超时"


class ProviderNetworkError(ProviderAdapterError):
    """DNS/连接失败等网络问题。"""

    code = "network"
    default_message = "无法连接上游服务"


class ProviderHTTPError(ProviderAdapterError):
    """其它非 2xx 状态码。"""

    code = "http_error"
    default_message = "上游返回错误状态"

    def __init__(self, status: int | None = None) -> None:
        text = (
            f"上游返回 HTTP {int(status)}"
            if status is not None
            else self.default_message
        )
        super().__init__(text, status=status)


class ProviderResponseError(ProviderAdapterError):
    """响应不是合法 JSON / 结构不符合预期 / 超过读取上限。"""

    code = "invalid_response"
    default_message = "上游响应格式不符合预期"


class UnsupportedVendorError(ProviderAdapterError):
    """该厂商不支持请求的能力（例如非 DeepSeek 的余额查询）。"""

    code = "unsupported"
    default_message = "该厂商不支持此能力"


# ---------------------------------------------------------------------------
# 端点拼接
# ---------------------------------------------------------------------------
def _provider_attr(provider: object, name: str, default: str = "") -> str:
    value = getattr(provider, name, default)
    return str(value or "").strip()


def _strip_suffixes(base: str, suffixes: Sequence[str]) -> str:
    clean = base.rstrip("/")
    for suffix in suffixes:
        if suffix and clean.endswith(suffix):
            clean = clean[: -len(suffix)].rstrip("/")
            break
    return clean


def provider_base_url(provider: object, *, vendor: Vendor | None = None) -> str:
    """provider 的 baseURL：显式配置优先，否则用厂商预设（自定义厂商必须显式）。"""
    resolved = vendor or resolve_vendor(
        vendor=_provider_attr(provider, "vendor"),
        api=_provider_attr(provider, "api"),
    )
    base = _provider_attr(provider, "base_url")
    if not base:
        base = preset_for(resolved).base_url
    return base.rstrip("/")


def endpoint_host(url: str) -> str:
    """URL 的 host（不含端口/路径/查询串）；解析失败返回空串。"""
    try:
        return str(urlsplit(str(url)).hostname or "")
    except ValueError:
        return ""


def models_endpoint(provider: object, *, vendor: Vendor | None = None) -> str:
    """``GET {base}/models``。

    - DeepSeek：base 若写成 ``.../anthropic``（Anthropic 兼容入口）会先去掉该段，
      再拼 ``/models``（``.../v1`` 保持原样，``{base}/models`` 同样成立）；
    - OpenAI / Anthropic：base 已含 ``/v1``，直接拼 ``/models``；
    - OpenAI 兼容 / 自定义：用户显式 baseURL + ``/models``。
    """
    resolved = vendor or resolve_vendor(
        vendor=_provider_attr(provider, "vendor"),
        api=_provider_attr(provider, "api"),
    )
    base = provider_base_url(provider, vendor=resolved)
    if resolved is Vendor.DEEPSEEK:
        base = _strip_suffixes(base, ("/anthropic",))
    return f"{base}/models"


def _origin(url: str) -> str:
    """``scheme://host[:port]``；不保留路径/查询串（也不允许凭据）。"""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        raise ProviderNetworkError() from None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ProviderNetworkError()
    return f"{parts.scheme}://{parts.netloc}"


def balance_endpoint(provider: object, *, vendor: Vendor | None = None) -> str:
    """DeepSeek 余额端点：``{origin}/user/balance``（base 带 /v1 或 /anthropic 取 origin）。"""
    resolved = vendor or resolve_vendor(
        vendor=_provider_attr(provider, "vendor"),
        api=_provider_attr(provider, "api"),
    )
    if resolved is not Vendor.DEEPSEEK:
        raise UnsupportedVendorError()
    base = provider_base_url(provider, vendor=resolved)
    return f"{_origin(base)}/user/balance"


def supports_balance(vendor: object) -> bool:
    """该厂商是否有余额查询端点。"""
    return capabilities_for(vendor)["balance"]


def unsupported_balance_reason(vendor: object) -> str:
    """余额不支持的稳定机器码（写进 ``error.details.reason``）。"""
    return "vendor_balance_unsupported"


def auth_headers(vendor: object, api_key: str, *, api: object = "") -> dict[str, str]:
    """构造鉴权头：Anthropic 协议用 ``x-api-key`` + 版本头，其余用 Bearer。

    key 只在这份 dict 里（内存），本函数不记录任何日志。
    """
    resolved = Vendor.parse(vendor) or Vendor.CUSTOM
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    key = str(api_key or "").strip()
    anthropic_style = resolved is Vendor.ANTHROPIC or (
        str(api or "").strip() == "anthropic-messages"
        and resolved in (Vendor.OPENAI_COMPATIBLE, Vendor.CUSTOM)
    )
    if anthropic_style:
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _elapsed_ms(started: float) -> int:
    return max(int(round((time.monotonic() - started) * 1000)), 0)


def _clean_text(value: object, *, max_length: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


def _positive_int(value: object, *, maximum: int = 10_000_000) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except (TypeError, ValueError):
            return None
    if not isinstance(value, (int, float)):
        return None
    number = int(value)
    if number <= 0 or number > maximum:
        return None
    return number


def _tokens(value: object, *, allowed: Sequence[str] = ALLOWED_MODALITIES) -> tuple[str, ...]:
    """把上游的字符串列表规范成去重小写元组（只保留已知标记）。"""
    if not isinstance(value, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        token = item.strip().lower()
        if token and token in allowed and token not in seen:
            seen.append(token)
    return tuple(seen)


def _effort(value: object) -> tuple[tuple[str, ...], str]:
    """解析 DeepSeek ``effort: {supported_levels, default_level}``。"""
    if not isinstance(value, Mapping):
        return (), ""
    levels = _tokens(value.get("supported_levels"), allowed=ALLOWED_EFFORT_LEVELS)
    default = _clean_text(value.get("default_level"), max_length=16).lower()
    if default not in ALLOWED_EFFORT_LEVELS:
        default = ""
    return levels, default


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """目录里的一个模型（字段与 GET /models/sync 的响应一致，camelCase）。"""

    id: str
    name: str = ""
    owned_by: str = ""
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    effort_levels: tuple[str, ...] = ()
    effort_default: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id}
        if self.name:
            payload["name"] = self.name
        if self.owned_by:
            payload["ownedBy"] = self.owned_by
        if self.context_window is not None:
            payload["contextWindow"] = int(self.context_window)
        if self.max_output_tokens is not None:
            payload["maxOutputTokens"] = int(self.max_output_tokens)
        if self.input_modalities:
            payload["inputModalities"] = list(self.input_modalities)
        if self.output_modalities:
            payload["outputModalities"] = list(self.output_modalities)
        if self.effort_levels:
            payload["effortLevels"] = list(self.effort_levels)
        if self.effort_default:
            payload["effortDefault"] = self.effort_default
        return payload


@dataclass(slots=True)
class ModelCatalog:
    """一次模型目录拉取的结果（``fetch_models`` 的返回值）。"""

    models: list[ModelInfo]
    latency_ms: int
    endpoint_host: str
    vendor: Vendor
    fetched_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor.value,
            "models": [model.as_dict() for model in self.models],
            "latency_ms": int(self.latency_ms),
            "endpoint_host": self.endpoint_host,
            "fetched_at": self.fetched_at,
        }


@dataclass(frozen=True, slots=True)
class BalanceEntry:
    """单币种余额（金额保留上游文本，避免浮点误差）。"""

    currency: str
    total_balance: str
    granted_balance: str
    topped_up_balance: str

    def as_dict(self) -> dict[str, str]:
        return {
            "currency": self.currency,
            "total_balance": self.total_balance,
            "granted_balance": self.granted_balance,
            "topped_up_balance": self.topped_up_balance,
        }


@dataclass(slots=True)
class BalanceInfo:
    """一次余额查询的结果（``fetch_balance`` 的返回值）。"""

    is_available: bool
    balances: list[BalanceEntry]
    latency_ms: int
    endpoint_host: str
    vendor: Vendor
    fetched_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor.value,
            "is_available": bool(self.is_available),
            "balance_infos": [entry.as_dict() for entry in self.balances],
            "latency_ms": int(self.latency_ms),
            "endpoint_host": self.endpoint_host,
            "fetched_at": self.fetched_at,
        }


@dataclass(slots=True)
class DiagnosticStep:
    """诊断的一步：状态 + 耗时 + 安全错误码。"""

    name: str
    status: str  # ok | error | skipped
    latency_ms: int = 0
    code: str = ""
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "latency_ms": int(self.latency_ms),
        }
        if self.code:
            payload["code"] = self.code
        if self.message:
            payload["message"] = self.message
        if self.detail:
            payload["detail"] = dict(self.detail)
        return payload


@dataclass(slots=True)
class Diagnostics:
    """一次完整诊断（models + balance）的结果。"""

    provider_id: str
    vendor: Vendor
    ok: bool
    steps: list[DiagnosticStep]
    latency_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "vendor": self.vendor.value,
            "ok": bool(self.ok),
            "latency_ms": int(self.latency_ms),
            "capabilities": capabilities_for(self.vendor),
            "steps": [step.as_dict() for step in self.steps],
        }


# ---------------------------------------------------------------------------
# HTTP 传输（只在这里接触网络）
# ---------------------------------------------------------------------------
def _timeout(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return number if number > 0 else DEFAULT_TIMEOUT


def _request_json(
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: object = DEFAULT_TIMEOUT,
) -> Mapping[str, Any]:
    """发 GET 并解析 JSON 对象；所有错误映射成 :class:`ProviderAdapterError`。"""
    request_object = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request_object, timeout=_timeout(timeout)) as response:
            status = int(getattr(response, "status", None) or 200)
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        # 故意不读 exc.read()：错误正文可能含上游内部信息，绝不转述。
        if code in (401, 403):
            raise ProviderAuthError(status=code) from None
        if code == 429:
            raise ProviderRateLimitError(status=code) from None
        raise ProviderHTTPError(code) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ProviderTimeoutError() from None
        raise ProviderNetworkError() from None
    except (TimeoutError, socket.timeout):
        raise ProviderTimeoutError() from None
    except (OSError, ValueError):
        raise ProviderNetworkError() from None

    if len(body) > MAX_RESPONSE_BYTES:
        raise ProviderResponseError("上游响应过大")
    if not 200 <= status < 300:
        raise ProviderHTTPError(status)
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        raise ProviderResponseError() from None
    if not isinstance(parsed, Mapping):
        raise ProviderResponseError()
    return parsed


# ---------------------------------------------------------------------------
# 模型目录解析
# ---------------------------------------------------------------------------
def _catalog_items(payload: Mapping[str, Any]) -> list[Any]:
    """从 ``data`` / ``models``（列表或 map）/ 裸列表里取条目。"""
    for name in ("data", "models"):
        source = payload.get(name)
        if isinstance(source, list):
            return source
        if isinstance(source, Mapping):
            items: list[Any] = []
            for key, value in source.items():
                if isinstance(value, Mapping):
                    item = dict(value)
                    item.setdefault("id", key)
                    items.append(item)
                else:
                    items.append(key)
            return items
    raise ProviderResponseError()


def _deepseek_model(item: Mapping[str, Any]) -> ModelInfo | None:
    model_id = _clean_text(item.get("id"), max_length=128)
    if not model_id:
        return None
    levels, default = _effort(item.get("effort"))
    return ModelInfo(
        id=model_id,
        name=_clean_text(item.get("name"), max_length=64) or model_id,
        owned_by=_clean_text(item.get("owned_by"), max_length=64),
        context_window=_positive_int(item.get("context_window")),
        max_output_tokens=_positive_int(item.get("max_output_tokens")),
        input_modalities=_tokens(item.get("input_modalities")),
        output_modalities=_tokens(item.get("output_modalities")),
        effort_levels=levels,
        effort_default=default,
    )


def _openai_model(item: Mapping[str, Any]) -> ModelInfo | None:
    model_id = _clean_text(item.get("id"), max_length=128)
    if not model_id:
        return None
    return ModelInfo(
        id=model_id,
        name=model_id,
        owned_by=_clean_text(item.get("owned_by"), max_length=64),
    )


def _anthropic_model(item: Mapping[str, Any]) -> ModelInfo | None:
    model_id = _clean_text(item.get("id"), max_length=128)
    if not model_id:
        return None
    return ModelInfo(
        id=model_id,
        name=_clean_text(item.get("display_name"), max_length=64) or model_id,
        owned_by=_clean_text(item.get("owned_by"), max_length=64) or "anthropic",
        context_window=_positive_int(item.get("context_window")),
        max_output_tokens=_positive_int(item.get("max_output_tokens")),
    )


def _parse_models(payload: Mapping[str, Any], vendor: Vendor) -> list[ModelInfo]:
    parser = {
        Vendor.DEEPSEEK: _deepseek_model,
        Vendor.ANTHROPIC: _anthropic_model,
    }.get(vendor, _openai_model)
    models: list[ModelInfo] = []
    seen: set[str] = set()
    for item in _catalog_items(payload):
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, Mapping):
            continue
        parsed = parser(item)
        if parsed is None or parsed.id in seen:
            continue
        seen.add(parsed.id)
        models.append(parsed)
        if len(models) >= MAX_MODELS:
            break
    return models


# ---------------------------------------------------------------------------
# 余额解析
# ---------------------------------------------------------------------------
def _amount(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return _clean_text(value, max_length=32)


def _parse_balance(payload: Mapping[str, Any], *, vendor: Vendor, latency_ms: int, host: str) -> BalanceInfo:
    is_available = payload.get("is_available")
    if not isinstance(is_available, bool):
        is_available = bool(is_available)
    entries: list[BalanceEntry] = []
    raw_infos = payload.get("balance_infos")
    if raw_infos is None:
        raw_infos = []
    if not isinstance(raw_infos, list):
        raise ProviderResponseError()
    for raw in raw_infos:
        if not isinstance(raw, Mapping):
            continue
        currency = _clean_text(raw.get("currency"), max_length=8).upper()
        if not currency:
            continue
        entries.append(
            BalanceEntry(
                currency=currency,
                total_balance=_amount(raw.get("total_balance")),
                granted_balance=_amount(raw.get("granted_balance")),
                topped_up_balance=_amount(raw.get("topped_up_balance")),
            )
        )
    return BalanceInfo(
        is_available=is_available,
        balances=entries,
        latency_ms=latency_ms,
        endpoint_host=host,
        vendor=vendor,
        fetched_at=_now_iso(),
    )


# ---------------------------------------------------------------------------
# 对外函数
# ---------------------------------------------------------------------------
def _require_key(api_key: object) -> str:
    key = str(api_key or "").strip()
    if not key:
        raise MissingKeyError()
    return key


def _provider_vendor(provider: object) -> Vendor:
    return resolve_vendor(
        vendor=_provider_attr(provider, "vendor"),
        api=_provider_attr(provider, "api"),
    )


def fetch_models(
    provider: object, api_key: object, *, timeout: object = DEFAULT_TIMEOUT
) -> ModelCatalog:
    """拉取模型目录（按 vendor 解析元数据）。

    :param provider: 任意带 ``id/api/base_url/vendor`` 属性的对象（如
        :class:`backend.agent_runtime.model_config.ModelProvider`）
    :param api_key: 已解析好的 key（本函数不负责从配置/环境读取）
    :raises MissingKeyError: key 为空
    :raises ProviderAdapterError: 各类上游/网络/解析错误
    """
    vendor = _provider_vendor(provider)
    key = _require_key(api_key)
    url = models_endpoint(provider, vendor=vendor)
    started = time.monotonic()
    payload = _request_json(
        url,
        headers=auth_headers(vendor, key, api=_provider_attr(provider, "api")),
        timeout=timeout,
    )
    latency = _elapsed_ms(started)
    models = _parse_models(payload, vendor)
    return ModelCatalog(
        models=models,
        latency_ms=latency,
        endpoint_host=endpoint_host(url),
        vendor=vendor,
        fetched_at=_now_iso(),
    )


def fetch_balance(
    provider: object, api_key: object, *, timeout: object = DEFAULT_TIMEOUT
) -> BalanceInfo | None:
    """查余额；仅 DeepSeek 支持，其它厂商返回 ``None``。

    不支持时调用方可用 :func:`unsupported_balance_reason` 取稳定机器码
    （写进 ``error.details.reason``）。
    """
    vendor = _provider_vendor(provider)
    if not supports_balance(vendor):
        return None
    key = _require_key(api_key)
    url = balance_endpoint(provider, vendor=vendor)
    started = time.monotonic()
    payload = _request_json(
        url,
        headers=auth_headers(vendor, key, api=_provider_attr(provider, "api")),
        timeout=timeout,
    )
    latency = _elapsed_ms(started)
    return _parse_balance(
        payload, vendor=vendor, latency_ms=latency, host=endpoint_host(url)
    )


def _error_step(name: str, error: ProviderAdapterError, started: float) -> DiagnosticStep:
    return DiagnosticStep(
        name=name,
        status="error",
        latency_ms=_elapsed_ms(started),
        code=error.code,
        message=error.safe_message,
    )


def diagnose(
    provider: object, api_key: object, *, timeout: object = DEFAULT_TIMEOUT
) -> Diagnostics:
    """诊断一个 provider：models + balance（不支持则 skipped）。

    缺 key 也会返回完整诊断（models 记 ``missing_key``、balance 记 skipped），
    方便设置页把问题定位到「没填 key」而不是笼统的失败。

    :return: :class:`Diagnostics`（``ok`` = models 成功且 balance 非 error）
    """
    started_all = time.monotonic()
    vendor = _provider_vendor(provider)
    key = str(api_key or "").strip()
    provider_id = _provider_attr(provider, "id")
    steps: list[DiagnosticStep] = []

    if not key:
        steps.append(
            DiagnosticStep(
                name="models",
                status="error",
                latency_ms=0,
                code=MissingKeyError.code,
                message=MissingKeyError.default_message,
            )
        )
    else:
        started = time.monotonic()
        try:
            catalog = fetch_models(provider, key, timeout=timeout)
        except ProviderAdapterError as exc:
            steps.append(_error_step("models", exc, started))
        else:
            steps.append(
                DiagnosticStep(
                    name="models",
                    status="ok",
                    latency_ms=catalog.latency_ms,
                    detail={
                        "model_count": len(catalog.models),
                        "endpoint_host": catalog.endpoint_host,
                    },
                )
            )

    if not supports_balance(vendor):
        steps.append(
            DiagnosticStep(
                name="balance",
                status="skipped",
                latency_ms=0,
                code=UnsupportedVendorError.code,
                message=unsupported_balance_reason(vendor),
            )
        )
    elif not key:
        steps.append(
            DiagnosticStep(
                name="balance",
                status="skipped",
                latency_ms=0,
                code=MissingKeyError.code,
                message=MissingKeyError.default_message,
            )
        )
    else:
        started = time.monotonic()
        try:
            balance = fetch_balance(provider, key, timeout=timeout)
        except ProviderAdapterError as exc:
            steps.append(_error_step("balance", exc, started))
        else:
            if balance is None:  # pragma: no cover - supports_balance 已挡住
                steps.append(
                    DiagnosticStep(
                        name="balance",
                        status="skipped",
                        latency_ms=0,
                        code=UnsupportedVendorError.code,
                        message=unsupported_balance_reason(vendor),
                    )
                )
            else:
                steps.append(
                    DiagnosticStep(
                        name="balance",
                        status="ok",
                        latency_ms=balance.latency_ms,
                        detail={
                            "is_available": balance.is_available,
                            "balances": [entry.as_dict() for entry in balance.balances],
                            "endpoint_host": balance.endpoint_host,
                        },
                    )
                )

    models_ok = any(step.name == "models" and step.status == "ok" for step in steps)
    balance_problem = any(
        step.name == "balance" and step.status == "error" for step in steps
    )
    return Diagnostics(
        provider_id=provider_id,
        vendor=vendor,
        ok=models_ok and not balance_problem,
        steps=steps,
        latency_ms=_elapsed_ms(started_all),
    )


# ---------------------------------------------------------------------------
# 用量白名单
# ---------------------------------------------------------------------------
def _json_safe(value: Any) -> Any:
    """把兼容上游对象压成可 JSON 化的结构（失败则返回 ``None``）。"""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return None


def sanitize_usage(payload: Mapping[str, Any], *, scope: str | None = None) -> dict[str, Any]:
    """用量响应白名单透传：只保留 :data:`USAGE_FIELDS`。

    ``scope`` 显式给出时覆盖上游值（请求参数是权威来源）。
    """
    if not isinstance(payload, Mapping):
        return {}
    data: dict[str, Any] = {}
    for key in USAGE_FIELDS:
        if key in payload:
            data[key] = _json_safe(payload[key])
    if scope:
        data["scope"] = str(scope)
    return data


__all__ = [
    "DEFAULT_TIMEOUT",
    "MAX_RESPONSE_BYTES",
    "MAX_MODELS",
    "USER_AGENT",
    "ANTHROPIC_VERSION",
    "ALLOWED_MODALITIES",
    "ALLOWED_EFFORT_LEVELS",
    "USAGE_SCOPES",
    "USAGE_FIELDS",
    "Vendor",
    "VendorPreset",
    "PRESETS",
    "API_VENDOR_MAP",
    "vendor_presets",
    "preset_for",
    "vendor_from_api",
    "resolve_vendor",
    "capabilities_for",
    "ProviderAdapterError",
    "MissingKeyError",
    "ProviderAuthError",
    "ProviderRateLimitError",
    "ProviderTimeoutError",
    "ProviderNetworkError",
    "ProviderHTTPError",
    "ProviderResponseError",
    "UnsupportedVendorError",
    "provider_base_url",
    "endpoint_host",
    "models_endpoint",
    "balance_endpoint",
    "supports_balance",
    "unsupported_balance_reason",
    "auth_headers",
    "ModelInfo",
    "ModelCatalog",
    "BalanceEntry",
    "BalanceInfo",
    "DiagnosticStep",
    "Diagnostics",
    "fetch_models",
    "fetch_balance",
    "diagnose",
    "sanitize_usage",
]
