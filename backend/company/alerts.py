# -*- coding: utf-8 -*-
"""公司告警出口（P1）：复用 ``backend.notify`` 的本地事件流，**不另造一套存储**。

取舍：

- **一个存储**：告警落 ``data/notifications.json``（``backend.notify``），带未读标记、
  5 分钟节流与可选 webhook；前端 ``NotifyBell`` 通过 ``/api/notify/*`` 直接消费，
  不需要新增表、新增 API 或第二份 JSON。
- **best-effort**：告警是旁路。:func:`emit` 吞掉**任何**异常并返回
  ``{"ok": False, "error": ...}``；告警发不出去绝不能拖垮调度 / 账本 / 发件主流程。
- **延迟导入**：``from backend import notify`` 放在函数内部。``backend.notify`` 会
  import ``backend.api.paths``（import 时 ``makedirs(data/)``），而本包其余模块是
  纯标准库、可离线使用的；只有真的要发告警时才碰通知中心。
- **稳定告警码**：调用方只认下面的 ``ALERT_*`` 常量，不解析中文 title；
  码同时写进 ``extra["code"]``，供前端 / DSH Source 做分支。
- **静默（P4）**：:func:`silence` / :func:`unsilence` 只维护一份**独立的小 JSON**
  （``<repo>/data/company_alert_silence.json``，``SC_COMPANY_ALERT_SILENCE`` 可覆盖），
  :func:`emit` 开头用 :func:`is_silenced` 短路，**不写通知中心、不抛异常**。
  读文件带 2 秒缓存（避免每条告警都读盘）；坏文件按"未静默"处理并记 warning ——
  静默文件损坏绝不能变成"告警被永久吞掉"。

用法::

    from backend.company import alerts

    alerts.emit("error", alerts.SCHEDULE_FAILED, "调度阶段失败：close 2026-11-04", detail)
    items = alerts.list_alerts(limit=20, unread_only=True)
    alerts.silence(60)                              # 全部告警静默 1 小时
    alerts.silence(30, codes=[alerts.MODEL_METRIC_BREACH])  # 只静默模型指标码
    alerts.unsilence()                              # 取消
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

LOGGER = logging.getLogger(__name__)

#: 告警在通知中心的 ``kind``（前端按此过滤/着色；不要改成中文）。
ALERT_KIND = "company"

#: 通知中心的 level 白名单（与 ``backend.notify`` 的 ``error/warn/info`` 一致）。
LEVELS = ("info", "warn", "error")

# ── 稳定告警码（只在末尾追加，不改名：前端/工单可能已按码分支）──
#: 调度阶段整体失败（没有任何成功步骤）。
SCHEDULE_FAILED = "SCHEDULE_FAILED"
#: 调度阶段部分失败（有 book 缺价/失败，其余继续）。
SCHEDULE_PARTIAL = "SCHEDULE_PARTIAL"
#: outbox 补发连续失败达到上限（事件不会再自动重试）。
OUTBOX_FAILED = "OUTBOX_FAILED"
#: 风控事件写 JSONL 失败（事件已进 outbox，等待补发）。
RISK_EMIT_FAILED = "RISK_EMIT_FAILED"
#: live 订单意向超过 TTL 被系统置为 expired。
LIVE_INTENT_EXPIRED = "LIVE_INTENT_EXPIRED"
#: 看门狗事件（本包只定义码；生产者是 ``backend/agent_runtime/watchdog.py``）。
WATCHDOG_EVENT = "WATCHDOG_EVENT"
#: 模型指标越界（P3：``model_monitor`` 消费指标 JSONL 后发出；首次 breach=warn，恶化=error）。
MODEL_METRIC_BREACH = "MODEL_METRIC_BREACH"
#: 模型指标恢复（P3：``state=recovered``；info 级，仅告知不再越界）。
MODEL_METRIC_RECOVERED = "MODEL_METRIC_RECOVERED"

#: 全部告警码（按定义顺序）。
ALERT_CODES = (
    SCHEDULE_FAILED,
    SCHEDULE_PARTIAL,
    OUTBOX_FAILED,
    RISK_EMIT_FAILED,
    LIVE_INTENT_EXPIRED,
    WATCHDOG_EVENT,
    MODEL_METRIC_BREACH,
    MODEL_METRIC_RECOVERED,
)

# ── 静默（P4）──
#: 静默文件的路径覆盖（默认 ``<repo>/data/company_alert_silence.json``；
#: 测试必须注入临时路径，**绝不**写真实 data/）。
SILENCE_PATH_ENV = "SC_COMPANY_ALERT_SILENCE"
#: 静默状态文件缓存秒数：同一进程内的连续 emit 不会反复读盘。
SILENCE_CACHE_SECONDS = 2.0
#: 单次静默时长上限（分钟）：7 天。防止误填超大值变成"永久静默"。
MAX_SILENCE_MINUTES = 7 * 24 * 60


def _notify():
    """延迟导入通知中心（import 失败由 :func:`emit` 吞掉，不影响主流程）。"""
    from backend import notify

    return notify


def _normalize_level(level: object) -> str:
    text = str(level or "info").strip().lower()
    if text in LEVELS:
        return text
    LOGGER.debug("未知告警 level=%r，按 info 处理", level)
    return "info"


def _normalize_throttle(throttle_seconds: object) -> int:
    """``None`` → 通知中心默认 300s；显式数字（含 0=不节流）原样透传。"""
    if throttle_seconds is None:
        notify = _notify()
        return int(getattr(notify, "DEFAULT_THROTTLE_S", 300) or 300)
    if isinstance(throttle_seconds, bool):
        return int(throttle_seconds)
    try:
        value = int(throttle_seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        notify = _notify()
        return int(getattr(notify, "DEFAULT_THROTTLE_S", 300) or 300)
    return max(0, value)


def level_for_status(status: object) -> str:
    """调度状态 → 告警级别（``failed``→error、``partial``→warn、其它→info）。"""
    text = str(status or "").strip().lower()
    if text == "failed":
        return "error"
    if text == "partial":
        return "warn"
    return "info"


# ══════════════════════════════════════════════════════════════════════
# 静默（P4）：一份独立的小 JSON，emit 在写通知中心之前短路
#
# 为什么不塞进 notify / settings：
#   - notify 是"事件流"，静默是"告警策略"，两者生命周期不同（静默会过期，
#     事件流不会）；混在一份文件里，notify.mark_read 之类写操作会互相踩。
#   - 本模块不依赖 db/api.paths（保持"纯标准库、可离线"），路径从 ``__file__``
#     推导到 ``<repo>/data``，测试用 ``SC_COMPANY_ALERT_SILENCE`` 注入临时路径。
#
# 文件形如::
#
#     {"until": "2026-11-04T05:30:00+08:00", "codes": ["MODEL_METRIC_BREACH"],
#      "at": "2026-11-04T04:30:00+08:00"}
#
# ``codes`` 为 ``null`` / ``[]`` 表示"全部告警码"。
# 读取失败 / 坏 JSON / 缺 until → 视为**未静默**并记 warning（fail-open：
# 宁可多报一条告警，也不能因为静默文件坏了把告警永久吞掉）。
# ══════════════════════════════════════════════════════════════════════

_SILENCE_LOCK = threading.RLock()
#: 进程内缓存：``{"path": str, "at": monotonic 秒, "data": dict | None}``。
#: ``data=None`` 也是有效缓存值（文件不存在/损坏），同样受 TTL 保护。
_silence_cache: Dict[str, Any] = {"path": "", "at": 0.0, "data": None}


def silence_path() -> Path:
    """静默文件路径：``SC_COMPANY_ALERT_SILENCE`` → ``<repo>/data/company_alert_silence.json``。"""
    raw = (os.environ.get(SILENCE_PATH_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[2] / "data" / "company_alert_silence.json"


def _now() -> datetime:
    """当前时间（带本地时区偏移；与 notify 写的 'YYYY-MM-DD HH:mm:ss' 同一墙钟）。"""
    return datetime.now().astimezone()


def _to_iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _parse_iso(value: object) -> Optional[datetime]:
    """ISO 串 → aware datetime；非法/缺省 → None（无时区按本地时间解释）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _empty_state() -> Dict[str, Any]:
    """未静默时的状态（键集合与 :func:`silence_state` 完全一致）。"""
    return {"active": False, "until": None, "codes": None, "remaining_seconds": 0, "at": None}


