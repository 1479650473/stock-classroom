# -*- coding: utf-8 -*-
"""stock-classroom MCP 工具集合：Q2 只读工具 + Q3 公司业务工具 + Q4 人审边界工具。

工具分两类（``TOOLS`` 里用 ``annotations.readOnlyHint`` 标注，``tools/list`` 会返回）：

- **只读**（15 个）：协议 / 快照 / 运行 / 质量 / 资金簿，Q3 的纸面账户、风控报告、
  证据列表、审计列表，以及 Q4 的 live 意向列表/单条/KPI、投委会决策详情、
  影子实盘状态。不写数据库、不下单、不提交运行、不读取凭据；
- **受控写**（6 个）：Q3 的 ``sc_evidence_record`` / ``sc_evidence_retract``，
  Q4 的 ``sc_live_order_intent_submit``（**只创建 pending**）与投委会的
  ``sc_committee_decision_open`` / ``sc_committee_vote`` /
  ``sc_committee_decision_finalize``（chair 规则必须人类签署）。只写公司账本
  ``data/company.db``，每次写都由 ``backend.company`` 在同一事务内落审计。

**L5 硬门槛（不得放宽）**：本服务**没有** live 意向的 approve / reject /
record_execution 工具，也没有任何真实下单、券商调用或行情库写入。
人类审批只能走 Flask API：agent 最多能把意向放进 ``pending`` 人审队列，
或把投委会决策推进到 ``decided``；「批准」这件事在 MCP 侧不存在。

数据访问约定：
- 行情/工作台 SQLite 一律用 ``mode=ro`` URI 打开，并设置 ``PRAGMA query_only=ON``；
- 公司账本通过 ``backend.company.CompanyDB`` 打开（它负责 schema 校验与事务）；
  只读工具不做任何业务写，DB 不存在时返回 ``available:false`` 且**不创建**文件；
- 不创建/迁移/修复行情库；
- 运行时管理 API 只发 GET，并携带 ``x-orchestrator-request: 1``；
- 失败优先返回 ``available: false``（可预期缺数据），而不是抛异常；
  写工具失败返回 ``isError: true`` + ``{"ok": false, "error": {code, message}}``。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:  # 正常从仓库根以 ``-m backend.mcp_server`` 启动
    from backend.workbench import protocol as WB_PROTOCOL
except ImportError:  # pragma: no cover - 兼容以包内相对路径导入
    from ..workbench import protocol as WB_PROTOCOL

try:  # Q3/Q4 公司后端：纸面账户 / 风控 / 证据库 / 审计 / live 人审 / 投委会 / 影子实盘
    from backend.company import (
        ACTOR_KINDS,
        COMMITTEE_RULES,
        COMMITTEE_VOTES,
        DEFAULT_DB_PATH as COMPANY_DEFAULT_DB_PATH,
        EVIDENCE_STATES,
        LIVE_INTENT_STATUSES,
        AuditLog,
        Committee,
        CompanyDB,
        CompanyError,
        EvidenceStore,
        LiveIntentBook,
        PaperAccount,
        RiskEngine,
        ShadowRunner,
    )
except ImportError:  # pragma: no cover - 兼容以包内相对路径导入
    from ..company import (
        ACTOR_KINDS,
        COMMITTEE_RULES,
        COMMITTEE_VOTES,
        DEFAULT_DB_PATH as COMPANY_DEFAULT_DB_PATH,
        EVIDENCE_STATES,
        LIVE_INTENT_STATUSES,
        AuditLog,
        Committee,
        CompanyDB,
        CompanyError,
        EvidenceStore,
        LiveIntentBook,
        PaperAccount,
        RiskEngine,
        ShadowRunner,
    )


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = REPO_ROOT / "data"

SQLITE_TIMEOUT_SECONDS = 3.0
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
EVENT_TAIL_LIMIT = 20

#: 公司账本路径覆盖（测试/多实例）；``backend.company.CompanyDB`` 自身也读这个变量。
COMPANY_DB_ENV = "SC_COMPANY_DB"
#: 写工具未显式传 ``actor`` 时的审计主体：便于把 MCP 调用与脚本/调度区分开。
COMPANY_DEFAULT_ACTOR = "mcp-agent"
#: 单簿快照最多返回的持仓条数（其余用 position_count / positions_truncated 表示）。
COMPANY_POSITION_LIMIT = 200
#: 风控报告附带的已落库风控事件条数。
COMPANY_RISK_EVENT_LIMIT = 20
#: 证据写入允许的 state；``retracted`` 只能由 ``sc_evidence_retract`` 产生。
EVIDENCE_WRITE_STATES = tuple(
    state for state in EVIDENCE_STATES if state != "retracted"
)

#: MCP Tool.annotations：让 agent/网关无需解析 description 就能区分读写边界。
READONLY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "openWorldHint": False,
}
WRITE_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
#: 非幂等写：重复调用会新建对象（live 意向 / 投委会决策）或直接拒绝（重复投票）。
#: ``idempotentHint=False`` 告诉网关/agent 不要自动重试，避免重复人审队列条目。
NON_IDEMPOTENT_WRITE_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

#: 指数裸码污染判定：同一代码在单表内的价格跨度超过该倍数即视为可疑。
INDEX_COLLISION_RATIO = 8.0
INDEX_COLLISION_CODES = ("000001", "399006", "399001", "000300", "000016", "000688")

ORCHESTRATOR_DEFAULT_URL = "http://127.0.0.1:3082"
ORCHESTRATOR_SETTINGS_PATH = "/orchestrator/api/settings"
ORCHESTRATOR_TIMEOUT_SECONDS = 3.0


class ToolError(RuntimeError):
    """工具执行失败（服务端会转成 ``isError: true`` 的文本结果）。

    - 不带 ``code``：沿用 Q2 的纯文本消息（``工具 X 执行失败：<message>``）；
    - 带 ``code``：服务端返回 ``{"ok": false, "error": {"code", "message"}}``
      JSON 文本，agent 可用稳定错误码分支（码值来自 ``backend.company.errors``）。
    """

    code = ""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(str(message))
        if code:
            self.code = str(code)
        self.detail: dict[str, Any] = dict(detail or {})

    def as_payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.detail:
            error["detail"] = self.detail
        return {"ok": False, "error": error}


# ══════════════════════════════════════════════════════════════════
# 通用小工具
# ══════════════════════════════════════════════════════════════════
def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _ts_iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _human_size(n: int | float) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TiB"


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_date(value: Any) -> str | None:
    """把 YYYYMMDD / YYYY-MM-DD[ ...] 统一成 ISO 日期字符串。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    match = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return text


def _data_dir() -> Path:
    raw = os.environ.get("SC_DATA_DIR")
    return Path(raw).expanduser() if raw else DEFAULT_DATA_DIR


def _workbench_db() -> Path:
    raw = os.environ.get("SC_WORKBENCH_DB")
    if raw:
        return Path(raw).expanduser()
    return _data_dir() / "workbench.db"


def _db_is_wal(path: Path) -> bool:
    """读 SQLite 文件头判断是否 WAL 模式（不打开数据库，不产生 sidecar）。"""
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    # 偏移 18/19：write/read format version；2 = WAL，1 = legacy rollback。
    return len(header) >= 20 and header[18] == 2


def _ro_connect(path: Path) -> sqlite3.Connection:
    """只读打开 SQLite；不创建 -wal/-shm/-journal，也不执行写语句。

    SQLite 对 WAL 库的普通 ``mode=ro`` 打开会生成 0 字节 ``-wal`` 和
    ``-shm``（属于对 data/ 的写）。这里分两条路径：

    - WAL 为空（没有未 checkpoint 的数据）：``mode=ro&immutable=1``，
      SQLite 不创建/不读取任何 sidecar；
    - WAL 非空（有活跃写入）：必须读 ``-wal`` 才能拿到最新数据，要求
      ``-shm`` 已由写进程创建，使用 ``mode=ro``；缺 ``-shm`` 时拒绝打开，
      避免自己创建 sidecar。
    """
    db_path = Path(path)
    wal_path = Path(str(db_path) + "-wal")
    shm_path = Path(str(db_path) + "-shm")
    journal_path = Path(str(db_path) + "-journal")
    uri = db_path.resolve().as_uri()

    def _size(candidate: Path) -> int:
        try:
            return candidate.stat().st_size
        except OSError:
            return 0

    if _db_is_wal(db_path):
        if _size(wal_path) > 0:
            if not shm_path.exists():
                raise sqlite3.OperationalError(
                    "检测到非空 WAL 但缺少 -shm；为避免在 data/ 创建 sidecar，拒绝打开"
                )
            uri += "?mode=ro"
        else:
            uri += "?mode=ro&immutable=1"
    else:
        if journal_path.exists():
            if _size(journal_path) > 0:
                raise sqlite3.OperationalError(
                    "检测到非空回滚日志（-journal）；为避免写 data/，拒绝打开"
                )
            uri += "?mode=ro&immutable=1"
        else:
            uri += "?mode=ro"

    con = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT_SECONDS * 1000)}")
    return con


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _table_count(con: sqlite3.Connection, table: str) -> int | None:
    try:
        return int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return None


def _table_names(con: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]


def _file_meta(path: Path) -> dict[str, Any]:
    stat = path.stat()
    age_hours = max(0.0, (time.time() - stat.st_mtime) / 3600.0)
    return {
        "path": str(path),
        "exists": True,
        "size_bytes": int(stat.st_size),
        "size_human": _human_size(stat.st_size),
        "mtime": _ts_iso(stat.st_mtime),
        "age_hours": round(age_hours, 2),
    }


