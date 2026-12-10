# -*- coding: utf-8 -*-
"""P3 模型指标**生产者**：从工作台库同步指标到 ``model_metrics.jsonl``。

背景：``model_monitor`` 只消费 feed、不算指标，于是 ``model-monitor`` Source 长期
没有数据源。研究流水线可以自己写 feed，但**工作台回测**（``backend/workbench``）
已经把每次运行的指标落在 ``data/workbench.db`` 的 ``run`` / ``run_metric`` 表里，
本模块负责把它们**搬运**成 feed 行（仍然不计算任何 IC/衰减/漂移）：

.. code-block:: text

    workbench.db (run/run_metric)  ──sync()──▶  <db parent>/model_metrics.jsonl
                                                       │  (model_monitor.check)
                                                       ▼
                                              model-monitor inbox 事件

四个约束：

1. **只读工作台**：``file:...?mode=ro`` 打开（``PRAGMA query_only=ON``），
   绝不写 ``workbench.db``；文件不存在只是 ``missing=true``，不抛异常。
2. **只搬已完成的运行**：``status IN ('finished','done','succeeded')``，
   按 ``finished_at/created_at DESC``（字段缺失时退回 ``run_id`` 排序）取最近
   ``max_runs`` 个；没有映射到指标名的运行不产生行。
3. **幂等追加**：状态文件 ``<db parent>/model_metrics_sync_state.json``
   （``SC_MODEL_METRICS_STATE`` 可覆盖；原子写）记录每个
   ``(strategy|metric)`` 最近一次成功写入的 ``feed_id`` / ``run_id``；
   同一 feed id 不重复追加，只有**更新的运行**才会追加新行。
4. **失败不拖垮调度**：feed 追加 / 状态写入的异常由调用方（``Scheduler``）兜底；
   审计写失败只记录在返回值的 ``errors`` 里，不影响已经落盘的 feed。

指标名映射（工作台没有固定名，默认表 + 可覆盖）：

===============  ==============================================  ================
metric           默认 name 别名（归一化后精确匹配）              方向 / 默认阈值
===============  ==============================================  ================
``ic``           ``ic`` / ``ic_mean`` / ``rank_ic`` / ``ic_ir``   higher_better / 0.02
``decay``        ``ic_decay`` / ``decay`` / ``half_life_decay``   lower_better / 0.20
``drift``        ``drift`` / ``psi`` / ``feature_drift``          lower_better / 0.10
``live_backtest_gap``  ``live_backtest_gap`` / ``gap`` /
                 ``live_vs_backtest_gap``                        lower_better / 0.10
===============  ==============================================  ================

名字归一化：小写、``-`` → ``_``、去掉所有空白、剥掉工作台策略前缀
（``" IC-Mean "`` → ``ic_mean``；``strategy.ic`` → ``ic``）。
一个运行内同一指标命中多个名字时取**别名表顺序**的第一个；同一名字有多条
``segment`` 时优先 ``overall`` → ``all`` → 空串，否则取第一行。

用法::

    from backend.company import model_metrics_source

    result = model_metrics_source.sync(db)           # 默认 workbench/feed/state 路径
    result["emitted"]                                # 本次新增的 feed 行数
    model_metrics_source.sync_feed_path(db)          # 消费端同一个文件
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import model_monitor, util

LOGGER = logging.getLogger(__name__)

#: 工作台库路径的环境变量（优先级低于显式 ``workbench_db=``）。
WORKBENCH_ENV = "SC_WORKBENCH_DB"
#: 同步状态文件路径的环境变量（``<db parent>/model_metrics_sync_state.json`` 可覆盖）。
STATE_ENV = "SC_MODEL_METRICS_STATE"
#: 默认状态文件名（与 ``model_metrics.jsonl`` 同级）。
STATE_FILENAME = "model_metrics_sync_state.json"
#: 状态文件 schema 版本（只是给未来升级留位，读的时候不强制）。
STATE_VERSION = 1

#: 视为“已完成”的 ``run.status``（工作台实际写 ``succeeded``，兼容外部写入）。
FINISHED_STATUSES: tuple[str, ...] = ("finished", "done", "succeeded")
#: 默认只回看最近多少个已完成运行。
DEFAULT_MAX_RUNS = 50
#: ``run_metric.segment`` 的优先级：总体在前，未知 segment 最后。
SEGMENT_PRIORITY: tuple[str, ...] = ("overall", "all", "")

#: 指标 → 工作台 ``run_metric.name`` 别名（按顺序取第一个匹配）。
DEFAULT_METRIC_MAP: dict[str, list[str]] = {
    "ic": ["ic", "ic_mean", "rank_ic", "ic_ir"],
    "decay": ["ic_decay", "decay", "half_life_decay"],
    "drift": ["drift", "psi", "feature_drift"],
    "live_backtest_gap": ["live_backtest_gap", "gap", "live_vs_backtest_gap"],
}
#: 指标 → 默认阈值（feed 行的 ``threshold``）。
DEFAULT_THRESHOLDS: dict[str, float] = {
    "ic": 0.02,
    "decay": 0.20,
    "drift": 0.10,
    "live_backtest_gap": 0.10,
}
#: 指标方向：``higher_better`` 低于阈值即 breach，``lower_better`` 高于阈值即 breach。
DIRECTION: dict[str, str] = {
    "ic": "higher_better",
    "decay": "lower_better",
    "drift": "lower_better",
    "live_backtest_gap": "lower_better",
}

#: 公司审计：``action`` / ``actor`` / ``object_type``。
AUDIT_ACTION = "model_metrics_sync"
AUDIT_ACTOR = "model_metrics_source"
AUDIT_OBJECT_TYPE = "model_metrics"

#: 指标顺序固定（feed 行 / 候选顺序稳定，便于测试与回放）。
METRICS: tuple[str, ...] = tuple(DEFAULT_METRIC_MAP)

_WHITESPACE_RE = re.compile(r"\s+")

__all__ = [
    "AUDIT_ACTION",
    "AUDIT_ACTOR",
    "DEFAULT_METRIC_MAP",
    "DEFAULT_THRESHOLDS",
    "DIRECTION",
    "FINISHED_STATUSES",
    "METRICS",
    "SEGMENT_PRIORITY",
    "STATE_ENV",
    "STATE_FILENAME",
    "WORKBENCH_ENV",
    "STATE_VERSION",
    "state_path",
    "sync",
    "sync_feed_path",
    "workbench_path",
]


# ══════════════════════════════════════════════════════════════════
# 1) 路径
# ══════════════════════════════════════════════════════════════════
def workbench_path() -> Path:
    """工作台库路径：``SC_WORKBENCH_DB`` → ``<repo>/data/workbench.db``。"""
    raw = str(os.environ.get(WORKBENCH_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser().absolute()
    from .db import DEFAULT_DB_PATH

    return Path(DEFAULT_DB_PATH).expanduser().absolute().parent / "workbench.db"


def sync_feed_path(db: object = None) -> Path:
    """同步目标的 feed 路径（与消费端 ``model_monitor.default_path`` 完全一致）。

    ``SC_COMPANY_MODEL_METRICS`` → ``<db parent>/model_metrics.jsonl``；
    ``db`` 为内存库/没传时退回公司库默认目录。
    """
    return Path(model_monitor.default_path(db)).expanduser().absolute()


def state_path(db: object = None) -> Path:
    """同步状态文件路径：``SC_MODEL_METRICS_STATE`` → ``<db parent>/<STATE_FILENAME>``。"""
    raw = str(os.environ.get(STATE_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser().absolute()
    target = getattr(db, "path", None)
    if target is not None:
        return Path(target).expanduser().absolute().parent / STATE_FILENAME
    from .db import DEFAULT_DB_PATH

    return Path(DEFAULT_DB_PATH).expanduser().absolute().parent / STATE_FILENAME


def _resolve_workbench(workbench_db: object = None) -> Path:
    if workbench_db not in (None, ""):
        return Path(str(workbench_db)).expanduser().absolute()
    return workbench_path()


# ══════════════════════════════════════════════════════════════════
# 2) 只读打开工作台
# ══════════════════════════════════════════════════════════════════
def _connect_readonly(target: Path) -> sqlite3.Connection:
    """``mode=ro`` 打开 SQLite；WAL 边车不可创建时退回 ``immutable=1``。

    正常路径只用 ``mode=ro``（读者不写库，最多由 SQLite 建 ``-shm``/``-wal``
    边车）。如果目录只读、导致 ``-shm`` 建不出来，``immutable=1`` 提供
    只读兜底（明确假设没有并发写在改这个文件）。
    """
    errors: list[str] = []
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        uri = target.as_uri() + suffix
        try:
            con = sqlite3.connect(uri, uri=True, timeout=10.0)
        except sqlite3.Error as exc:
            errors.append(f"{suffix}: {type(exc).__name__}: {exc}")
            continue
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            return con
        except sqlite3.Error as exc:  # pragma: no cover - 极罕见
            errors.append(f"{suffix}: {type(exc).__name__}: {exc}")
            con.close()
    raise sqlite3.OperationalError(
        f"无法只读打开工作台库 {target}（{' / '.join(errors)}）"
    )


@contextlib.contextmanager
def _open_workbench(target: Path):
    con = _connect_readonly(target)
    try:
        yield con
    finally:
        con.close()


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]) for row in rows}


# ══════════════════════════════════════════════════════════════════
# 3) 读取运行 / 指标
# ══════════════════════════════════════════════════════════════════
def _as_limit(max_runs: object) -> int:
    if isinstance(max_runs, bool) or max_runs is None:
        return DEFAULT_MAX_RUNS
    try:
        value = int(max_runs)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MAX_RUNS
    return max(0, value)


def _read_runs(con: sqlite3.Connection, limit: int) -> list[dict[str, Any]]:
    """最近 ``limit`` 个已完成 run（列可缺失；缺 ``status`` 时视为不可判定 → []）。"""
    columns = _columns(con, "run")
    if "run_id" not in columns or "status" not in columns:
        LOGGER.debug("workbench.run 缺 run_id/status 列，按 0 个运行处理")
        return []
    names = ("run_id", "kind", "strategy_version", "params_json", "finished_at", "created_at")
    fields = [name if name in columns else f"NULL AS {name}" for name in names]
    order_columns = [name for name in ("finished_at", "created_at") if name in columns]
    if order_columns:
        order = ", ".join(f"COALESCE({name}, '') DESC" for name in order_columns)
        order += ", run_id DESC"
    else:  # 两个时间列都缺：退回 run_id 排序（仍是确定顺序）
        order = "run_id DESC"
    placeholders = ",".join("?" for _ in FINISHED_STATUSES)
    sql = (
        f"SELECT {', '.join(fields)} FROM run "
        f"WHERE LOWER(COALESCE(status, '')) IN ({placeholders}) "
        f"ORDER BY {order} LIMIT ?"
    )
    try:
        rows = con.execute(sql, (*FINISHED_STATUSES, int(limit))).fetchall()
    except sqlite3.Error as exc:
        raise sqlite3.OperationalError(f"读取 workbench.run 失败：{exc}") from exc
    return [{name: row[name] for name in names} for row in rows]


def _read_metrics(
    con: sqlite3.Connection, run_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    columns = _columns(con, "run_metric")
    if not {"run_id", "name", "value"} <= columns or not run_ids:
        return {}
    segment = "segment" if "segment" in columns else "'' AS segment"
    placeholders = ",".join("?" for _ in run_ids)
    sql = (
        f"SELECT run_id, name, {segment}, value FROM run_metric "
        f"WHERE run_id IN ({placeholders}) ORDER BY rowid"
    )
    try:
        rows = con.execute(sql, tuple(run_ids)).fetchall()
    except sqlite3.Error:
        # 不是 rowid 表（或某些怪 schema）：顺序退化为表扫描顺序。
        sql = sql.replace(" ORDER BY rowid", "")
        rows = con.execute(sql, tuple(run_ids)).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        rid = str(row["run_id"])
        grouped.setdefault(rid, []).append(
            {
                "name": row["name"],
                "segment": row["segment"],
                "value": row["value"],
            }
        )
    return grouped


# ══════════════════════════════════════════════════════════════════
# 4) 映射 / 方向 / 策略
# ══════════════════════════════════════════════════════════════════
def _normalize_name(value: object) -> str:
    """指标名归一化：小写、``-`` → ``_``、去空白、去工作台前缀。

    workbench 把策略指标写成 ``strategy.<name>``（runner 里 ``f"strategy.{k}"``），
    因此匹配别名前先剥掉该前缀；``bench.*`` 等非策略指标保持原样（不会误映射）。
    """
    text = str(value if value is not None else "").strip().lower()
    text = text.replace("-", "_")
    text = _WHITESPACE_RE.sub("", text)
    if text.startswith("strategy."):
        text = text[len("strategy."):]
    return text


def _merge_metric_map(
    metric_map: Mapping[str, Iterable[object]] | None,
) -> dict[str, tuple[str, ...]]:
    """默认表 + 调用方覆盖（按 metric 合并，空别名列表=禁用该指标）。"""
    merged: dict[str, tuple[str, ...]] = {}
    overrides = metric_map if isinstance(metric_map, Mapping) else {}
    for metric, defaults in DEFAULT_METRIC_MAP.items():
        raw = overrides.get(metric, defaults)
        if isinstance(raw, str):
            raw = (raw,)
        aliases: list[str] = []
        try:
            candidates = list(raw)  # type: ignore[arg-type]
        except TypeError:
            candidates = list(defaults)
        for alias in candidates:
            normalized = _normalize_name(alias)
            if normalized and normalized not in aliases:
                aliases.append(normalized)
        merged[metric] = tuple(aliases)
    return merged


def _merge_thresholds(thresholds: Mapping[str, object] | None) -> dict[str, float]:
    merged = dict(DEFAULT_THRESHOLDS)
    overrides = thresholds if isinstance(thresholds, Mapping) else {}
    for metric, default in DEFAULT_THRESHOLDS.items():
        if metric not in overrides:
            continue
        number = _as_float(overrides.get(metric))
        if number is None:
            LOGGER.debug("阈值 %r=%r 不是有限数字，使用默认 %s", metric, overrides.get(metric), default)
            continue
        merged[metric] = number
    return merged


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _segment_rank(value: object) -> int:
    text = str(value if value is not None else "").strip().lower()
    try:
        return SEGMENT_PRIORITY.index(text)
    except ValueError:
        return len(SEGMENT_PRIORITY)


def _pick_metric_row(
    rows: Sequence[Mapping[str, Any]], aliases: Sequence[str]
) -> Mapping[str, Any] | None:
    """同一运行的指标行里按别名顺序取第一个；同名多 segment 按优先级。"""
    normalized = [
        (index, _normalize_name(row.get("name")), row)
        for index, row in enumerate(rows)
        if _normalize_name(row.get("name"))
    ]
    for alias in aliases:
        matches = [item for item in normalized if item[1] == alias]
        if not matches:
            continue
        matches.sort(key=lambda item: (_segment_rank(item[2].get("segment")), item[0]))
        return matches[0][2]
    return None


def _strategy_of(run: Mapping[str, Any]) -> str:
    """``strategy_version`` → ``params_json.strategy`` → ``kind`` → ``unknown``。"""
    raw = str(run.get("strategy_version") or "").strip()
    if raw:
        return raw[:200]
    params = run.get("params_json")
    if isinstance(params, (str, bytes)) and str(params).strip():
        try:
            params = json.loads(params)
        except (TypeError, ValueError):
            LOGGER.debug("run %r 的 params_json 不是合法 JSON", run.get("run_id"))
            params = None
    if isinstance(params, Mapping):
        raw = str(params.get("strategy") or "").strip()
        if raw:
            return raw[:200]
    raw = str(run.get("kind") or "").strip()
    return (raw or "unknown")[:200]


def _at_of(run: Mapping[str, Any], now_iso: str) -> str:
    """feed 时间：``finished_at``（归一成 ISO）→ ``now``。"""
    raw = run.get("finished_at")
    if raw not in (None, ""):
        try:
            return util.to_iso(raw)
        except Exception:  # noqa: BLE001 - 坏时间戳退回 now，不阻断其它运行
            LOGGER.debug("run %r 的 finished_at=%r 无法解析，使用 now", run.get("run_id"), raw)
    return now_iso


def _state_of(metric: str, value: float, threshold: float) -> str:
    if DIRECTION.get(metric) == "higher_better":
        return "breach" if value < threshold else "recovered"
    return "breach" if value > threshold else "recovered"


def _run_candidates(
    run: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    metric_map: Mapping[str, Sequence[str]],
    thresholds: Mapping[str, float],
    now_iso: str,
) -> tuple[list[dict[str, Any]], int]:
    """把一个运行的指标行 → 候选 feed 行；返回 ``(候选, 非数字 value 数)``。"""
    if not rows:
        return [], 0
    run_id = str(run.get("run_id") or "").strip()
    strategy = _strategy_of(run)
    kind = str(run.get("kind") or "").strip() or "unknown"
    at = _at_of(run, now_iso)
    # 与 SQL 的 COALESCE(finished_at, created_at, '') 保持一致：'' 是有效值，
    # 只有 NULL（列缺失/未写）才回退。
    order_time = run.get("finished_at")
    if order_time is None:
        order_time = run.get("created_at")
    order = [str(order_time if order_time is not None else ""), run_id]
    candidates: list[dict[str, Any]] = []
    invalid = 0
    for metric in METRICS:
        picked = _pick_metric_row(rows, metric_map.get(metric, ()))
        if picked is None:
            continue
        value = _as_float(picked.get("value"))
        if value is None:
            invalid += 1
            LOGGER.debug(
                "run %r metric=%s value=%r 不是有限数字，跳过",
                run_id,
                metric,
                picked.get("value"),
            )
            continue
        threshold = float(thresholds.get(metric, DEFAULT_THRESHOLDS[metric]))
        candidates.append(
            {
                "_pair": f"{strategy}|{metric}",
                "_order": order,
                "id": f"wb:{run_id}:{metric}",
                "at": at,
                "strategy": strategy,
                "metric": metric,
                "value": value,
                "threshold": threshold,
                "state": _state_of(metric, value, threshold),
                "detail": f"workbench run {run_id} ({kind})",
                "_run_id": run_id,
            }
        )
    return candidates, invalid


# ══════════════════════════════════════════════════════════════════
# 5) 状态文件（幂等）
# ══════════════════════════════════════════════════════════════════
def _same_path(left: object, right: object) -> bool:
    try:
        a = os.path.normcase(str(Path(str(left)).expanduser().absolute()))
        b = os.path.normcase(str(Path(str(right)).expanduser().absolute()))
    except (OSError, ValueError):
        return False
    return a == b


def _load_state(path: Path, feed: Path) -> dict[str, dict[str, Any]]:
    """读状态文件；缺失/损坏/属于另一个 feed → 空状态（当成首次同步）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        LOGGER.warning("读取模型指标同步状态失败 %s: %s", path, exc)
        return {}
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        LOGGER.warning("模型指标同步状态不是合法 JSON，按空状态重同步：%s", path)
        return {}
    if not isinstance(data, Mapping):
        LOGGER.warning("模型指标同步状态不是对象，按空状态重同步：%s", path)
        return {}
    recorded_feed = data.get("feed")
    if recorded_feed not in (None, "") and not _same_path(recorded_feed, feed):
        LOGGER.info(
            "同步状态属于另一个 feed（%s ≠ %s），按空状态处理", recorded_feed, feed
        )
        return {}
    pairs = data.get("pairs")
    if not isinstance(pairs, Mapping):
        return {}
    loaded: dict[str, dict[str, Any]] = {}
    for key, info in pairs.items():
        if not isinstance(info, Mapping):
            continue
        feed_id = str(info.get("feed_id") or "").strip()
        if not feed_id:
            continue
        loaded[str(key)] = {
            "feed_id": feed_id,
            "run_id": str(info.get("run_id") or ""),
            "at": str(info.get("at") or ""),
            "order": [str(part) for part in (info.get("order") or [])][:2],
        }
    return loaded


