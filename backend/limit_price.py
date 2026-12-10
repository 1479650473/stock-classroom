# -*- coding: utf-8 -*-
"""涨跌停价的只读派生接口（数据来自 data/kline.db 的 st_history / limit_event）。

设计要点
--------
1. **幅度规则**（交易所）：
   主板(600/601/603/605/000/001/002/003) ±10%，其中 **ST/*ST ±5%**；
   创业板(300/301/302)、科创板(688/689) ±20%；
   北交所(920/430/830/870) ±30%。
2. **价格公式**：`limit = round2(prev_close × (1 ± rate))`，四舍五入到分（半进）。
   注意：回测里若用 qfq 序列，除权日的"前收盘"与交易所口径不同 →
   除权日附近请使用 `limit_event` 表（已按当时口径落库），不要自己现算。
3. **判断是否涨跌停**：直接查 `limit_event`（只存触及过涨跌停的股票日，表很小），
   不要对全表实时算——那样每次都要 LAG 全历史。

用法
----
    from backend.limit_price import limit_prices, load_events, annotate

    con = sqlite3.connect('data/kline.db')
    ev = load_events(con, start='20260101', end='20261023')     # DataFrame
    df = annotate(df, con)      # 给 df(code,date) 加 is_limit_up/is_limit_down/is_limit_up_open
"""
from __future__ import annotations

import os
import sqlite3

MAINBOARD = ("600", "601", "603", "605", "000", "001", "002", "003")
CHINEXT_STAR = ("300", "301", "302", "688", "689")
BSE = ("920", "430", "830", "870")

DEFAULT_RATE = {
    "mainboard": 0.10,
    "chinext_star": 0.20,
    "bse": 0.30,
    "mainboard_st": 0.05,
}

DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "kline.db")


def round2_half_up(x: float) -> float:
    """四舍五入到分（半进，不是 Python 的银行家舍入）。"""
    return int(x * 100 + 0.5 + 1e-9) / 100.0


def board_of(code: str) -> str:
    p = code[:3]
    if p in BSE:
        return "bse"
    if p in CHINEXT_STAR:
        return "chinext_star"
    return "mainboard"


def rate_of(code: str, is_st: bool = False) -> float:
    """默认幅度（不查库）。主板 ST 返回 0.05。"""
    if board_of(code) == "mainboard" and is_st:
        return DEFAULT_RATE["mainboard_st"]
    return DEFAULT_RATE[board_of(code)]


def limit_prices(prev_close: float, rate: float):
    """返回 (涨停价, 跌停价)。"""
    return round2_half_up(prev_close * (1 + rate)), round2_half_up(prev_close * (1 - rate))


def _connect(db=None):
    db = db or DEFAULT_DB
    p = os.path.abspath(db).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=60)


def st_intervals(con, code: str):
    """某只票的 ST 区间列表 [(start, end)]。"""
    return con.execute(
        "SELECT start_date, end_date FROM st_history WHERE code=? ORDER BY start_date",
        (code,)).fetchall()


def is_st(con, code: str, date: str) -> bool:
    return con.execute(
        "SELECT COUNT(*) FROM st_history WHERE code=? AND start_date<=? AND end_date>?",
        (code, date, date)).fetchone()[0] > 0


def load_events(con=None, start: str | None = None, end: str | None = None,
                codes=None, direction: str | None = None):
    """读取 limit_event。返回 pandas.DataFrame。"""
    import pandas as pd
    own = con is None
    con = con or _connect()
    sql = ("SELECT code,date,dir,rate,limit_price,prev_close,open_hit,high_hit,close_hit "
           "FROM limit_event WHERE 1=1")
    args = []
    if start:
        sql += " AND date>=?"
        args.append(start)
    if end:
        sql += " AND date<=?"
        args.append(end)
    if direction:
        sql += " AND dir=?"
        args.append(direction)
    if codes:
        codes = list(codes)
        sql += f" AND code IN ({','.join('?' * len(codes))})"
        args.extend(codes)
    df = pd.read_sql_query(sql, con, params=args)
    if own:
        con.close()
    return df


def is_limit(con, code: str, date: str, direction: str = "up", mode: str = "close") -> bool:
    """某票某日是否涨/跌停。mode: close(收盘封板) / high(盘中触及) / open(开盘即封)。"""
    col = {"close": "close_hit", "high": "high_hit", "open": "open_hit"}.get(mode, "close_hit")
    r = con.execute(
        f"SELECT {col} FROM limit_event WHERE code=? AND date=? AND dir=?",
        (code, date, direction)).fetchone()
    return bool(r and r[0])


def annotate(df, con=None, date_col: str = "date", code_col: str = "code",
             prefix: str = ""):
    """给 (code,date) 的 DataFrame 打上涨跌停标记列（原地不动，返回新 df）。

    新增列：{prefix}is_limit_up / is_limit_down（收盘封板）、
            {prefix}is_limit_up_open（开盘即涨停 → 回测不可买入）
    """
    import pandas as pd
    own = con is None
    con = con or _connect()

    def fetch(lo, hi):
        return con.execute(
            "SELECT code,date,dir,open_hit,close_hit FROM limit_event WHERE date>=? AND date<=?",
            (lo, hi)).fetchall()

    out = df.copy()
    dates = sorted({str(d) for d in out[date_col]})
    if not dates:
        return out
    rows = fetch(dates[0], dates[-1])
    up, dn, up_open = set(), set(), set()
    for code, d, dr, oh, ch in rows:
        if dr == "up":
            if ch:
                up.add((code, d))
            if oh:
                up_open.add((code, d))
        elif ch:
            dn.add((code, d))
    keys = list(zip(out[code_col].astype(str), out[date_col].astype(str)))
    out[f"{prefix}is_limit_up"] = [k in up for k in keys]
    out[f"{prefix}is_limit_down"] = [k in dn for k in keys]
    out[f"{prefix}is_limit_up_open"] = [k in up_open for k in keys]
    if own:
        con.close()
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="涨跌停派生接口自检")
    ap.add_argument("--code", default="600519")
    ap.add_argument("--date", default=None)
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    con = _connect(a.db)
    print("ST 区间:", st_intervals(con, a.code) or "无")
    for code, rate in ((a.code, rate_of(a.code)), (a.code, rate_of(a.code, True))):
        print(f"  rate={rate}: 前收 10.00 -> {limit_prices(10.00, rate)}")
    if a.date:
        print(f"  {a.code} {a.date}: ST={is_st(con, a.code, a.date)} "
              f"涨停={is_limit(con, a.code, a.date, 'up')} 跌停={is_limit(con, a.code, a.date, 'down')}")
    print("limit_event 行数:", con.execute("SELECT COUNT(*) FROM limit_event").fetchone()[0])
    con.close()
