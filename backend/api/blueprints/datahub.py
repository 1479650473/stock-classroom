# -*- coding: utf-8 -*-
"""DataHub blueprint — 数据资产 / 数据来源 / 管线状态 的只读可视化接口。

前端「数据」页两个 Tab（数据库 / 数据管道）只依赖这里。

  GET  /api/datahub/inventory      —— 所有库/表的体积、行数、覆盖区间、新鲜度
  GET  /api/datahub/sources        —— 数据来源清单 + 每种数据的来源路由 + 当前新鲜度
  GET  /api/datahub/pipeline       —— 管线步骤（含数据源标签）+ 最近运行 + 定时任务
  GET  /api/datahub/table/<db>/<name> —— 单表详情（列、样本行、区间）
  POST /api/datahub/refresh        —— 请求后台重算（行数缓存 + inventory 缓存）

性能策略（实测每张表 COUNT(*) 的代价，2026-10-31）
---------------------------------------------------
  minute.kline_min5   8,723 万行 → COUNT 94.4s   （MAX(dt) 0.00s，有索引）
  notices.notices     530 万行   → COUNT 26.2s   （MAX(date) 0.00s）
  fund_flow_daily     1,378 万行 → COUNT 14.6s
  kline_unadj         1,036 万行 → COUNT 8.2s
  fundamental         750 万行   → COUNT 8.7s
⇒ **接口绝不现场 COUNT(*)**：
  1) 有 sqlite_stat1（跑过 ANALYZE）→ 直接用估算值（标记 approx）
  2) 否则读持久化行数缓存 output/data_cache/row_counts.json（TTL 6h）
  3) 都没有 → 返回 null + rows_pending，并由后台线程补算（逐个 COUNT，写完落盘）
  日期区间用索引求 MIN/MAX（实测 0~1s），是"新鲜度"的主要依据。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

from flask import Blueprint, request

from ..envelope import err, ok

bp = Blueprint("datahub", __name__, url_prefix="/api/datahub")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))   # backend/api/blueprints/datahub.py → 项目根
try:
    from ..paths import DATA_DIR as _PATHS_DATA_DIR
    DATA_DIR = _PATHS_DATA_DIR
except Exception:  # noqa: BLE001
    DATA_DIR = os.path.join(ROOT, "data")

CACHE_DIR = os.path.join(ROOT, "output", "data_cache")
INV_CACHE = os.path.join(CACHE_DIR, "inventory.json")
ROW_CACHE = os.path.join(CACHE_DIR, "row_counts.json")
INV_TTL = 600            # 秒：inventory 缓存有效期（超过则后台刷新，先返回旧值）
SMALL_EXACT_LIMIT = 200_000   # 行数 <= 此值直接精确 COUNT（几毫秒），避免 rowid 空洞虚高
ROW_TTL = 6 * 3600       # 秒：行数缓存有效期
LOG_DIR = os.path.join(DATA_DIR, "logs")

# 这些表的日期列不代表"数据日期"，不参与新鲜度判断：
#   stock_list.updated_at 是每行插入时间（名录整体每天刷新，但老行不会变）
NO_DATE_TABLES = {"stock_list"}

DB_META = {
    "kline.db": {"label": "行情主库", "category": "market",
                 "desc": "日/周/月K、资金流、板块、复权事件、财报三大表、派生表"},
    "minute.db": {"label": "分钟线", "category": "market", "desc": "5 分钟线（部分标的）"},
    "notices.db": {"label": "公告库", "category": "info", "desc": "沪深公告全量"},
    "fundamental.db": {"label": "财务指标", "category": "fundamental", "desc": "PE/PB/市值等日频指标"},
    "fund_arb.db": {"label": "基金套利", "category": "fund", "desc": "LOF/ETF 溢价与净值"},
    "futures.db": {"label": "期货", "category": "futures",
                   "desc": "股指期货（IF/IH/IC/IM）+ 商品期货 48 个主连日K（2026-11-06 新增）"},
    "bond.db": {"label": "债券", "category": "bond",
                "desc": "可转债要素+日K、债券指数、国债期货、中债收益率曲线、REITs（2026-11-05/06 新增）"},
    "etf_flow.db": {"label": "ETF资金流", "category": "fund",
                    "desc": "ETF 日快照（成交额/份额/折溢价）+ 宽基分类 + 申赎口径净流入（自 2026-11-06 起累积）"},
    "hk_us.db": {"label": "港股/美股", "category": "overseas",
                 "desc": "港股/美股行情快照 + 近 500 日日K（国信官方接口，10 只试点）"},
    "ths_client.db": {"label": "同花顺客户端接口", "category": "flow",
                      "desc": "逆向提取的人气榜/连板历史/龙虎榜名单/概念树/指数成分（未公开接口，仅研究）"},
    "macro.db": {"label": "宏观", "category": "macro", "desc": "宏观指标"},
    "ai_trader.db": {"label": "AI 交易", "category": "trade", "desc": "AI 操盘记录"},
    "sim_trade.db": {"label": "模拟盘", "category": "trade", "desc": "模拟账户与流水"},
    "agent.db": {"label": "Agent", "category": "trade", "desc": "Agent 运行记录"},
    "alpha.db": {"label": "Alpha", "category": "trade", "desc": "Alpha-GPT 结果"},
    "stock_cache.db": {"label": "缓存", "category": "trade", "desc": "临时缓存"},
}

SKIP_TABLES = {"sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}
DATE_CANDIDATES = ("date", "trade_date", "dt", "period_end", "ex_date", "start_date",
                   "day", "updated_at", "last_date", "report_date")
CODE_CANDIDATES = ("code", "ticker", "symbol", "thscode")

TABLE_LABELS = {
    "kline_unadj": "未复权日K", "adj_event": "复权事件(同花顺)", "adj_event_tdx": "复权事件(通达信)",
    "adj_event_best": "复权事件(仲裁)", "limit_event": "涨跌停事件", "market_daily": "大盘情绪",
    "kline_weekly": "周K", "kline_monthly": "月K", "board_daily": "板块日线", "board_list": "板块名录",
    "chip_distribution": "筹码分布", "etf_daily": "ETF 日线", "etf_list": "ETF 名录",
    "fund_flow_daily": "资金流(日)", "fund_flow": "资金流(明细)", "fund_hold": "基金持仓",
    "holder_count": "股东户数", "industry_pe": "行业PE", "lhb_daily": "龙虎榜(日)", "lhb_stock": "龙虎榜(个股)",
    "margin_daily": "融资融券", "north_flow": "北向资金", "limit_up": "涨停池",
    "st_history": "ST 历史", "st_event": "ST 事件", "suspend_history": "停牌区间",
    "trade_day": "交易日历", "stock_list": "股票名录", "high_low": "新高新低",
    "sector_board": "行业板块", "sector_data": "板块数据", "stock_sector": "板块成分",
    "name_history": "名称变更", "daily_basic": "每日基础指标", "share_float": "流通股本",
    "dividend": "分红送转", "data_update_log": "更新日志",
    "fin_income": "利润表", "fin_balance": "资产负债表", "fin_cashflow": "现金流量表",
    "fundamental": "财务指标", "notices": "公告", "kline_min5": "5分钟线",
    "bond_list": "可转债要素", "bond_daily": "可转债日K", "bond_index": "债券指数",
    "bond_index_meta": "债券指数说明", "bond_futures_daily": "国债期货", "bond_yield_curve": "收益率曲线",
    "reits_list": "REITs 名录", "reits_daily": "REITs 日K",
    "futures_daily": "期货日K", "futures_meta": "期货合约信息",
    "hk_us_quote": "港股/美股快照", "hk_us_daily": "港股/美股日K", "hk_us_meta": "海外标的清单",
    "etf_snapshot": "ETF日快照", "etf_flow_daily": "ETF份额流", "etf_category_daily": "ETF宽基分类", "etf_broad_map": "ETF宽基映射",
    "ths_popularity_rank": "同花顺人气榜", "ths_limit_history": "连板/涨跌停历史",
    "ths_lhb_list": "龙虎榜名单(同花顺)", "ths_concept": "同花顺概念树",
    "ths_index_constituents": "指数成分(同花顺)", "ths_market_event": "市场事件",
}
TABLE_CATEGORY = {
    "adj_event": "derived", "adj_event_tdx": "derived", "adj_event_best": "derived",
    "limit_event": "derived", "market_daily": "derived", "kline_weekly": "derived",
    "kline_monthly": "derived", "high_low": "derived", "st_history": "derived", "st_event": "derived",
    "suspend_history": "derived", "name_history": "derived", "trade_day": "market",
    "fund_flow_daily": "flow", "fund_flow": "flow", "lhb_daily": "flow", "lhb_stock": "flow",
    "margin_daily": "flow", "north_flow": "flow", "limit_up": "flow", "chip_distribution": "flow",
    "fin_income": "fundamental", "fin_balance": "fundamental", "fin_cashflow": "fundamental",
    "fundamental": "fundamental", "industry_pe": "fundamental", "holder_count": "fundamental",
    "etf_daily": "fund", "etf_list": "fund", "fund_hold": "fund",
    "board_daily": "market", "board_list": "market", "sector_board": "market",
    "sector_data": "market", "stock_sector": "market", "stock_list": "market",
    "kline_unadj": "market", "kline_min5": "market", "notices": "info",
    "bond_list": "bond", "bond_daily": "bond", "bond_index": "bond", "bond_index_meta": "bond",
    "bond_futures_daily": "bond", "bond_yield_curve": "bond", "reits_list": "fund", "reits_daily": "fund",
    "futures_daily": "futures", "futures_meta": "futures",
    "hk_us_quote": "overseas", "hk_us_daily": "overseas", "hk_us_meta": "overseas",
    "etf_snapshot": "fund", "etf_flow_daily": "fund", "etf_category_daily": "fund", "etf_broad_map": "fund",
    "ths_popularity_rank": "flow", "ths_limit_history": "flow", "ths_lhb_list": "flow",
    "ths_market_event": "flow", "ths_concept": "market", "ths_index_constituents": "market",
}
LEGACY_TABLES = re.compile(r".*_rollback_.*|^stg_.*|^_meta$|^_import_batches$")

_refresh_lock = threading.Lock()
_refreshing = {"on": False}
_count_lock = threading.Lock()
_counting = {"on": False}
_mem_inventory: dict = {}


# ───────────────────────────── 基础 ─────────────────────────────
def _connect(db_path: str):
    uri = "file:" + db_path.replace("\\", "/") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3.0)
    con.execute("PRAGMA query_only=1")
    return con


def _db_files() -> list[str]:
    return sorted(f for f in os.listdir(DATA_DIR) if f.endswith(".db"))


def _budget_query(con, sql, params=(), budget_ms: int = 1500):
    """带时间预算的查询：超时返回 None（不抛异常）。用于 MIN/MAX 这类可能扫全表的操作。"""
    t0 = time.time()

    def _handler():
        return 1 if (time.time() - t0) * 1000 > budget_ms else 0

    try:
        con.set_progress_handler(_handler, 2000)
        return con.execute(sql, params).fetchone()
    except sqlite3.OperationalError as e:  # noqa: PERF203
        if "interrupt" in str(e).lower():
            return None
        raise
    finally:
        try:
            con.set_progress_handler(None, 0)
        except Exception:  # noqa: BLE001
            pass


def _stat1(con, table: str):
    try:
        row = con.execute("SELECT stat FROM sqlite_stat1 WHERE tbl=? ORDER BY idx='' DESC LIMIT 1",
                          (table,)).fetchone()
        if row and row[0]:
            return int(str(row[0]).split()[0])
    except Exception:  # noqa: BLE001
        pass
    return None


# ─────────────────────── 行数缓存（慢查询的唯一出口） ───────────────────────
def _load_row_cache() -> dict:
    try:
        return json.load(open(ROW_CACHE, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_row_cache(cache: dict):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = ROW_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    # Windows 上 os.replace 偶尔被索引/杀软短暂占用 → 重试，最后退化为直接写
    for _ in range(3):
        try:
            os.replace(tmp, ROW_CACHE)
            return
        except PermissionError:
            time.sleep(0.2)
    try:
        with open(ROW_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        if os.path.exists(tmp):
            os.remove(tmp)
    except Exception:  # noqa: BLE001
        pass


def _count_worker(tasks: list[tuple[str, str]]):
    """后台逐个 COUNT(*) 并写缓存。tasks=[(db, table)]"""
    cache = _load_row_cache()
    for db, table in tasks:
        path = os.path.join(DATA_DIR, db)
        if not os.path.exists(path):
            continue
        try:
            con = _connect(path)
            t0 = time.time()
            n = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            con.close()
            cache[f"{db}::{table}"] = {"rows": n, "approx": False,
                                       "at": datetime.now().isoformat(timespec="seconds"),
                                       "ms": int((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            cache[f"{db}::{table}"] = {"rows": None, "error": str(e)[:120],
                                       "at": datetime.now().isoformat(timespec="seconds")}
        _save_row_cache(cache)
    with _count_lock:
        _counting["on"] = False
    _refresh_async_inventory()


def _fill_counts_async(tasks: list[tuple[str, str]]):
    if not tasks:
        return
    with _count_lock:
        if _counting["on"]:
            return
        _counting["on"] = True
    threading.Thread(target=_count_worker, args=(tasks,), daemon=True,
                     name="datahub-count").start()


def _rows_for(con, db: str, table: str, kind: str, cache: dict):
    """返回 (rows, approx, pending)。stat1 > 持久缓存 > MAX(rowid) 估算 > 排队后台 COUNT。

    MAX(rowid) 是 O(1)（SQLite 直接读最后一页），对"只追加"的表（kline/notice/minute）
    与 COUNT(*) 基本相等，用来给大表一个即时数字；真正的精确值由后台线程补。

    2026-11-05 修正：小表（<= SMALL_EXACT_LIMIT 行）直接精确 COUNT。
    背景：INSERT OR REPLACE 会造成 rowid 空洞，`bond_index` 实际 21,762 行但
    `MAX(rowid)`=102,560（多次全量替换后），页面上因此显示虚高 5 倍；
    而 20 万行以内 COUNT(*) 只要几毫秒，没必要用估算。
    """
    if kind == "view":
        return None, False, False        # view 在外层用年表汇总
    limit = SMALL_EXACT_LIMIT

    def _exact():
        try:
            return int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]), False, False
        except Exception:  # noqa: BLE001
            return None
    est = _stat1(con, table)
    if est is not None:
        if est <= limit:
            got = _exact()
            if got:
                return got
        return est, True, False
    hit = cache.get(f"{db}::{table}")
    if hit and hit.get("at"):
        try:
            age = time.time() - datetime.fromisoformat(hit["at"]).timestamp()
        except Exception:  # noqa: BLE001
            age = 10 ** 9
        if hit.get("rows") is not None and age < ROW_TTL:
            return hit["rows"], bool(hit.get("approx")), False
    try:
        r = con.execute(f'SELECT MAX(rowid) FROM "{table}"').fetchone()   # O(1)
        if r and r[0]:
            val = int(r[0])
            if val <= limit:
                got = _exact()
                if got:
                    return got
            return val, True, True     # 估算值 + 仍排队精确 COUNT
    except Exception:  # noqa: BLE001
        pass
    return None, False, True


def _columns(con, table: str) -> list[str]:
    try:
        return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    except Exception:  # noqa: BLE001
        return []


def _label_for(table: str) -> str:
    m = re.match(r"^kline_(\d{4})$", table)
    if m:
        return f"日K({m.group(1)})"
    return TABLE_LABELS.get(table, table)


def _norm_date(v) -> str | None:
    if v is None:
        return None
    s = str(v)
    if re.match(r"^\d{8}$", s):
        return s
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10].replace("-", "")
    if re.match(r"^\d{12,14}$", s):      # 202610301500
        return s[:8]
    return None


def _trade_dates(limit: int = 60) -> list[str]:
    p = os.path.join(DATA_DIR, "kline.db")
    if not os.path.exists(p):
        return []
    try:
        con = _connect(p)
        rows = con.execute("SELECT date FROM trade_day ORDER BY date DESC LIMIT ?", (limit,)).fetchall()
        con.close()
        out = []
        for (d,) in rows:
            n = _norm_date(d)
            if n:
                out.append(n)
        return list(reversed(out))
    except Exception:  # noqa: BLE001
        return []


def _freshness(latest: str | None, tdates: list[str]) -> dict:
    if not latest or not tdates:
        return {"status": "unknown", "lag": None}
    last = tdates[-1]
    if latest >= last:
        return {"status": "fresh", "lag": 0}
    if latest in tdates:
        return {"status": "stale", "lag": len(tdates) - 1 - tdates.index(latest)}
    try:
        lag_days = (datetime.strptime(last, "%Y%m%d") - datetime.strptime(latest, "%Y%m%d")).days
        return {"status": "stale" if lag_days <= 7 else "missing", "lag": lag_days,
                "lag_unit": "day"}
    except Exception:  # noqa: BLE001
        return {"status": "unknown", "lag": None}


# ───────────────────────────── 扫描 ─────────────────────────────
def _scan_db(db: str, tdates: list[str], cache: dict, pending: list) -> dict:
    path = os.path.join(DATA_DIR, db)
    meta = DB_META.get(db, {"label": db, "category": "trade", "desc": ""})
    info = {"name": db, "label": meta["label"], "category": meta["category"], "desc": meta["desc"],
            "size_mb": round(os.path.getsize(path) / 1048576, 2), "tables": [], "rows": 0,
            "rows_pending": 0}
    try:
        con = _connect(path)
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)[:120]
        return info
    try:
        objs = con.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        year_rows = {}      # name -> (rows, latest)
        year_candidates = []  # (year:int, name, rows) 仅年份分表
        for name, typ in objs:
            if name in SKIP_TABLES or LEGACY_TABLES.match(name):
                continue
            cols = _columns(con, name)
            dcol = None if name in NO_DATE_TABLES else next(
                (c for c in DATE_CANDIDATES if c in cols), None)
            ccol = next((c for c in CODE_CANDIDATES if c in cols), None)
            rows, approx, is_pending = _rows_for(con, db, name, typ, cache)
            earliest = latest = None
            ym = re.match(r"^kline_(\d{4})$", name)
            if ym:
                # 年份分表：日期区间直接由表名推出（省掉 39 次全表 MIN/MAX 扫描，
                # 实测 kline.db 扫描从 34s → 2s）；真实 MAX 只对最新一年查一次（见下）。
                if rows:
                    earliest, latest = f"{ym.group(1)}0101", f"{ym.group(1)}1231"
                year_candidates.append((int(ym.group(1)), name, rows))
            elif dcol and typ != "view":     # view 的 MIN/MAX 会扫全部年表，交给外层汇总
                # MIN(date) 在没有 date 前导索引的表上要反向扫全表，所以大表只求 MAX。
                # 注意**不要**用 set_progress_handler 卡时间预算：每 2000 条 VM 指令回调一次
                # Python 太贵，一张 1377 万行的表会被拖到 >5s 并直接判超时（实测踩过，
                # 结果 fund_flow_daily 的 latest 永久为空）。不带预算反而 1.0s 就跑完。
                try:
                    if rows is None or rows > 1_500_000:
                        r = con.execute(f'SELECT MAX("{dcol}") FROM "{name}"').fetchone()
                        if r:
                            latest = _norm_date(r[0])
                    else:
                        r = con.execute(f'SELECT MIN("{dcol}"), MAX("{dcol}") FROM "{name}"').fetchone()
                        if r:
                            earliest, latest = _norm_date(r[0]), _norm_date(r[1])
                except Exception:  # noqa: BLE001
                    pass
            if ym:
                year_rows[name] = (rows, latest)
            fr = _freshness(latest, tdates) if dcol else {"status": "unknown", "lag": None}
            item = {"name": name, "label": _label_for(name), "kind": typ,
                    "category": TABLE_CATEGORY.get(name, meta["category"]),
                    "rows": rows, "approx": approx, "rows_pending": is_pending,
                    "date_col": dcol, "earliest": earliest, "latest": latest,
                    "freshness": fr}
            info["tables"].append(item)
            if is_pending:
                pending.append((db, name))
        # 年份分表：只对「最新的有数据的年份」查一次真实 MAX，用来定 kline_daily 的新鲜度
        real_latest = None
        for y, yname, yrows in sorted(year_candidates, reverse=True):
            if not yrows:
                continue
            try:
                r = con.execute(f'SELECT MAX(date) FROM "{yname}"').fetchone()
                real_latest = _norm_date(r[0]) if r else None
            except Exception:  # noqa: BLE001
                real_latest = None
            if real_latest:
                for t in info["tables"]:
                    if t["name"] == yname:
                        t["latest"] = real_latest
                        t["freshness"] = _freshness(real_latest, tdates)
                        break
                year_rows[yname] = (yrows, real_latest)
            break
        # kline_daily 是跨年 union view：用年表汇总（避免对 1500 万行 view 做 COUNT）
        if any(t["name"] == "kline_daily" for t in info["tables"]) and year_rows:
            total = sum((v[0] or 0) for v in year_rows.values())
            latest = real_latest or max((v[1] for v in year_rows.values() if v[1]), default=None)
            for t in info["tables"]:
                if t["name"] == "kline_daily":
                    t["rows"] = total or None
                    t["approx"] = True
                    t["latest"] = latest
                    t["rows_pending"] = False
                    if latest and t["date_col"]:
                        t["freshness"] = _freshness(latest, tdates)
                    break
        info["rows"] = sum((t["rows"] or 0) for t in info["tables"] if t["kind"] == "table")
        info["rows_pending"] = sum(1 for t in info["tables"] if t["rows_pending"])
    finally:
        con.close()
    return info


def _build_inventory() -> dict:
    t0 = time.time()
    tdates = _trade_dates()
    cache = _load_row_cache()
    pending: list[tuple[str, str]] = []
    dbs = [_scan_db(db, tdates, cache, pending) for db in _db_files()]
    tables = [dict(t, db=d["name"]) for d in dbs for t in d["tables"]]
    size_mb = round(sum(d["size_mb"] for d in dbs), 1)
    stale = [t for t in tables if t["freshness"]["status"] in ("stale", "missing")]
    # 「数据最新日」只看行情/基本面类真实数据；adj_event 里含未来除权日（如 2026-11-06），
    # 拿它当"最新"会误导，单独给出 future_event_max。
    real = [t for t in tables if not t["name"].startswith("adj_event")]
    fut = [t["latest"] for t in tables if t["name"].startswith("adj_event") and t["latest"]]
    data = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "build_ms": int((time.time() - t0) * 1000),
        "last_trade_date": tdates[-1] if tdates else None,
        "summary": {
            "db_count": len(dbs), "size_mb": size_mb, "table_count": len(tables),
            "total_rows": sum(d["rows"] for d in dbs),
            "stale_count": len(stale),
            "rows_pending": sum(d["rows_pending"] for d in dbs),
            "data_date_min": min([t["earliest"] for t in real if t["earliest"]], default=None),
            "data_date_max": max([t["latest"] for t in real if t["latest"]], default=None),
            "future_event_max": max(fut, default=None),
        },
        "databases": dbs, "tables": tables,
        "recent_trade_dates": tdates[-15:],
    }
    return data, pending


def _write_cache(data: dict):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = INV_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, INV_CACHE)


def _refresh_async_inventory():
    with _refresh_lock:
        if _refreshing["on"]:
            return
        _refreshing["on"] = True

    def _run():
        global _mem_inventory
        try:
            data, pending = _build_inventory()
            _write_cache(data)
            _mem_inventory = data
            if pending:
                _fill_counts_async(pending)
        except Exception:  # noqa: BLE001
            pass
        finally:
            _refreshing["on"] = False

    threading.Thread(target=_run, daemon=True, name="datahub-refresh").start()


def _load_inventory(force: bool = False) -> dict:
    global _mem_inventory
    if force:
        data, pending = _build_inventory()
        _write_cache(data)
        _mem_inventory = data
        if pending:
            _fill_counts_async(pending)
        data["cache_age_s"] = 0
        data["refreshing"] = False
        return data
    if os.path.exists(INV_CACHE):
        age = time.time() - os.path.getmtime(INV_CACHE)
        try:
            data = json.load(open(INV_CACHE, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = None
        if data:
            if age > INV_TTL:
                _refresh_async_inventory()
                data["refreshing"] = True
            else:
                data["refreshing"] = False
            data["cache_age_s"] = int(age)
            _mem_inventory = data
            return data
    # 冷启动：同步构建一次（日期区间走索引，通常 < 3s），行数由后台补
    data, pending = _build_inventory()
    _write_cache(data)
    _mem_inventory = data
    if pending:
        _fill_counts_async(pending)
    data["cache_age_s"] = 0
    data["refreshing"] = bool(pending)
    return data


# ───────────────────────────── 接口 ─────────────────────────────
@bp.route("/inventory", methods=["GET"])
def inventory():
    try:
        return ok(_load_inventory(force=request.args.get("force") == "1"))
    except Exception as e:  # noqa: BLE001
        return err(500, "inventory_failed", str(e)[:200])


@bp.route("/refresh", methods=["POST"])
def refresh():
    _refresh_async_inventory()
    return ok({"queued": True})


@bp.route("/sources", methods=["GET"])
def sources():
    """数据来源清单 + 每种数据的来源路由 + 新鲜度。"""
    try:
        from backend.data_registry import CATEGORIES, DATA_TYPES, SOURCES

        inv = _load_inventory()
        tmap = {(t["db"], t["name"]): t for t in inv["tables"]}
        out_types = []
        for dt in DATA_TYPES:
            tables = []
            for tb in dt.get("tables") or []:
                t = tmap.get((dt["db"], tb))
                if not t:
                    continue
                tables.append({"name": t["name"], "label": t["label"], "rows": t["rows"],
                               "latest": t["latest"], "codes": t.get("codes"),
                               "freshness": t["freshness"]})
            worst = {"status": _pick_worst([t["freshness"]["status"] for t in tables]),
                     "lag": None}
            for t in tables:
                if t["freshness"]["status"] == worst["status"]:
                    worst["lag"] = t["freshness"].get("lag")
                    worst["table"] = t["name"]
                    break
            out_types.append({
                **{k: dt.get(k) for k in ("key", "label", "category", "db", "cadence", "sla")},
                "routes": dt.get("routes") or [],
                "table_stats": tables,
                "freshness": worst or {"status": "unknown", "lag": None},
            })
        return ok({
            "generated_at": inv["generated_at"],
            "last_trade_date": inv.get("last_trade_date"),
            "categories": CATEGORIES,
            "sources": [{**s, "data_types": [d["key"] for d in DATA_TYPES
                                             if any(r["source"] == s["key"] for r in d["routes"])]}
                        for s in SOURCES],
            "data_types": out_types,
        })
    except Exception as e:  # noqa: BLE001
        return err(500, "sources_failed", str(e)[:200])


def _pick_worst(statuses: list[str]) -> str:
    """取一组状态里最差的那个；'unknown' 不参与比较（无日期列的表不该把整类拖成未知）。"""
    real = [s for s in statuses if s != "unknown"]
    if not real:
        return "unknown"
    rank = {"fresh": 0, "stale": 1, "missing": 2}
    return max(real, key=lambda s: rank.get(s, 0))


def _read_json(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _run_history(limit: int = 30):
    p = os.path.join(LOG_DIR, "update_daily_exitcodes.log")
    if not os.path.exists(p):
        return []
    try:
        return open(p, encoding="utf-8", errors="replace").read().strip().splitlines()[-limit:]
    except Exception:  # noqa: BLE001
        return []


def _notifications(limit: int = 8):
    data = _read_json(os.path.join(DATA_DIR, "notifications.json"))
    if not data:
        return []
    arr = data if isinstance(data, list) else (data.get("items") or [])
    return arr[-limit:]


@bp.route("/pipeline", methods=["GET"])
def pipeline():
    """管线步骤 + 最近运行 + 定时任务 + 各步数据新鲜度。"""
    try:
        from backend.data_registry import (CATEGORIES, DATA_TYPES, PIPELINE, SCHEDULES,
                                          source_index)
        inv = _load_inventory()
        tmap = {(t["db"], t["name"]): t for t in inv["tables"]}
        dtmap = {d["key"]: d for d in DATA_TYPES}
        sidx = source_index()
        marker = _read_json(os.path.join(DATA_DIR, "update_marker.json")) or {}
        run_steps = marker.get("steps") or {}
        rank = {"fresh": 0, "unknown": 1, "stale": 2, "missing": 3}

        steps = []
        for i, st in enumerate(PIPELINE, 1):
            fresh = []
            for dk in st.get("data_types") or []:
                dt = dtmap.get(dk)
                if not dt:
                    continue
                for tb in dt.get("tables") or []:
                    t = tmap.get((dt["db"], tb))
                    if t:
                        fresh.append({"data_type": dk, "table": tb, "latest": t["latest"],
                                      "status": t["freshness"]["status"],
                                      "lag": t["freshness"].get("lag")})
            worst = _pick_worst([f["status"] for f in fresh])
            last_run = run_steps.get(st["id"])
            if last_run is None:
                for k, v in run_steps.items():
                    if k == st["id"] or str(k) in st["id"] or st["id"] in str(k):
                        last_run = v
                        break
            steps.append({
                "id": st["id"], "order": i, "label": st["label"],
                "sources": [sidx.get(s, {"key": s, "name": s}) for s in st.get("sources") or []],
                "data_types": [{f: dtmap[dk].get(f) for f in ("key", "label", "category")}
                               for dk in (st.get("data_types") or []) if dk in dtmap],
                "tables": st.get("tables") or [],
                "expect_secs": st.get("expect_secs"),
                "critical": bool(st.get("critical")),
                "note": st.get("note") or "",
                "freshness": worst,
                "table_freshness": fresh,
                "last_run": last_run,
            })

        return ok({
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "last_trade_date": inv.get("last_trade_date"),
            "categories": CATEGORIES,
            "steps": steps,
            "run": {
                "started": marker.get("started"), "finished": marker.get("finished"),
                "elapsed": marker.get("elapsed"), "ok": marker.get("ok"),
                "state": marker.get("_run_state"), "pid": marker.get("_pid"),
                "skipped": marker.get("skipped"), "error": marker.get("error"),
                "mem": marker.get("_mem_start"),
            },
            "history": _run_history(),
            "schedules": SCHEDULES,
            "notifications": _notifications(),
            "summary": {
                "step_count": len(steps),
                "fresh": sum(1 for s in steps if s["freshness"] == "fresh"),
                "stale": sum(1 for s in steps if s["freshness"] == "stale"),
                "missing": sum(1 for s in steps if s["freshness"] == "missing"),
                "unknown": sum(1 for s in steps if s["freshness"] == "unknown"),
            },
        })
    except Exception as e:  # noqa: BLE001
        return err(500, "pipeline_failed", str(e)[:200])


@bp.route("/table/<db>/<name>", methods=["GET"])
def table_detail(db: str, name: str):
    """单表详情：列、样本行、区间、行数（抽屉里看结构用）。"""
    safe = os.path.basename(db)
    if safe not in _db_files():
        return err(404, "db_not_found", f"没有这个库: {safe}")
    try:
        con = _connect(os.path.join(DATA_DIR, safe))
    except Exception as e:  # noqa: BLE001
        return err(500, "db_open_failed", str(e)[:200])
    try:
        cols = con.execute(f'PRAGMA table_info("{name}")').fetchall()
        if not cols:
            return err(404, "table_not_found", f"{safe} 里没有表 {name}")
        colinfo = [{"name": c[1], "type": c[2], "pk": bool(c[5])} for c in cols]
        names = [c["name"] for c in colinfo]
        dcol = next((c for c in DATE_CANDIDATES if c in names), None)
        cache = _load_row_cache()
        rows, approx, pending = _rows_for(con, safe, name, "table", cache)
        if rows is None:
            hit = _budget_query(con, f'SELECT COUNT(*) FROM "{name}"', budget_ms=3000)
            if hit:
                rows = hit[0]
                pending = False
        earliest = latest = None
        if dcol:
            r = _budget_query(con, f'SELECT MIN("{dcol}"), MAX("{dcol}") FROM "{name}"', budget_ms=3000)
            if r:
                earliest, latest = _norm_date(r[0]), _norm_date(r[1])
        try:
            sample = con.execute(f'SELECT * FROM "{name}" ORDER BY rowid DESC LIMIT 20').fetchall()
        except Exception:  # noqa: BLE001
            sample = con.execute(f'SELECT * FROM "{name}" LIMIT 20').fetchall()
        return ok({
            "db": safe, "table": name, "columns": colinfo,
            "rows": rows, "approx": approx, "rows_pending": pending, "date_col": dcol,
            "earliest": earliest, "latest": latest,
            "sample": [[str(v)[:160] if v is not None else None for v in row] for row in sample],
        })
    except Exception as e:  # noqa: BLE001
        return err(500, "table_detail_failed", str(e)[:200])
    finally:
        con.close()


# ── ETF 资金看板（data/etf_flow.db，2026-11-07 新增）─────────────────────────
# 复刻「重点ETF资金看板」可公开复刻的部分：成交额 Top20 + 宽基分类。
# 净流入 = 份额变化 × IOPV/收盘（申赎口径近似），免费源无份额历史 → 自 2026-11-06 起累积。
ETF_FLOW_DB = os.path.join(DATA_DIR, "etf_flow.db")
ETF_FLOW_CACHE = os.path.join(CACHE_DIR, "etf_flow.json")
ETF_FLOW_TTL = 300


def _build_etf_flow() -> dict:
    if not os.path.exists(ETF_FLOW_DB):
        return {"available": False, "reason": "etf_flow.db 不存在（先跑 scripts/etf_flow_sync.py）"}
    con = sqlite3.connect(f"file:{ETF_FLOW_DB.replace(os.sep, '/')}?mode=ro", uri=True, timeout=60)
    try:
        d0 = con.execute("SELECT MAX(date) FROM etf_snapshot").fetchone()[0]
        if not d0:
            return {"available": False, "reason": "etf_snapshot 为空"}
        note = con.execute("SELECT v FROM etf_meta WHERE k='note'").fetchone()
        sync = con.execute("SELECT v FROM etf_meta WHERE k='last_sync'").fetchone()
        # 榜单口径对齐机构看板：只取「宽基股票 ETF」（etf_broad_map 命中的），
        # 占比分母 = 这 Top20 的成交额合计（东财/机构看板同口径；货币/债券/QDII/行业主题不参与）。
        cat_map = {r[0]: r[1] for r in con.execute("SELECT code, category FROM etf_broad_map")}
        broad = set(cat_map)
        top = con.execute(
            "SELECT code, name, price, pct, amount, shares FROM etf_snapshot "
            "WHERE date=? AND amount IS NOT NULL AND code IN (%s) "
            "ORDER BY amount DESC LIMIT 20" % ",".join("?" * len(broad)),
            (d0, *sorted(broad))).fetchall() if broad else []
        top_sum = sum(r[4] or 0 for r in top)
        total_amount = con.execute(
            "SELECT SUM(amount) FROM etf_snapshot WHERE date=?", (d0,)).fetchone()[0] or 0.0
        broad_amount = con.execute(
            "SELECT SUM(amount) FROM etf_snapshot WHERE date=? AND code IN (%s)"
            % ",".join("?" * len(broad)), (d0, *sorted(broad))).fetchone()[0] if broad else 0.0
        cnt = con.execute("SELECT COUNT(*) FROM etf_snapshot WHERE date=?", (d0,)).fetchone()[0]
        cat_order = ["沪深300", "中证1000", "中证500", "科创50", "中证A500", "创业板指",
                     "上证50", "其他宽基", "创业板50", "双创50", "中证2000", "国证2000"]
        # 最新日分类聚合（成交额/涨跌幅/数量）
        cats: dict[str, dict] = {}
        for code, name, pct, amount in con.execute(
                "SELECT code, name, pct, amount FROM etf_snapshot WHERE date=?", (d0,)):
            c = cat_map.get(code)
            if not c:
                continue
            st = cats.setdefault(c, {"amount": 0.0, "pcts": [], "count": 0, "flow": 0.0, "flow_n": 0})
            st["amount"] += amount or 0.0
            st["count"] += 1
            if pct is not None:
                st["pcts"].append(pct)
        # 最近 30 个有份额流的日期 → 分类日净流入矩阵
        dates = [r[0] for r in con.execute(
            "SELECT DISTINCT date FROM etf_flow_daily ORDER BY date DESC LIMIT 30").fetchall()]
        dates = sorted(dates)
        flow_map: dict[str, dict[str, float]] = {}
        if dates:
            qs = ",".join("?" * len(dates))
            for code, date, nf in con.execute(
                    f"SELECT code, date, net_flow FROM etf_flow_daily WHERE date IN ({qs})", dates):
                c = cat_map.get(code)
                if c is None or nf is None:
                    continue
                flow_map.setdefault(date, {})
                flow_map[date][c] = flow_map[date].get(c, 0.0) + nf
        matrix = []
        for date in dates:
            cells = {c: round(flow_map.get(date, {}).get(c, 0.0) / 1e8, 2) for c in cat_order}
            cells["合计"] = round(sum(cells.values()), 2)
            matrix.append({"date": date, "cells": cells})
        # 把最新日的净流入并进分类卡片
        latest_flow = flow_map.get(d0, {})
        cat_rows = []
        for c in cat_order:
            st = cats.get(c)
            if not st:
                continue
            cat_rows.append({
                "category": c, "count": st["count"],
                "amount": round(st["amount"] / 1e8, 2),
                "pct_avg": round(sum(st["pcts"]) / len(st["pcts"]), 2) if st["pcts"] else None,
                "net_flow": round(latest_flow[c] / 1e8, 2) if c in latest_flow else None,
            })
        return {
            "available": True,
            "date": d0,
            "synced_at": sync[0] if sync else None,
            "note": note[0] if note else None,
            "summary": {
                "etf_count": cnt,
                "total_amount": round(total_amount / 1e8, 2),
                "broad_amount": round((broad_amount or 0) / 1e8, 2),
                "top20_amount": round(top_sum / 1e8, 2),
                "has_flow": bool(dates),
                "flow_days": len(dates),
            },
            "top20": [{
                "code": r[0], "name": r[1], "price": r[2], "pct": r[3],
                "amount": round((r[4] or 0) / 1e8, 2),
                "ratio": round((r[4] or 0) / top_sum * 100, 2) if top_sum else None,
                "shares": r[5],
            } for r in top],
            "categories": cat_rows,
            "flow_matrix": matrix,
            "flow_categories": cat_order + ["合计"],
        }
    finally:
        con.close()


@bp.route("/etf_flow", methods=["GET"])
def etf_flow():
    """ETF 资金看板数据（成交额 Top20 + 宽基分类 + 申赎口径净流入矩阵）。"""
    try:
        cached = _read_json(ETF_FLOW_CACHE)
        if cached and isinstance(cached, dict) and (time.time() - cached.get("_ts", 0)) < ETF_FLOW_TTL:
            return ok(cached["data"])
        data = _build_etf_flow()
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = ETF_FLOW_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "data": data}, f, ensure_ascii=False)
        os.replace(tmp, ETF_FLOW_CACHE)
        return ok(data)
    except Exception as e:  # noqa: BLE001
        return err(500, "etf_flow_failed", str(e)[:200])