def _write_state(
    path: Path,
    feed: Path,
    pairs: Mapping[str, Mapping[str, Any]],
    now_iso: str,
) -> None:
    """原子写状态文件（同目录 ``.tmp`` + ``os.replace``）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": STATE_VERSION,
        "feed": str(feed),
        "updated_at": now_iso,
        "pairs": {key: dict(value) for key, value in sorted(pairs.items())},
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:  # pragma: no cover - 清理失败不影响主流程
            LOGGER.debug("清理同步状态临时文件失败：%s", temporary)


# ══════════════════════════════════════════════════════════════════
# 6) feed 追加 / 审计
# ══════════════════════════════════════════════════════════════════
def _append_feed(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """追加写 feed（不覆盖旧行；旧文件末尾缺换行时先补一个分隔符）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_separator = False
    if path.is_file() and path.stat().st_size > 0:
        try:
            with open(path, "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                needs_separator = handle.read(1) != b"\n"
        except OSError:  # pragma: no cover - 极端竞态
            needs_separator = False
    with open(path, "ab") as handle:
        if needs_separator:
            handle.write(b"\n")
        for row in rows:
            public = {key: value for key, value in row.items() if not str(key).startswith("_")}
            handle.write(util.dumps_line(public).encode("utf-8"))
            handle.write(b"\n")


def _write_audit(
    db, result: Mapping[str, Any], pairs: Sequence[str], feed: Path
) -> list[str]:
    """写公司审计 ``model_metrics_sync``（payload 只有摘要）；失败不抛。"""
    try:
        from .audit import AuditLog

        AuditLog(db).append(
            AUDIT_ACTOR,
            AUDIT_ACTION,
            AUDIT_OBJECT_TYPE,
            feed.name,
            {
                "runs": int(result.get("runs") or 0),
                "emitted": int(result.get("emitted") or 0),
                "skipped": int(result.get("skipped") or 0),
                "feed": str(feed),
                "pairs": list(pairs)[:20],
            },
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不能把已落盘的 feed 变成失败
        message = f"audit: {type(exc).__name__}: {exc}"
        LOGGER.warning("模型指标同步审计写入失败：%s", message)
        return [message]
    return []


# ══════════════════════════════════════════════════════════════════
# 7) 主入口
# ══════════════════════════════════════════════════════════════════
def sync(
    db,
    *,
    workbench_db: object = None,
    feed_path: object = None,
    metric_map: Mapping[str, Sequence[object]] | None = None,
    thresholds: Mapping[str, object] | None = None,
    max_runs: object = DEFAULT_MAX_RUNS,
    now: object = None,
) -> dict[str, Any]:
    """把工作台最近完成的 run 指标同步进 model 指标 feed。

    :param db: :class:`~backend.company.db.CompanyDB`（只用于路径与审计）。
    :param workbench_db: 工作台库路径；``None`` → :func:`workbench_path`。
    :param feed_path: feed 路径；``None`` → :func:`sync_feed_path`（与消费端同源）。
    :param metric_map: ``{metric: [name, ...]}`` 覆盖默认别名表（按键合并）。
    :param thresholds: ``{metric: number}`` 覆盖默认阈值（非法值忽略）。
    :param max_runs: 最多回看多少个已完成 run（``<=0`` → 不做任何事）。
    :param now: ``finished_at`` 缺失时用的时间（测试注入）；``None`` → 现在。
    :return: ``{runs, emitted, skipped, missing, feed, state}``；
        workbench 文件不存在时 ``missing=True`` 且其余计数为 0（不抛）。
        ``skipped`` = 未命中指标名的 run + 非数字 value + 同 id 去重 + 旧 run（回退）。
    """
    feed = sync_feed_path(db) if feed_path in (None, "") else Path(
        str(feed_path)
    ).expanduser().absolute()
    state_file = state_path(db)
    now_iso = util.to_iso(now) if now is not None else util.now_iso()
    result: dict[str, Any] = {
        "runs": 0,
        "emitted": 0,
        "skipped": 0,
        "missing": False,
        "feed": str(feed),
        "state": str(state_file),
    }
    target = _resolve_workbench(workbench_db)
    if not target.is_file():
        result["missing"] = True
        LOGGER.debug("工作台库不存在，模型指标同步跳过：%s", target)
        return result
    limit = _as_limit(max_runs)
    if limit <= 0:
        return result

    mapping = _merge_metric_map(metric_map)
    threshold_map = _merge_thresholds(thresholds)

    with _open_workbench(target) as con:
        runs = _read_runs(con, limit)
        result["runs"] = len(runs)
        if not runs:
            return result
        grouped = _read_metrics(con, [str(run.get("run_id") or "") for run in runs])

    chosen: dict[str, dict[str, Any]] = {}
    skipped = 0
    for run in runs:
        run_id = str(run.get("run_id") or "").strip()
        rows = grouped.get(run_id, [])
        candidates, invalid = _run_candidates(run, rows, mapping, threshold_map, now_iso)
        skipped += invalid
        if not candidates and not invalid:
            skipped += 1  # 这个 run 没有任何可映射指标：跳过整条运行
            LOGGER.debug("workbench run %r 没有可映射指标，跳过", run_id)
            continue
        for candidate in candidates:
            # runs 已按“最新在前”排序：每个 pair 只保留最新运行。
            chosen.setdefault(candidate["_pair"], candidate)

    previous = _load_state(state_file, feed)
    fresh: list[dict[str, Any]] = []
    for pair, candidate in chosen.items():
        prior = previous.get(pair) or {}
        prior_id = str(prior.get("feed_id") or "")
        if prior_id and prior_id == candidate["id"]:
            skipped += 1
            LOGGER.debug("feed id 已写过，跳过：%s", candidate["id"])
            continue
        prior_order = [str(part) for part in (prior.get("order") or [])][:2]
        if prior_order and candidate["_order"] <= prior_order:
            # 例如 max_runs 缩小后回看到更旧的 run：不把旧读数重新追加。
            skipped += 1
            LOGGER.debug(
                "候选 %s 不新于已同步的 %s，跳过", candidate["id"], prior.get("feed_id")
            )
            continue
        fresh.append(candidate)

    fresh.sort(key=lambda item: (util.to_datetime(item["at"]), item["id"]))
    result["skipped"] = skipped
    if not fresh:
        return result

    _append_feed(feed, fresh)
    result["emitted"] = len(fresh)
    for candidate in fresh:
        previous[candidate["_pair"]] = {
            "feed_id": candidate["id"],
            "run_id": candidate["_run_id"],
            "at": candidate["at"],
            "order": list(candidate["_order"]),
        }
    _write_state(state_file, feed, previous, now_iso)
    errors = _write_audit(
        db, result, [item["_pair"] for item in fresh], feed
    )
    if errors:
        result["errors"] = errors
    LOGGER.info(
        "模型指标同步：runs=%s emitted=%s skipped=%s feed=%s",
        result["runs"],
        result["emitted"],
        result["skipped"],
        feed,
    )
    return result
