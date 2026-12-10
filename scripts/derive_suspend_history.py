# -*- coding: utf-8 -*-
"""P0-3 派生停牌区间 `suspend_history`（主库 data/kline.db）。

**为什么做**
1. **回测撮合**：停牌日不能交易，用收盘价"成交"是假的。
2. **数据完整性区分**：某只票某天没有 K 线，可能是①停牌 ②抓取失败。
   2026-10-26 事故里 kline 只进来 19%，如果没有停牌表，事后无法区分
   "这几千只是真没交易" 还是 "我们没抓到"。**这是同一类问题的两面。**

**怎么判定**
主口径是 **K 线缺行推断**：只在「全市场完整日」上判断 ——
某日全市场覆盖率显著低于邻域中位数（<90%）时，该日整日不可信，直接排除，
否则一次抓取事故会把全市场判成停牌（2026-10-26 就是这么差点发生的）。
然后对每只票，在完整日序列上找连续缺失 ≥2 个交易日、且前后都有数据的区间。

**公告做佐证**：notices.db 里 `停牌公告` 有 2.87 万条，但噪声多
（盘中临时停牌 / 可转债转股停牌 / "停牌前十大股东" 这类信息性公告 /
撤销风险警示的 1 日停牌）。所以公告只用来给推断区间打 `confirmed` 标记，不单独成区间。

产出：`suspend_history(code, start_date, end_date, n_days, confirmed, evidence)`

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\derive_suspend_history.py --apply
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
KLINE = os.path.join(DATA, "kline.db")
NOTICES = os.path.join(DATA, "notices.db")

MIN_GAP_DAYS = 2          # 连续缺失 ≥2 个交易日才算停牌（1 天多为数据噪声/临时停牌）
GOOD_RATIO = 0.90         # 当日覆盖率 ≥ 邻域中位数的 90% 才算"完整日"
WINDOW = 10               # 邻域窗口（前后各 10 个交易日）
START_DATE = "20160101"   # 与公告库覆盖一致

# 北交所/新三板代码排除：这些票 2021-11 北交所成立前在**新三板**挂牌，交易极稀疏
# （920523 在 2016 年只有 3 个交易日有成交），"缺行"是没成交 ≠ 停牌。
# 实测：这 4 个前缀贡献 2,695 个"停牌区间"，其中只有 5.5% 有停牌公告佐证
#（主板/创业板佐证率 85%/94%），几乎全是伪停牌，故整段排除（回测里它们本来也不在股票池）。
EXCLUDE_PREFIX = ("920", "43", "83", "87")
EXCLUDE_SQL = " AND ".join(f"code NOT LIKE '{p}%'" for p in EXCLUDE_PREFIX)

DDL = [
    """CREATE TABLE IF NOT EXISTS suspend_history (
        code TEXT, start_date TEXT, end_date TEXT, n_days INTEGER,
        confirmed INTEGER, evidence TEXT,
        PRIMARY KEY (code, start_date))""",
    "CREATE INDEX IF NOT EXISTS idx_suspend_code ON suspend_history(code, start_date)",
    """CREATE TABLE IF NOT EXISTS trade_day (
        date TEXT PRIMARY KEY, idx INTEGER, n_stocks INTEGER, is_good INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_trade_day_idx ON trade_day(idx)",
]


def _uri(p, mode="ro"):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode={mode}"


def build_trade_day(con) -> dict:
    """全市场逐日覆盖 + 完整日判定（邻域中位数法，抵消股票数逐年增长）。"""
    rows = con.execute("SELECT date, COUNT(DISTINCT code) FROM kline_daily "
                       "WHERE date>=? GROUP BY date ORDER BY date", (START_DATE,)).fetchall()
    if not rows:
        return {"days": 0, "good": 0}
    counts = [int(n) for _, n in rows]
    con.execute("DELETE FROM trade_day")
    out = []
    for i, (d, _n) in enumerate(rows):
        lo, hi = max(0, i - WINDOW), min(len(counts), i + WINDOW + 1)
        med = statistics.median(counts[lo:hi])
        good = 1 if counts[i] >= GOOD_RATIO * med else 0
        out.append((d, i, counts[i], good))
    con.executemany("INSERT OR REPLACE INTO trade_day VALUES (?,?,?,?)", out)
    con.commit()
    n_good = sum(r[3] for r in out)
    bad = [(r[0], r[2]) for r in out if not r[3]]
    print(f"  交易日 {len(out)} 天 | 完整日 {n_good} 天 | 残日 {len(bad)} 天")
    if bad:
        print(f"  残日样例（前 8）: {bad[:8]}")
    return {"days": len(out), "good": n_good, "bad": len(bad)}


def load_suspend_notices() -> set:
    """停牌类公告的 (code, date8) 集合，用于佐证。排除可转债/盘中临时/信息性公告。"""
    if not os.path.exists(NOTICES):
        return set()
    n = sqlite3.connect(_uri(NOTICES), uri=True, timeout=120)
    try:
        rows = n.execute(
            "SELECT code, date, title FROM notices WHERE "
            "(type='停牌公告' OR type='交易所停复牌公告' OR title LIKE '%股票停牌%' "
            "OR title LIKE '%停牌%')").fetchall()
    finally:
        n.close()
    bad_words = ("转债", "转股", "盘中临时", "停牌前十大", "停牌前一个交易日",
                 "进展", "提示", "问询", "可能", "核查")
    out = set()
    for code, date, title in rows:
        if not code:
            continue
        t = title or ""
        if any(w in t for w in bad_words):
            continue
        out.add((code, str(date).replace("-", "")[:8]))
    return out