def _normalize_codes_read(raw: object) -> tuple[Optional[List[str]], bool]:
    """解析文件里的 ``codes``：返回 ``(codes, valid)``。

    - 缺省 / ``null`` / ``[]`` → ``(None, True)``（全部告警码）；
    - 字符串数组 → 去重去空后的列表；
    - 出现非字符串项 → 丢掉该项；**全都非法**或根本不是数组 → ``(None, False)``
      （文件按损坏处理 = 未静默，不因为坏字段把全部告警静默掉）。
    """
    if raw is None:
        return None, True
    if not isinstance(raw, (list, tuple)):
        return None, False
    codes: List[str] = []
    invalid = 0
    for item in raw:
        if not isinstance(item, str):
            invalid += 1
            continue
        text = item.strip()
        if text and text not in codes:
            codes.append(text)
    if not codes:
        # 全空数组 = 全部告警码；全是垃圾项 = 坏文件
        return None, invalid == 0
    if invalid:
        LOGGER.warning("告警静默文件 codes 里有 %d 个非字符串项，已忽略", invalid)
    return codes, True


def _normalize_codes_write(raw: object) -> Optional[List[str]]:
    """写入时的 ``codes`` 校验：``None`` / 空数组 → None（全部）；非字符串项 → ValueError。"""
    if raw is None:
        return None
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise ValueError("codes 必须是字符串数组（不传表示全部告警码）")
    codes: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("codes 里的每一项都必须是字符串告警码")
        text = item.strip()
        if text and text not in codes:
            codes.append(text)
    return codes or None


