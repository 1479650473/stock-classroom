# -*- coding: utf-8 -*-
"""check_freshness.py — 统一数据新鲜度断言（日期 / 表 / 字段）。

为什么需要（2026-11-08，task-9）：
  `update_daily` 的校验**只看「最新日期」**，所以会出现
  「11-06 缺 303 只股票 / 1668 只 ETF，但仍显示 K线最新 20261106 ✅」；
  同理 `fund_flow_daily` 停更、`market_daily` 涨跌停家数被写成 0/个位数，
  都**不会被"最新日期"检查发现**。本脚本把断言统一成三层：
    ① 日期：窗口内每个交易日都必须有数据；最新日期必须 = 权威交易日（按表给 T+1 宽限）
    ② 表：   当日行数相对上一交易日不得显著下降（按表给最小比率）
    ③ 字段：关键字段非空 / 在合理范围（如 market_daily 的 total_count）
  另外检测「幽灵日期」（MAX(date) > 权威交易日）—— 未来交易日会被数据源静默回落填充。

退出码：0 = 全部 PASS（WARN 不阻断）；1 = 存在 FAIL。

用法：
  python scripts/check_freshness.py                 # 人读
  python scripts/check_freshness.py --json          # 机器可读
  python scripts/check_freshness.py --window 5 --quiet
  python scripts/check_freshness.py --strict        # WARN 也算失败（供 CI/门禁）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")


def _d8(v) -> str:
    """日期归一化：YYYY-MM-DD / YYYYMMDD / datetime → YYYYMMDD。"""
    return re.sub(r"\D", "", str(v or ""))[:8]


def _ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect("file:" + os.path.abspath(path).replace("\\", "/") + "?mode=ro",
                           uri=True, timeout=30)


# ── 表配置 ────────────────────────────────────────────────────────────
# (db文件名, 表名, 日期列, T+1宽限交易日数, 最小行数比率(0=只要非空), 中文名)
TABLES = [
    ("kline.db", "fund_flow_daily", "date", 0, 0.98, "资金流(FF 信号源)"),
    ("kline.db", "market_daily", "date", 0, 0.99, "涨跌停家数"),
    ("kline.db", "limit_up", "date", 0, 0.0, "涨停池"),
    ("kline.db", "lhb_daily", "trade_date", 1, 0.0, "龙虎榜"),
    ("kline.db", "margin_daily", "date", 1, 0.98, "两融明细"),
    ("kline.db", "industry_pe", "date", 0, 0.98, "行业PE"),
    ("kline.db", "board_daily", "date", 0, 0.98, "板块指数"),
    ("kline.db", "chip_distribution", "date", 0, 0.95, "筹码分布"),
    ("kline.db", "etf_daily", "date", 0, 0.95, "ETF日线"),
    ("kline.db", "north_flow", "date", 0, 0.0, "北向资金"),
    ("kline.db", "high_low", "date", 0, 0.0, "新高新低家数"),
    ("notices.db", "notices", "date", 0, 0.0, "公告"),
    # fundamental 是「轮换型」表（每天只刷一批 code：实测 11-06=1328 / 11-05=1120 / 11-04=1087 只），
    # 按「当日行数比率」断言会误报 → 改用按 code 的最新日期分布判断，见 ROTATION_TABLES。
    ("fundamental.db", "fundamental", "date", 0, 0.0, "估值(PE/PB，轮换型)"),
]

# 轮换型表：(db, table, 日期列, 允许的最大陈旧交易日数)
# 判据：该表按 code 聚合的 MAX(date)，陈旧占比不得超过阈值（一轮刷新周期内应覆盖全市场）
ROTATION_TABLES = [("fundamental.db", "fundamental", "date", 5, 0.60)]


def trading_days(lookback: int = 40) -> list[str]:
    """权威交易日列表（升序，只取 is_good=1 且 <= 今天）。"""
    con = _ro(os.path.join(DATA, "kline.db"))
    try:
        today = datetime.now().strftime("%Y%m%d")
        rows = con.execute(
            "SELECT date FROM trade_day WHERE is_good=1 AND date<=? ORDER BY date", (today,)).fetchall()
        return [_d8(r[0]) for r in rows][-lookback:]
    finally:
        con.close()


def table_daily(db: str, table: str, dcol: str) -> dict:
    """{YYYYMMDD: 行数}（日期归一化后聚合）。表/库不存在返回 None。"""
    path = os.path.join(DATA, db)
    if not os.path.exists(path):
        return None
    con = _ro(path)
    try:
        rows = con.execute(f'SELECT "{dcol}", COUNT(*) FROM "{table}" GROUP BY "{dcol}"').fetchall()
        out: dict[str, int] = {}
        for d, n in rows:
            k = _d8(d)
            if k:
                out[k] = out.get(k, 0) + int(n)
        return out
    except sqlite3.Error:
        return None
    finally:
        con.close()


def rotation_check(db: str, table: str, dcol: str, max_stale_days: int) -> tuple[int, int, float]:
    """轮换型表：返回 (总 code, 陈旧 code 数, 陈旧占比)。

    判据：按 code 聚合的 MAX(date) 应落在最近 max_stale_days 个交易日内
    （fundamental 每天只刷一批，一轮周期内应覆盖全市场）。
    """
    cal = trading_days()
    if not cal:
        return 0, 0, 0.0
    cutoff = cal[-min(max_stale_days, len(cal))]
    path = os.path.join(DATA, db)
    if not os.path.exists(path):
        return 0, 0, 0.0
    con = _ro(path)
    try:
        rows = con.execute(
            f'SELECT code, MAX("{dcol}") AS mx FROM "{table}" GROUP BY code').fetchall()
        tot = len(rows)
        stale = sum(1 for _c, mx in rows if not _d8(mx) or _d8(mx) < cutoff)
        return tot, stale, (stale / tot if tot else 0.0)
    except sqlite3.Error:
        return 0, 0, 0.0
    finally:
        con.close()


# ── 字段检查器：(db, table) → 返回 [(字段说明, 问题数, level)] ──────────
def field_checks() -> list[tuple]:
    out = []
    # market_daily：total_count 必须与当日实际股票数同量级；lu/ld 不得为 NULL
    p = os.path.join(DATA, "kline.db")
    con = _ro(p)
    try:
        bad_total = con.execute(
            "SELECT COUNT(*) FROM market_daily WHERE date >= '20200101' AND "
            "(total_count IS NULL OR total_count < 1000)").fetchone()[0]
        out.append(("market_daily.total_count >= 1000 (2020 起)", bad_total, "FAIL"))
        bad_lu = con.execute(
            "SELECT COUNT(*) FROM market_daily WHERE date >= '20200101' AND "
            "(lu_count IS NULL OR ld_count IS NULL)").fetchone()[0]
        out.append(("market_daily.lu_count/ld_count 非空", bad_lu, "FAIL"))
        # 涨停家数异常：某日 lu_count=0 且 total_count>=1000（正常交易日极少 0 涨停）
        zero_lu = con.execute(
            "SELECT COUNT(*) FROM market_daily WHERE date >= '20240101' AND "
            "total_count >= 1000 AND lu_count = 0").fetchone()[0]
        out.append(("market_daily 有成交却 0 涨停（2024 起）", zero_lu, "WARN"))
        # north_flow 字段为空（源已停发 → 只 WARN）
        nul = con.execute("SELECT COUNT(*) FROM north_flow WHERE net_flow IS NULL").fetchone()[0]
        tot = con.execute("SELECT COUNT(*) FROM north_flow").fetchone()[0]
        out.append((f"north_flow.net_flow 非空（当前 {nul}/{tot} 为空；该源已停发）", nul, "WARN"))
    finally:
        con.close()
    return out


def check(window: int = 10) -> dict:
    cal = trading_days()
    result = {"generated_at": datetime.now().isoformat(timespec="seconds"),
              "auth_last_trading_day": cal[-1] if cal else "",
              "window": window, "checks": [], "fail": 0, "warn": 0}
    if not cal:
        result["checks"].append({"scope": "calendar", "item": "trade_day", "level": "FAIL",
                                 "detail": "无法取得交易日历（trade_day 为空）"})
        result["fail"] = 1
        return result
    last = cal[-1]
    win = cal[-min(window, len(cal)):]

    def add(scope, item, level, detail=""):
        result["checks"].append({"scope": scope, "item": item, "level": level, "detail": detail})
        if level == "FAIL":
            result["fail"] += 1
        elif level == "WARN":
            result["warn"] += 1

    # ① K线本身（权威基准）
    d = table_daily("kline.db", "kline_2026", "date")
    if d is None:
        add("kline.db", "kline_2026", "FAIL", "表不存在")
    else:
        if last not in d:
            add("kline.db", "kline_2026", "FAIL", f"权威交易日 {last} 无数据")
        prev = cal[-2] if len(cal) > 1 else None
        if prev and prev in d and d.get(last, 0) < d[prev] * 0.99:
            add("kline.db", "kline_2026", "FAIL",
                f"最新日行数 {d.get(last,0)} < 上一交易日 {d[prev]} 的 99%")
        if d and max(d) > last:
            add("kline.db", "kline_2026", "FAIL", f"幽灵日期 MAX={max(d)} > 权威 {last}")

    # ② 各表：日期 / 表（行数）/ 幽灵日期
    for db, tbl, dcol, grace, min_ratio, cn in TABLES:
        scope = f"{db}:{tbl}"
        daily = table_daily(db, tbl, dcol)
        if daily is None:
            add(scope, f"{cn}", "FAIL", "表不存在或无法读取")
            continue
        if not daily:
            add(scope, f"{cn}", "FAIL", "表为空")
            continue
        # 期望最新日（按 T+1 宽限回退）
        idx = -1 - int(grace)
        expect = cal[idx] if len(cal) >= abs(idx) else cal[0]
        mx = max(daily)
        if mx < expect:
            add(scope, f"{cn}", "FAIL", f"最新 {mx} 落后期望 {expect}（宽限 {grace} 日）")
        if mx > last:
            add(scope, f"{cn}", "FAIL", f"幽灵日期 MAX={mx} > 权威 {last}")
        # 窗口内逐日存在性（**只要求到 expect 为止**：T+1 表的最新 1 日允许尚未发布）
        missing = [x for x in win if x <= expect and x not in daily]
        if missing:
            add(scope, f"{cn}", "FAIL", f"窗口内缺 {len(missing)} 日: {missing[:5]}")
        # 行数比率（只对窗口内有数据的日子，且该表是"每票一行"型）
        if min_ratio > 0:
            drops = []
            for i in range(1, len(win)):
                a, b = win[i], win[i - 1]
                if a in daily and b in daily and daily[b] > 0:
                    if daily[a] < daily[b] * min_ratio:
                        drops.append(f"{a}:{daily[a]}/{daily[b]}")
            if drops:
                add(scope, f"{cn}", "FAIL",
                    f"行数显著下降(<{min_ratio:.0%}): {drops[:4]}")
        if not [c for c in result["checks"] if c["scope"] == scope]:
            add(scope, f"{cn}", "PASS", f"最新 {mx} / 窗口 {len(win)} 日齐全")

    # ③ 轮换型表：按 code 的 MAX(date) 判断（按当日行数会误报）
    for db, tbl, dcol, max_stale, max_ratio in ROTATION_TABLES:
        scope = f"{db}:{tbl}"
        tot, stale, ratio = rotation_check(db, tbl, dcol, max_stale)
        item = f"轮换型新鲜度（{max_stale} 交易日内）"
        if tot == 0:
            add(scope, item, "FAIL", "无可读 code")
        elif ratio > max_ratio:
            add(scope, item, "WARN",
                f"{stale}/{tot}={ratio:.0%} 只估值陈旧 >{max_stale} 交易日（>阈值 {max_ratio:.0%}，轮换未完成？）")
        else:
            add(scope, item, "PASS", f"{stale}/{tot}={ratio:.0%} 陈旧")

    # ④ 字段
    for item, bad, level in field_checks():
        add("fields", item, level if bad else "PASS",
            f"{bad} 行异常" if bad else "OK")

    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="统一数据新鲜度断言")
    ap.add_argument("--window", type=int, default=10, help="检查最近 N 个交易日（默认 10）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--quiet", action="store_true", help="只输出 FAIL/WARN")
    ap.add_argument("--strict", action="store_true", help="WARN 也视为失败")
    a = ap.parse_args(argv)

    r = check(a.window)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        print("=" * 100)
        print(f"数据新鲜度断言   权威最后交易日={r['auth_last_trading_day']}  窗口={r['window']}  "
              f"FAIL={r['fail']} WARN={r['warn']}")
        print("=" * 100)
        for c in r["checks"]:
            if a.quiet and c["level"] == "PASS":
                continue
            mark = {"FAIL": "✗", "WARN": "!", "PASS": "✓"}[c["level"]]
            print(f"  {mark} [{c['level']:4s}] {c['scope']:26s} {c['item'][:44]:46s} {c['detail'][:90]}")
        if r["fail"] == 0:
            print("\n[OK] 无 FAIL" + ("（有 WARN）" if r["warn"] else ""))
        else:
            print(f"\n[FAIL] {r['fail']} 项未通过 —— 数据不新鲜/不完整，请先修复再下游使用")
    return 1 if (r["fail"] or (a.strict and r["warn"])) else 0


if __name__ == "__main__":
    raise SystemExit(main())