def derive_gaps(con, min_gap: int = MIN_GAP_DAYS, notices=()) -> list:
    """在完整日序列上找每只票的连续缺失区间。"""
    con.execute("DROP TABLE IF EXISTS temp._gd")
    con.execute("CREATE TEMP TABLE _gd (idx INTEGER PRIMARY KEY, date TEXT)")
    con.executemany("INSERT INTO _gd VALUES (?,?)", con.execute(
        "SELECT idx, date FROM trade_day WHERE is_good=1").fetchall())

    con.execute("CREATE TEMP TABLE _ob (code TEXT, idx INTEGER)")
    con.execute(f"""INSERT INTO _ob
        SELECT k.code, g.idx FROM (
            SELECT code, date FROM kline_daily WHERE date>=? AND ({EXCLUDE_SQL})
        ) k JOIN _gd g ON g.date = k.date""", (START_DATE,))
    con.commit()
    t0 = time.time()
    n_ob = con.execute("SELECT COUNT(*) FROM _ob").fetchone()[0]
    print(f"  (code, 完整日) 观测点 {n_ob:,} 个，耗时 {time.time()-t0:.1f}s")

    con.execute("""CREATE TEMP TABLE _gap AS
        SELECT code, LAG(idx) OVER (PARTITION BY code ORDER BY idx) AS pidx, idx
        FROM _ob""")
    gaps = con.execute("""SELECT code, pidx, idx, idx-pidx-1 AS n
        FROM _gap WHERE pidx IS NOT NULL AND idx-pidx-1 >= ?""", (min_gap,)).fetchall()
    print(f"  连续缺失 ≥{min_gap} 日的区间: {len(gaps):,} 个")

    idx2date = dict(con.execute("SELECT idx, date FROM _gd").fetchall())
    out = []
    for code, pidx, idx, n in gaps:
        s = idx2date.get(pidx + 1)
        e = idx2date.get(idx - 1)
        if not s or not e:
            continue
        conf = 0
        # 佐证：区间 ±5 个交易日内有停牌公告
        lo, hi = pidx - 5, idx + 5
        for i in range(max(0, lo), hi + 1):
            d = idx2date.get(i)
            if d and (code, d) in notices:
                conf = 1
                break
        out.append((code, s, e, int(n), conf, "kline_gap" + ("+notice" if conf else "")))
    con.execute("DROP TABLE IF EXISTS temp._ob")
    con.execute("DROP TABLE IF EXISTS temp._gap")
    con.execute("DROP TABLE IF EXISTS temp._gd")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-gap", type=int, default=MIN_GAP_DAYS)
    a = ap.parse_args()
    con = sqlite3.connect(_uri(KLINE, "rw"), uri=True, timeout=1800)
    for d in DDL:
        con.execute(d)
    con.commit()
    con.execute("PRAGMA cache_size=-200000")

    print("=== 1. 判定完整交易日 ===")
    st = build_trade_day(con)

    print("=== 2. 读取停牌类公告（佐证）===")
    notices = load_suspend_notices()
    print(f"  停牌公告 (code,date) 集合: {len(notices):,}")

    print(f"=== 3. 推断停牌区间（连续缺失 ≥{a.min_gap} 日）===")
    con.execute("DELETE FROM suspend_history")
    con.commit()
    rows = derive_gaps(con, a.min_gap, notices)
    con.executemany("INSERT OR REPLACE INTO suspend_history VALUES (?,?,?,?,?,?)", rows)
    con.commit()

    print("=== 4. 校验 ===")
    print("  区间数:", con.execute("SELECT COUNT(*) FROM suspend_history").fetchone()[0])
    print("  涉及 code:", con.execute("SELECT COUNT(DISTINCT code) FROM suspend_history").fetchone()[0])
    print("  公告佐证命中率:",
          con.execute("SELECT confirmed, COUNT(*) FROM suspend_history GROUP BY confirmed").fetchall())
    print("  缺失天数分布:",
          con.execute("SELECT CASE WHEN n_days=2 THEN '2' WHEN n_days<=5 THEN '3-5' "
                      "WHEN n_days<=20 THEN '6-20' WHEN n_days<=60 THEN '21-60' "
                      "ELSE '>60' END b, COUNT(*) FROM suspend_history GROUP BY b ORDER BY 2 DESC").fetchall())
    print("\n  逐年停牌区间数:")
    for y, n in con.execute("SELECT SUBSTR(start_date,1,4) y, COUNT(*) FROM suspend_history "
                            "GROUP BY y ORDER BY y"):
        print(f"    {y}: {n}")
    print("\n  逐年平均每日停牌家数（抽查每季首日）:")
    for q in ("20160301", "20180301", "20200302", "20220301", "20240301", "20250303", "20260302", "20261026"):
        n = con.execute("SELECT COUNT(*) FROM suspend_history WHERE start_date<=? AND end_date>=?",
                        (q, q)).fetchone()[0]
        print(f"    {q}: {n} 只")
    print("\n  最长停牌 8 例:")
    for r in con.execute("SELECT code, start_date, end_date, n_days, confirmed FROM suspend_history "
                         "ORDER BY n_days DESC LIMIT 8"):
        print(f"    {r[0]}  {r[1]}~{r[2]}  {r[3]} 日  confirmed={r[4]}")
    con.close()
    print("\n完成（幂等重建）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