def _coerce_minutes(value: object) -> int:
    """``minutes`` 校验：int / 整数值 float / 数字字符串；bool 与非数字 → ValueError。"""
    if isinstance(value, bool) or value is None:
        raise ValueError("minutes 必须是整数（0 或负数表示取消静默）")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError("minutes 必须是整数分钟")
    if isinstance(value, str):
        text = value.strip()
        if text and text.lstrip("+-").isdigit():
            return int(text)
    raise ValueError("minutes 必须是整数（0 或负数表示取消静默）")


def _read_silence_file(path: Path) -> Optional[Dict[str, Any]]:
    """读静默文件 → ``{"until": datetime, "codes", "at"}``；不存在/损坏 → None + warning。"""
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        LOGGER.warning(
            "告警静默文件不可读，按未静默处理 %s（%s: %s）", path, type(exc).__name__, exc
        )
        return None
    if not isinstance(raw, dict):
        LOGGER.warning("告警静默文件不是 JSON object，按未静默处理：%s", path)
        return None
    until = _parse_iso(raw.get("until"))
    if until is None:
        LOGGER.warning("告警静默文件缺少合法 until，按未静默处理：%s", path)
        return None
    codes, valid = _normalize_codes_read(raw.get("codes"))
    if not valid:
        LOGGER.warning("告警静默文件 codes 非法，按未静默处理：%s", path)
        return None
    return {"until": until, "codes": codes, "at": _parse_iso(raw.get("at"))}


def _cached_silence(path: Path) -> Optional[Dict[str, Any]]:
    """带 TTL 的静默文件读取（同一路径 ``SILENCE_CACHE_SECONDS`` 内只读一次盘）。"""
    key = str(path)
    now_mono = time.monotonic()
    with _SILENCE_LOCK:
        cached = _silence_cache
        if cached["path"] == key and now_mono - cached["at"] < SILENCE_CACHE_SECONDS:
            return cached["data"]
    data = _read_silence_file(path)
    with _SILENCE_LOCK:
        _silence_cache.update({"path": key, "at": now_mono, "data": data})
    return data


def _reset_silence_cache() -> None:
    """清空进程内缓存（测试 / 外部直接改文件后调用）。"""
    with _SILENCE_LOCK:
        _silence_cache.update({"path": "", "at": 0.0, "data": None})