def _int_arg(args: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    raw = args.get(name, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ToolError(f"参数 {name} 必须是整数")
    if not low <= raw <= high:
        raise ToolError(f"参数 {name} 必须在 [{low}, {high}] 内")
    return raw


def _str_arg(args: dict[str, Any], name: str, *, required: bool = False) -> str | None:
    raw = args.get(name)
    if raw is None:
        if required:
            raise ToolError(f"缺少参数 {name}")
        return None
    if not isinstance(raw, str):
        raise ToolError(f"参数 {name} 必须是字符串")
    text = raw.strip()
    if not text:
        if required:
            raise ToolError(f"参数 {name} 不能为空")
        return None
    return text


# ══════════════════════════════════════════════════════════════════
# 1) sc_protocol_info
# ══════════════════════════════════════════════════════════════════
_REJECT_REASON_LABELS = {
    "no_bar": "当日无行情（停牌或数据缺失）",
    "no_prev_close": "无前收，无法计算涨跌停",
    "suspended": "停牌区间命中",
    "limit_up_open": "开盘触及涨停，买不进",
    "limit_down_open": "开盘触及跌停，卖不出",
    "one_word_board": "一字板（买卖都禁止）",
    "insufficient_cash": "现金不足（缩量到 0）",
    "lot_rounding_to_zero": "目标金额不足一手",
    "unsupported_corporate_action": "不支持的公司行为",
    "bad_trade_day": "残日 / 非交易日",
    "not_in_universe": "不在股票池",
    "new_listing_unsupported": "上市首 5 日：v0 不支持",
    "price_out_of_range": "成交价越出 [low, high]（数据错误）",
    "plan_not_executed": "区间结束，计划不顺延",
}


def _wb_const(name: str) -> Any:
    try:
        return getattr(WB_PROTOCOL, name)
    except AttributeError as exc:  # pragma: no cover - 协议模块缺常量时应显式报错
        raise ToolError(f"workbench 协议缺少常量 {name}: {exc}") from None


def sc_protocol_info(_args: dict[str, Any]) -> dict[str, Any]:
    """返回工作台冻结协议版本、成本口径与拒绝原因枚举（数值全部 import）。"""
    reasons = list(_wb_const("REJECT_REASONS"))
    return {
        "protocol_version": _wb_const("PROTOCOL_VERSION"),
        "engine_version": _wb_const("ENGINE_VERSION"),
        "source": "backend/workbench/protocol.py",
        "account": {
            "lot": _wb_const("LOT"),
            "initial_cash": _wb_const("INITIAL_CASH"),
            "tick": _wb_const("TICK"),
            "currency": "CNY",
        },
        "cost_model": {
            "commission_rate": _wb_const("COMM_RATE"),
            "min_commission": _wb_const("MIN_COMM"),
            "stamp_rate_sell": _wb_const("STAMP_RATE"),
            "transfer_rate": _wb_const("TRANSFER_RATE"),
            "slippage_bps_core": _wb_const("SLIPPAGE_BPS_CORE"),
            "slippage_bps_grid": list(_wb_const("SLIPPAGE_BPS_GRID")),
            "rounding": "佣金/过户费/印花税逐笔四舍五入到分；滑点按 notional 计算、逐笔不取整",
            "side_note": "印花税仅卖出收取；佣金有最低收费；滑点买卖各收一次",
        },
        "limit_rules": {
            "one_word_pct": _wb_const("ONE_WORD_PCT"),
            "limit_eps": _wb_const("LIMIT_EPS"),
            "gem_20pct_from": _wb_const("GEM_20PCT_FROM"),
            "st_10pct_from": _wb_const("ST_10PCT_FROM"),
            "bse_30pct_from": _wb_const("BSE_30PCT_FROM"),
            "select_30pct_from": _wb_const("SELECT_30PCT_FROM"),
            "select_30pct_to": _wb_const("SELECT_30PCT_TO"),
            "board_note": (
                "主板、创业板/科创板、北交所、ST 主板各自按板块与日期规则判定；"
                "具体百分比由 protocol.limit_pct() 给出，本服务不复制数值。"
            ),
        },
        "reject_reasons": [
            {
                "code": code,
                "description": _REJECT_REASON_LABELS.get(code, "未提供说明"),
            }
            for code in reasons
        ],
        "reject_reason_count": len(reasons),
        "readonly": True,
    }


# ══════════════════════════════════════════════════════════════════
# 2) sc_snapshot_describe
# ══════════════════════════════════════════════════════════════════
DATASETS: dict[str, dict[str, Any]] = {
    "kline": {
        "file": "kline.db",
        "tables": (
            ("kline_unadj", "date"),
            ("trade_day", "date"),
            ("stock_list", None),
        ),
    },
    "fundamental": {
        "file": "fundamental.db",
        "tables": (("fundamental", "date"),),
    },
    "notices": {
        "file": "notices.db",
        "tables": (
            ("notices", "date"),
            ("fetch_log", "date"),
        ),
    },
}
DATASET_ORDER = ("kline", "fundamental", "notices")


def _dataset_table_stats(
    con: sqlite3.Connection, table: str, date_column: str | None
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": table,
        "rows": None,
        "date_min": None,
        "date_max": None,
    }
    try:
        item["rows"] = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error as exc:
        item["error"] = f"{type(exc).__name__}: {exc}"
        return item

    if date_column:
        # MIN/MAX 分开查：SQLite 对单侧聚合可走索引端点，
        # 合并成 ``SELECT MIN(x), MAX(x)`` 反而常退化为全索引扫描。
        try:
            low = con.execute(
                f'SELECT MIN("{date_column}") FROM "{table}"'
            ).fetchone()[0]
            high = con.execute(
                f'SELECT MAX("{date_column}") FROM "{table}"'
            ).fetchone()[0]
            item["date_min"] = _normalize_date(low)
            item["date_max"] = _normalize_date(high)
        except sqlite3.Error as exc:
            item["date_error"] = f"{type(exc).__name__}: {exc}"
    return item


def sc_snapshot_describe(args: dict[str, Any]) -> dict[str, Any]:
    """描述 data/ 下主要 DB 文件：mtime、大小、主要表行数与日期范围。"""
    requested = _str_arg(args, "dataset")
    if requested is not None:
        key = requested.lower()
        if key not in DATASETS:
            return {
                "available": False,
                "dataset": requested,
                "error": f"未知 dataset：{requested}",
                "known_datasets": list(DATASET_ORDER),
                "data_dir": str(_data_dir()),
            }
        selected = (key,)
    else:
        selected = DATASET_ORDER

    report: dict[str, Any] = {
        "available": False,
        "dataset": requested.lower() if requested else None,
        "data_dir": str(_data_dir()),
        "generated_at": _now_iso(),
        "datasets": [],
    }

    for key in selected:
        spec = DATASETS[key]
        path = _data_dir() / str(spec["file"])
        entry: dict[str, Any] = {
            "dataset": key,
            "file": str(spec["file"]),
            "path": str(path),
            "available": False,
            "tables": [],
            "errors": [],
        }
        if not path.is_file():
            entry["error"] = "数据库文件不存在"
            entry["errors"].append(entry["error"])
            report["datasets"].append(entry)
            continue

        try:
            entry.update(_file_meta(path))
        except OSError as exc:
            entry["error"] = f"无法读取文件元数据：{type(exc).__name__}: {exc}"
            entry["errors"].append(entry["error"])
            report["datasets"].append(entry)
            continue

        try:
            con = _ro_connect(path)
        except (sqlite3.Error, OSError, ValueError) as exc:
            entry["error"] = f"只读打开失败：{type(exc).__name__}: {exc}"
            entry["errors"].append(entry["error"])
            report["datasets"].append(entry)
            continue

        try:
            for table, date_column in spec["tables"]:
                stats = _dataset_table_stats(con, table, date_column)
                entry["tables"].append(stats)
                if "error" in stats:
                    entry["errors"].append(f"{table}: {stats['error']}")
        finally:
            con.close()

        entry["available"] = any(t.get("rows") is not None for t in entry["tables"])
        report["datasets"].append(entry)

    report["available"] = any(d.get("available") for d in report["datasets"])
    if not report["available"] and not report.get("error"):
        report["error"] = "所选数据快照不可用"
    return report


# ══════════════════════════════════════════════════════════════════
# 3) sc_wb_list_runs
# ══════════════════════════════════════════════════════════════════
_RUN_LIST_COLUMNS = (
    "run_id",
    "kind",
    "status",
    "protocol_id",
    "strategy_version",
    "snapshot_id",
    "pool_id",
    "n_codes",
    "initial_cash",
    "slippage_bps",
    "created_at",
    "finished_at",
    "error",
    "submitted_by",
)


def sc_wb_list_runs(args: dict[str, Any]) -> dict[str, Any]:
    """读取工作台运行记录（只读 workbench.db，按 created_at 倒序）。"""
    limit = _int_arg(args, "limit", 10, 1, 200)
    db_path = _workbench_db()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "limit": limit,
    }
    if not db_path.is_file():
        out["error"] = "workbench.db 不存在"
        return out

    try:
        con = _ro_connect(db_path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        out["error"] = f"只读打开失败：{type(exc).__name__}: {exc}"
        return out

    try:
        if not _table_exists(con, "run"):
            out["error"] = "workbench.db 缺少 run 表"
            return out
        total = int(con.execute("SELECT COUNT(*) FROM run").fetchone()[0])
        rows = con.execute(
            "SELECT " + ",".join(_RUN_LIST_COLUMNS) + " FROM run "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.Error as exc:
        out["error"] = f"读取 run 表失败：{type(exc).__name__}: {exc}"
        return out
    finally:
        con.close()

    runs = [dict(row) for row in rows]
    out.update(
        {
            "available": True,
            "total_runs": total,
            "count": len(runs),
            "runs": runs,
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 4) sc_wb_get_run
# ══════════════════════════════════════════════════════════════════
def _read_manifest(run_dir: Any) -> tuple[dict[str, Any] | None, str, str | None, str | None]:
    """读取 run_dir/manifest.json；返回 (manifest, source, path, error)。"""
    if not run_dir:
        return None, "missing", None, None
    path = Path(str(run_dir)) / "manifest.json"
    try:
        if not path.is_file():
            return None, "missing", str(path), None
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return None, "too_large", str(path), f"manifest.json 超过 {MAX_MANIFEST_BYTES} 字节，未读取"
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "error", str(path), f"{type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, "error", str(path), "manifest.json 顶层不是对象"
    return data, "file", str(path), None


def _path_exists(value: Any) -> bool:
    if not value:
        return False
    try:
        return Path(str(value)).is_file()
    except OSError:
        return False


def sc_wb_get_run(args: dict[str, Any]) -> dict[str, Any]:
    """按 run_id 返回 manifest / metrics / 产物清单 / 输入 / 裁决 / 最近事件。"""
    run_id = _str_arg(args, "run_id", required=True)
    assert run_id is not None
    db_path = _workbench_db()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "run_id": run_id,
    }
    if not db_path.is_file():
        out["error"] = "workbench.db 不存在"
        return out

    try:
        con = _ro_connect(db_path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        out["error"] = f"只读打开失败：{type(exc).__name__}: {exc}"
        return out

    try:
        if not _table_exists(con, "run"):
            out["error"] = "workbench.db 缺少 run 表"
            return out
        row = con.execute("SELECT * FROM run WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise ToolError(f"未找到 run_id：{run_id}")
        run = dict(row)
        params: dict[str, Any] = {}
        raw_params = run.pop("params_json", None)
        if raw_params:
            try:
                parsed = json.loads(raw_params)
                if isinstance(parsed, dict):
                    params = parsed
            except (TypeError, json.JSONDecodeError):
                params = {}
        run["params"] = params

        artifacts = [
            dict(r)
            for r in con.execute(
                "SELECT name,path,sha256,bytes FROM run_artifact "
                "WHERE run_id=? ORDER BY name",
                (run_id,),
            )
        ]
        for artifact in artifacts:
            artifact["exists"] = _path_exists(artifact.get("path"))

        inputs = [
            dict(r)
            for r in con.execute(
                "SELECT name,path,sha256,bytes FROM run_input "
                "WHERE run_id=? ORDER BY name",
                (run_id,),
            )
        ]
        for item in inputs:
            item["exists"] = _path_exists(item.get("path"))

        metrics = [
            dict(r)
            for r in con.execute(
                "SELECT name,segment,value,definition_version FROM run_metric "
                "WHERE run_id=? ORDER BY name,segment",
                (run_id,),
            )
        ]
        verdict_row = con.execute(
            "SELECT verdict,by,at,basis FROM run_verdict WHERE run_id=?", (run_id,)
        ).fetchone()
        verdict = dict(verdict_row) if verdict_row else None

        event_total = int(
            con.execute(
                "SELECT COUNT(*) FROM run_event WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        )
        event_rows = con.execute(
            "SELECT seq,ts,level,message FROM run_event WHERE run_id=? "
            "ORDER BY seq DESC LIMIT ?",
            (run_id, EVENT_TAIL_LIMIT),
        ).fetchall()
        events = [dict(r) for r in reversed(event_rows)]
    except sqlite3.Error as exc:
        out["error"] = f"读取 run 失败：{type(exc).__name__}: {exc}"
        return out
    finally:
        con.close()

    manifest, manifest_source, manifest_path, manifest_error = _read_manifest(
        run.get("run_dir")
    )
    out.update(
        {
            "available": True,
            "run": run,
            "manifest": manifest,
            "manifest_source": manifest_source,
            "manifest_path": manifest_path,
            "manifest_error": manifest_error,
            "metrics": metrics,
            "artifacts": artifacts,
            "inputs": inputs,
            "verdict": verdict,
            "event_total": event_total,
            "events": events,
            "events_note": f"仅返回最近 {EVENT_TAIL_LIMIT} 条事件，完整事件请查 run_event 表",
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 5) sc_data_quality_report
# ══════════════════════════════════════════════════════════════════
KNOWN_ISSUES: tuple[dict[str, Any], ...] = (
    {
        "id": "index_collision",
        "severity": "high",
        "title": "裸代码指数行混入个股 K 线（000001 等）",
        "detail": (
            "kline 库曾把上证指数等指数序列以 6 位裸码写入个股表：000001（上证指数 vs 平安银行）、"
            "399006、399001、000300、000016、000688。历史修复 4,197 行，但抓取管线仍可能复发。"
        ),
        "impact": (
            "价格跳变（如 000001 open 从约 10.30 跳到 3963）、收益率/因子/回测被污染；"
            "单代码价格 max/min 可能超过 8 倍。"
        ),
        "recommendation": (
            "取数后按代码做价格跳变筛查（max/min > 8 倍剔除并审计）；抓取侧加市场前缀校验；"
            "不要假设换库后已修复。"
        ),
        "source": "AGENTS.md 已知风险；backend/strategy/fix_index_collision.py；docs/DB_UNIFY.md",
    },
    {
        "id": "adjustment_basis",
        "severity": "high",
        "title": "复权口径混用（前复权 / 不复权 / 估值表）",
        "detail": (
            "kline_YYYY 为前复权序列，kline_unadj 为不复权序列，复权事件在 adj_event_best；"
            "fundamental 的 pe/pb 与价格口径不能直接混算。"
        ),
        "impact": "跨表 JOIN、收益率、回测成交价出现口径错配；会把复权缺口误判为收益或异常。",
        "recommendation": (
            "一次研究只选一种价格口径；回测用前复权价，并用不复权价/复权事件复核成交与除权日；"
            "不要用复权价反推真实成交价。"
        ),
        "source": "docs/DB_UNIFY.md；backend/workbench/protocol.py；shared 数据口径",
    },
    {
        "id": "suspension_limit",
        "severity": "medium",
        "title": "停牌与涨跌停未在历史回测中过滤",
        "detail": (
            "历史回测默认未剔除停牌、涨跌停开盘/一字板，买卖可能按不可成交价格撮合。"
            "库内有 suspend_history、limit_event、st_history 可用于过滤。"
        ),
        "impact": "收益轻微高估；流动性差的标的更明显。",
        "recommendation": (
            "回测/评估前用 suspend_history / limit_event / st_history 过滤；"
            "报告注明是否过滤及影响方向。"
        ),
        "source": "AGENTS.md 已知风险；backend/workbench/protocol.py REJECT_REASONS",
    },
    {
        "id": "listed_date_missing",
        "severity": "medium",
        "title": "stock_list.listed_date 缺失",
        "detail": (
            "股票基础表部分记录 listed_date 为空，无法可靠判断上市首日/次新股窗口，"
            "影响 new_listing_unsupported 与上市初期过滤。"
        ),
        "impact": "次新股过滤、上市首 N 日规则可能失效或误杀。",
        "recommendation": (
            "使用前检查 listed_date 覆盖率；缺失标的按保守规则排除，"
            "或回退到首条 K 线日期并记录审计。"
        ),
        "source": "data/kline.db stock_list；backend/workbench/protocol.py",
    },
)


def _latest_kline_shard(con: sqlite3.Connection) -> tuple[str | None, int]:
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'"
    ).fetchall()
    names = sorted(
        (str(row[0]) for row in rows if re.fullmatch(r"kline_\d{4}", str(row[0]))),
        reverse=True,
    )
    for name in names:
        count = _table_count(con, name)
        if count:
            return name, count
    return (names[0] if names else None), 0


def _check_index_collision(con: sqlite3.Connection) -> dict[str, Any]:
    shard, total = _latest_kline_shard(con)
    if shard is None:
        return {"status": "unknown", "detail": "未找到 kline_YYYY 分片表"}
    if total <= 0:
        return {"status": "unknown", "detail": f"最新分片 {shard} 为空"}

    evidence: list[dict[str, Any]] = []
    for code in INDEX_COLLISION_CODES:
        try:
            row = con.execute(
                f'SELECT COUNT(*), MIN(close), MAX(close) FROM "{shard}" WHERE code=?',
                (code,),
            ).fetchone()
        except sqlite3.Error as exc:
            return {"status": "unknown", "detail": f"查询 {shard} 失败：{exc}"}
        count = int(row[0] or 0)
        if not count:
            continue
        low = _as_float(row[1])
        high = _as_float(row[2])
        ratio = (high / low) if low and high and low > 0 else None
        evidence.append(
            {
                "code": code,
                "table": shard,
                "rows": count,
                "close_min": low,
                "close_max": high,
                "ratio": round(ratio, 2) if ratio is not None else None,
            }
        )

    flagged = [
        item
        for item in evidence
        if item["ratio"] is not None and item["ratio"] > INDEX_COLLISION_RATIO
    ]
    if flagged:
        return {
            "status": "warn",
            "table": shard,
            "detail": (
                f"在 {shard} 检出 {len(flagged)} 个裸码价格跨度 > "
                f"{INDEX_COLLISION_RATIO:g}×"
            ),
            "evidence": evidence,
        }
    return {
        "status": "ok",
        "table": shard,
        "detail": (
            f"在 {shard} 未检出价格跨度 > {INDEX_COLLISION_RATIO:g}× 的裸码；"
            "仍建议每次取数后做同样筛查"
        ),
        "evidence": evidence,
    }


def _check_listed_date(con: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(con, "stock_list"):
        return {"status": "unknown", "detail": "stock_list 表不存在"}
    try:
        row = con.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN listed_date IS NULL OR TRIM(CAST(listed_date AS TEXT))='' "
            "THEN 1 ELSE 0 END) FROM stock_list"
        ).fetchone()
    except sqlite3.Error as exc:
        return {"status": "unknown", "detail": f"查询失败：{exc}"}
    total = int(row[0] or 0)
    missing = int(row[1] or 0)
    ratio = (missing / total) if total else 0.0
    return {
        "status": "warn" if missing else "ok",
        "detail": f"listed_date 缺失 {missing}/{total}（{ratio:.1%}）",
        "missing": missing,
        "total": total,
    }


def _check_suspension_limit(con: sqlite3.Connection) -> dict[str, Any]:
    counts = {
        table: _table_count(con, table)
        for table in ("suspend_history", "limit_event", "st_history")
    }
    missing = [name for name, value in counts.items() if value is None]
    evidence = [f"{name}={value}" for name, value in counts.items()]
    if missing:
        return {
            "status": "unknown",
            "detail": f"缺少表：{', '.join(missing)}",
            "evidence": evidence,
        }
    return {
        "status": "ok",
        "detail": "过滤所需表均存在；回测是否实际使用需看具体脚本",
        "evidence": evidence,
    }


def _check_adjustment_basis(con: sqlite3.Connection) -> dict[str, Any]:
    names = set(_table_names(con))
    shards = sorted(name for name in names if re.fullmatch(r"kline_\d{4}", name))
    adj_count = _table_count(con, "adj_event_best")
    has_unadj = "kline_unadj" in names
    if has_unadj and adj_count is not None:
        return {
            "status": "ok",
            "detail": (
                f"kline_unadj 存在；adj_event_best={adj_count} 行；"
                f"kline_YYYY 分片={len(shards)} 个"
            ),
            "evidence": {
                "kline_unadj": True,
                "adj_event_best_rows": adj_count,
                "shards": len(shards),
            },
        }
    return {
        "status": "unknown",
        "detail": "kline_unadj 或 adj_event_best 不可用，无法核对复权口径",
    }


def _safe_quality_check(fn: Callable[[sqlite3.Connection], dict[str, Any]],
                        con: sqlite3.Connection) -> dict[str, Any]:
    try:
        return fn(con)
    except sqlite3.Error as exc:
        return {"status": "unknown", "detail": f"检查失败：{type(exc).__name__}: {exc}"}
    except Exception as exc:  # 防御：单个检查的 bug 不应让整个报告失败
        return {"status": "unknown", "detail": f"检查失败：{type(exc).__name__}: {exc}"}


def _quality_checks() -> dict[str, dict[str, Any]]:
    blank = {
        issue["id"]: {
            "status": "unknown",
            "detail": "kline.db 不可用，未能执行检查",
        }
        for issue in KNOWN_ISSUES
    }
    db_path = _data_dir() / "kline.db"
    if not db_path.is_file():
        for item in blank.values():
            item["detail"] = "kline.db 不存在，未能执行检查"
        return blank

    try:
        con = _ro_connect(db_path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        for item in blank.values():
            item["detail"] = f"kline.db 只读打开失败：{type(exc).__name__}: {exc}"
        return blank

    try:
        return {
            "index_collision": _safe_quality_check(_check_index_collision, con),
            "adjustment_basis": _safe_quality_check(_check_adjustment_basis, con),
            "suspension_limit": _safe_quality_check(_check_suspension_limit, con),
            "listed_date_missing": _safe_quality_check(_check_listed_date, con),
        }
    finally:
        con.close()


def sc_data_quality_report(_args: dict[str, Any]) -> dict[str, Any]:
    """返回已知数据质量提示，并尽量附带只读 DB 检查证据。"""
    checks = _quality_checks()
    issues: list[dict[str, Any]] = []
    status_counts = {"warn": 0, "ok": 0, "unknown": 0}
    for known in KNOWN_ISSUES:
        item = {key: value for key, value in known.items()}
        check = checks.get(
            known["id"], {"status": "unknown", "detail": "未执行检查"}
        )
        item["check"] = check
        status_counts[check.get("status", "unknown")] = (
            status_counts.get(check.get("status", "unknown"), 0) + 1
        )
        issues.append(item)

    kline_db = _data_dir() / "kline.db"
    return {
        "generated_at": _now_iso(),
        "data_dir": str(_data_dir()),
        "database": {
            "kline_db": str(kline_db),
            "available": kline_db.is_file(),
        },
        "summary": {
            "issues": len(issues),
            "checks_warn": status_counts.get("warn", 0),
            "checks_ok": status_counts.get("ok", 0),
            "checks_unknown": status_counts.get("unknown", 0),
        },
        "issues": issues,
        "readonly": True,
    }


# ══════════════════════════════════════════════════════════════════
# 6) sc_book_state
# ══════════════════════════════════════════════════════════════════
def _settings_endpoint() -> str:
    raw = (os.environ.get("SC_ORCHESTRATOR_URL") or ORCHESTRATOR_DEFAULT_URL).strip()
    base = raw.rstrip("/")
    if base.endswith(ORCHESTRATOR_SETTINGS_PATH):
        return base
    return base + ORCHESTRATOR_SETTINGS_PATH


def _orchestrator_timeout() -> float:
    raw = os.environ.get("SC_ORCHESTRATOR_TIMEOUT")
    if not raw:
        return ORCHESTRATOR_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return ORCHESTRATOR_TIMEOUT_SECONDS
    return min(30.0, max(0.5, value))


def _fetch_settings() -> tuple[dict[str, Any] | None, str, float, str | None]:
    endpoint = _settings_endpoint()
    timeout = _orchestrator_timeout()
    request = urllib.request.Request(
        endpoint,
        method="GET",
        headers={
            "x-orchestrator-request": "1",
            "Accept": "application/json",
            "User-Agent": "stock-classroom-mcp/0.1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2_000_000)
            status = int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        return None, endpoint, timeout, f"HTTP {exc.code} {exc.reason}"
    except Exception as exc:  # URLError / timeout / refused / DNS ...
        reason = getattr(exc, "reason", exc)
        return None, endpoint, timeout, f"{type(exc).__name__}: {reason}"

    if status != 200:
        return None, endpoint, timeout, f"HTTP {status}"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, endpoint, timeout, f"响应不是合法 JSON：{type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, endpoint, timeout, "响应顶层不是 JSON 对象"
    return data, endpoint, timeout, None


def _company_block(data: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    blocks = data.get("blocks")
    block = blocks.get("company") if isinstance(blocks, dict) else None
    company = block.get("value") if isinstance(block, dict) else None
    revision = block.get("revision") if isinstance(block, dict) else None
    if not isinstance(company, dict):
        fallback = data.get("company")
        company = fallback if isinstance(fallback, dict) else {}
    return company, revision


def _book_summary(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"raw": raw}
    strategies = raw.get("strategies")
    limits = raw.get("limits")
    if not isinstance(strategies, list):
        strategies = []
    if not isinstance(limits, dict):
        limits = {}
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "state": raw.get("state"),
        "capital": raw.get("capital"),
        "strategies": strategies,
        "strategy_count": len(strategies),
        "limits": limits,
    }


def _book_state_from_company_db(book: str | None) -> dict[str, Any] | None:
    """运行时不可达时的本地兜底：直接读 company.db 的 book 注册表。

    返回 None 表示本地账本不存在/不可读，调用方保留运行时错误。
    """
    db_path = _company_db_path()
    if not db_path.is_file():
        return None
    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        rows = db.list_books()
        books = [
            {
                "id": row["book"],
                "name": row["name"],
                "state": row["state"],
                "capital": float(row["capital"]),
                "strategies": list(row["strategy_ids"]),
                "strategy_count": len(row["strategy_ids"]),
                "limits": {
                    str(key): float(value) for key, value in (row["limits"] or {}).items()
                },
            }
            for row in rows
        ]
        out: dict[str, Any] = {
            "available": True,
            "source": "company_db",
            "db_path": str(db_path),
            "runtime_available": False,
            "all_book_ids": [item["id"] for item in books],
        }
        if book is not None:
            filtered = [item for item in books if item.get("id") == book]
            if not filtered:
                out.update(
                    {
                        "book": book,
                        "matched": False,
                        "count": 0,
                        "books": [],
                        "message": f"company.db 中未找到 book={book}",
                    }
                )
                return out
            books = filtered
            out.update({"book": book, "matched": True})
        out.update({"count": len(books), "books": books})
        return out
    except (CompanyError, sqlite3.Error, OSError):
        return None
    finally:
        if db is not None:
            db.close()


def sc_book_state(args: dict[str, Any]) -> dict[str, Any]:
    """读取公司 book 注册表；优先运行时 API，不可达时回退 company.db（本地只读）。"""
    book = _str_arg(args, "book")
    data, endpoint, timeout, error = _fetch_settings()
    base: dict[str, Any] = {
        "available": False,
        "endpoint": endpoint,
        "timeout_seconds": timeout,
        "requested_book": book,
    }
    if error is not None:
        local = _book_state_from_company_db(book)
        if local is not None:
            local["endpoint"] = endpoint
            local["timeout_seconds"] = timeout
            local["requested_book"] = book
            local["runtime_error"] = error
            return local
        base["error"] = error
        return base
    assert data is not None

    company, revision = _company_block(data)
    raw_books = company.get("books")
    if not isinstance(raw_books, list):
        base["error"] = "设置响应中缺少 company.books 数组"
        base["company_revision"] = revision
        return base

    books = [_book_summary(item) for item in raw_books]
    all_book_ids = [item.get("id") for item in books if item.get("id") is not None]
    base.update(
        {
            "available": True,
            "policy_version": data.get("policyVersion"),
            "company_revision": revision,
            "all_book_ids": all_book_ids,
        }
    )

    if book is not None:
        filtered = [item for item in books if item.get("id") == book]
        if not filtered:
            base.update(
                {
                    "book": book,
                    "matched": False,
                    "count": 0,
                    "books": [],
                    "message": f"company.books 中未找到 book={book}",
                }
            )
            return base
        books = filtered

    base.update(
        {
            "book": book,
            "matched": True,
            "count": len(books),
            "books": books,
        }
    )
    return base


# ══════════════════════════════════════════════════════════════════
# 7) sc_paper_account_state（Q3 纸面账户，只读）
# ══════════════════════════════════════════════════════════════════
def _company_db_path() -> Path:
    """公司账本路径：``SC_COMPANY_DB`` 覆盖，否则 backend.company 的默认 data/company.db。"""
    raw = os.environ.get(COMPANY_DB_ENV)
    if raw:
        return Path(raw).expanduser()
    return Path(COMPANY_DEFAULT_DB_PATH)


def _company_tool_error(exc: CompanyError) -> ToolError:
    """company 层业务异常 → 带稳定错误码的 ToolError（服务端转 isError:true）。"""
    return ToolError(exc.message, code=exc.code, detail=exc.detail)


def _company_read_error(exc: BaseException) -> tuple[str, str]:
    """只读工具把异常降级成 ``(error, error_code)``，不冒泡成 isError。"""
    if isinstance(exc, CompanyError):
        return exc.message, exc.code
    return f"读取 company.db 失败：{type(exc).__name__}: {exc}", "company_db_error"


@contextmanager
def _company_write_db(db_path: Path) -> Iterator[CompanyDB]:
    """写工具专用的公司账本上下文（Q3/Q4 共用）。

    - 打开 ``CompanyDB``（写工具允许初始化/迁移 schema）；
    - ``CompanyError`` → 带 stable code 的 :class:`ToolError`（服务端转 isError + JSON）；
    - ``sqlite3.Error`` → ``company_db_error``；
    - 无论成败都关闭连接；异常在关闭后继续上抛。
    """
    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        yield db
    except CompanyError as exc:
        raise _company_tool_error(exc) from None
    except sqlite3.Error as exc:
        raise ToolError(
            f"写入 company.db 失败：{type(exc).__name__}: {exc}",
            code="company_db_error",
            detail={"db_path": str(db_path)},
        ) from None
    finally:
        if db is not None:
            db.close()


def _book_snapshot_payload(paper: PaperAccount, book: str) -> dict[str, Any]:
    """单簿账户快照：cash / nav / positions / updated_at + 账户元数据。"""
    account = paper.require_account(book)
    state = paper.snapshot(book)
    positions = [position.to_dict() for position in state.positions]
    return {
        "book": state.book,
        "cash": float(state.cash),
        "cash_fen": int(state.cash * 100),
        "nav": float(state.nav),
        "nav_fen": int(state.nav * 100),
        "market_value": float(state.market_value),
        "high_water_mark": float(state.high_water_mark),
        "initial_capital": float(account.initial_capital),
        "realized_pnl": float(account.realized_pnl),
        "opened_at": account.opened_at,
        "last_eod_date": account.last_eod_date,
        "updated_at": state.updated_at,
        "position_count": len(positions),
        "positions_truncated": len(positions) > COMPANY_POSITION_LIMIT,
        "positions": positions[:COMPANY_POSITION_LIMIT],
    }


def sc_paper_account_state(args: dict[str, Any]) -> dict[str, Any]:
    """只读：返回纸面账户快照；无该 book 的账户时 available:false（不建库）。"""
    book = _str_arg(args, "book")
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "book": book,
        "db_path": str(db_path),
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        # 只读工具不写 inbox：emit_events=False。
        paper = PaperAccount(db, emit_events=False)
        if book is not None:
            out.update({"available": True, "account": _book_snapshot_payload(paper, book)})
            return out

        accounts: list[dict[str, Any]] = []
        for row in db.query("SELECT book FROM account ORDER BY book"):
            summary = _book_snapshot_payload(paper, row["book"])
            summary.pop("positions", None)
            accounts.append(summary)
        out.update(
            {
                "available": True,
                "account": None,
                "count": len(accounts),
                "accounts": accounts,
            }
        )
        return out
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()


# ══════════════════════════════════════════════════════════════════
# 8) sc_risk_report（Q3 风控读数，只读评估）
# ══════════════════════════════════════════════════════════════════
def sc_risk_report(args: dict[str, Any]) -> dict[str, Any]:
    """只读：返回某 book 的当前风控读数/限额/等级与未落库事件；缺 book 时列全部限额。"""
    book = _str_arg(args, "book")
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "book": book,
        "db_path": str(db_path),
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        paper = PaperAccount(db, emit_events=False)
        engine = RiskEngine(db, paper=paper)
        if book is not None:
            report = engine.report(book)
            # persist=False：本工具是只读视图，不写 risk_event / 不发 inbox 事件。
            events = [
                event.to_dict()
                for event in engine.evaluate(book, persist=False)
            ]
            report.update(
                {
                    "db_path": str(db_path),
                    "events": events,
                    "event_count": len(events),
                    "active_kinds": [
                        kind for kind, level in report["levels"].items() if level != "ok"
                    ],
                    "persisted": False,
                    "persistence_note": (
                        "只读评估：不写 risk_event、不发 inbox 事件；"
                        "需要落库或触发风控工单请由风控任务调用 RiskEngine.evaluate_and_emit"
                    ),
                    "recent_events": [
                        event.to_dict()
                        for event in engine.recent_events(book, limit=COMPANY_RISK_EVENT_LIMIT)
                    ],
                }
            )
            out.update(report)
            out["available"] = True
            return out

        books: list[dict[str, Any]] = []
        for info in db.list_books():
            limits = engine.limits_of(info["book"])
            books.append(
                {
                    "book": info["book"],
                    "name": info["name"],
                    "state": info["state"],
                    "limits": {
                        key: float(value) for key, value in limits.items()
                    },
                    "has_account": paper.get_account(info["book"]) is not None,
                }
            )
        out.update(
            {
                "available": True,
                "count": len(books),
                "books": books,
                "recent_events": [
                    event.to_dict()
                    for event in engine.recent_events(None, limit=COMPANY_RISK_EVENT_LIMIT)
                ],
            }
        )
        return out
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()


# ══════════════════════════════════════════════════════════════════
# 9) sc_evidence_record / 10) sc_evidence_retract（Q3 受控写）
# ══════════════════════════════════════════════════════════════════
#: 证据写入字段（与 EvidenceStore.record 的入参一致；actor 单独处理）。
EVIDENCE_FIELDS = (
    "hypothesis",
    "strategy",
    "run_id",
    "state",
    "summary",
    "protocol_version",
    "metric_definition_version",
    "manifest_hash",
    "limitations",
)


def _structured_str(args: dict[str, Any], name: str) -> str:
    """必填字符串；失败时抛带 invalid_argument 码的 ToolError（写工具 JSON 错误体）。"""
    try:
        value = _str_arg(args, name, required=True)
    except ToolError as exc:
        raise ToolError(str(exc), code="invalid_argument") from None
    assert value is not None
    return value


def _evidence_write_actor(args: dict[str, Any]) -> str:
    """写工具的操作者（缺省 mcp-agent）；非字符串时给稳定错误码。"""
    try:
        return _str_arg(args, "actor") or COMPANY_DEFAULT_ACTOR
    except ToolError as exc:
        raise ToolError(str(exc), code="invalid_argument") from None


def sc_evidence_record(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：登记一条证据（缺字段由证据库拒绝；同假设重复写由 store 决定幂等/冲突）。"""
    raw_state = args.get("state")
    if raw_state is not None and str(raw_state).strip() not in EVIDENCE_WRITE_STATES:
        raise ToolError(
            "state 只允许 {}；撤回（retracted）必须调用 sc_evidence_retract".format(
                " / ".join(EVIDENCE_WRITE_STATES)
            ),
            code="invalid_argument",
            detail={"field": "state", "allowed": list(EVIDENCE_WRITE_STATES)},
        )

    actor = _evidence_write_actor(args)
    db_path = _company_db_path()
    entry: dict[str, Any] = {field: args.get(field) for field in EVIDENCE_FIELDS}
    entry["actor"] = actor

    before = None
    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)  # 写工具允许初始化 schema（读工具不会走到这里）
        store = EvidenceStore(db)
        hypothesis = entry.get("hypothesis")
        if hypothesis is not None and str(hypothesis).strip():
            # 仅用于返回 created/idempotent；内容相同/冲突的判定由 store 决定。
            before = store.get(hypothesis)
        result = store.record(entry)
    except CompanyError as exc:
        raise _company_tool_error(exc) from None
    except sqlite3.Error as exc:
        raise ToolError(
            f"写入 company.db 失败：{type(exc).__name__}: {exc}",
            code="company_db_error",
            detail={"db_path": str(db_path)},
        ) from None
    finally:
        if db is not None:
            db.close()

    created = before is None or before.evidence_id != result.evidence_id
    return {
        "ok": True,
        "tool": "sc_evidence_record",
        "db_path": str(db_path),
        "created": created,
        "idempotent": not created,
        "entry": result.to_dict(),
        "audit": {
            "action": "evidence_recorded",
            "note": "审计由 EvidenceStore.record 在同一事务内写入，payload 只存 sha256/字节数",
        },
    }


def sc_evidence_retract(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：撤回某 hypothesis 的最新证据（保留原记录、重复撤回幂等）。"""
    hypothesis = _structured_str(args, "hypothesis")
    reason = _structured_str(args, "reason")
    actor = _evidence_write_actor(args)
    db_path = _company_db_path()

    before = None
    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        store = EvidenceStore(db)
        before = store.get(hypothesis)
        result = store.retract(hypothesis, reason, actor)
    except CompanyError as exc:
        raise _company_tool_error(exc) from None
    except sqlite3.Error as exc:
        raise ToolError(
            f"写入 company.db 失败：{type(exc).__name__}: {exc}",
            code="company_db_error",
            detail={"db_path": str(db_path)},
        ) from None
    finally:
        if db is not None:
            db.close()

    already = before is not None and before.state == "retracted"
    return {
        "ok": True,
        "tool": "sc_evidence_retract",
        "db_path": str(db_path),
        "hypothesis": result.hypothesis,
        "already_retracted": already,
        "idempotent": already,
        "entry": result.to_dict(),
        "audit": {
            "action": "evidence_retracted",
            "note": "撤回不删除原记录，只改 state 并记录时间/人/原因（原因只存 sha256）",
        },
    }


# ══════════════════════════════════════════════════════════════════
# 11) sc_evidence_list（只读）
# ══════════════════════════════════════════════════════════════════
def sc_evidence_list(args: dict[str, Any]) -> dict[str, Any]:
    """只读：按 state 过滤证据条目（默认全部状态、20 条）；DB 缺失时 available:false。"""
    state = _str_arg(args, "state")
    limit = _int_arg(args, "limit", 20, 1, 200)
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "state": state,
        "limit": limit,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        store = EvidenceStore(db)
        entries = [
            entry.to_dict() for entry in store.list(state=state, limit=limit)
        ]
        total = store.count()
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    out.update(
        {
            "available": True,
            "count": len(entries),
            "total": total,
            "entries": entries,
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 12) sc_audit_list（只读）
# ══════════════════════════════════════════════════════════════════
def sc_audit_list(args: dict[str, Any]) -> dict[str, Any]:
    """只读：返回审计条目（payload 只存 sha256/字节数）并校验哈希链。"""
    limit = _int_arg(args, "limit", 50, 1, 500)
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "limit": limit,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        audit = AuditLog(db)
        entries = [entry.to_dict() for entry in audit.list(limit)]
        total = audit.count()
        chain_ok, chain_error = audit.verify_chain()
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    out.update(
        {
            "available": True,
            "count": len(entries),
            "total": total,
            "chain": {"ok": bool(chain_ok), "error": chain_error},
            "payload_note": (
                "审计只保存 payload 的 sha256 与字节数，不保存原文；"
                "summary/reason 等长文本不会出现在审计条目里"
            ),
            "entries": entries,
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# Q4 公共常量与参数解析（live 意向 / 投委会 / 影子实盘）
# ══════════════════════════════════════════════════════════════════
#: live 意向允许的方向（与 company 层同一枚举）。
LIVE_SIDES = ("buy", "sell")
#: 单条意向最多引用的证据条数（company 层同值，这里提前给出可读错误）。
LIVE_MAX_EVIDENCE_REFS = 20
#: qty 的合理上限：挡住误传的极端值；100 股整数倍由 company 层强制。
LIVE_MAX_QTY = 1_000_000_000

#: live 意向所有状态都不改变“没有 approve 工具”这一事实，写进返回体便于网关断言。
LIVE_MCP_BOUNDARY: dict[str, Any] = {
    "approval_channel": "Flask API（人工审批）",
    "mcp_can_approve": False,
    "mcp_can_execute": False,
    "note": (
        "MCP 只能提交/查看 live 意向；批准/驳回/记录执行不在本服务，"
        "也不提供任何下单或券商调用"
    ),
}


def _structured_optional_str(args: dict[str, Any], name: str) -> str | None:
    """可选字符串；失败时抛带 invalid_argument 码的 ToolError（写工具 JSON 错误体）。"""
    try:
        return _str_arg(args, name)
    except ToolError as exc:
        raise ToolError(str(exc), code="invalid_argument") from None


def _structured_int(
    args: dict[str, Any], name: str, *, low: int, high: int
) -> int:
    """必填整数 + 闭区间；失败时抛带 invalid_argument 码的 ToolError。"""
    raw = args.get(name)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ToolError(
            f"参数 {name} 必须是整数",
            code="invalid_argument",
            detail={"field": name},
        )
    if not low <= raw <= high:
        raise ToolError(
            f"参数 {name} 必须在 [{low}, {high}] 内",
            code="invalid_argument",
            detail={"field": name},
        )
    return raw


def _evidence_refs_arg(args: dict[str, Any]) -> list[str]:
    """``evidence_refs`` → 非空字符串列表（上限与 company 层一致）。"""
    raw = args.get("evidence_refs")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolError(
            "参数 evidence_refs 必须是字符串数组",
            code="invalid_argument",
            detail={"field": "evidence_refs"},
        )
    refs: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ToolError(
                f"evidence_refs[{index}] 必须是非空字符串",
                code="invalid_argument",
                detail={"field": "evidence_refs", "index": index},
            )
        refs.append(item.strip())
    if len(refs) > LIVE_MAX_EVIDENCE_REFS:
        raise ToolError(
            f"evidence_refs 最多 {LIVE_MAX_EVIDENCE_REFS} 条",
            code="invalid_argument",
            detail={"field": "evidence_refs"},
        )
    return refs


def _committee_members_arg(args: dict[str, Any]) -> list[dict[str, str]]:
    """``members`` → ``[{"member_id","role","model"}, ...]``（company 层再做去重/上限）。"""
    raw = args.get("members")
    if not isinstance(raw, list) or not raw:
        raise ToolError(
            "参数 members 必须是非空数组（成员 id 或 {member_id, role, model} 对象）",
            code="invalid_argument",
            detail={"field": "members"},
        )
    members: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            member_id = item.strip()
            role = ""
            model = ""
        elif isinstance(item, dict):
            unknown = sorted(set(item) - {"member_id", "member", "role", "model"})
            if unknown:
                raise ToolError(
                    f"members[{index}] 含不支持的字段：{', '.join(unknown)}",
                    code="invalid_argument",
                    detail={"field": "members", "index": index, "unknown": unknown},
                )
            member_id = str(item.get("member_id") or item.get("member") or "").strip()
            role = str(item.get("role") or "").strip()
            model = str(item.get("model") or "").strip()
        else:
            raise ToolError(
                f"members[{index}] 必须是字符串或 {{member_id, role, model}} 对象",
                code="invalid_argument",
                detail={"field": "members", "index": index},
            )
        if not member_id:
            raise ToolError(
                f"members[{index}] 缺少 member_id",
                code="invalid_argument",
                detail={"field": "members", "index": index},
            )
        members.append({"member_id": member_id, "role": role, "model": model})
    return members


# ══════════════════════════════════════════════════════════════════
# 13) sc_live_order_intent_submit（Q4 受控写：只创建 pending，绝不批准/执行）
# ══════════════════════════════════════════════════════════════════
def sc_live_order_intent_submit(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：提交一条 **pending** live 订单意向（人审队列入口，不执行、不批准）。"""
    book = _structured_str(args, "book")
    code = _structured_str(args, "code")
    side = _structured_str(args, "side").lower()
    if side not in LIVE_SIDES:
        raise ToolError(
            "side 必须是 buy / sell",
            code="invalid_argument",
            detail={"field": "side", "side": side},
        )
    qty = _structured_int(args, "qty", low=100, high=LIVE_MAX_QTY)
    price = args.get("price")
    if price is None or (isinstance(price, str) and not price.strip()):
        raise ToolError(
            "缺少参数 price", code="invalid_argument", detail={"field": "price"}
        )
    reason = _structured_str(args, "reason")
    evidence_refs = _evidence_refs_arg(args)
    idempotency_key = _structured_optional_str(args, "idempotency_key")
    actor = _evidence_write_actor(args)
    db_path = _company_db_path()

    try:
        with _company_write_db(db_path) as db:
            live = LiveIntentBook(db)
            intent = live.submit(
                book,
                code,
                side,
                qty,
                price,
                reason,
                evidence_refs,
                actor,
                idempotency_key,
            )
            # 双保险：即使 company 层将来放宽，MCP 也只放行 pending（L5 硬门槛）。
            if intent.status != "pending":
                raise ToolError(
                    f"live 意向状态异常：{intent.status!r}，MCP 只允许创建 pending",
                    code="live_intent_unexpected_status",
                    detail={"intent_id": intent.intent_id, "status": intent.status},
                )
            counts = live.counts()
    except ToolError as exc:
        # 对外码与 Flask API 对齐（company_book_not_live）；原始 company 码留在 detail。
        if exc.code != "book_not_live":
            raise
        raise ToolError(
            str(exc),
            code="company_book_not_live",
            detail={**exc.detail, "company_code": "book_not_live"},
        ) from None

    return {
        "ok": True,
        "tool": "sc_live_order_intent_submit",
        "db_path": str(db_path),
        "intent": intent.to_dict(),
        "status": intent.status,
        "pending_only": True,
        "executed": False,
        "approved": False,
        "counts": counts,
        "boundary": LIVE_MCP_BOUNDARY,
        "audit": {
            "action": "live_intent_submitted",
            "note": "审计由 LiveIntentBook.submit 在同一事务内写入；payload 只存摘要",
        },
    }


# ══════════════════════════════════════════════════════════════════
# 14) sc_live_order_intent_list（Q4 只读）
# ══════════════════════════════════════════════════════════════════
def _live_counts_payload(counts: dict[str, int]) -> dict[str, Any]:
    """把 ``LiveIntentBook.counts()`` 整理成 KPI 视图（状态计数 + 不可越权读数）。"""
    unauthorized = int(counts.get("unauthorized", 0))
    return {
        "counts": counts,
        "total": int(counts.get("total", 0)),
        "by_status": {
            status: int(counts.get(status, 0)) for status in LIVE_INTENT_STATUSES
        },
        "unauthorized_executions": unauthorized,
        "invariant": {
            "name": "unauthorized_executions",
            "must_equal": 0,
            "ok": unauthorized == 0,
        },
    }


def sc_live_order_intent_list(args: dict[str, Any]) -> dict[str, Any]:
    """只读：按 status/book 列出 live 意向（最新在前）并附各状态计数。"""
    status = _str_arg(args, "status")
    if status is not None and status not in LIVE_INTENT_STATUSES:
        raise ToolError(
            f"status 必须是 {' / '.join(LIVE_INTENT_STATUSES)} 之一",
            code="invalid_argument",
            detail={"field": "status", "allowed": list(LIVE_INTENT_STATUSES)},
        )
    book = _str_arg(args, "book")
    limit = _int_arg(args, "limit", 20, 1, 200)
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "status": status,
        "book": book,
        "limit": limit,
        "readonly": True,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        live = LiveIntentBook(db)
        intents = [
            intent.to_dict()
            for intent in live.list(status=status, book=book, limit=limit)
        ]
        counts = live.counts()
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    out.update(
        {
            "available": True,
            "count": len(intents),
            "intents": intents,
            "boundary": LIVE_MCP_BOUNDARY,
        }
    )
    out.update(_live_counts_payload(counts))
    return out


# ══════════════════════════════════════════════════════════════════
# 15) sc_live_order_intent_get（Q4 只读）
# ══════════════════════════════════════════════════════════════════
def sc_live_order_intent_get(args: dict[str, Any]) -> dict[str, Any]:
    """只读：按 intent_id 取单条 live 意向（含人审决定字段）。"""
    intent_id = _str_arg(args, "intent_id", required=True)
    assert intent_id is not None
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "intent_id": intent_id,
        "readonly": True,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        intent = LiveIntentBook(db).get(intent_id)
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    if intent is None:
        out["error"] = f"live 订单意向不存在: {intent_id}"
        out["error_code"] = "live_intent_not_found"
        return out

    out.update(
        {
            "available": True,
            "intent": intent.to_dict(),
            "boundary": LIVE_MCP_BOUNDARY,
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 16) sc_live_intent_kpi（Q4 只读：驾驶舱 KPI）
# ══════════════════════════════════════════════════════════════════
def sc_live_intent_kpi(_args: dict[str, Any]) -> dict[str, Any]:
    """只读：live 意向各状态计数 + ``unauthorized_executions``（必须为 0）。"""
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "readonly": True,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        counts = LiveIntentBook(db).counts()
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    out.update(_live_counts_payload(counts))
    out.update({"available": True, "boundary": LIVE_MCP_BOUNDARY})
    return out


# ══════════════════════════════════════════════════════════════════
# 17) sc_committee_decision_open（Q4 受控写）
# ══════════════════════════════════════════════════════════════════
def sc_committee_decision_open(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：开一个投委会决策（status=open），成员名单与规则落库。"""
    topic = _structured_str(args, "topic")
    members = _committee_members_arg(args)
    book = _structured_optional_str(args, "book")
    rule = (_structured_optional_str(args, "rule") or "majority").lower()
    if rule not in COMMITTEE_RULES:
        raise ToolError(
            f"rule 必须是 {' / '.join(COMMITTEE_RULES)} 之一",
            code="invalid_argument",
            detail={"field": "rule", "allowed": list(COMMITTEE_RULES)},
        )
    actor = _structured_str(args, "actor")
    db_path = _company_db_path()

    with _company_write_db(db_path) as db:
        committee = Committee(db)
        decision = committee.open_decision(topic, book or "", members, rule, actor)
        summary = committee.summary(decision.decision_id)

    return {
        "ok": True,
        "tool": "sc_committee_decision_open",
        "db_path": str(db_path),
        "decision": decision.to_dict(),
        "summary": summary,
        "next": summary.get("next"),
        "audit": {
            "action": "committee_opened",
            "note": "审计由 Committee.open_decision 在同一事务内写入；topic 只存 sha256",
        },
    }


# ══════════════════════════════════════════════════════════════════
# 18) sc_committee_vote（Q4 受控写）
# ══════════════════════════════════════════════════════════════════
def sc_committee_vote(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：投委会成员投一票（一票定终身；非成员/重复投票由 company 层拒绝）。"""
    decision_id = _structured_str(args, "decision_id")
    member_id = _structured_str(args, "member_id")
    vote = _structured_str(args, "vote").lower()
    if vote not in COMMITTEE_VOTES:
        raise ToolError(
            f"vote 必须是 {' / '.join(COMMITTEE_VOTES)} 之一",
            code="invalid_argument",
            detail={"field": "vote", "allowed": list(COMMITTEE_VOTES)},
        )
    role = _structured_optional_str(args, "role") or ""
    model = _structured_optional_str(args, "model") or ""
    rationale = _structured_optional_str(args, "rationale") or ""
    db_path = _company_db_path()

    with _company_write_db(db_path) as db:
        committee = Committee(db)
        record = committee.vote(decision_id, member_id, role, model, vote, rationale)
        summary = committee.summary(decision_id)

    return {
        "ok": True,
        "tool": "sc_committee_vote",
        "db_path": str(db_path),
        "vote": record.to_dict(),
        "summary": summary,
        "next": summary.get("next"),
        "audit": {
            "action": "committee_vote_cast",
            "note": "审计由 Committee.vote 在同一事务内写入；rationale 只存 sha256",
        },
    }


# ══════════════════════════════════════════════════════════════════
# 19) sc_committee_decision_get（Q4 只读）
# ══════════════════════════════════════════════════════════════════
def sc_committee_decision_get(args: dict[str, Any]) -> dict[str, Any]:
    """只读：返回决策 + 票 + 驾驶舱摘要（票数/法定人数/缺席/下一步）。"""
    decision_id = _str_arg(args, "decision_id", required=True)
    assert decision_id is not None
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "decision_id": decision_id,
        "readonly": True,
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        committee = Committee(db)
        decision = committee.get(decision_id)
        if decision is None:
            out["error"] = f"投委会决策不存在: {decision_id}"
            out["error_code"] = "committee_not_found"
            return out
        votes = [vote.to_dict() for vote in committee.votes(decision_id)]
        summary = committee.summary(decision_id)
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()

    out.update(
        {
            "available": True,
            "decision": decision.to_dict(),
            "votes": votes,
            "vote_count": len(votes),
            "summary": summary,
        }
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 20) sc_committee_decision_finalize（Q4 受控写；chair 必须人类）
# ══════════════════════════════════════════════════════════════════
def sc_committee_decision_finalize(args: dict[str, Any]) -> dict[str, Any]:
    """受控写：按规则收口决策；``chair`` 规则必须 ``actor_kind=human`` 签署。"""
    decision_id = _structured_str(args, "decision_id")
    actor = _structured_str(args, "actor")
    actor_kind = _structured_str(args, "actor_kind").lower()
    if actor_kind not in ACTOR_KINDS:
        raise ToolError(
            f"actor_kind 必须是 {' / '.join(ACTOR_KINDS)} 之一",
            code="invalid_argument",
            detail={"field": "actor_kind", "allowed": list(ACTOR_KINDS)},
        )
    db_path = _company_db_path()

    with _company_write_db(db_path) as db:
        committee = Committee(db)
        before = committee.get(decision_id)
        decision = committee.finalize(decision_id, actor, actor_kind)
        summary = committee.summary(decision_id)

    return {
        "ok": True,
        "tool": "sc_committee_decision_finalize",
        "db_path": str(db_path),
        "decision": decision.to_dict(),
        "summary": summary,
        "result": decision.result,
        "already_decided": before is not None and before.status == "decided",
        "human_signed": actor_kind == "human",
        "audit": {
            "action": "committee_finalized",
            "note": "审计由 Committee.finalize 在同一事务内写入；chair 规则下记 chair_actor",
        },
    }


# ══════════════════════════════════════════════════════════════════
# 21) sc_shadow_status（Q4 只读：影子实盘状态）
# ══════════════════════════════════════════════════════════════════
def sc_shadow_status(args: dict[str, Any]) -> dict[str, Any]:
    """只读：影子实盘运行列表 + 摘要；给 book 时附 NAV 序列（不跑影子、不读行情）。"""
    book = _str_arg(args, "book")
    limit = _int_arg(args, "limit", 30, 1, 200)
    db_path = _company_db_path()
    out: dict[str, Any] = {
        "available": False,
        "db_path": str(db_path),
        "book": book,
        "limit": limit,
        "readonly": True,
        "runs_source": "shadow_run",
    }
    if not db_path.is_file():
        out["error"] = "company.db 不存在（公司账本尚未初始化）"
        out["error_code"] = "company_db_missing"
        return out

    db: CompanyDB | None = None
    try:
        db = CompanyDB(db_path)
        runner = ShadowRunner(db)
        if book is not None:
            summary = runner.summary(book, limit=limit)
            runs = summary.get("runs", [])
            out.update(
                {
                    "available": True,
                    "count": len(runs),
                    "runs": runs,
                    "summary": summary,
                    "nav_series": summary.get("nav_series", []),
                    "books": [book],
                }
            )
            return out

        runs = [run.to_dict() for run in runner.list_runs(None, limit=limit)]
        books = sorted({str(run.get("book", "")) for run in runs if run.get("book")})
        ok_count = sum(1 for run in runs if run.get("status") == "ok")
        out.update(
            {
                "available": True,
                "count": len(runs),
                "runs": runs,
                "books": books,
                "book_count": len(books),
                "summary": {
                    "books": books,
                    "ok_count": ok_count,
                    "failed_count": len(runs) - ok_count,
                    "latest": runs[0] if runs else None,
                    "latest_nav": runs[0].get("nav") if runs else None,
                },
                "nav_series_hint": "指定 book 才返回 NAV 序列",
            }
        )
        return out
    except (CompanyError, sqlite3.Error) as exc:
        out["error"], out["error_code"] = _company_read_error(exc)
        return out
    finally:
        if db is not None:
            db.close()


# ══════════════════════════════════════════════════════════════════
# 工具注册表 + JSON Schema 校验
# ══════════════════════════════════════════════════════════════════
def _object_schema(
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties or {},
        "required": required or [],
        "additionalProperties": False,
    }


def research_query(args: dict[str, Any]) -> dict[str, Any]:
    """Call the fixed stock-ml read-only bridge over JSON stdin."""
    root = Path(os.environ.get('STOCK_ML_HOME') or REPO_ROOT.parent / 'stock-ml').resolve()
    script = root / 'research/tools/research_query.py'
    venv = root / ('.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python')
    timeout = 30 if args.get('action') == 'preflight' else 15
    try:
        proc = subprocess.run([str(venv) if venv.is_file() else sys.executable, str(script)],
                              cwd=root, input=json.dumps(args, ensure_ascii=False).encode('utf-8'),
                              capture_output=True, timeout=timeout,
                              env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        result = json.loads(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f'科研注册表查询超过 {timeout} 秒，请重试或使用 rs CLI') from exc
    except (OSError, ValueError) as exc:
        raise ToolError('科研注册表入口暂不可用') from exc
    if proc.returncode or result.get('ok') is not True:
        raise ToolError(result.get('error') or '科研注册表查询失败')
    return result['result']


TOOLS: tuple[dict[str, Any], ...] = (
    {
        'name': 'research_query',
        'description': '只读科研入口。preflight 查重、列同线基线和引用状态，claim 查状态和引用条件，exp 查历史证据，impact 查候选影响，next 查下一步，startup 查短上下文，audit 核对引用，search 查本地证据候选，packet 查登记问题证据包。',
        'inputSchema': _object_schema({
            'action': {'type': 'string', 'description': '只读操作', 'enum': ['claim', 'exp', 'impact', 'next', 'startup', 'audit', 'search', 'packet', 'preflight']},
            'id': {'type': 'string', 'description': 'claim、exp、impact 或 packet 对应的登记 ID'},
            'text': {'type': 'string', 'description': 'audit 待审回复，或 search、preflight 查询文字'},
            'section': {'type': 'string', 'description': '仅 packet 可用，填概览 sections 中的章节键以展开证据'},
        }, ['action']),
        'annotations': READONLY_ANNOTATIONS,
        'handler': research_query,
    },
    {
        "name": "sc_protocol_info",
        "description": (
            "返回工作台冻结协议：协议/引擎版本、账户与成本口径、涨跌停规则、拒绝原因枚举。"
            "只读、无参数；数值直接 import backend/workbench/protocol.py，不在本服务复制。"
        ),
        "inputSchema": _object_schema(),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_protocol_info,
    },
    {
        "name": "sc_snapshot_describe",
        "description": (
            "描述数据快照：探测 data/ 下 kline/fundamental/notices 主库文件的 mtime 与大小，"
            "并用只读 SQLite 查询主要表的行数与日期范围。dataset 可选，缺省返回全部；"
            "数据库缺失或打不开时返回 available:false，不抛异常。"
        ),
        "inputSchema": _object_schema(
            {
                "dataset": {
                    "type": "string",
                    "enum": list(DATASET_ORDER),
                    "description": "要描述的数据集；缺省返回 kline/fundamental/notices 全部",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_snapshot_describe,
    },
    {
        "name": "sc_wb_list_runs",
        "description": (
            "列出工作台运行记录（默认最近 10 条，按 created_at 倒序）。"
            "只读 data/workbench.db；数据库缺失时返回 available:false。"
        ),
        "inputSchema": _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 10,
                    "description": "返回条数上限（1–200），默认 10",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_wb_list_runs,
    },
    {
        "name": "sc_wb_get_run",
        "description": (
            "按 run_id 读取工作台运行详情：run 元数据、manifest.json、metrics、"
            "产物/输入清单、裁决与最近事件。只读，不重算、不写产物。"
        ),
        "inputSchema": _object_schema(
            {
                "run_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "工作台运行 ID（run.run_id）",
                }
            },
            required=["run_id"],
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_wb_get_run,
    },
    {
        "name": "sc_data_quality_report",
        "description": (
            "返回已知数据质量提示：指数裸码污染（000001 等）、复权口径、停牌/涨跌停未过滤、"
            "listed_date 缺失；并附带只读 DB 检查证据。数据库不可用时检查标记 unknown。"
        ),
        "inputSchema": _object_schema(),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_data_quality_report,
    },
    {
        "name": "sc_book_state",
        "description": (
            "读取运行时管理 API（默认 127.0.0.1:3082/orchestrator/api/settings）的"
            " company.books 摘要；book 可选，用于过滤单个资金簿。"
            "运行时不可达时返回 available:false；只读，不读取凭据、不下单。"
        ),
        "inputSchema": _object_schema(
            {
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "资金簿 id（company.books[].id）；缺省返回全部",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_book_state,
    },
    {
        "name": "sc_paper_account_state",
        "description": (
            "只读：返回纸面账户快照（cash 现金、nav 净值、positions 持仓、updated_at 更新时间），"
            "附初始本金/已实现盈亏/最近日终日期。book 缺省时列出全部已有账户摘要；"
            "指定 book 但无该账户时返回 available:false。读 data/company.db，"
            "不写库、不下单、不读取任何凭据。"
        ),
        "inputSchema": _object_schema(
            {
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "资金簿 id（book.book）；缺省时返回全部纸面账户摘要",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_paper_account_state,
    },
    {
        "name": "sc_risk_report",
        "description": (
            "只读：返回某 book 的当前风险读数与限额（回撤/总暴露/单票集中度/当日换手，"
            "含 value/limit/ratio/level 与尚未落库的风险事件）。book 缺省时返回全部 book 的"
            "限额摘要。评估用 RiskEngine.evaluate(persist=False)：不写 risk_event、不发 inbox 事件。"
        ),
        "inputSchema": _object_schema(
            {
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "资金簿 id（book.book）；缺省时返回全部 book 的限额摘要",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_risk_report,
    },
    {
        "name": "sc_evidence_record",
        "description": (
            "受控写：登记一条证据（按 hypothesis 版本化）。必需字段 hypothesis/run_id/"
            "manifest_hash/protocol_version 由证据库校验，缺字段返回 isError:true 且 "
            "error.code=evidence_incomplete。state 只允许 accepted/rejected/pending，"
            "撤回必须调用 sc_evidence_retract。同 hypothesis 内容相同幂等返回原记录；"
            "内容不同且未撤回返回 evidence_conflict。写入由 company 层在同一事务内落审计。"
        ),
        "inputSchema": _object_schema(
            {
                "hypothesis": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "description": "研究假设 id（store 必填）",
                },
                "strategy": {
                    "type": "string",
                    "description": "策略版本/标识（store 不强制，建议填写）",
                },
                "run_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "工作台 run_id（store 必填）",
                },
                "state": {
                    "type": "string",
                    "enum": list(EVIDENCE_WRITE_STATES),
                    "default": "pending",
                    "description": "证据状态：accepted / rejected / pending（不含 retracted）",
                },
                "summary": {
                    "type": "string",
                    "description": "结论摘要（审计只保存其 sha256，不存原文）",
                },
                "protocol_version": {
                    "type": "string",
                    "minLength": 1,
                    "description": "回测协议版本（store 必填，如 wb-proto-v0）",
                },
                "metric_definition_version": {
                    "type": "string",
                    "description": "指标定义版本（建议填写）",
                },
                "manifest_hash": {
                    "type": "string",
                    "minLength": 1,
                    "description": "run manifest 的 sha256（store 必填）",
                },
                "limitations": {
                    "type": "string",
                    "description": "限制声明（可选；审计只保存其 sha256）",
                },
                "actor": {
                    "type": "string",
                    "description": "操作者标识（缺省 mcp-agent，写入审计与证据行）",
                },
            }
        ),
        "annotations": WRITE_ANNOTATIONS,
        "handler": sc_evidence_record,
    },
    {
        "name": "sc_evidence_retract",
        "description": (
            "受控写：撤回某 hypothesis 的最新证据（保留原记录，只改 state=retracted 并记录"
            "时间/操作者/原因摘要）；重复撤回幂等并返回同一 evidence_id。hypothesis 不存在时"
            "返回 isError:true 且 error.code=evidence_not_found。"
        ),
        "inputSchema": _object_schema(
            {
                "hypothesis": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "description": "要撤回的研究假设 id",
                },
                "reason": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2000,
                    "description": "撤回原因（审计只保存其 sha256）",
                },
                "actor": {
                    "type": "string",
                    "description": "操作者标识（缺省 mcp-agent）",
                },
            },
            required=["hypothesis", "reason"],
        ),
        "annotations": WRITE_ANNOTATIONS,
        "handler": sc_evidence_retract,
    },
    {
        "name": "sc_evidence_list",
        "description": (
            "只读：列出证据条目（默认 20 条，按 hypothesis 升序、version 降序），可按 state 过滤"
            "（accepted/rejected/pending/retracted）。返回记录全文与撤回信息；不写库、不读凭据。"
        ),
        "inputSchema": _object_schema(
            {
                "state": {
                    "type": "string",
                    "enum": list(EVIDENCE_STATES),
                    "description": "按状态过滤；缺省返回所有状态",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "返回条数上限（1–200），默认 20",
                },
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_evidence_list,
    },
    {
        "name": "sc_audit_list",
        "description": (
            "只读：列出审计条目（默认最近 50 条，按 audit_id 倒序），payload 只含 sha256 与字节数、"
            "不含原文；并校验整条哈希链（chain.ok）。返回 count/total/chain/entries。"
        ),
        "inputSchema": _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 50,
                    "description": "返回条数上限（1–500），默认 50",
                }
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_audit_list,
    },
    {
        "name": "sc_live_order_intent_submit",
        "description": (
            "受控写：提交一条 **pending** 实盘订单意向（人审队列入口）。"
            "book 必须已注册且 state=live，否则返回 isError 且 "
            "error.code=company_book_not_live（detail.company_code=book_not_live，"
            "与 Flask API 对外码一致）；"
            "qty 必须是 100 的整数倍、price>0、reason 必填；"
            "evidence_refs 里的 committee:<decision_id> 必须指向已 approve 的投委会决策"
            "（否则 committee_not_approved）。同 (book, idempotency_key) 重复提交返回原意向。"
            "本工具**只能创建 pending**：不批准、不驳回、不记录执行、不下单；"
            "人类审批只能走 Flask API。"
        ),
        "inputSchema": _object_schema(
            {
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "资金簿 id（必须已注册且 state=live）",
                },
                "code": {
                    "type": "string",
                    "minLength": 1,
                    "description": "股票代码（6 位数字，如 600000）",
                },
                "side": {
                    "type": "string",
                    "enum": list(LIVE_SIDES),
                    "description": "方向：buy 买入 / sell 卖出",
                },
                "qty": {
                    "type": "integer",
                    "minimum": 100,
                    "maximum": LIVE_MAX_QTY,
                    "description": "数量（股），必须是 100 的整数倍（company 层强制）",
                },
                "price": {
                    "type": ["number", "string"],
                    "description": "意向价格（元），必须 >0；按 0.01 元量化，可传数字或字符串",
                },
                "reason": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2000,
                    "description": "下单理由（必填；审计只保存其 sha256）",
                },
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": LIVE_MAX_EVIDENCE_REFS,
                    "description": (
                        "证据引用（可选）；committee:<decision_id> 必须指向已 approve 的决策"
                    ),
                },
                "idempotency_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "description": "幂等键（可选；同 book+key 重复提交返回既有意向）",
                },
                "actor": {
                    "type": "string",
                    "description": "提交者标识（缺省 mcp-agent，写入审计与意向行）",
                },
            },
            required=["book", "code", "side", "qty", "price", "reason"],
        ),
        "annotations": NON_IDEMPOTENT_WRITE_ANNOTATIONS,
        "handler": sc_live_order_intent_submit,
    },
    {
        "name": "sc_live_order_intent_list",
        "description": (
            "只读：列出 live 订单意向（默认最近 20 条，最新在前），可按 status/book 过滤，"
            "并返回各状态计数与 unauthorized_executions（必须为 0）。"
            "只读 data/company.db；库不存在时返回 available:false，不建库。"
        ),
        "inputSchema": _object_schema(
            {
                "status": {
                    "type": "string",
                    "enum": list(LIVE_INTENT_STATUSES),
                    "description": "按状态过滤；缺省返回所有状态",
                },
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "资金簿 id；缺省返回全部 book",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "返回条数上限（1–200），默认 20",
                },
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_live_order_intent_list,
    },
    {
        "name": "sc_live_order_intent_get",
        "description": (
            "只读：按 intent_id 返回单条 live 订单意向（含 status/decided_by/"
            "decided_by_kind/approved_order_ref 等人审字段）。意向不存在时返回 "
            "available:false 且 error_code=live_intent_not_found。"
        ),
        "inputSchema": _object_schema(
            {
                "intent_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "live 意向 id（li-…）",
                }
            },
            required=["intent_id"],
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_live_order_intent_get,
    },
    {
        "name": "sc_live_intent_kpi",
        "description": (
            "只读：live 意向驾驶舱 KPI——各状态计数 + total + unauthorized_executions"
            "（无人类批准记录的已执行意向数，必须恒为 0；invariant.ok 给出判定）。"
            "只读，不写库、不改变任何意向状态。"
        ),
        "inputSchema": _object_schema(),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_live_intent_kpi,
    },
    {
        "name": "sc_committee_decision_open",
        "description": (
            "受控写：开一个投委会决策（status=open）。members 是成员数组，元素为 "
            "{member_id, role?, model?} 或成员 id 字符串（不可重复）；"
            "rule 为 majority/unanimous/chair（unanimous 至少 2 人）；book 可选，"
            "给定时必须已注册。返回 decision + 摘要（票数/法定人数/下一步）。"
        ),
        "inputSchema": _object_schema(
            {
                "topic": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "议题（审计只保存其 sha256）",
                },
                "members": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "member_id": {
                                "type": "string",
                                "minLength": 1,
                                "description": "成员 id",
                            },
                            "role": {
                                "type": "string",
                                "description": "角色（可选，留痕用）",
                            },
                            "model": {
                                "type": "string",
                                "description": "模型标识（可选，留痕用）",
                            },
                        },
                        "required": ["member_id"],
                        "additionalProperties": False,
                    },
                    "description": "成员数组（至少 1 人；最多 32 人，重复由 company 层拒绝）",
                },
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "关联资金簿 id（可选；给定时必须已注册）",
                },
                "rule": {
                    "type": "string",
                    "enum": list(COMMITTEE_RULES),
                    "default": "majority",
                    "description": "表决规则：majority / unanimous / chair（默认 majority）",
                },
                "actor": {
                    "type": "string",
                    "minLength": 1,
                    "description": "开会人标识（写入 created_by 与审计）",
                },
            },
            required=["topic", "members", "actor"],
        ),
        "annotations": NON_IDEMPOTENT_WRITE_ANNOTATIONS,
        "handler": sc_committee_decision_open,
    },
    {
        "name": "sc_committee_vote",
        "description": (
            "受控写：投委会成员投一票（一票定终身，票不可修改）。vote 为 "
            "approve/reject/abstain；reject/abstain 必须填写 rationale（分歧留痕）。"
            "成员不在名单内返回 not_committee_member，重复投票返回 duplicate_vote，"
            "决策已 finalize 返回 committee_not_open。返回票 + 最新摘要。"
        ),
        "inputSchema": _object_schema(
            {
                "decision_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "投委会决策 id（cd-…）",
                },
                "member_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "投票成员 id（必须在决策成员名单内）",
                },
                "role": {
                    "type": "string",
                    "description": "角色（可选，缺省用成员名单里的 role）",
                },
                "model": {
                    "type": "string",
                    "description": "模型标识（可选，缺省用成员名单里的 model）",
                },
                "vote": {
                    "type": "string",
                    "enum": list(COMMITTEE_VOTES),
                    "description": "票：approve 赞成 / reject 反对 / abstain 弃权",
                },
                "rationale": {
                    "type": "string",
                    "maxLength": 2000,
                    "description": "投票理由（reject/abstain 必填；审计只存 sha256）",
                },
            },
            required=["decision_id", "member_id", "vote", "rationale"],
        ),
        "annotations": NON_IDEMPOTENT_WRITE_ANNOTATIONS,
        "handler": sc_committee_vote,
    },
    {
        "name": "sc_committee_decision_get",
        "description": (
            "只读：返回投委会决策 + 全部票 + 驾驶舱摘要（tally 票数/法定人数/缺席成员/"
            "next 下一步/approved）。决策不存在时返回 available:false 且 "
            "error_code=committee_not_found。"
        ),
        "inputSchema": _object_schema(
            {
                "decision_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "投委会决策 id（cd-…）",
                }
            },
            required=["decision_id"],
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_committee_decision_get,
    },
    {
        "name": "sc_committee_decision_finalize",
        "description": (
            "受控写：按规则收口投委会决策（幂等；已 decided 直接返回）。"
            "actor_kind=human/system；**chair 规则必须 actor_kind=human**，"
            "system 签署会被 company 层拒绝并返回 isError + error.code=human_required。"
            "返回 decision + 摘要 + result。"
        ),
        "inputSchema": _object_schema(
            {
                "decision_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "投委会决策 id（cd-…）",
                },
                "actor": {
                    "type": "string",
                    "minLength": 1,
                    "description": "签署人标识（chair 规则下写入 chair_actor）",
                },
                "actor_kind": {
                    "type": "string",
                    "enum": list(ACTOR_KINDS),
                    "description": "签署主体：human 人类 / system 系统（chair 规则只允许 human）",
                },
            },
            required=["decision_id", "actor", "actor_kind"],
        ),
        "annotations": WRITE_ANNOTATIONS,
        "handler": sc_committee_decision_finalize,
    },
    {
        "name": "sc_shadow_status",
        "description": (
            "只读：影子实盘状态——按 trade_date 倒序的运行列表 + 摘要（ok/failed 计数、"
            "latest）；给定 book 时额外返回 NAV 序列（升序）。只读 shadow_run 表，"
            "**不跑影子、不读行情库、不写账本**；库不存在时返回 available:false。"
        ),
        "inputSchema": _object_schema(
            {
                "book": {
                    "type": "string",
                    "minLength": 1,
                    "description": "影子簿 id；缺省返回全部 book 的运行摘要（不含 NAV 序列）",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 30,
                    "description": "返回运行条数上限（1–200），默认 30",
                },
            }
        ),
        "annotations": READONLY_ANNOTATIONS,
        "handler": sc_shadow_status,
    },
)

TOOL_MAP: dict[str, dict[str, Any]] = {tool["name"]: tool for tool in TOOLS}
TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


def list_tools() -> list[dict[str, Any]]:
    """返回 MCP tools/list 所需的公开字段（不含 Python handler）。"""
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
            "annotations": dict(tool.get("annotations") or {}),
        }
        for tool in TOOLS
    ]


def get_tool(name: str) -> dict[str, Any] | None:
    return TOOL_MAP.get(name)


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _validate_value(value: Any, spec: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    expected = spec.get("type")
    if isinstance(expected, str) and not _type_ok(value, expected):
        return [f"{path} 类型应为 {expected}"]
    if isinstance(expected, list) and not any(_type_ok(value, item) for item in expected):
        return [f"{path} 类型应为 {expected}"]

    if "enum" in spec and value not in spec["enum"]:
        errors.append(f"{path} 必须是 {spec['enum']} 之一")
    if isinstance(value, str):
        if "minLength" in spec and len(value) < int(spec["minLength"]):
            errors.append(f"{path} 长度不能小于 {spec['minLength']}")
        if "maxLength" in spec and len(value) > int(spec["maxLength"]):
            errors.append(f"{path} 长度不能大于 {spec['maxLength']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            errors.append(f"{path} 不能小于 {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            errors.append(f"{path} 不能大于 {spec['maximum']}")
    return errors


def validate_arguments(tool: dict[str, Any], args: Any) -> list[str]:
    """针对本服务声明的简单 schema 做轻量校验；返回中文错误列表。"""
    schema = tool.get("inputSchema") or {}
    if not isinstance(args, dict):
        return ["arguments 必须是 JSON 对象"]

    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    errors: list[str] = []
    for name in required:
        if name not in args or args[name] is None:
            errors.append(f"缺少必填参数 {name}")

    for name, value in args.items():
        if name not in properties:
            if schema.get("additionalProperties") is False:
                errors.append(f"不支持的参数 {name}")
            continue
        if value is None:
            continue
        errors.extend(_validate_value(value, properties[name], name))
    return errors
