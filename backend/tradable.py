# -*- coding: utf-8 -*-
"""是否可交易：停牌判定接口（数据来自 data/kline.db 的 suspend_history / trade_day）。

为什么需要
----------
回测里"某只票某天没有 K 线"有两种完全不同的原因：
  ① **停牌** —— 真的不能交易，用收盘价成交是假的；
  ② **抓取失败** —— 数据缺失，不能算成停牌（2026-10-26 kline 只进来 19% 就是这种）。
`suspend_history` 用「K 线缺行 + 全市场完整日门槛」把两者分开：
只有在全市场覆盖率正常的交易日上出现的连续缺失（≥2 日）才算停牌。

用法
----
    from backend.tradable import is_suspended, annotate, suspend_stats

    con = sqlite3.connect('data/kline.db')
    is_suspended(con, '000029', '20180101')        # True（深深房A 长期停牌）
    df = annotate(df, con)                          # 加 is_suspended 列
    suspend_stats(con, '20260101', '20261023')
"""
from __future__ import annotations

import os
import sqlite3

DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "kline.db")


def _connect(db=None):
    db = db or DEFAULT_DB
    p = os.path.abspath(db).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=60)


def is_suspended(con, code: str, date: str) -> bool:
    """某票某日是否停牌。date 支持 20260101 / 2026-01-01。"""
    d = str(date).replace("-", "")[:8]
    return con.execute(
        "SELECT COUNT(*) FROM suspend_history WHERE code=? AND start_date<=? AND end_date>=?",
        (code, d, d)).fetchone()[0] > 0


def is_good_day(con, date: str) -> bool:
    """该交易日全市场行情是否完整（残日返回 False）。残日的数据不可用于决策。"""
    d = str(date).replace("-", "")[:8]
    r = con.execute("SELECT is_good FROM trade_day WHERE date=?", (d,)).fetchone()
    return bool(r and r[0])


def suspend_intervals(con, code: str):
    return con.execute(
        "SELECT start_date, end_date, n_days, confirmed FROM suspend_history "
        "WHERE code=? ORDER BY start_date", (code,)).fetchall()


def suspend_stats(con, start: str = "20160101", end: str = "99999999") -> dict:
    """区间内每日停牌家数序列 + 概况。"""
    rows = con.execute(
        "SELECT start_date, end_date FROM suspend_history "
        "WHERE end_date>=? AND start_date<=?", (start, end)).fetchall()
    return {"intervals": len(rows), "start": start, "end": end}


def annotate(df, con=None, date_col: str = "date", code_col: str = "code",
             prefix: str = "", mark_bad_day: bool = True):
    """给 (code,date) DataFrame 加 `{prefix}is_suspended`；可选 `{prefix}is_bad_day`。

    注意：`is_bad_day` 为 True 的行说明**当天全市场行情残缺**（如 2026-10-26），
    这些样本在训练/回测里应当整日剔除，而不是当停牌。
    """
    own = con is None
    con = con or _connect()
    out = df.copy()
    keys = list(zip(out[code_col].astype(str), out[date_col].astype(str).str.replace("-", "").str[:8]))
    if not keys:
        return out
    lo = min(k[1] for k in keys)
    hi = max(k[1] for k in keys)
    bad_days = set()
    if mark_bad_day:
        bad_days = {r[0] for r in con.execute(
            "SELECT date FROM trade_day WHERE is_good=0 AND date BETWEEN ? AND ?", (lo, hi))}
    rows = con.execute(
        "SELECT code, start_date, end_date FROM suspend_history "
        "WHERE end_date>=? AND start_date<=?", (lo, hi)).fetchall()
    spans = {}
    for code, s, e in rows:
        spans.setdefault(code, []).append((s, e))

    def hit(code, d):
        for s, e in spans.get(code, ()):
            if s <= d <= e:
                return True
        return False

    out[f"{prefix}is_suspended"] = [hit(c, d) for c, d in keys]
    if mark_bad_day:
        out[f"{prefix}is_bad_day"] = [d in bad_days for _, d in keys]
    if own:
        con.close()
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="停牌判定自检")
    ap.add_argument("--code", default="000029")
    ap.add_argument("--date", default="20180101")
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    con = _connect(a.db)
    print(f"{a.code} {a.date}: 停牌={is_suspended(con, a.code, a.date)} "
          f"| 完整日={is_good_day(con, a.date)}")
    print("  区间:", suspend_intervals(con, a.code))
    print("  总区间数:", con.execute("SELECT COUNT(*) FROM suspend_history").fetchone()[0],
          "| 残日天数:", con.execute("SELECT COUNT(*) FROM trade_day WHERE is_good=0").fetchone()[0])
    con.close()