def silence_state(now: Optional[datetime] = None) -> Dict[str, Any]:
    """当前静默状态（只读，永不抛异常）。

    :return: ``{"active", "until", "codes", "remaining_seconds", "at"}``；
        ``until`` / ``at`` 是带时区的 ISO 串，``codes`` 为 ``None`` 表示全部告警码。
    """
    state = _empty_state()
    try:
        data = _cached_silence(silence_path())
        if data is None:
            return state
        current = _now() if now is None else now
        until = data["until"]
        remaining = int((until - current).total_seconds())
        if remaining <= 0:
            return state
        state.update(
            {
                "active": True,
                "until": _to_iso(until),
                "codes": None if data["codes"] is None else list(data["codes"]),
                "remaining_seconds": remaining,
                "at": None if data["at"] is None else _to_iso(data["at"]),
            }
        )
    except Exception as exc:  # noqa: BLE001 - 状态查询失败不能影响 emit
        LOGGER.warning("读取告警静默状态失败，按未静默处理：%s: %s", type(exc).__name__, exc)
        return _empty_state()
    return state


def is_silenced(code: object = None) -> bool:
    """该告警码当前是否被静默。

    - 未静默 / 已过期 → False；
    - ``codes`` 为 ``None``（全部告警码）→ True；
    - 传了 ``code`` 且 ``codes`` 有限定 → 只匹配列表里的码；
    - ``code`` 缺省但 ``codes`` 有限定 → True（"有静默生效"这件事本身）；
    - 任何内部异常 → False（fail-open）。
    """
    try:
        state = silence_state()
        if not state.get("active"):
            return False
        codes = state.get("codes")
        if not codes or code is None:
            return True
        return str(code).strip() in codes
    except Exception as exc:  # noqa: BLE001 - 静默检查绝不能阻断告警主流程
        LOGGER.warning("告警静默判定失败，按未静默处理：%s: %s", type(exc).__name__, exc)
        return False


