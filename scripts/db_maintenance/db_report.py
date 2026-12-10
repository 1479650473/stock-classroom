# -*- coding: utf-8 -*-
"""数据库全景报告生成器：数据种类 / 表结构 / 日期覆盖。

只读。产出 Markdown（给人看）+ JSON（给 agent 用）。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\db_maintenance\\db_report.py
  .\\.update-venv\\Scripts\\python.exe scripts\\db_maintenance\\db_report.py --md out.md --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
OUTDIR = os.path.join(ROOT, "output", "db_maintenance")

# 业务分类（表名 -> 种类）
CATEGORIES = [
    ("行情·日K", "kline_daily / kline_YYYY 年度分表（qfq，volume=股 amount=元）",
     lambda t: t == "kline_daily" or (t.startswith("kline_") and t[6:].isdigit())),
    ("行情·周/月K", "kline_weekly / kline_monthly", lambda t: t in ("kline_weekly", "kline_monthly")),
    ("行情·分钟线", "minute.db:5min K 线（不复权）", lambda t: t in ("kline_min5", "minute_universe")),
    ("ETF", "etf_list / etf_daily", lambda t: t in ("etf_list", "etf_daily")),
    ("资金流", "fund_flow_daily（东财/新浪，个股主力净额）", lambda t: t in ("fund_flow_daily", "fund_flow")),
    ("两融", "margin_daily（融资融券余额）", lambda t: t == "margin_daily"),
    ("龙虎榜", "lhb_daily / lhb_stock", lambda t: t in ("lhb_daily", "lhb_stock")),
    ("涨停/情绪", "limit_up / market_daily / north_flow / high_low", 
     lambda t: t in ("limit_up", "market_daily", "north_flow", "high_low",
                     "limit_up_pm_rollback_20261013")),
    ("板块", "board_list / board_daily / sector_board / sector_data / stock_sector",
     lambda t: t in ("board_list", "board_daily", "sector_board", "sector_data", "stock_sector")),
    ("估值/基本面", "fundamental.db: PE/PB；industry_pe 行业PE",
     lambda t: t in ("fundamental", "industry_pe")),
    ("筹码/股东", "chip_distribution / holder_count / fund_hold",
     lambda t: t in ("chip_distribution", "holder_count", "fund_hold")),
    ("名录", "stock_list", lambda t: t == "stock_list"),
    ("公告", "notices.db:全市场公告", lambda t: t in ("notices", "fetch_log")),
    ("LOF套利", "fund_arb.db", lambda t: True),      # 独立库，兜底
    ("宏观", "macro.db", lambda t: True),
    ("模拟交易", "sim_trade.db", lambda t: True),
    ("AI操盘手(停用)", "ai_trader.db", lambda t: True),
    ("网关/因子", "agent.db / alpha.db", lambda t: True),
    ("派生·涨跌停", "st_history / st_event / limit_event",
     lambda t: t in ("st_history", "st_event", "limit_event")),
    ("派生·停牌", "suspend_history / trade_day", lambda t: t in ("suspend_history", "trade_day")),
    ("占位/空表", "已建表未填数据", lambda t: t in ("daily_basic", "dividend", "name_history", "share_float")),
]

DATE_COLS = ("date", "trade_date", "dt", "day", "datetime", "time", "ts", "update_date",
             "report_date", "ann_date", "end_date", "updated_at", "last_date", "listed_date")

# 行数缓存：大库 COUNT(*) 很贵（minute.db 8700 万行约 3 分钟）。
# 键 = 文件::表::大小::mtime → 文件没变就复用。
CACHE_PATH = os.path.join(OUTDIR, "_count_cache.json")


def _load_cache() -> dict:
    try:
        return json.load(open(CACHE_PATH, encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(c: dict) -> None:
    try:
        os.makedirs(OUTDIR, exist_ok=True)
        json.dump(c, open(CACHE_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


def _ro(p):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def _fmt_dt(v):
    if v is None:
        return "-"
    s = str(v)
    if len(s) == 14 and s.isdigit():          # YYYYMMDDHHMMSS
        return f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:19]


def profile_db(path: str, cache: dict) -> dict:
    name = os.path.basename(path)
    st = os.stat(path)
    sig = f"{st.st_size}:{int(st.st_mtime)}"
    info = {"file": name, "size_mb": round(os.path.getsize(path) / 1048576, 1),
            "mtime": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M"),
            "tables": {}, "views": []}
    con = sqlite3.connect(_ro(path), uri=True, timeout=60)
    con.execute("PRAGMA query_only=1")
    cur = con.cursor()
    try:
        for k in ("page_size", "page_count", "freelist_count", "journal_mode"):
            try:
                info[k] = cur.execute(f"PRAGMA {k}").fetchone()[0]
            except sqlite3.OperationalError:
                pass
        objs = cur.execute(
            "SELECT type,name FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        info["views"] = [n for t, n in objs if t == "view"]
        for typ, t in objs:
            if typ != "table":
                continue
            rec = {"cols": [], "rows": None, "date_col": None,
                   "dmin": None, "dmax": None, "by_year": None}
            rec["cols"] = [c[1] for c in cur.execute(f'PRAGMA table_info("{t}")')]
            t0 = time.time()
            ck = f"{name}::{t}::{sig}"
            if ck in cache:
                rec["rows"] = cache[ck]
                rec["cached"] = True
            else:
                try:
                    rec["rows"] = cur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                except sqlite3.OperationalError as e:
                    rec["err"] = f"count: {e}"
                if rec["rows"] is not None:
                    cache[ck] = rec["rows"]
            dcol = None
            for c in DATE_COLS:
                if c in rec["cols"]:
                    dcol = c
                    break
            if dcol:
                rec["date_col"] = dcol
                try:
                    r = cur.execute(f'SELECT MIN("{dcol}"), MAX("{dcol}") FROM "{t}"').fetchone()
                    rec["dmin"], rec["dmax"] = r[0], r[1]
                except sqlite3.OperationalError:
                    pass
                # 年度分布（仅对中小表，避免大表全扫）
                if rec["rows"] is not None and rec["rows"] <= 5_000_000:
                    try:
                        rec["by_year"] = [
                            (str(y), int(n)) for y, n in cur.execute(
                                f'SELECT SUBSTR(CAST("{dcol}" AS TEXT),1,4) y, COUNT(*) '
                                f'FROM "{t}" GROUP BY y ORDER BY y') if y]
                    except sqlite3.OperationalError:
                        pass
            rec["secs"] = round(time.time() - t0, 1)
            info["tables"][t] = rec
    finally:
        con.close()
    return info


def kline_depth(cache: dict) -> list:
    """日K 逐年覆盖深度：交易日数 / 股票数 / 日均行数（股票池增长与交易日口径）。"""
    p = os.path.join(DATA, "kline.db")
    st = os.stat(p)
    sig = f"{st.st_size}:{int(st.st_mtime)}"
    con = sqlite3.connect(_ro(p), uri=True, timeout=300)
    out = []
    try:
        tabs = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'")]
        for t in sorted(tabs, key=lambda x: int(x.split("_")[1])):
            y = t.split("_")[1]
            ck = f"depth::{t}::{sig}"
            if ck in cache:
                v = cache[ck]
                out.append((y, v[0], v[1], v[2]))
                continue
            try:
                n, codes, days = con.execute(
                    f'SELECT COUNT(*), COUNT(DISTINCT code), COUNT(DISTINCT date) FROM "{t}"').fetchone()
            except sqlite3.OperationalError:
                continue
            if not n:
                continue
            v = [int(n), int(codes), int(days)]
            cache[ck] = v
            out.append((y, v[0], v[1], v[2]))
    finally:
        con.close()
    return out


def effective_coverage() -> list:
    """**有效覆盖**：min/max 日期会骗人（如 chip 2021 年就有行，但每年只有 3k 行）。

    这里给"真正能用的区间/只数"，是判断某类数据能不能支撑研究的关键。
    """
    out = []

    def q(db, sql, args=()):
        try:
            con = sqlite3.connect(_ro(os.path.join(DATA, db)), uri=True, timeout=300)
            try:
                return con.execute(sql, args).fetchone()
            finally:
                con.close()
        except Exception:
            return None

    r = q("minute.db", "SELECT COUNT(*) FROM minute_universe")
    if r:
        out.append(("分钟线(5min)", f"仅 **{r[0]:,} 只**（占全市场 ~22%）", "2020-01-02 起，不复权"))
    r = q("kline.db", "SELECT COUNT(*), COUNT(DISTINCT date) FROM industry_pe")
    if r:
        out.append(("行业 PE", f"**仅 {r[1]} 个交易日**", f"{r[0]:,} 行，2026-09 起；做不了长历史行业中性化"))
    r = q("kline.db", """SELECT SUM(CASE WHEN CAST(date AS TEXT)>='2025' THEN 1 ELSE 0 END), COUNT(*)
                         FROM chip_distribution""")
    if r:
        out.append(("筹码分布", f"**{r[0]:,} / {r[1]:,} 行在 2025 年以后**",
                    "2021-2024 每年仅 3~5 千行（≈每天 10~20 只），密集覆盖实际只有 2025-09 起"))
    r = q("fundamental.db", """SELECT MIN(CAST(date AS TEXT)), MAX(CAST(date AS TEXT)),
                                      COUNT(DISTINCT code) FROM fundamental""")
    if r:
        out.append(("个股 PE/PB", f"{r[0]} ~ {r[1]}，{r[2]:,} 个 code",
                    "按 code%3 轮换抓取，单日只有约 1/3；3 日并集约 3,600 只（占全市场 67%）"))
    r = q("kline.db", "SELECT COUNT(*), MIN(date), MAX(date) FROM north_flow")
    if r:
        out.append(("北向资金", f"{r[0]:,} 行 / {r[0]:,} 天",
                    f"仅**日度汇总**（无个股持股），{r[1]} 起；单源东财"))
    r = q("kline.db", "SELECT COUNT(*), MIN(date) FROM high_low")
    if r:
        out.append(("新高新低", f"{r[0]:,} 天", f"{r[1]} 起；单源东财"))
    r = q("kline.db", "SELECT COUNT(*), MIN(date) FROM limit_up")
    if r:
        out.append(("涨停池(东财)", f"{r[0]:,} 行", f"{r[1]} 起（近月才有，更早不可回溯）"))
    r = q("kline.db", "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM lhb_daily")
    if r:
        out.append(("龙虎榜", f"{r[0]:,} 行", f"{r[1]} ~ {r[2]}（横线日期格式）"))
    r = q("kline.db", "SELECT COUNT(*), MIN(date), MAX(date) FROM margin_daily")
    if r:
        out.append(("两融", f"{r[0]:,} 行", f"{r[1]} ~ {r[2]}（源 T+1）"))
    r = q("kline.db", "SELECT COUNT(*), MIN(date), MAX(date) FROM fund_flow_daily")
    if r:
        out.append(("个股资金流", f"{r[0]:,} 行", f"{r[1]} ~ {r[2]}（约 5,200 只/日）"))
    r = q("notices.db", "SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) FROM notices")
    if r:
        out.append(("公告", f"{r[0]:,} 条 / {r[1]:,} 只", f"{r[2]} ~ {r[3]}"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", default=None)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    stamp = datetime.now().strftime("%Y%m%d")
    a.md = a.md or os.path.join(OUTDIR, f"db_report_{stamp}.md")
    a.json = a.json or os.path.join(OUTDIR, f"db_report_{stamp}.json")
    os.makedirs(OUTDIR, exist_ok=True)
    cache = _load_cache()

    dbs = sorted(f for f in os.listdir(DATA) if f.endswith(".db"))
    print(f"发现 {len(dbs)} 个库: {dbs}")
    profiles = {}
    for f in dbs:
        t0 = time.time()
        profiles[f] = profile_db(os.path.join(DATA, f), cache)
        print(f"  {f}: {len(profiles[f]['tables'])} 表, {time.time()-t0:.1f}s")
    depth = kline_depth(cache)
    _save_cache(cache)
    eff = effective_coverage()

    # ---------- 组装 Markdown ----------
    L = []
    total_mb = sum(p["size_mb"] for p in profiles.values())
    total_tables = sum(len(p["tables"]) for p in profiles.values())
    total_rows = sum(r["rows"] or 0 for p in profiles.values() for r in p["tables"].values())
    L += [f"# 数据库全景报告（{stamp}）", "",
          f"> 生成时间 {datetime.now():%Y-%m-%d %H:%M} ｜ 只读扫描 `stock-classroom/data/`",
          "",
          f"- **库文件** {len(dbs)} 个，合计 **{total_mb/1024:.2f} GB**",
          f"- **表** {total_tables} 张，合计 **{total_rows:,} 行**", ""]

    L += ["## 一、库文件总览", "",
          "| 库文件 | 大小 | 表数 | 最后更新 | journal | 说明 |", "|---|---|---|---|---|---|"]
    DESCR = {
        "kline.db": "行情主库（日/周/月K、ETF、资金流、两融、龙虎榜、板块、估值、筹码、派生表）",
        "minute.db": "5min 分钟线（不复权）",
        "fundamental.db": "个股 PE/PB 日序列",
        "notices.db": "全市场公告（2016-01 起）",
        "fund_arb.db": "LOF 套利（独立任务同步）",
        "sim_trade.db": "模拟交易账户/订单/净值",
        "ai_trader.db": "AI 操盘手（已停用）",
        "macro.db": "宏观指标",
        "stock_cache.db": "实时快照（不可回溯）",
        "agent.db": "Agent 网关审计",
        "alpha.db": "因子库",
    }
    for f in dbs:
        p = profiles[f]
        L.append(f"| `{f}` | {p['size_mb']:.1f} MB | {len(p['tables'])} | {p['mtime']} | "
                 f"{p.get('journal_mode','-')} | {DESCR.get(f,'')} |")
    L.append("")

    # 分类清单
    L += ["## 二、数据种类清单", ""]
    used = set()
    for cat, desc, pred in CATEGORIES:
        hits = []
        for f in dbs:
            for t, r in profiles[f]["tables"].items():
                if (f, t) in used:
                    continue
                # 独立库整体归一类
                if cat in ("LOF套利", "宏观", "模拟交易", "AI操盘手(停用)", "网关/因子"):
                    if (cat == "LOF套利" and f == "fund_arb.db") or \
                       (cat == "宏观" and f == "macro.db") or \
                       (cat == "模拟交易" and f == "sim_trade.db") or \
                       (cat.startswith("AI操盘手") and f == "ai_trader.db") or \
                       (cat == "网关/因子" and f in ("agent.db", "alpha.db")):
                        pass
                    else:
                        continue
                if pred(t):
                    hits.append((f, t, r))
                    used.add((f, t))
        if not hits:
            continue
        L += [f"### {cat}", "", f"*{desc}*", "",
              "| 库 | 表 | 行数 | 列数 | 日期列 | 起 | 止 |", "|---|---|---|---|---|---|---|"]
        for f, t, r in sorted(hits, key=lambda x: -(x[2]["rows"] or 0)):
            L.append(f"| {f} | `{t}` | {r['rows']:,} | {len(r['cols'])} | "
                     f"{r['date_col'] or '-'} | {_fmt_dt(r['dmin'])} | {_fmt_dt(r['dmax'])} |")
        L.append("")

    # 未归类
    rest = [(f, t, r) for f in dbs for t, r in profiles[f]["tables"].items()
            if (f, t) not in used]
    if rest:
        L += ["### 其他 / 未归类", "", "| 库 | 表 | 行数 | 日期列 | 起 | 止 |",
              "|---|---|---|---|---|---|"]
        for f, t, r in sorted(rest, key=lambda x: -(x[2]["rows"] or 0)):
            L.append(f"| {f} | `{t}` | {r['rows']:,} | {r['date_col'] or '-'} | "
                     f"{_fmt_dt(r['dmin'])} | {_fmt_dt(r['dmax'])} |")
        L.append("")

    # 关键表的年度覆盖
    L += ["## 三、重点表的年度覆盖", ""]

    # 3.0 日K 逐年深度（最直观的一张表：股票池怎么长起来的、每年多少交易日）
    if depth:
        L += ["### 3.0 日K 逐年覆盖深度（股票池增长 + 交易日数）", "",
              "| 年 | 行数 | 股票数 | 交易日 | 日均行数 |", "|---|---|---|---|---|"]
        for y, n, codes, days in depth:
            L += [f"| {y} | {n:,} | {codes:,} | {days} | {n/days:.0f} |"]
        L += ["", "> 2009 及以前只有零星几只票（数据源限制，不是缺口）；"
                  "2010 起才逐步覆盖全市场，2020 后稳定在 5,000+ 只。", ""]
    kl = profiles.get("kline.db", {}).get("tables", {})
    years = sorted(t for t in kl if t.startswith("kline_") and t[6:].isdigit())
    if years:
        L += ["### 3.1 日K 年度分表（`kline_YYYY`）", "",
              "| 年份表 | 行数 | 起 | 止 |", "|---|---|---|---|"]
        tot = 0
        for t in years:
            r = kl[t]
            if not (r["rows"] or 0):
                L.append(f"| `{t}` | 0（预建空表） | - | - |")
                continue
            tot += r["rows"] or 0
            L.append(f"| `{t}` | {r['rows']:,} | {_fmt_dt(r['dmin'])} | {_fmt_dt(r['dmax'])} |")
        L += ["", f"合计 **{tot:,}** 行（含 `kline_daily` 视图 = 全部分表的 UNION ALL）。", ""]

    for t in ("fund_flow_daily", "etf_daily", "margin_daily", "chip_distribution",
              "lhb_daily", "kline_weekly", "kline_monthly", "fundamental",
              "kline_min5", "notices"):
        for f in dbs:
            r = profiles[f]["tables"].get(t)
            if not r or not r.get("by_year"):
                continue
            L += [f"### 3.x `{f}` / `{t}` 年度行数", "",
                  "| 年 | 行数 |", "|---|---|"]
            for y, n in r["by_year"]:
                L.append(f"| {y} | {n:,} |")
            L.append("")

    # 数据细节：列清单（重点表）
    L += ["## 四、重点表字段", ""]
    for f, t in [("kline.db", "kline_2026"), ("fundamental.db", "fundamental"),
                 ("notices.db", "notices"), ("kline.db", "fund_flow_daily"),
                 ("kline.db", "margin_daily"), ("kline.db", "lhb_daily"),
                 ("kline.db", "chip_distribution"), ("kline.db", "stock_list"),
                 ("minute.db", "kline_min5"), ("kline.db", "st_history"),
                 ("kline.db", "limit_event"), ("kline.db", "suspend_history"),
                 ("kline.db", "trade_day")]:
        r = profiles.get(f, {}).get("tables", {}).get(t)
        if not r:
            continue
        L += [f"- **`{f}` / `{t}`**（{r['rows']:,} 行）：`{'`, `'.join(r['cols'])}`"]
    L.append("")

    # 派生表
    L += ["## 五、派生表（本地计算，非外部采集）", "",
          "| 表 | 行数 | 生成脚本 | 重建频率 |", "|---|---|---|---|"]
    DERIVED = [("st_history", "derive_st_history.py", "周五 20:30"),
               ("st_event", "derive_st_history.py", "周五 20:30"),
               ("limit_event", "derive_limit_events.py", "每日 20:50（当年）/ 周五全量"),
               ("suspend_history", "derive_suspend_history.py", "周五 20:30"),
               ("trade_day", "derive_suspend_history.py", "周五 20:30")]
    for t, script, freq in DERIVED:
        r = kl.get(t)
        if r:
            L.append(f"| `{t}` | {r['rows']:,} | `scripts/{script}` | {freq} |")
    L.append("")

    # 空表
    empty = [(f, t) for f in dbs for t, r in profiles[f]["tables"].items()
             if r["rows"] == 0]
    L += ["## 六、有效覆盖（判断「能不能用」的关键）", "",
          "> 只看 min/max 日期会骗人：例如筹码 2021 年就有行，但 2021-2024 每年只有 3~5 千行。",
          "", "| 数据 | 有效覆盖 | 说明 |", "|---|---|---|"]
    for a_, b_, c_ in eff:
        L += [f"| {a_} | {b_} | {c_} |"]
    L += [""]

    L += ["## 七、空表（已建结构但未填数据）", ""]
    if empty:
        for f, t in empty:
            L.append(f"- `{f}` / `{t}`")
    else:
        L.append("无")
    L.append("")

    L += ["## 八、日期格式与口径（重要）", "",
          "- **`YYYYMMDD`**：kline / 资金流 / 两融 / ETF / 行业PE / 涨停 / 板块 / 情绪 / 分钟线 / 公告",
          "- **`YYYY-MM-DD`**：`lhb_daily.trade_date`、`north_flow.date`、`high_low.date`、`fundamental.date`",
          "- **`YYYYMMDDHHMMSS`**：`kline_min5.dt`",
          "- K 线全库 **qfq（基准=最新）**，`volume=股`、`amount=元`；写入落 `kline_YYYY` 分表",
          "- `kline_daily` 是 **UNION ALL 视图**，`MAX(date)` 会扫全部年度表（约 2.7s），运维查询请用 `kline_{当年}`",
          "- 指数用**带前缀代码**存储：`sh000001`（上证指数）/`sz399001`/`sh000300`，与个股 `000001`（平安银行）区分",
          ""]

    text = "\n".join(L) + "\n"
    open(a.md, "w", encoding="utf-8").write(text)
    json.dump(profiles, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n[md]   -> {a.md}")
    print(f"[json] -> {a.json}")
    print(f"总计 {total_mb/1024:.2f} GB / {total_tables} 表 / {total_rows:,} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
