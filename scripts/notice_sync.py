# -*- coding: utf-8 -*-
"""公告库同步（stock-classroom 主库数据源之一）。

数据：东财全市场公告（akshare `stock_notice_report`），落库 data/notices.db。
表：
    notices(date, code, name, title, type, url)  PK(date, code, title)
    fetch_log(date, n)                           PK(date)

策略：
    * 只补「fetch_log 里没有的日期」，幂等（INSERT OR IGNORE）。
    * 默认回看 --lookback 天（默认 20），只跑工作日（接口对周末返回空）。
    * 一天一次请求；失败重试 3 次，仍失败则跳过并记日志（不阻塞整体）。
    * 每次退出码：0=全部成功或无事可做；1=有日期失败。

用法:
    .\\.update-venv\\Scripts\\python.exe scripts\\notice_sync.py
    .\\.update-venv\\Scripts\\python.exe scripts\\notice_sync.py --lookback 60
    .\\.update-venv\\Scripts\\python.exe scripts\\notice_sync.py --start 2016-01-01 --end 2026-10-23
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "notices.db")
LOGDIR = os.path.join(ROOT, "data", "logs")
LOG = os.path.join(LOGDIR, "notices_sync.log")

DDL = [
    """CREATE TABLE IF NOT EXISTS notices (
        date TEXT, code TEXT, name TEXT, title TEXT, type TEXT, url TEXT,
        PRIMARY KEY (date, code, title))""",
    "CREATE TABLE IF NOT EXISTS fetch_log (date TEXT PRIMARY KEY, n INT)",
]


def log(msg: str) -> None:
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}'
    print(line, flush=True)
    os.makedirs(LOGDIR, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback", type=int, default=20, help="回看天数（默认 20）")
    ap.add_argument("--start", default=None, help="起始日 YYYY-MM-DD（给了就忽略 lookback）")
    ap.add_argument("--end", default=None, help="结束日 YYYY-MM-DD（默认今天）")
    ap.add_argument("--sleep", type=float, default=0.3)
    a = ap.parse_args()

    try:
        import akshare as ak
    except Exception as e:  # noqa: BLE001
        log(f"FATAL: 无法 import akshare: {e}")
        return 1

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    con = sqlite3.connect(DB, timeout=180)
    for d in DDL:
        con.execute(d)
    con.commit()

    # 交易日历：只对交易日发起请求，避免把节假日当成"抓取失败"
    cal_path = os.path.join(ROOT, "data", "trade_calendar.json")
    cal = None
    if os.path.exists(cal_path):
        try:
            cal = {str(x).replace("-", "") for x in json.load(open(cal_path, encoding="utf-8"))}
        except Exception as e:  # noqa: BLE001
            log(f"WARN: 交易日历读取失败，退化为只跳周末: {e}")

    done = {r[0] for r in con.execute("SELECT date FROM fetch_log")}
    end = datetime.strptime(a.end, "%Y-%m-%d") if a.end else datetime.now()
    start = (datetime.strptime(a.start, "%Y-%m-%d") if a.start
             else end - timedelta(days=a.lookback))
    log(f"公告同步 {start:%Y-%m-%d} ~ {end:%Y-%m-%d} | 库内已有 {len(done)} 天 | DB={DB}")

    total_new, n_days, failed = 0, 0, []
    d = start
    while d <= end:
        ds = d.strftime("%Y%m%d")
        if ds in done:
            d += timedelta(days=1)
            continue
        if cal is not None and ds not in cal:
            d += timedelta(days=1)          # 非交易日，静默跳过
            continue
        if cal is None and d.weekday() >= 5:
            d += timedelta(days=1)
            continue
        df, err = None, None
        for _ in range(3):
            try:
                df = ak.stock_notice_report(symbol="全部", date=ds)
                break
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(2)
        if df is None:
            failed.append((ds, str(err)[:80]))
            log(f"  {ds} FAIL {str(err)[:80]}")
            d += timedelta(days=1)
            continue
        if len(df) > 0:
            rows = [(ds, str(r["代码"]).zfill(6), str(r["名称"]), str(r["公告标题"])[:200],
                     str(r["公告类型"])[:50], str(r["网址"])[:300]) for _, r in df.iterrows()]
            con.executemany("INSERT OR IGNORE INTO notices VALUES (?,?,?,?,?,?)", rows)
            con.execute("INSERT OR REPLACE INTO fetch_log VALUES (?,?)", (ds, len(rows)))
            con.commit()
            total_new += len(rows)
        else:
            con.execute("INSERT OR REPLACE INTO fetch_log VALUES (?,0)", (ds,))
            con.commit()
        n_days += 1
        time.sleep(a.sleep)
        d += timedelta(days=1)

    n_total = con.execute("SELECT COUNT(*) FROM notices").fetchone()[0]
    n_days2 = con.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0]
    mx = con.execute("SELECT MAX(date) FROM notices").fetchone()[0]
    con.close()
    log(f"完成: 本次新增 {total_new:,} | 库内合计 {n_total:,} 条 | 覆盖 {n_days2} 天 | 最新 {mx} | "
        f"处理 {n_days} 天 | 失败 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
