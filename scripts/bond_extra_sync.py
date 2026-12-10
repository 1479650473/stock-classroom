# -*- coding: utf-8 -*-
"""债券周边数据接入：国债期货主连 + 中债收益率曲线 + 公募 REITs → bond.db。

## 为什么加
现有债券层只有：可转债（bond_list/bond_daily）+ 4 条债券指数 + 自建二级债基指数。
缺三类**新的数据类型**：
1. **国债期货**（T/TF/TS/TL 主连）—— 利率交易最直接的先行指标，且能算 IRR/基差；
2. **中债收益率曲线**（多期限：3M~30Y，多个券种曲线）—— 比 macro.db 的单点 `cn10y` 信息量大得多，
   可算期限利差、信用利差、骑乘收益；
3. **公募 REITs**（~100 只）—— 全新资产类别，与债券同属"类固收"。

## 数据源（2026-11-05 实测，akshare 1.18.64）
| 数据 | 接口 | 实测 |
|---|---|---|
| 国债期货主连 | `futures_zh_daily_sina(T0/TF0/TS0/TL0)` | 2,377/2,377/1,991/857 行，最新 2026-11-05 |
| 中债收益率曲线 | `bond_china_yield(start_date, end_date)` | 同一年内区间可用（2026 全年 624 行/11s）；**跨年区间返回 0 行** → 按年分块 |
| REITs 实时 | `reits_realtime_em()` | 100 行 × 12 列 |
| REITs 历史 | `reits_hist_em(code)` | 例如 508000 1,303 行（2021-06 起），0.9s/只 |

## 表（data/bond.db）
- `bond_futures_daily(code,date,open,high,low,close,volume,hold,settle)`
- `bond_yield_curve(curve,date,m3,m6,y1,y3,y5,y7,y10,y30)` —— 日期为 YYYYMMDD，缺失期限为 NULL
- `reits_list(code,name,updated_at)`
- `reits_daily(code,date,open,high,low,close,volume,amount)`

用法：
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_extra_sync.py --mode daily    # ~15s
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_extra_sync.py --mode full     # ~4min（含 REITs 全历史）
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOND_DB = os.path.join(ROOT, "data", "bond.db")
LOGDIR = os.path.join(ROOT, "data", "logs")
FUTURES = {"T0": "十年国债主连", "TF0": "五年国债主连", "TS0": "二年国债主连", "TL0": "三十年国债主连"}
YIELD_START_YEAR = 2016

DDL = [
    """CREATE TABLE IF NOT EXISTS bond_futures_daily (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, hold REAL, settle REAL, PRIMARY KEY (code, date))""",
    """CREATE TABLE IF NOT EXISTS bond_yield_curve (
        curve TEXT, date TEXT, m3 REAL, m6 REAL, y1 REAL, y3 REAL, y5 REAL, y7 REAL, y10 REAL, y30 REAL,
        PRIMARY KEY (curve, date))""",
    "CREATE INDEX IF NOT EXISTS idx_yield_date ON bond_yield_curve(date)",
    """CREATE TABLE IF NOT EXISTS reits_list (
        code TEXT PRIMARY KEY, name TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS reits_daily (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL, PRIMARY KEY (code, date))""",
]
TENORS = [("3月", "m3"), ("6月", "m6"), ("1年", "y1"), ("3年", "y3"),
          ("5年", "y5"), ("7年", "y7"), ("10年", "y10"), ("30年", "y30")]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "bond_extra.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def num(v):
    try:
        if v is None or v == "" or (isinstance(v, float) and v != v):  # NaN
            return None
        return float(v)
    except Exception:  # noqa: BLE001
        return None


def d8(v) -> str:
    return str(v).replace("-", "")[:8]


# ─────────────────────── 1. 国债期货 ───────────────────────
def sync_futures(con) -> dict:
    import akshare as ak
    total = 0
    for code, name in FUTURES.items():
        try:
            df = ak.futures_zh_daily_sina(symbol=code)
            rows = [(code, d8(r["date"]), num(r["open"]), num(r["high"]), num(r["low"]),
                     num(r["close"]), num(r["volume"]), num(r["hold"]), num(r["settle"]))
                    for _, r in df.iterrows()]
            con.executemany(
                "INSERT OR REPLACE INTO bond_futures_daily "
                "(code,date,open,high,low,close,volume,hold,settle) VALUES (?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            total += len(rows)
            log(f"期货 {code}({name}): {len(rows)} 行, 最新 {rows[-1][1]}")
        except Exception as e:  # noqa: BLE001
            log(f"!! 期货 {code} 失败: {type(e).__name__}: {str(e)[:120]}")
    return {"futures_rows": total}


# ─────────────────────── 2. 中债收益率曲线 ───────────────────────
def sync_yield(con, start_year: int = YIELD_START_YEAR) -> dict:
    import akshare as ak
    today = datetime.now()
    total = 0
    years = list(range(start_year, today.year + 1))
    for y in years:
        s = f"{y}0101"
        e = f"{y}1231" if y < today.year else today.strftime("%Y%m%d")
        try:
            df = ak.bond_china_yield(start_date=s, end_date=e)
        except Exception as ex:  # noqa: BLE001
            log(f"!! 收益率曲线 {y} 失败: {type(ex).__name__}: {str(ex)[:120]}")
            continue
        if df is None or len(df) == 0:
            log(f"  收益率曲线 {y}: 0 行")
            continue
        rows = []
        for _, r in df.iterrows():
            curve = str(r.get("曲线名称") or "").strip()
            d = d8(r.get("日期"))
            if not curve or d == "nan":
                continue
            vals = [num(r.get(col)) for col, _ in TENORS]
            rows.append((curve, d, *vals))
        con.executemany(
            "INSERT OR REPLACE INTO bond_yield_curve "
            "(curve,date,m3,m6,y1,y3,y5,y7,y10,y30) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        total += len(rows)
        log(f"  收益率曲线 {y}: {len(rows)} 行 ({df['曲线名称'].nunique()} 条曲线)")
    stat = con.execute("SELECT COUNT(*), COUNT(DISTINCT curve), MIN(date), MAX(date) FROM bond_yield_curve").fetchone()
    log(f"收益率曲线合计: {stat[0]} 行 / {stat[1]} 条曲线 / {stat[2]} ~ {stat[3]}")
    return {"yield_rows": total, "yield_curves": stat[1], "yield_latest": stat[3]}


# ─────────────────────── 3. REITs ───────────────────────
def sync_reits_list(con) -> list[tuple[str, str]]:
    import akshare as ak
    df = ak.reits_realtime_em()
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("代码") or "").strip()
        name = str(r.get("名称") or "").strip()
        if len(code) == 6 and code.isdigit():
            rows.append((code, name, now))
    con.executemany("INSERT OR REPLACE INTO reits_list (code,name,updated_at) VALUES (?,?,?)", rows)
    con.commit()
    log(f"REITs 名录: {len(rows)} 只")
    return [(c, n) for c, n, _ in rows]


def sync_reits_daily(con, universe, full: bool) -> dict:
    import akshare as ak
    if full:
        total = 0
        for i, (code, name) in enumerate(universe, 1):
            try:
                df = ak.reits_hist_em(symbol=code)
                if df is None or len(df) == 0:
                    continue
                rows = [(code, d8(r["日期"]), num(r["今开"]), num(r["最高"]), num(r["最低"]),
                         num(r["最新价"]), num(r["成交量"]), num(r["成交额"])) for _, r in df.iterrows()]
                con.executemany(
                    "INSERT OR REPLACE INTO reits_daily (code,date,open,high,low,close,volume,amount) "
                    "VALUES (?,?,?,?,?,?,?,?)", rows)
                con.commit()
                total += len(rows)
                if i % 20 == 0:
                    log(f"  REITs 历史进度 {i}/{len(universe)} rows={total}")
            except Exception as e:  # noqa: BLE001
                log(f"!! REITs {code} 失败: {type(e).__name__}: {str(e)[:100]}")
            time.sleep(0.2)
        stat = con.execute("SELECT COUNT(*), COUNT(DISTINCT code), MAX(date) FROM reits_daily").fetchone()
        log(f"REITs 历史: {stat[0]} 行 / {stat[1]} 只 / 最新 {stat[2]}")
        return {"reits_rows": total, "reits_db": stat[0], "reits_latest": stat[2]}
    # daily：用实时表写当日 bar。
    # 日期口径：用**国债期货最新交易日**作为参照（实时表本身不带日期）。
    # 教训：2026-11-06 00:00 跑时若直接用 datetime.now() 会把 11-05 的收盘价标成 11-06。
    df = ak.reits_realtime_em()
    ref = con.execute("SELECT MAX(date) FROM bond_futures_daily").fetchone()[0]
    today = str(ref)[:8] if ref else datetime.now().strftime("%Y%m%d")
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("代码") or "").strip()
        if len(code) != 6 or not code.isdigit():
            continue
        close = num(r.get("最新价"))
        vol = num(r.get("成交量")) or 0
        if not close or close <= 0 or vol <= 0:
            continue
        rows.append((code, today, num(r.get("开盘价")) or close, num(r.get("最高价")) or close,
                     num(r.get("最低价")) or close, close, vol, num(r.get("成交额"))))
    con.executemany(
        "INSERT OR REPLACE INTO reits_daily (code,date,open,high,low,close,volume,amount) "
        "VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    log(f"REITs 当日 bar: {len(rows)} 只 ({today})")
    return {"reits_today": len(rows)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("daily", "full"), default="daily")
    ap.add_argument("--yield-start-year", type=int, default=YIELD_START_YEAR)
    a = ap.parse_args()
    con = sqlite3.connect(BOND_DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()
    t0 = time.time()
    res = {"mode": a.mode}
    try:
        res.update(sync_futures(con))
        if a.mode == "full":
            res.update(sync_yield(con, a.yield_start_year))
        else:
            res.update(sync_yield(con, datetime.now().year))     # 日常只刷当年
        universe = sync_reits_list(con)
        res.update(sync_reits_daily(con, universe, full=(a.mode == "full")))
        log(f"══ 完成 {res} 耗时 {time.time()-t0:.0f}s ══")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
