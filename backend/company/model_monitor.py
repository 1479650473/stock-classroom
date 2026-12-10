# -*- coding: utf-8 -*-
"""P3 模型监控事件生产者：把**指标 JSONL** 变成 ``model-monitor.jsonl`` 事件。

背景（P1 遗留）：``inbox.emit_model_event`` 只是出口，本包**不计算** IC/衰减/漂移，
所以 ``model-monitor`` Source 长期没有数据源、工单永远不会产生。研究流水线 /
工作台会把指标算好并落成一行一条的 JSONL，本模块负责**只做消费与转发**：

.. code-block:: text

    <db parent>/model_metrics.jsonl     # 默认位置；SC_COMPANY_MODEL_METRICS 可覆盖
    {"id":"m1","at":"2026-11-04T15:10:00+08:00","strategy":"S-REV",
     "metric":"ic","value":0.008,"threshold":0.02,"state":"breach","detail":"..."}

四个约束：

1. **不计算指标**：本模块没有行情/模型依赖，值域/方向语义完全由生产方决定；
   本包只做 schema 校验（坏行跳过，不阻断同一文件的其它行）。
2. **不丢进度**：字节偏移存 ``model_metric_cursor``（schema v4 → v5 新表），
   重启后从上次 offset 继续；文件被截断（offset > size）时自动回到 0 重扫，
   靠去重状态机保证不重复发事件。
3. **不重复发**：同一 ``(strategy, metric)`` 连续相同 ``state`` 不重发；
   ``breach`` 只有在**比上次更严重**（离阈值更远）时才再发一条；
   ``recovered`` 重复出现也不再发。最近状态按 ``strategy|metric`` 存进游标表
   （``last_state``/``last_value`` 两列是 JSON 对象，不是标量——一个文件可以含多个策略）。
4. **告警是旁路**：``breach`` → ``MODEL_METRIC_BREACH``（首次 warn / 恶化 error），
   ``recovered`` → ``MODEL_METRIC_RECOVERED``（info）；``alerts.emit`` 永不抛异常，
   告警发不出去不影响事件与游标。

为什么叫"生产者"却不读行情：这是**边界**——模型指标是研究线的产物，公司层只消费；
把 IC 计算塞进公司包会让公司层依赖模型权重与行情，违背本包的纯标准库/离线约束。

循环导入：``inbox`` / ``alerts`` / ``db`` 都在函数内延迟导入（``inbox`` 反向 import
本包其它模块），模块顶层只依赖 ``util``。

用法::

    from backend.company import model_monitor

    model_monitor.check(db)                       # 调度器 close phase 每轮调用
    entries, offset = model_monitor.read_feed()   # 只读文件（不写库/不发事件）
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Mapping

from . import util

LOGGER = logging.getLogger(__name__)

#: 指标文件路径的环境变量（优先级高于默认位置，低于显式 ``path=``）。
FEED_ENV = "SC_COMPANY_MODEL_METRICS"
#: 默认文件名（放在公司库同目录，与 ``company.db`` / ``company_inbox/`` 同级）。
FEED_FILENAME = "model_metrics.jsonl"
#: 游标表 ``source`` 列的**前缀**；完整键 = 前缀 + 指标文件绝对路径（见 :func:`source_key`）。
CURSOR_SOURCE = "model_metrics"

#: 一行必须带的字段（缺任一 → 跳过该行）。
REQUIRED_FIELDS = ("id", "at", "strategy", "metric", "value", "threshold", "state")
#: 允许的 metric（与 ``inbox.MODEL_METRICS`` 同源；这里复制一份避免模块级循环导入）。
METRICS = ("ic", "decay", "drift", "live_backtest_gap")
#: 允许的 state（与 ``inbox.MODEL_STATES`` 同源）。
STATES = ("breach", "recovered")

#: "越低越差"的指标：breach 时 ``value < threshold``，越低于阈值越严重。
DOWN_METRICS = frozenset({"ic", "decay"})
#: "越高越差"的指标：breach 时 ``value > threshold``，越高于阈值越严重。
UP_METRICS = frozenset({"drift", "live_backtest_gap"})

#: 严重度比较的浮点容差（同一读数重复写入不应触发"恶化"）。
EPSILON = 1e-12

AUDIT_ACTOR = "model_monitor"

__all__ = [
    "CURSOR_SOURCE",
    "DOWN_METRICS",
    "FEED_ENV",
    "FEED_FILENAME",
    "METRICS",
    "REQUIRED_FIELDS",
    "STATES",
    "UP_METRICS",
    "check",
    "default_path",
    "read_feed",
    "severity",
    "source_key",
]


class FeedEntries(list):
    """``read_feed`` 的条目列表（普通 ``list``，附带本次读取的元数据）。

    ``read_feed`` 按契约返回 ``(entries, new_offset)``；``skipped`` / ``path`` /
    ``missing`` 这些"计数"挂在返回的 list 上，调用方既可以直接解包，也可以当
    普通 list 传给别的函数::

        entries, offset = read_feed(path)
        entries.skipped   # 坏行 + 缺字段 + 未知 metric 的行数
        entries.missing   # 文件不存在 / 不是普通文件
    """

    skipped: int = 0
    missing: bool = False
    path: str = ""
    start_offset: int = 0

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.skipped = 0
        self.missing = False
        self.path = ""
        self.start_offset = 0


# ══════════════════════════════════════════════════════════════════
# 1) 路径 / 游标
# ══════════════════════════════════════════════════════════════════
def default_path(db: object = None) -> Path:
    """指标文件默认路径：``SC_COMPANY_MODEL_METRICS`` → ``<db parent>/model_metrics.jsonl``。

    ``db`` 为 ``:memory:``（``db.path is None``）或没传时退回公司库默认目录，
    仍然只在 ``data/`` 下**读**这个文件，不创建它。
    """
    raw = str(os.environ.get(FEED_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    target = getattr(db, "path", None)
    if target is not None:
        return Path(target).parent / FEED_FILENAME
    from .db import DEFAULT_DB_PATH

    return Path(DEFAULT_DB_PATH).parent / FEED_FILENAME


def _resolve_path(db: object = None, path: object = None) -> Path:
    if path not in (None, ""):
        return Path(str(path)).expanduser().absolute()
    return default_path(db).expanduser().absolute()


def source_key(path: object) -> str:
    """游标表 ``source`` 键：``model_metrics:<指标文件绝对路径>``。

    按**文件路径**分游标（而不是全库一条）：``SC_COMPANY_MODEL_METRICS`` 切换文件、
    测试用显式 ``path=``、或同时研究多条流水线时，各自的 offset/去重状态互不污染
    （跨文件复用同一个 offset 会跳过新文件开头的行）。
    """
    target = Path(str(path)).expanduser().absolute()
    return f"{CURSOR_SOURCE}:{target}"


def _decode_map(text: object) -> dict[str, str]:
    """``last_state``/``last_value`` 的 JSON 对象 → ``{pair: str}``（坏值当空）。"""
    raw = str(text or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        LOGGER.debug("游标状态不是合法 JSON，按空处理：%r", raw[:80])
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    return {
        str(name): str(value)
        for name, value in parsed.items()
        if value not in (None, "")
    }


def _encode_map(mapping: Mapping[str, str]) -> str:
    if not mapping:
        return ""
    return json.dumps(dict(mapping), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_cursor(db, source: str) -> tuple[int, dict[str, str], dict[str, str]]:
    row = db.query_one(
        "SELECT offset, last_state, last_value FROM model_metric_cursor WHERE source = ?",
        (source,),
    )
    if row is None:
        return 0, {}, {}
    try:
        offset = max(0, int(row["offset"] or 0))
    except (TypeError, ValueError):
        offset = 0
    return offset, _decode_map(row["last_state"]), _decode_map(row["last_value"])


def _save_cursor(
    db,
    *,
    source: str,
    offset: int,
    states: Mapping[str, str],
    values: Mapping[str, str],
    now: object = None,
) -> None:
    """把 offset + 每个 ``strategy|metric`` 的最近状态写回游标表（UPSERT 幂等）。"""
    now_text = util.to_iso(now) if now is not None else util.now_iso()
    with db.transaction():
        db.execute(
            "INSERT INTO model_metric_cursor(source, offset, updated_at, last_state, "
            "last_value) VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
            "offset = excluded.offset, updated_at = excluded.updated_at, "
            "last_state = excluded.last_state, last_value = excluded.last_value",
            (
                source,
                max(0, int(offset)),
                now_text,
                _encode_map(states),
                _encode_map(values),
            ),
        )


# ══════════════════════════════════════════════════════════════════
# 2) 读取（容错）
# ══════════════════════════════════════════════════════════════════
def _pair_key(strategy: str, metric: str) -> str:
    return f"{strategy}|{metric}"


def _normalize(obj: Mapping[str, Any]) -> dict[str, Any] | None:
    """校验一条原始 JSON；不合法返回 ``None``（调用方计入 skipped）。"""
    missing = [name for name in REQUIRED_FIELDS if obj.get(name) in (None, "")]
    if missing:
        return None
    strategy = str(obj.get("strategy") or "").strip()
    if not strategy or len(strategy) > 200:
        return None
    metric = str(obj.get("metric") or "").strip()
    if metric not in METRICS:
        LOGGER.debug("未知 metric=%r，跳过", metric)
        return None
    if metric not in DOWN_METRICS and metric not in UP_METRICS:
        # 防御：METRICS 新增但忘了定义方向时不要瞎猜严重度
        LOGGER.warning("metric=%r 没有定义方向（DOWN/UP_METRICS），跳过", metric)
        return None
    state = str(obj.get("state") or "").strip().lower()
    if state not in STATES:
        LOGGER.debug("未知 model state=%r，跳过", state)
        return None
    try:
        value = float(obj.get("value"))  # type: ignore[arg-type]
        threshold = float(obj.get("threshold"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(value) and math.isfinite(threshold)):
        return None
    try:
        at_iso = util.to_iso(obj.get("at"))
    except Exception:  # noqa: BLE001 - 时间戳坏掉 = 坏行，跳过
        return None
    entry: dict[str, Any] = {
        "id": str(obj.get("id") or "").strip(),
        "at": at_iso,
        "strategy": strategy,
        "metric": metric,
        "value": value,
        "threshold": threshold,
        "state": state,
    }
    detail = obj.get("detail")
    if detail not in (None, ""):
        entry["detail"] = str(detail)[:2000]
    seq = obj.get("seq")
    if isinstance(seq, int) and not isinstance(seq, bool):
        entry["seq"] = seq
    return entry


def read_feed(
    path: object = None, offset: int = 0, *, db: object = None
) -> tuple[FeedEntries, int]:
    """从 ``offset`` 起读指标 JSONL；返回 ``(entries, new_offset)``。

    - **坏行跳过**：非法 JSON / 非对象 / 缺必需字段 / 未知 metric / 非法 state /
      非数字 value 都不抛异常，只计入 ``entries.skipped``；
    - **半行不消费**：文件末尾没有换行符的最后一段视为"生产方还没写完"，
      offset 停在最后一个完整行结尾，下次再读（避免解析半截 JSON 后丢行）；
    - **截断自愈**：``offset > 文件大小``（文件被重写/轮转）时从 0 重扫，
      重复的状态由 :func:`check` 的去重状态机吞掉；
    - **文件不存在**：``([], 0)``，``entries.missing=True``，不报错。

    :param path: 显式路径；``None`` → :func:`default_path`（env → db 同目录）。
    :param offset: 字节偏移（负数按 0）。
    :param db: 只用于推导默认路径（不写库）。
    """
    target = _resolve_path(db, path)
    entries = FeedEntries()
    entries.path = str(target)
    try:
        start = max(0, int(offset))
    except (TypeError, ValueError):
        start = 0
    entries.start_offset = start
    if not target.is_file():
        entries.missing = True
        return entries, 0
    try:
        with open(target, "rb") as handle:
            size = int(os.fstat(handle.fileno()).st_size)
            if start > size:
                LOGGER.info("指标文件被截断（offset=%s > size=%s），从头重扫", start, size)
                start = 0
                entries.start_offset = 0
            handle.seek(start)
            chunk = handle.read()
    except OSError as exc:
        LOGGER.warning("读取指标文件失败 %s: %s", target, exc)
        entries.missing = True
        return entries, 0

    new_offset = start
    if not chunk:
        return entries, new_offset
    if not chunk.endswith(b"\n"):
        cut = chunk.rfind(b"\n")
        if cut < 0:
            return entries, new_offset  # 整块都是半行：一个字都不消费
        chunk = chunk[: cut + 1]
    for raw in chunk.split(b"\n")[:-1]:
        new_offset += len(raw) + 1
        if not raw.strip():
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            entries.skipped += 1
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            entries.skipped += 1
            LOGGER.debug("坏行跳过（非法 JSON）：%s", text[:120])
            continue
        if not isinstance(obj, Mapping):
            entries.skipped += 1
            continue
        entry = _normalize(obj)
        if entry is None:
            entries.skipped += 1
            continue
        entries.append(entry)
    return entries, new_offset


# ══════════════════════════════════════════════════════════════════
# 3) 状态机 / 告警
# ══════════════════════════════════════════════════════════════════
def severity(metric: str, value: float, threshold: float) -> float:
    """``breach`` 的严重度：离阈值越远越大（方向按 metric 语义）。

    ``ic``/``decay`` 越低越差（``threshold - value``）；``drift``/``live_backtest_gap``
    越高越差（``value - threshold``）。未知 metric 按"越高越差"兜底（本模块已先过滤）。
    """
    if metric in DOWN_METRICS:
        return float(threshold) - float(value)
    return float(value) - float(threshold)


def _should_emit(
    prev_state: str, prev_value: float | None, entry: Mapping[str, Any]
) -> bool:
    """是否发一条新事件（同一 pair 连续相同 state 不重发）。"""
    state = str(entry["state"])
    if prev_state not in STATES:
        return True  # 第一次见到这个 pair
    if state != prev_state:
        return True  # breach ↔ recovered
    if state == "recovered":
        return False  # 连续 recovered 没有新信息
    if prev_value is None:
        return True
    return (
        severity(str(entry["metric"]), entry["value"], entry["threshold"])
        > severity(str(entry["metric"]), prev_value, entry["threshold"]) + EPSILON
    )


def _alert(
    entry: Mapping[str, Any], *, previous_state: str, path: str
) -> bool:
    """发模型指标告警（best-effort）；返回是否真的调用成功。"""
    from . import alerts  # 延迟导入：alerts 会碰 backend.notify

    strategy = str(entry["strategy"])
    metric = str(entry["metric"])
    state = str(entry["state"])
    value = float(entry["value"])
    threshold = float(entry["threshold"])
    key = f"{strategy}:{metric}"
    extra = {
        "strategy": strategy,
        "metric": metric,
        "state": state,
        "value": value,
        "threshold": threshold,
        "feed_id": entry.get("id", ""),
        "feed": path,
    }
    if state == "breach":
        # 首次越界 warn；从 breach 进一步恶化 error（同一 pair 已由状态机去重，
        # 所以这里 throttle_seconds=0：不要再用 5 分钟节流吞掉"恶化"告警）。
        level = "error" if previous_state == "breach" else "warn"
        title = f"模型指标越界：{strategy}/{metric}"
        detail = (
            f"value={value:g} threshold={threshold:g} state=breach "
            f"（上一状态：{previous_state or 'none'}）"
        )
        result = alerts.emit(
            level,
            alerts.MODEL_METRIC_BREACH,
            title,
            detail,
            key=key,
            throttle_seconds=0,
            extra=extra,
        )
    else:
        title = f"模型指标恢复：{strategy}/{metric}"
        detail = f"value={value:g} threshold={threshold:g} state=recovered"
        result = alerts.emit(
            "info",
            alerts.MODEL_METRIC_RECOVERED,
            title,
            detail,
            key=key,
            throttle_seconds=0,
            extra=extra,
        )
    return bool(isinstance(result, Mapping) and result.get("ok"))


# ══════════════════════════════════════════════════════════════════
# 4) 主入口
# ══════════════════════════════════════════════════════════════════
def check(
    db,
    inbox: object = None,
    *,
    path: object = None,
    now: object = None,
) -> dict[str, Any]:
    """读增量指标 → 发 ``model.*`` inbox 事件 → 推进游标。

    :param db: :class:`~backend.company.db.CompanyDB`（写游标 / 分配 inbox seq）。
    :param inbox: ``CompanyInbox``；``None`` → 用同一个 db 新建（延迟导入）。
    :param path: 指标文件路径；``None`` → :func:`default_path`。
    :param now: 游标 ``updated_at`` 的时间（测试注入）；``None`` → 现在。
    :return: ``{"read": n, "emitted": m, "skipped": k, "offset": byte, "path": str}``；
        文件不存在时额外 ``"missing": True`` 且 ``offset=0``。
        ``skipped`` = 坏行/无效行 + 被状态机去重 + 发件失败的行数。
    """
    if inbox is None:
        from .inbox import CompanyInbox

        inbox = CompanyInbox(db)
    target = _resolve_path(db, path)
    result: dict[str, Any] = {
        "read": 0,
        "emitted": 0,
        "skipped": 0,
        "offset": 0,
        "path": str(target),
    }
    if not target.is_file():
        result.pop("path")
        result["missing"] = True
        return result

    start, states, values = _load_cursor(db, source_key(target))
    entries, new_offset = read_feed(target, start, db=db)
    if entries.missing:  # 竞态：is_file 之后文件被删/不可读
        result.pop("path")
        result["missing"] = True
        return result

    result["read"] = len(entries)
    result["skipped"] = int(entries.skipped)
    result["offset"] = new_offset
    errors: list[str] = []
    alerts_sent = 0

    for entry in entries:
        key = _pair_key(str(entry["strategy"]), str(entry["metric"]))
        prev_state = states.get(key, "")
        prev_value = None
        raw_prev = values.get(key)
        if raw_prev not in (None, ""):
            try:
                prev_value = float(raw_prev)
            except (TypeError, ValueError):
                prev_value = None
        if not _should_emit(prev_state, prev_value, entry):
            result["skipped"] += 1
            LOGGER.debug(
                "模型指标未变化，跳过：%s state=%s value=%s",
                key,
                entry["state"],
                entry["value"],
            )
            continue
        payload: dict[str, Any] = {
            "strategy": entry["strategy"],
            "metric": entry["metric"],
            "value": entry["value"],
            "threshold": entry["threshold"],
            "state": entry["state"],
            # 信封 id/seq 由 inbox 全局计数器分配（model-<seq>，唯一）；
            # 生产方的原始 id/seq 保留在这里，便于回溯到指标文件。
            "feed_id": entry["id"],
            "feed": str(target),
        }
        if "seq" in entry:
            payload["feed_seq"] = entry["seq"]
        if "detail" in entry:
            payload["detail"] = entry["detail"]
        try:
            inbox.emit_model_event(
                "",
                f"model.{entry['state']}",
                payload,
                actor=AUDIT_ACTOR,
                at=entry["at"],
            )
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断同批其它行
            # InboxWriteError：信封已进 outbox，游标可以继续前进（不会丢）；
            # 其它异常：记 errors，仍然前进（避免同一坏行永久卡住整个 feed）。
            message = f"{entry['id']}: {type(exc).__name__}: {exc}"
            errors.append(message)
            result["skipped"] += 1
            LOGGER.warning("模型指标发件失败：%s", message)
            continue
        result["emitted"] += 1
        states[key] = str(entry["state"])
        values[key] = repr(float(entry["value"]))
        try:
            if _alert(entry, previous_state=prev_state, path=str(target)):
                alerts_sent += 1
        except Exception:  # noqa: BLE001 - 告警是旁路
            LOGGER.debug("模型指标告警失败（已忽略）", exc_info=True)

    try:
        _save_cursor(
            db,
            source=source_key(target),
            offset=new_offset,
            states=states,
            values=values,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001 - 游标写失败必须暴露给调度器
        message = f"cursor: {type(exc).__name__}: {exc}"
        errors.append(message)
        LOGGER.warning("模型指标游标写入失败：%s", message)
    result["alerts"] = alerts_sent
    if errors:
        result["errors"] = errors
    return result
