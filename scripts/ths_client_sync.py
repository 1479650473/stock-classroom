# -*- coding: utf-8 -*-
r"""同花顺客户端接口数据同步（逆向得到的未公开接口）→ `data/ths_client.db`。

> ⚠️ **风险与合规**：这些接口来自同花顺 PC 客户端逆向（`docs/THS_CLIENT_API.md`），
> 未公开、无文档、无 SLA，可能随时变更或限流；程序化调用可能违反同花顺服务条款。
> **仅用于个人研究/内部实验，不得作为生产数据源，不得对外分发数据。**
> 生产请用官方授权接口（fuyao 等）。

## 同步内容
| 表 | 内容 | 来源接口 |
|---|---|---|
| `ths_popularity_rank` | 人气榜 Top100（rank/market/code/rank_change）| `apiGate.../popularity/v1/get_rank_hundred?type=1` |
| `ths_limit_history` | 涨停/跌停/连板历史（涨跌幅、连板数、封板率、平均换手、次日溢价…）| `client.10jqka.com.cn/lmpstc/stock/historyList` |
| `ths_lhb_list` | 龙虎榜当日名单 | `client.10jqka.com.cn/clientlhb/cjpk/stocklist?date=` |
| `ths_concept` | 概念树（概念名 ↔ 885xxx/886xxx 指数代码 ↔ 父概念）| `basic.../concept/v2/open/api/pc_concept/subordinate/v1/total_list` |
| `ths_index_constituents` | 指数成分（沪深300/创业板/深证成指/中证500/中证1000/北证50）| `zx.../globalindex/astock/stocks` |
| `ths_market_event` | 市场事件/两市统计（涨停数、成交额、事件类型）| `client.../lmpstc/marketevent/getEvent` |

## 用法
```bat
.\\`.update-venv...     # 约 10-20s
.\\.update-venv\Scripts\python.exe scripts\ths_client_sync.py --mode full --days 30   # 回填最近 30 个交易日
```
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "ths_client.db")
KLINE = os.path.join(ROOT, "data", "kline.db")
LOGDIR = os.path.join(ROOT, "data", "logs")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "http://www.10jqka.com.cn/",
    "Accept": "*/*",
}
SLEEP = 0.6
INDEX_LIST = [
    ("399300", "33", "沪深300"),
    ("399006", "33", "创业板指"),
    ("399001", "33", "深证成指"),
    ("399905", "33", "中证500"),
    ("399852", "33", "中证1000"),
    ("899050", "33", "北证50"),
]

DDL = [
    """CREATE TABLE IF NOT EXISTS ths_meta (k TEXT PRIMARY KEY, v TEXT)""",
    """CREATE TABLE IF NOT EXISTS ths_popularity_rank (
        date TEXT, rank_type INTEGER, rank INTEGER, market TEXT, code TEXT, rank_change INTEGER,
        PRIMARY KEY (date, rank_type, rank))""",
    """CREATE TABLE IF NOT EXISTS ths_limit_history (
        date TEXT, list_type TEXT, code TEXT, name TEXT,
        gains REAL, price REAL, board_count REAL, close_ratio REAL, avg_turnover_rate REAL,
        avg_next_gains REAL, next_high_open_rate REAL, next_high_close_rate REAL,
        start_date TEXT, end_date TEXT, stock_interval_gains REAL, index_interval_gains REAL,
        continuous TEXT, as_of_day_limit_up REAL,
        PRIMARY KEY (date, list_type, code))""",
    "CREATE INDEX IF NOT EXISTS idx_ths_limit_code ON ths_limit_history(code)",
    """CREATE TABLE IF NOT EXISTS ths_lhb_list (
        date TEXT, code TEXT, name TEXT, PRIMARY KEY (date, code))""",
    """CREATE TABLE IF NOT EXISTS ths_concept (
        concept_name TEXT PRIMARY KEY, index_code TEXT, market_id TEXT, degree TEXT,
        concept_degree TEXT, parent TEXT, level INTEGER, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS ths_index_constituents (
        index_code TEXT, market TEXT, index_name TEXT, code TEXT, code_market TEXT,
        updated_at TEXT, PRIMARY KEY (index_code, market, code))""",
    """CREATE TABLE IF NOT EXISTS ths_market_event (
        date TEXT PRIMARY KEY, next_date TEXT, ssec_open_gain REAL, ssec_close_gain REAL,
        limitup_num INTEGER, limitdown_num INTEGER, volume TEXT, turnover TEXT,
        event_type TEXT, title TEXT, url TEXT)""",
]

S = requests.Session()
S.headers.update(HEADERS)
_last = [0.0]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "ths_client.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def get(url: str, params: dict | None = None, retries: int = 3):
    wait = SLEEP - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    for i in range(retries):
        try:
            r = S.get(url, params=params, timeout=20)
            if r.status_code == 200:
                try:
                    return r.json()
                except Exception:  # noqa: BLE001
                    return {"_raw": r.text}
            if r.status_code >= 500:
                time.sleep(1.5 * (i + 1))
                continue
            return None
        except Exception:  # noqa: BLE001
            time.sleep(1.5 * (i + 1))
    return None


def latest_trade_date() -> str:
    try:
        con = sqlite3.connect(f"file:{KLINE.replace(os.sep, '/')}?mode=ro", uri=True, timeout=30)
        row = con.execute(
            "SELECT MAX(date) FROM trade_day WHERE is_good=1 AND date<=?",
            (datetime.now().strftime("%Y%m%d"),)).fetchone()
        con.close()
        if row and row[0]:
            return f"{row[0][:4]}-{row[0][4:6]}-{row[0][6:8]}"
    except Exception:  # noqa: BLE001
        pass
    return (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")


def sync_popularity(con, date: str) -> int:
    j = get("https://apigate.10jqka.com.cn/d/platform/clientapi/popularity/v1/get_rank_hundred",
            {"type": 1})
    arr = (((j or {}).get("data") or {}).get("rank_top") or [])
    rows = [(date, 1, int(x.get("rank") or 0), str(x.get("market") or ""),
             str(x.get("code") or ""), int(x.get("rank_change") or 0)) for x in arr]
    con.executemany("INSERT OR REPLACE INTO ths_popularity_rank VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    log(f"人气榜: {len(rows)} 条 ({date})")
    return len(rows)


def sync_limit_history(con, date: str) -> int:
    total = 0
    for t in ("limitUp", "limitDown", "continuous"):
        j = get("https://client.10jqka.com.cn/lmpstc/stock/historyList",
                {"startDate": date, "endDate": date, "type": t})
        arr = (j or {}).get("data") or []
        rows = []
        for x in arr:
            rows.append((
                date, t, str(x.get("code") or ""), str(x.get("name") or ""),
                x.get("gains"), x.get("price"), x.get("amount"), x.get("closeRatio"),
                x.get("avgTurnoverRate"), x.get("avgNextGains"),
                x.get("nextHighOpenRate"), x.get("nextHighCloseRate"),
                x.get("startDate"), x.get("endDate"),
                x.get("stockIntervalGains"), x.get("indexIntervalGains"),
                x.get("continuous"), x.get("asOfDayLimitUp"),
            ))
        con.executemany(
            "INSERT OR REPLACE INTO ths_limit_history (date,list_type,code,name,gains,price,"
            "board_count,close_ratio,avg_turnover_rate,avg_next_gains,next_high_open_rate,"
            "next_high_close_rate,start_date,end_date,stock_interval_gains,index_interval_gains,"
            "continuous,as_of_day_limit_up) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        total += len(rows)
        log(f"连板/涨跌停 {t}: {len(rows)} 条 ({date})")
    return total


def sync_lhb(con, date: str) -> int:
    j = get("http://client.10jqka.com.cn/clientlhb/cjpk/stocklist", {"date": date})
    arr = (j or {}).get("data") or []
    rows = [(str(x.get("date") or date), str(x.get("stockCode") or ""),
             str(x.get("stockName") or "")) for x in arr]
    con.executemany("INSERT OR REPLACE INTO ths_lhb_list VALUES (?,?,?)", rows)
    con.commit()
    log(f"龙虎榜名单: {len(rows)} 条 ({date})")
    return len(rows)


def sync_concepts(con) -> int:
    j = get("http://basic.10jqka.com.cn/concept/v2/open/api/pc_concept/subordinate/v1/total_list")
    roots = (j or {}).get("data") or []
    now = datetime.now().isoformat(timespec="seconds")
    rows = []

    def walk(items, parent, level):
        for it in items or []:
            name = str(it.get("concept_name") or "").strip()
            if not name:
                continue
            rows.append((name, str(it.get("index_code") or ""), str(it.get("market_id") or ""),
                         str(it.get("degree") or ""), str(it.get("concept_degree") or ""),
                         parent, level, now))
            walk(it.get("children_concepts"), name, level + 1)

    walk(roots, None, 1)
    con.execute("DELETE FROM ths_concept")
    con.executemany("INSERT OR REPLACE INTO ths_concept VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    log(f"概念树: {len(rows)} 个概念（根 {len(roots)} 个）")
    return len(rows)


def sync_index_constituents(con) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    total = 0
    for code, mkt, name in INDEX_LIST:
        j = get("http://zx.10jqka.com.cn/globalindex/astock/stocks",
                {"indexcode": code, "market": mkt})
        data = (j or {}).get("data") if isinstance(j, dict) else None
        if not data:
            log(f"!! 指数成分 {code}({name}) 为空: {str((j or {}).get('message'))[:60]}")
            continue
        rows = []
        for item in str(data).split("|"):
            if "_" not in item:
                continue
            c, m = item.split("_", 1)
            rows.append((code, mkt, name, c, m, now))
        con.executemany(
            "INSERT OR REPLACE INTO ths_index_constituents "
            "(index_code,market,index_name,code,code_market,updated_at) VALUES (?,?,?,?,?,?)", rows)
        con.commit()
        total += len(rows)
        log(f"指数成分 {code}({name}): {len(rows)} 只")
    return total


def sync_market_event(con, days: int = 10) -> int:
    end = latest_trade_date()
    start = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=days * 2)).strftime("%Y-%m-%d")
    j = get("https://client.10jqka.com.cn/lmpstc/marketevent/getEvent",
            {"start": start, "end": end, "orderby": "date", "order": "desc"})
    arr = (((j or {}).get("data") or {}).get("data") or [])
    rows = [(str(x.get("date") or ""), str(x.get("next") or ""), x.get("ssecOpenGain"),
             x.get("ssecCloseGain"), x.get("limitupNum"), x.get("limitdownNum"),
             str(x.get("volume") or ""), str(x.get("turnover") or ""),
             str(x.get("eventType") or ""), str(x.get("title") or ""), str(x.get("url") or ""))
            for x in arr if x.get("date")]
    con.executemany("INSERT OR REPLACE INTO ths_market_event VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    log(f"市场事件: {len(rows)} 天 ({start}~{end})")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("daily", "full"), default="daily")
    ap.add_argument("--days", type=int, default=30, help="full 模式回填的交易日数")
    ap.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（默认最近交易日）")
    a = ap.parse_args()
    os.makedirs(LOGDIR, exist_ok=True)
    con = sqlite3.connect(DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()
    t0 = time.time()
    try:
        if a.mode == "daily":
            date = a.date or latest_trade_date()
            log(f"══ 同花顺客户端接口同步 daily 日期={date} ══")
            n1 = sync_popularity(con, date)
            n2 = sync_limit_history(con, date)
            n3 = sync_lhb(con, date)
            n4 = sync_market_event(con, days=10)
            n5 = sync_concepts(con)
            n6 = sync_index_constituents(con)
            con.execute("INSERT OR REPLACE INTO ths_meta VALUES ('last_daily', ?)",
                        (datetime.now().isoformat(timespec="seconds"),))
            con.execute("INSERT OR REPLACE INTO ths_meta VALUES ('source_note', ?)",
                        ("同花顺客户端未公开接口（逆向），仅研究用途；不当生产数据源",))
            con.commit()
            log(f"══ daily 完成: 人气{n1} 连板{n2} 龙虎榜{n3} 事件{n4} 概念{n5} 成分{n6} "
                f"耗时 {time.time()-t0:.0f}s ══")
        else:
            date = a.date or latest_trade_date()
            log(f"══ full 回填最近 {a.days} 个交易日（截至 {date}）══")
            kcon = sqlite3.connect(f"file:{KLINE.replace(os.sep, '/')}?mode=ro", uri=True, timeout=30)
            dates = [r[0] for r in kcon.execute(
                "SELECT date FROM trade_day WHERE is_good=1 AND date<=? ORDER BY date DESC LIMIT ?",
                (date.replace("-", ""), a.days)).fetchall()]
            kcon.close()
            total = 0
            for d in sorted(dates):
                ds = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                total += sync_limit_history(con, ds)
            log(f"══ full 完成: 连板/涨跌停 {total} 行，{len(dates)} 个交易日，"
                f"耗时 {time.time()-t0:.0f}s ══")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
