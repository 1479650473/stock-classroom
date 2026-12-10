# -*- coding: utf-8 -*-
"""公司后端公共工具：时间、日期、确定性 JSON、摘要。

时间口径（全包统一）：

- 所有落库时间都是**本地时区**的 ISO-8601 字符串，精确到秒，例如
  ``2026-11-03T09:35:00+08:00``；
- 日期一律 ``YYYY-MM-DD`` 字符串（``trade_date``），便于 SQLite 排序与
  Source 拼 Thread；
- 只做展示/告警的事件（JSONL）允许把 Decimal 转 float，账本本身永远整数分。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .errors import ValidationError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPACT_DATE_RE = re.compile(r"^\d{8}$")


def now_iso() -> str:
    """当前本地时间 ISO-8601（秒精度）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def to_datetime(value: object) -> datetime:
    """把 ``None / datetime / date / str / 时间戳`` 归一为本地时区 datetime。"""
    if value is None:
        return datetime.now().astimezone()
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, bool):
        raise ValidationError("时间不能是 bool", detail={"field": "at"})
    elif isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValidationError("时间戳不能是 NaN/Inf", detail={"field": "at"})
        moment = datetime.fromtimestamp(float(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValidationError("时间不能为空", detail={"field": "at"})
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                raise ValidationError(
                    f"无法解析时间: {value!r}（支持 ISO-8601 或 YYYY-MM-DD HH:MM:SS）",
                    detail={"field": "at"},
                ) from None
    else:
        raise ValidationError(
            f"时间类型不支持: {type(value).__name__}", detail={"field": "at"}
        )
    if moment.tzinfo is None:
        moment = moment.astimezone()  # 视为本地时间
    return moment.astimezone()


def to_iso(value: object = None) -> str:
    """归一成 ISO-8601 本地时间字符串（秒精度）。"""
    return to_datetime(value).isoformat(timespec="seconds")


def to_date(value: object) -> str:
    """归一成 ``YYYY-MM-DD``。

    接受 ``date/datetime``、``20261103``（int 或 str）、``2026-11-03``。
    """
    if isinstance(value, datetime):
        return to_datetime(value).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        raise ValidationError("日期不能是 bool", detail={"field": "date"})

    if isinstance(value, int):
        text = f"{value:08d}"
    elif isinstance(value, str):
        text = value.strip()
        if _DATE_RE.match(text):
            try:
                return date.fromisoformat(text).isoformat()
            except ValueError:
                raise ValidationError(f"非法日期: {value!r}", detail={"field": "date"}) from None
        if not _COMPACT_DATE_RE.match(text):
            raise ValidationError(
                f"无法解析日期: {value!r}（支持 YYYY-MM-DD 或 YYYYMMDD）",
                detail={"field": "date"},
            )
    else:
        raise ValidationError(
            f"日期类型不支持: {type(value).__name__}", detail={"field": "date"}
        )

    if not _COMPACT_DATE_RE.match(text):
        raise ValidationError(f"非法日期: {value!r}", detail={"field": "date"})
    try:
        return date.fromisoformat(f"{text[0:4]}-{text[4:6]}-{text[6:8]}").isoformat()
    except ValueError:
        raise ValidationError(f"非法日期: {value!r}", detail={"field": "date"}) from None


def date_of(value: object) -> str:
    """取某个时刻的本地日期（用于 fill.trade_date / Thread 拼装）。"""
    if isinstance(value, str) and len(value) >= 10 and _DATE_RE.match(value[:10]):
        return value[:10]
    return to_date(to_datetime(value))


def canonical_json(obj: Any) -> str:
    """确定性 JSON：键排序、无多余空格、保留中文。"""
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def dumps_line(obj: Any) -> str:
    """单行 JSON（inbox 用）：键排序，NaN/Inf 直接报错。"""
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_payload(payload: object) -> tuple[str, int]:
    """返回 ``(sha256, 字节数)``；审计只落这两个值，不落原文。"""
    if payload is None:
        text = ""
    elif isinstance(payload, str):
        text = payload
    elif isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    elif isinstance(payload, Mapping):
        text = canonical_json(dict(payload))
    else:
        text = canonical_json(jsonable(payload))
    return sha256_text(text), len(text.encode("utf-8"))


def jsonable(value: Any) -> Any:
    """转成严格 JSON 可编码结构。

    - ``Decimal`` → float（事件是通知层；精确金额看 DB 的整数分）；
    - ``datetime/date`` → ISO 字符串；
    - ``Path`` → 字符串；
    - NaN/Inf → ``None``（避免写出非法 JSON）。
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    return str(value)


def require_text(value: object, field: str, *, max_len: int = 2000) -> str:
    """必填字符串（去首尾空白、拒绝空串、限制长度）。"""
    if value is None:
        raise ValidationError(f"{field} 不能为空", detail={"field": field})
    text = str(value).strip()
    if not text:
        raise ValidationError(f"{field} 不能为空", detail={"field": field})
    if len(text) > max_len:
        raise ValidationError(
            f"{field} 过长（>{max_len} 字符）", detail={"field": field}
        )
    return text


def require_int(value: object, field: str) -> int:
    """必填整数；bool 不是整数。"""
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数", detail={"field": field})
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise ValidationError(f"{field} 必须是整数", detail={"field": field})


__all__ = [
    "canonical_json",
    "date_of",
    "digest_payload",
    "dumps_line",
    "jsonable",
    "now_iso",
    "require_int",
    "require_text",
    "sha256_text",
    "to_date",
    "to_datetime",
    "to_iso",
]