def _write_silence_file(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写：同目录临时文件 + ``os.replace``（读方永远看不到半截 JSON）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover - 临时文件清理失败不影响主流程
            LOGGER.debug("静默临时文件清理失败：%s", temporary)


def silence(minutes: object, *, codes: object = None) -> Dict[str, Any]:
    """设置告警静默；``minutes <= 0`` 等同于 :func:`unsilence`（取消静默）。

    :param minutes: 静默分钟数（1..:data:`MAX_SILENCE_MINUTES`）；0/负数 = 取消。
    :param codes: 只静默这些告警码（``None`` / ``[]`` = 全部告警码）。
    :return: ``{"ok": True, **silence_state()}``。
    :raises ValueError: ``minutes`` / ``codes`` 非法或超出上限。
    :raises OSError: 写盘失败（由 HTTP 层映射 503）。
    """
    value = _coerce_minutes(minutes)
    if value <= 0:
        return unsilence()
    if value > MAX_SILENCE_MINUTES:
        raise ValueError(f"minutes 不能超过 {MAX_SILENCE_MINUTES} 分钟（7 天）")
    wanted = _normalize_codes_write(codes)
    current = _now()
    payload = {
        "until": _to_iso(current + timedelta(minutes=value)),
        "codes": wanted,
        "at": _to_iso(current),
    }
    _write_silence_file(silence_path(), payload)
    _reset_silence_cache()
    return {"ok": True, **silence_state()}


def unsilence() -> Dict[str, Any]:
    """取消告警静默（幂等：本来就没有文件也返回成功）。

    :return: ``{"ok": True, **silence_state()}``（此时 ``active`` 恒为 False）。
    :raises OSError: 删除失败（由 HTTP 层映射 503）。
    """
    try:
        silence_path().unlink()
    except FileNotFoundError:
        pass
    _reset_silence_cache()
    return {"ok": True, **silence_state()}


def emit(
    level: str,
    code: str,
    title: str,
    detail: object = "",
    *,
    key: str = "",
    throttle_seconds: object = None,
    extra: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """发一条公司告警（best-effort，**永不抛异常**）。

    :param level: ``info`` / ``warn`` / ``error``（非法值按 ``info``）。
    :param code: 稳定告警码（:data:`ALERT_CODES` 之一；写进 ``extra["code"]``）。
    :param title: 一句话标题（前端列表主文案）。
    :param detail: 详情（通知中心截断到 2000 字符）。
    :param key: 节流键；为空时用 ``code``（同类告警 5 分钟内只记一条）。
    :param throttle_seconds: ``None`` → 通知中心默认（300s）；``0`` → 不节流。
    :param extra: 额外结构化字段（合并成 ``{"code": code, **extra}``；同名键会覆盖 code）。
    :return: ``{"ok": True, "code", "level", "key", "throttled", "item"}``、
        ``{"ok": True, "silenced": True, "until": ...}``（静默命中，未写通知中心）或
        ``{"ok": False, "code", "level", "key", "error"}``。
    """
    level_text = _normalize_level(level)
    code_text = str(code or "").strip() or "UNKNOWN"
    title_text = str(title or "").strip() or code_text
    detail_text = "" if detail is None else str(detail)
    key_text = str(key or "").strip() or code_text
    if is_silenced(code_text):
        # 静默中：不写通知中心、不节流、不抛异常；返回里带 until 便于调用方/日志定位
        state = silence_state()
        LOGGER.debug("公司告警被静默 code=%s until=%s", code_text, state.get("until"))
        return {
            "ok": True,
            "silenced": True,
            "code": code_text,
            "level": level_text,
            "key": key_text,
            "until": state.get("until"),
        }
    payload: Dict[str, Any] = {"code": code_text}
    if extra:
        try:
            payload.update({str(name): value for name, value in dict(extra).items()})
        except (TypeError, ValueError):  # pragma: no cover - Mapping 保证可解包
            LOGGER.debug("告警 extra 不是 Mapping，已忽略：%r", extra)
    try:
        notify = _notify()
        throttle = _normalize_throttle(throttle_seconds)
        item = notify.push(
            ALERT_KIND,
            title_text,
            level=level_text,
            detail=detail_text,
            key=key_text,
            throttle_seconds=throttle,
            extra=payload,
        )
    except Exception as exc:  # noqa: BLE001 - 告警是旁路，绝不影响主流程
        LOGGER.warning("公司告警发送失败 code=%s: %s: %s", code_text, type(exc).__name__, exc)
        return {
            "ok": False,
            "code": code_text,
            "level": level_text,
            "key": key_text,
            "error": f"{type(exc).__name__}: {exc}",
        }
    throttled = False
    if isinstance(item, Mapping):
        throttled = bool(item.get("throttled"))
    return {
        "ok": True,
        "code": code_text,
        "level": level_text,
        "key": key_text,
        "throttled": throttled,
        "item": item,
    }


def _all_items(*, unread_only: bool = False) -> List[Dict[str, Any]]:
    """通知中心的全部条目（最多 ``MAX_KEEP`` 条；失败抛异常，由调用方决定吞不吞）。"""
    notify = _notify()
    keep = int(getattr(notify, "MAX_KEEP", 500) or 500)
    items = notify.list_items(limit=max(keep, 1), unread_only=bool(unread_only))
    return [dict(item) for item in items if isinstance(item, Mapping)]


def list_alerts(limit: int = 50, unread_only: bool = False) -> List[Dict[str, Any]]:
    """公司告警列表（**只保留 ``kind == "company"``**，最新在前）。"""
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = 50
    if wanted <= 0:
        wanted = 50
    items = [
        item for item in _all_items(unread_only=unread_only)
        if str(item.get("kind") or "") == ALERT_KIND
    ]
    return items[:wanted]


def unread_count() -> int:
    """未读**公司**告警数（不把其它 kind 的通知算进来）。"""
    items = [item for item in _all_items(unread_only=True)
             if str(item.get("kind") or "") == ALERT_KIND]
    return len(items)


__all__ = [
    "ALERT_CODES",
    "ALERT_KIND",
    "LEVELS",
    "LIVE_INTENT_EXPIRED",
    "MAX_SILENCE_MINUTES",
    "MODEL_METRIC_BREACH",
    "MODEL_METRIC_RECOVERED",
    "OUTBOX_FAILED",
    "RISK_EMIT_FAILED",
    "SCHEDULE_FAILED",
    "SCHEDULE_PARTIAL",
    "SILENCE_CACHE_SECONDS",
    "SILENCE_PATH_ENV",
    "WATCHDOG_EVENT",
    "emit",
    "is_silenced",
    "level_for_status",
    "list_alerts",
    "silence",
    "silence_path",
    "silence_state",
    "unread_count",
    "unsilence",
]
