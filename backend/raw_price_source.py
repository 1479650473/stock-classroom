# -*- coding: utf-8 -*-
"""未复权价格 + 公司行为数据源（只读外部数据湖，**绝不写 stock-classroom 的任何表**）。

## 为什么需要这个模块

`stock-classroom/data/kline.db` 的 `kline_daily` 是 **前复权(qfq)** 序列 —— 三个 akshare 行情源
全部写死 `adjust="qfq"`（见 `backend/akshare_source.py`）。qfq 的问题：

1. **价格不是当时可交易的价格** —— 实证：600519 在 2024-06-18 库内 1382.64，真实未复权价 1521.50，
   差 9.1%。用它算成交价、整手金额、涨停价、最低佣金临界点全部失真。
2. **历史会随未来变化** —— 每来一次分红，整条历史序列再乘一个系数。
   "同一 as-of 特征两次计算必须一致"这条不变量永远过不了。
3. **未来信息泄漏** —— 模型看到的是被未来分红修正过的价格。

## 语义分工（治理核心）

| 用途 | 用哪套数据 | 入口 |
|---|---|---|
| 模拟买卖、成交价、涨跌停、申报单位 | **未复权** | 本模块 `get_raw_kline()` |
| 账户持仓、分红送转、最终结算 | **未复权 + 公司行为账本** | 本模块 `get_corporate_actions()` |
| 历史形态特征（必须 as-of） | 未复权原始价，或明确按时点构造的调整特征 | 本模块 + 特征层 |
| K 线视觉展示 | 可继续用 `kline_daily`（前复权） | 现有接口，**但不得用于回测成交** |

**禁止**：用 `kline_daily`（qfq）算任何成交价或结算金额。
**禁止**：把本模块的未复权价直接接到展示层（展示层现有前复权序列是刻意的，视觉上无跳空）。

## 数据来源

`D:\\小光工作区\\projects\\trading-agent\\data-lake\\raw.db`（只读打开，`mode=ro`）：
- `raw_kline`：1,808 万行未复权日线，5,906 只（含 366 只退市股），1990-12-19 ~ 最新
- `dividends`：56,491 行分红送转（含除权除息日）
- `universe` / `name_history`

可用环境变量覆盖：`TRADING_AGENT_RAW_DB`、`TRADING_AGENT_HOME`。
"""
from __future__ import annotations

import os
import sqlite3
from typing import Optional

_DEFAULT_HOME = r"D:\小光工作区\projects\trading-agent"


def _home() -> str:
    return os.environ.get("TRADING_AGENT_HOME") or _DEFAULT_HOME


def raw_db_path() -> str:
    p = os.environ.get("TRADING_AGENT_RAW_DB")
    if p:
        return p
    return os.path.join(_home(), "data-lake", "raw.db")


def available() -> bool:
    """数据湖是否就绪。调用方必须显式处理 False（不要静默回退到前复权数据）。"""
    return os.path.exists(raw_db_path())


def _conn() -> sqlite3.Connection:
    path = raw_db_path()
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"未复权数据湖不存在: {path}\n"
            f"请先运行 trading-agent/scripts/fetch_raw_data.py，或设置 TRADING_AGENT_RAW_DB。\n"
            f"**不要**用 kline_daily 的前复权数据替代。")
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def get_raw_kline(code: str, limit: Optional[int] = None,
                  date_from: Optional[str] = None,
                  date_to: Optional[str] = None) -> list[dict]:
    """未复权日线，按日期升序。

    Returns: [{'date','open','high','low','close','volume','amount','source'}, ...]
    date 为 'YYYYMMDD'。
    """
    code = str(code).zfill(6)
    sql = ("SELECT date,open,high,low,close,volume,amount,source FROM raw_kline "
           "WHERE code=?")
    args: list = [code]
    if date_from:
        sql += " AND date>=?"
        args.append(str(date_from))
    if date_to:
        sql += " AND date<=?"
        args.append(str(date_to))
    sql += " ORDER BY date"
    if limit:
        # 取最近 limit 根：先倒序取再翻正
        sql2 = sql.replace("ORDER BY date", "ORDER BY date DESC LIMIT ?")
        rows = _conn().execute(sql2, args + [int(limit)]).fetchall()
        return [dict(r) for r in reversed(rows)]
    return [dict(r) for r in _conn().execute(sql, args).fetchall()]


def get_corporate_actions(code: str) -> list[dict]:
    """分红送转事件（用于账户事件账本）。

    Returns: [{'ex_date','cash_per_share','bonus_ratio','plan','progress'}, ...]
    `cash_per_share` 已由"每 10 股"换算为"每股"；`bonus_ratio` 为每股送转股数。
    只有除权除息日落在某交易日时，才允许在该日入账。
    """
    code = str(code).zfill(6)
    rows = _conn().execute(
        "SELECT ex_date, cash_ratio, bonus_ratio, plan, progress FROM dividends "
        "WHERE code=? AND ex_date<>'' ORDER BY ex_date", (code,)).fetchall()
    out = []
    for r in rows:
        out.append({
            "ex_date": r["ex_date"],
            "cash_per_share": float(r["cash_ratio"] or 0) / 10.0,
            "bonus_ratio": float(r["bonus_ratio"] or 0) / 10.0,
            "plan": r["plan"] or "",
            "progress": r["progress"] or "",
        })
    return out


def universe(status: Optional[str] = None) -> list[dict]:
    sql = "SELECT code,name,status,delisted_date,board FROM universe"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY code"
    return [dict(r) for r in _conn().execute(sql, args).fetchall()]


_COV_CACHE: dict = {"at": 0.0, "data": None}
_COV_TTL = 300.0


def coverage() -> dict:
    """覆盖度自检（接入前应调用一次，把结果写进审计报告）。

    18M 行的 COUNT(*) 在 SQLite 上要几秒，且被并发训练抢占时会超时 →
    这里加 300s 内存缓存；健康检查不应每次触发全表扫描。
    """
    import time
    if _COV_CACHE["data"] is not None and time.time() - _COV_CACHE["at"] < _COV_TTL:
        return _COV_CACHE["data"]
    if not available():
        return {"available": False, "path": raw_db_path()}
    c = _conn()
    r = c.execute("SELECT COUNT(*) n, COUNT(DISTINCT code) codes, MIN(date) a, MAX(date) b "
                  "FROM raw_kline").fetchone()
    dl = c.execute("""SELECT COUNT(DISTINCT k.code) n FROM raw_kline k
                      JOIN universe u ON u.code=k.code WHERE u.status='delisted'""").fetchone()
    dv = c.execute("SELECT COUNT(*) n, COUNT(DISTINCT code) codes FROM dividends").fetchone()
    out = {
        "available": True,
        "path": raw_db_path(),
        "raw_kline_rows": r["n"], "raw_kline_codes": r["codes"],
        "date_range": [r["a"], r["b"]],
        "delisted_codes_with_price": dl["n"],
        "dividend_rows": dv["n"], "dividend_codes": dv["codes"],
        "adjust": "raw",          # 语义标记：本模块只返回未复权价
        "cached_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _COV_CACHE["at"] = time.time()
    _COV_CACHE["data"] = out
    return out


if __name__ == "__main__":
    import json
    print(json.dumps(coverage(), ensure_ascii=False, indent=1))
    for code in ("600519", "000001"):
        bars = get_raw_kline(code, limit=3)
        print(code, [(b["date"], b["open"], b["close"]) for b in bars])
        print("  公司行为:", get_corporate_actions(code)[-2:])
