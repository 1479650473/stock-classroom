# -*- coding: utf-8 -*-
"""P0-2 派生涨跌停事件表 `limit_event`（主库 data/kline.db）。

幅度规则（交易所）：
  主板(600/601/603/605/000/001/002/003)  ±10% ；其中 **ST/*ST ±5%**
  创业板(300/301/302) / 科创板(688/689)  ±20%
  北交所(920/43x/83x/87x)                ±30%
涨跌停价 = 前收盘 × (1±比例)，四舍五入到分（半进，不是银行家舍入）。

产物：
  limit_event(code, date, dir, rate, limit_price, prev_close,
              open_hit, high_hit, close_hit)
  —— 只存"当天触及过涨/跌停价"的行（全市场约 1~2% 的行），所以表很小。
  判 `is_limit_up(code,date)` 就看这张表有没有 (code,date,'up')。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\derive_limit_events.py --start 2016 --end 2026
  .\\.update-venv\\Scripts\\python.exe scripts\\derive_limit_events.py --repair-market-daily
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")

MAINBOARD = ("600", "601", "603", "605", "000", "001", "002", "003")

# 半进四舍五入到分：floor(x*100+0.5)/100
def _round2(expr: str) -> str:
    return f"CAST({expr}*100 + 0.5000001 AS INTEGER) / 100.0"


RATE_CASE = f"""CASE
    WHEN code LIKE '688%' OR code LIKE '689%' THEN 0.20
    WHEN code LIKE '300%' OR code LIKE '301%' OR code LIKE '302%' THEN 0.20
    WHEN code LIKE '920%' OR code LIKE '430%' OR code LIKE '830%' OR code LIKE '870%' THEN 0.30
    WHEN code IN (SELECT code FROM _st_codes)
         AND EXISTS (SELECT 1 FROM st_history s
                     WHERE s.code = k.code AND k.date >= s.start_date AND k.date < s.end_date)
         THEN 0.05
    ELSE 0.10
  END"""

UP = _round2("pc*(1+rate)")
DN = _round2("pc*(1-rate)")

# 判定口径（关键）：qfq 序列在"2 位小数四舍五入"上和真实除权价错位，
# 早年份累计复权因子 f 远小于 1 时误差被放大 1/f 倍，精确等值比较会大量漏判。
# 正确做法：用**收益率**比较 + 舍入容差 eps = 0.005 元 / 前收盘（收益率口径）。
# 而且涨跌停是"当日收益率上限"，收益率不可能超过它 → 只需单边比较，不会因容差过度误判。
UP_HIT = "high/pc - 1 >= rate - 0.005/pc"
DN_HIT = "low/pc - 1 <= -(rate) + 0.005/pc"
EXACT_UP = "ABS(high-up) < 0.005"
EXACT_DN = "ABS(low-dn) < 0.005"
OPEN_UP = "open/pc - 1 >= rate - 0.005/pc"
OPEN_DN = "open/pc - 1 <= -(rate) + 0.005/pc"
CLOSE_UP = "close/pc - 1 >= rate - 0.005/pc"
CLOSE_DN = "close/pc - 1 <= -(rate) + 0.005/pc"

DDL = [
    """CREATE TABLE IF NOT EXISTS limit_event (
        code TEXT, date TEXT, dir TEXT, rate REAL, limit_price REAL, prev_close REAL,
        open_hit INTEGER, high_hit INTEGER, close_hit INTEGER, exact_hit INTEGER,
        PRIMARY KEY (code, date, dir))""",
    "CREATE INDEX IF NOT EXISTS idx_limit_event_dt ON limit_event(date, dir, close_hit)",
]


def table_exists(con, t) -> bool:
    return con.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()[0] > 0


def year_tables(con):
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'"
    ).fetchall()
    return sorted(int(r[0].split("_")[1]) for r in rows)


def derive_year(con, year: int, prev_year: int | None, replace: bool = True) -> int:
    t = f"kline_{year}"
    if not table_exists(con, t):
        return 0
    if replace:
        con.execute("DELETE FROM limit_event WHERE date LIKE ?", (f"{year}%",))
        con.commit()
    src = f'SELECT code,date,open,high,low,close FROM "{t}"'
    if prev_year and table_exists(con, f"kline_{prev_year}"):
        src = (f'SELECT code,date,open,high,low,close FROM "{t}" UNION ALL '
               f'SELECT code,date,open,high,low,close FROM "kline_{prev_year}" WHERE date IN '
               f'(SELECT DISTINCT date FROM "kline_{prev_year}" ORDER BY date DESC LIMIT 8)')
    sql = f"""
    WITH k AS (
        SELECT code,date,open,high,low,close,
               LAG(close) OVER (PARTITION BY code ORDER BY date) AS pc
        FROM ({src})
        WHERE date LIKE '{year}%'
    ),
    r AS (SELECT *, {RATE_CASE} AS rate FROM k),
    lim AS (
        SELECT code,date,open,high,low,close,pc,rate,{UP} AS up,{DN} AS dn
        FROM r WHERE pc IS NOT NULL AND pc > 0
    )
    INSERT OR REPLACE INTO limit_event
    SELECT code,date,'up',rate,up,pc,
           CASE WHEN {OPEN_UP} THEN 1 ELSE 0 END,
           CASE WHEN {UP_HIT} THEN 1 ELSE 0 END,
           CASE WHEN {CLOSE_UP} THEN 1 ELSE 0 END,
           CASE WHEN {EXACT_UP} THEN 1 ELSE 0 END
    FROM lim WHERE {UP_HIT} AND high>0
    UNION ALL
    SELECT code,date,'down',rate,dn,pc,
           CASE WHEN {OPEN_DN} THEN 1 ELSE 0 END,
           CASE WHEN {DN_HIT} THEN 1 ELSE 0 END,
           CASE WHEN {CLOSE_DN} THEN 1 ELSE 0 END,
           CASE WHEN {EXACT_DN} THEN 1 ELSE 0 END
    FROM lim WHERE {DN_HIT} AND low>0
    """
    con.execute(sql)
    con.commit()
    return con.execute(
        "SELECT COUNT(*) FROM limit_event WHERE date LIKE ?", (f"{year}%",)).fetchone()[0]


def validate(con) -> None:
    print("\n=== 校验：按日「收盘涨停家数」vs market_daily.lu_count ===")
    rows = con.execute("""
        SELECT m.date, m.lu_count, m.ld_count,
               (SELECT COUNT(*) FROM limit_event e WHERE e.date=m.date AND e.dir='up'   AND e.close_hit=1) lu,
               (SELECT COUNT(*) FROM limit_event e WHERE e.date=m.date AND e.dir='down' AND e.close_hit=1) ld
        FROM market_daily m WHERE m.date >= '20160101' ORDER BY m.date
    """).fetchall()
    good = [r for r in rows if (r[1] or 0) > 0 and (r[2] or 0) > 0]
    if not good:
        print("  无可比样本")
        return
    n = len(good)
    mae_lu = sum(abs(r[3] - r[1]) for r in good) / n
    mae_ld = sum(abs(r[4] - r[2]) for r in good) / n
    bias_lu = sum(r[3] - r[1] for r in good) / n
    bias_ld = sum(r[4] - r[2] for r in good) / n
    xs = [r[3] for r in good]; ys = [r[1] for r in good]
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    sx = sum((a - mx) ** 2 for a in xs) ** 0.5
    sy = sum((b - my) ** 2 for b in ys) ** 0.5
    corr = cov / (sx * sy) if sx and sy else 0
    print(f"  可比交易日 {n} 个（market_daily 两列都 >0）")
    print(f"  涨停: 相关 {corr:.4f} | 平均绝对差 {mae_lu:.1f} | 平均偏差(推导-东财) {bias_lu:+.1f}")
    print(f"  跌停: 平均绝对差 {mae_ld:.1f} | 平均偏差 {bias_ld:+.1f}")
    print("  近 10 日明细:")
    for r in rows[-10:]:
        print(f"    {r[0]}  涨停 推导={r[3]:>3} 东财={r[1]:>3}   跌停 推导={r[4]:>3} 东财={r[2]:>3}")
    zeros = con.execute("SELECT COUNT(*) FROM market_daily WHERE date>='20160101' AND lu_count=0").fetchone()[0]
    tot = con.execute("SELECT COUNT(*) FROM market_daily WHERE date>='20160101'").fetchone()[0]
    print(f"\n  market_daily 在 2016 起 lu_count=0 的天数: {zeros}/{tot}（参考口径已损坏，见文档）")


def repair_market_daily(con) -> int:
    """用推导结果修补 market_daily 里 lu_count/ld_count 为 0 或缺失的交易日。"""
    bak = os.path.join(ROOT, "data", "market_daily_bak_limit_repair.json")
    rows = con.execute("""
        SELECT m.date, m.lu_count, m.ld_count,
               (SELECT COUNT(*) FROM limit_event e WHERE e.date=m.date AND e.dir='up'   AND e.close_hit=1),
               (SELECT COUNT(*) FROM limit_event e WHERE e.date=m.date AND e.dir='down' AND e.close_hit=1)
        FROM market_daily m WHERE m.date >= '20160101'
    """).fetchall()
    import json
    with open(bak, "w", encoding="utf-8") as f:
        json.dump([{"date": r[0], "lu": r[1], "ld": r[2]} for r in rows], f, ensure_ascii=False)
    fixed = 0
    for d, lu, ld, dlu, dld in rows:
        new_lu, new_ld = lu, ld
        if (lu or 0) == 0 and dlu > 0:
            new_lu = dlu
        if (ld or 0) == 0 and dld > 0:
            new_ld = dld
        if (new_lu, new_ld) != (lu, ld):
            con.execute("UPDATE market_daily SET lu_count=?, ld_count=? WHERE date=?", (new_lu, new_ld, d))
            fixed += 1
    con.commit()
    print(f"\n  market_daily 修补 {fixed} 天；原值备份 -> {bak}")
    return fixed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=2016)
    ap.add_argument("--end", type=int, default=2026)
    ap.add_argument("--repair-market-daily", action="store_true")
    ap.add_argument("--skip-derive", action="store_true")
    ap.add_argument("--incremental", action="store_true",
                    help="只重建 --start..--end 区间（默认当年），不清空历史 —— 每日刷新用")
    a = ap.parse_args()
    if a.incremental and a.start == 2016 and a.end == 2026:
        from datetime import datetime
        y = datetime.now().year
        a.start = a.end = y

    con = sqlite3.connect(KLINE, timeout=900)
    # 只有"全量模式"才 DROP 重建（保证 schema 一致）；
    # **增量模式绝不能 DROP** —— 否则每日任务会把 2016~上年 的历史全部抹掉。
    # （2026-10-27 实际踩过：DeriveDaily 用 --incremental 跑，DROP 后只重建当年，
    #   246k 行历史被清空。教训：派生脚本的"破坏性动作"必须与模式绑定。）
    if not a.incremental:
        con.execute("DROP TABLE IF EXISTS limit_event")
    for d in DDL:
        con.execute(d)
    con.commit()
    con.execute("PRAGMA cache_size=-200000")

    if not table_exists(con, "st_history"):
        print("FATAL: 缺少 st_history，请先跑 scripts/derive_st_history.py")
        return 1
    con.execute("CREATE TEMP TABLE _st_codes AS SELECT DISTINCT code FROM st_history")
    con.execute("CREATE INDEX IF NOT EXISTS temp.idx_stc ON _st_codes(code)")
    print(f"ST 主表: {con.execute('SELECT COUNT(*) FROM _st_codes').fetchone()[0]} 只 code")

    if not a.skip_derive:
        n_before = con.execute("SELECT COUNT(*) FROM limit_event").fetchone()[0]
        years = [y for y in year_tables(con) if a.start <= y <= a.end]
        print(f"派生 limit_event: 年份 {years} | incremental={a.incremental} | 重建前行数 {n_before:,}")
        if not a.incremental:
            con.execute("DELETE FROM limit_event")
            con.commit()
        for y in years:
            t0 = time.time()
            n = derive_year(con, y, y - 1, replace=a.incremental)
            print(f"  kline_{y}: limit_event 累计 {n:,} 行 ({time.time()-t0:.1f}s)")
        n_after = con.execute("SELECT COUNT(*) FROM limit_event").fetchone()[0]
        # 破坏性缩水护栏：增量模式只应"持平或略增"，掉超过 20% 说明误删了历史
        if a.incremental and n_before and n_after < n_before * 0.8:
            print(f"FATAL: 增量模式导致行数从 {n_before:,} 掉到 {n_after:,}（>20%），"
                  f"可能误删历史；请立即跑全量重建。")
            return 2

    total = con.execute("SELECT COUNT(*) FROM limit_event").fetchone()[0]
    print(f"\nlimit_event 合计 {total:,} 行")
    print("  按方向:", con.execute("SELECT dir, COUNT(*) FROM limit_event GROUP BY dir").fetchall())
    print("  按幅度:", con.execute("SELECT rate, COUNT(*) FROM limit_event GROUP BY rate ORDER BY 2 DESC").fetchall())
    print("  收盘涨停(close_hit) 按年:",
          con.execute("SELECT SUBSTR(date,1,4) y, COUNT(*) FROM limit_event "
                      "WHERE dir='up' AND close_hit=1 GROUP BY y ORDER BY y").fetchall())

    validate(con)
    if a.repair_market_daily:
        repair_market_daily(con)
        validate(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
