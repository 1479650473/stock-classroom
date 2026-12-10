# -*- coding: utf-8 -*-
"""每周数据库巡检（周五收盘后跑）。

覆盖：
  1  磁盘 / 各库体积 / 备份年龄
  2  完整性  PRAGMA quick_check
  3  鲜度    每张关键表最新日期 vs 应有交易日（按 T+1 豁免）
  4  覆盖度  全市场表在最新交易日的行数 / 行数比
  5  异常    全零 K 线、停牌填充、重复键、幽灵日期
  6  管线    update_marker 状态 + 退出码日志 + 是否仍在跑
  7  接口    数据源连通性探测（东财/新浪/腾讯/巨潮/东财公告）
  8  冗余    每种数据类型"接口数"矩阵 + 探测结论
  9  口径    检查是否还有别的 kline.db/notices.db 游离在主库之外

退出码：0 = 全绿或有 WARN；1 = 有 FAIL。
用法:
    .\\.update-venv\\Scripts\\python.exe scripts\\db_maintenance\\weekly_health.py
    .\\.update-venv\\Scripts\\python.exe scripts\\db_maintenance\\weekly_health.py --no-net --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
PROJECTS = os.path.dirname(ROOT)

OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"

# (db, table, date_col, 允许落后交易日, 说明)
SPECS = [
    ("kline.db", "@kline_year", "date", 0, "日K年度分表"),
    ("kline.db", "etf_daily", "date", 1, "源 T+1"),
    ("kline.db", "fund_flow_daily", "date", 0, "无 date 索引"),
    ("kline.db", "lhb_daily", "trade_date", 1, "T+1；横线格式"),
    ("kline.db", "margin_daily", "date", 1, "源 T+1"),
    ("kline.db", "limit_up", "date", 0, ""),
    ("kline.db", "market_daily", "date", 0, ""),
    ("kline.db", "north_flow", "date", 1, "仅东财源"),
    ("kline.db", "high_low", "date", 1, "仅东财源"),
    ("kline.db", "board_daily", "date", 0, ""),
    ("kline.db", "industry_pe", "date", 0, ""),
    ("kline.db", "chip_distribution", "date", 1, "250 天重算，随 K 线 T+1"),
    ("kline.db", "stock_list", None, None, "名录"),
    ("fundamental.db", "fundamental", "date", 0, "PE/PB"),
    ("minute.db", "kline_min5", "dt", 0, "dt=YYYYMMDDHHMMSS"),
    ("notices.db", "notices", "date", 0, "公告库"),
]

# (db, table, date_col, 阈值, 回看窗口(交易日), 说明)
# fundamental 是"按 code%3 轮换"，单日只有 ~1/3，必须按 3 日窗口合并算覆盖率
COVERAGE = [
    ("kline.db", "fund_flow_daily", "date", 0.80, 1, "单日应全市场"),
    ("kline.db", "chip_distribution", "date", 0.80, 1, "单日应全市场"),
    ("kline.db", "margin_daily", "date", 0.60, 1, "两融标的池"),
    ("fundamental.db", "fundamental", "date", 0.65, 3, "code%3 轮换；轮换宇宙约 4070，天花板≈75%"),
]

SOURCES = {
    "东财-datacenter": "https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_LHB_BOARDDETAIL&pageSize=1",
    "东财-push2his(K线)": "https://92.push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.600036&klt=101&fqt=1&beg=20261001&end=20500101&fields1=f1&fields2=f51,f53",
    "东财-公告": "https://np-anotice-stock.eastmoney.com/api/security/ann?page_size=1&page_index=1&ann_type=A&client_source=web&stock_list=",
    "新浪-资金流": "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs?daima=sh600036",
    "腾讯-行情": "https://qt.gtimg.cn/q=sh600036",
    "巨潮-行业PE": "https://www.cninfo.com.cn/",
}

# 只做 quick_check 的小库；minute.db/notices 太大，默认跳过（--full 才查）
LIGHT_CHECK = ["kline.db", "fundamental.db", "fund_arb.db", "stock_cache.db", "sim_trade.db"]
FULL_CHECK = ["kline.db", "fundamental.db", "fund_arb.db", "minute.db", "notices.db"]

REDUNDANCY = [
    ("日K线", ["东财-push2his(K线)", "腾讯-行情", "新浪-资金流"], "akshare.stock_zh_a_hist + 新浪直连 fallback"),
    ("ETF 日线", ["新浪-资金流", "东财-push2his(K线)"], "ak_fetch_etf_kline：新浪为主"),
    ("资金流", ["新浪-资金流", "东财-datacenter"], "ak_fetch_fund_flow：新浪为主"),
    ("龙虎榜", ["东财-datacenter"], "ak_fetch_lhb_range：**单源**"),
    ("两融", ["东财-datacenter"], "ak_fetch_margin_day：**单源**"),
    ("北向资金", ["东财-datacenter"], "ak_get_north_flow：**单源（已知缺口）**"),
    ("新高新低", ["东财-datacenter"], "ak_get_high_low：**单源（已知缺口）**"),
    ("涨停池", ["东财-datacenter"], "ak_get_limit_up：**单源**"),
    ("板块指数", ["巨潮-行业PE", "东财-datacenter"], "THS + 东财"),
    ("行业PE", ["巨潮-行业PE"], "cache_industry_pe：巨潮 **单源**"),
    ("公告", ["东财-公告", "巨潮-行业PE"], "notice_sync：东财；巨潮可作备源（未接）"),
    ("分钟线", ["baostock"], "baostock 主源（另有新浪仅 8 天）"),
    ("实时快照", ["腾讯-行情", "新浪-资金流"], "ak_get_spot_all + 新浪 fallback"),
]

STRAY_NAMES = {"kline.db", "notices.db", "fundamental.db", "minute.db", "fund_arb.db"}


class Report:
    def __init__(self):
        self.checks = []
        self.sec = ""

    def section(self, name):
        self.sec = name

    def add(self, name, status, detail, extra=None):
        self.checks.append({"section": self.sec, "check": name, "status": status,
                            "detail": detail, "extra": extra or {}})
        mark = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL", INFO: "INFO"}[status]
        print(f"  [{mark}] {name}: {detail}")

    def counts(self):
        c = {OK: 0, WARN: 0, FAIL: 0, INFO: 0}
        for x in self.checks:
            c[x["status"]] += 1
        return c


def dbpath(name):
    return os.path.join(DATA, name)


def ro(p):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return "file:" + q + "?mode=ro"


def norm(d):
    if d is None:
        return None
    return str(d).replace("-", "").replace("/", "")[:8]


def load_calendar():
    p = os.path.join(DATA, "trade_calendar.json")
    if not os.path.exists(p):
        return None
    try:
        return sorted({str(x).replace("-", "") for x in json.load(open(p, encoding="utf-8"))})
    except Exception:  # noqa: BLE001
        return None


def latest_trading_day(cal, lag=0):
    today = datetime.now().strftime("%Y%m%d")
    days = [d for d in cal if d <= today]
    if not days:
        return None
    i = len(days) - 1 - lag
    return days[i] if i >= 0 else None


def kline_year_table(con):
    rows = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'").fetchall()
    years = sorted((r[0] for r in rows), key=lambda x: int(x.split("_")[1]))
    return years[-1] if years else None


def resolve_kline_current(con):
    """返回 (year_table, max_date)。从最新年份往回找**有数据**的年度表，跳过预建的空表（如 kline_2027）。"""
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'").fetchall()
    years = sorted((r[0] for r in rows), key=lambda x: int(x.split("_")[1]), reverse=True)
    for t in years:
        mx = con.execute(f'SELECT MAX(date) FROM "{t}"').fetchone()[0]
        if mx:
            return t, norm(mx)
    return (years[0] if years else None), None


def probe_baostock():
    """baostock 是分钟线唯一主源，用登录/登出探活（自带超时壳）。"""
    try:
        import baostock as bs
        r = bs.login()
        ok = getattr(r, "error_code", "1") == "0"
        bs.logout()
        return ok, f"login error_code={getattr(r, 'error_code', '?')} {getattr(r, 'error_msg', '')[:60]}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:80]}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-net", action="store_true")
    ap.add_argument("--full", action="store_true", help="包含 minute.db/notices.db 的 quick_check（更慢）")
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    a = ap.parse_args()
    stamp = datetime.now().strftime("%Y%m%d")
    outdir = os.path.join(ROOT, "output", "db_maintenance")
    os.makedirs(outdir, exist_ok=True)
    a.json = a.json or os.path.join(outdir, f"weekly_{stamp}.json")
    a.md = a.md or os.path.join(outdir, f"weekly_{stamp}.md")

    rep = Report()
    cal = load_calendar()
    started = time.time()
    print(f"=== 数据库周检 {stamp} | root={ROOT}")

    # ---------------- 1. 磁盘 / 体积 ----------------
    rep.section("1.磁盘与体积")
    try:
        du = shutil.disk_usage("D:\\")
        free_gb = du.free / 1073741824
        st = OK if free_gb > 20 else (WARN if free_gb > 10 else FAIL)
        rep.add("D盘可用空间", st, f"{free_gb:.1f} GB 可用 / {du.total/1073741824:.0f} GB")
    except Exception as e:  # noqa: BLE001
        rep.add("D盘可用空间", WARN, f"读取失败: {e}")

    total_mb = 0
    for f in sorted(os.listdir(DATA)):
        if not f.endswith(".db"):
            continue
        p = os.path.join(DATA, f)
        mb = os.path.getsize(p) / 1048576
        total_mb += mb
        age_h = (time.time() - os.path.getmtime(p)) / 3600
        st = OK
        if f in ("kline.db", "minute.db", "fundamental.db") and age_h > 24 * 5:
            st = WARN
        rep.add(f"库 {f}", st, f"{mb:.1f} MB, {age_h:.1f} 小时前更新")
    rep.add("主库合计", INFO, f"{total_mb/1024:.2f} GB")

    # ---------------- 2. 完整性 ----------------
    rep.section("2.完整性")
    check_list = FULL_CHECK if a.full else LIGHT_CHECK
    for f in check_list:
        p = dbpath(f)
        if not os.path.exists(p):
            rep.add(f"quick_check {f}", WARN, "库不存在")
            continue
        try:
            t0 = time.time()
            con = sqlite3.connect(ro(p), uri=True, timeout=30)
            cur = con.execute("PRAGMA quick_check")
            rows = [r[0] for r in cur.fetchall()]
            con.close()
            good = rows == ["ok"]
            rep.add(f"quick_check {f}", OK if good else FAIL,
                    f"{'ok' if good else f'{len(rows)} 行异常，前 3: {rows[:3]}'} ({time.time()-t0:.0f}s)")
        except Exception as e:  # noqa: BLE001
            rep.add(f"quick_check {f}", FAIL, f"{type(e).__name__}: {e}")
    for f in [x for x in FULL_CHECK if x not in check_list]:
        rep.add(f"quick_check {f}", INFO, "跳过（大库，--full 才查）")

    # ---------------- 3. 鲜度 ----------------
    rep.section("3.鲜度")
    if cal is None:
        rep.add("交易日历", FAIL, "data/trade_calendar.json 不可用")
    else:
        today_latest = latest_trading_day(cal, 0)
        rep.add("最近交易日", INFO, today_latest)
        con_cache = {}

        def conn(db):
            if db not in con_cache:
                con_cache[db] = sqlite3.connect(ro(dbpath(db)), uri=True, timeout=30)
            return con_cache[db]

        kyear, kl_day = None, None
        try:
            kyear, kl_day = resolve_kline_current(conn("kline.db"))
        except Exception:  # noqa: BLE001
            pass

        freshness = {}
        for db, table, col, lag, note in SPECS:
            t = kyear if table == "@kline_year" else table
            if t is None:
                rep.add(f"{db}:{table}", WARN, "表不存在")
                continue
            if not os.path.exists(dbpath(db)):
                rep.add(f"{db}:{t}", FAIL, "库不存在")
                continue
            try:
                c = conn(db)
                if col is None:
                    n = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    rep.add(f"{t}", OK if n > 0 else WARN, f"{n} 行 ({note})")
                    continue
                mx = c.execute(f'SELECT MAX("{col}") FROM "{t}"').fetchone()[0]
                mxn = norm(mx)
                if mxn is None:
                    rep.add(f"{t}", FAIL, "无数据")
                    continue
                expect = latest_trading_day(cal, lag or 0)
                st = OK if mxn >= expect else (WARN if mxn >= latest_trading_day(cal, (lag or 0) + 1) else FAIL)
                freshness[t] = {"max": mxn, "raw": mx, "expect": expect, "lag": lag, "status": st}
                rep.add(f"{t}", st, f"max={mxn} 期望>={expect} (lag{lag}) {note}")
            except Exception as e:  # noqa: BLE001
                rep.add(f"{t}", FAIL, f"{type(e).__name__}: {str(e)[:80]}")

        # ---------------- 4. 覆盖度 ----------------
        rep.section("4.覆盖度")
        if kl_day is None:
            kl_day = freshness.get(kyear or "", {}).get("max")
        try:
            kn = conn("kline.db").execute(f'SELECT COUNT(*) FROM "{kyear}" WHERE date=?', (kl_day,)).fetchone()[0]
            rep.add("最新交易日 K 线行数", INFO if kn > 4000 else WARN, f"{kl_day}: {kn} 行")
            for db, table, col, thresh, win, cnote in COVERAGE:
                try:
                    fr = freshness.get(table) or {}
                    if not fr.get("raw"):
                        rep.add(f"覆盖 {table}", INFO, "鲜度未取到 max，跳过")
                        continue
                    day, dayn = fr["raw"], fr["max"]
                    kn2 = conn("kline.db").execute(
                        f'SELECT COUNT(*) FROM "{kyear}" WHERE date=?', (dayn,)).fetchone()[0]
                    if win <= 1:
                        n = conn(db).execute(
                            f'SELECT COUNT(DISTINCT code) FROM "{table}" WHERE "{col}"=?', (day,)).fetchone()[0]
                    else:
                        n = conn(db).execute(
                            f'SELECT COUNT(DISTINCT code) FROM "{table}" WHERE "{col}" IN '
                            f'(SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}"<=? '
                            f'ORDER BY "{col}" DESC LIMIT {win})', (day,)).fetchone()[0]
                    base = kn2 or kn
                    ratio = (n / base) if base else 0
                    st = OK if ratio >= thresh else (WARN if ratio >= thresh * 0.7 else FAIL)
                    rep.add(f"覆盖 {table}", st,
                            f"{dayn}(近{win}日): {n}/{base} = {ratio*100:.1f}% "
                            f"(阈值 {thresh*100:.0f}%) | {cnote}")
                except Exception as e:  # noqa: BLE001
                    rep.add(f"覆盖 {table}", WARN, f"{type(e).__name__}: {str(e)[:70]}")
        except Exception as e:  # noqa: BLE001
            rep.add("最新交易日 K 线行数", FAIL, f"{type(e).__name__}: {str(e)[:80]}")

        # ---------------- 5. 异常 ----------------
        rep.section("5.异常行")
        try:
            c = conn("kline.db")
            z = c.execute(f'SELECT COUNT(*) FROM "{kyear}" WHERE close=0 AND open=0').fetchone()[0]
            rep.add("全零 K 线", OK if z == 0 else FAIL, f"{z} 行（应为 0）")
            s = c.execute(f'SELECT COUNT(*) FROM "{kyear}" WHERE volume=0 AND close>0').fetchone()[0]
            rep.add("停牌填充行(volume=0,close>0)", OK if s == 0 else WARN, f"{s} 行")
            dup = c.execute(f'SELECT COUNT(*) FROM (SELECT code,date FROM "{kyear}" GROUP BY code,date HAVING COUNT(*)>1)').fetchone()[0]
            rep.add("重复主键", OK if dup == 0 else FAIL, f"{dup} 组")
            # 幽灵日期
            ghosts = []
            for db, table, col, lag, note in SPECS:
                t = kyear if table == "@kline_year" else table
                if col is None or not os.path.exists(dbpath(db)):
                    continue
                try:
                    mx = norm(conn(db).execute(f'SELECT MAX("{col}") FROM "{t}"').fetchone()[0])
                    if mx and kl_day and mx > kl_day:
                        ghosts.append(f"{t}={mx}")
                except Exception:  # noqa: BLE001
                    pass
            rep.add("幽灵日期", OK if not ghosts else FAIL,
                    "无" if not ghosts else f"{len(ghosts)} 张表超前于 K 线: {ghosts[:6]}")

            # 残日检测（T-DATA-04）：近 20 个交易日逐日行数 vs 中位数
            # 2026-10-26 的教训：MAX(date) 到了不代表当天是全的 —— 当天只进来 19%
            # 也会被"鲜度"判 OK。这一项专门抓"整日残缺"。
            try:
                days = c.execute(f'SELECT date, COUNT(*) FROM "{kyear}" '
                                 f'GROUP BY date ORDER BY date DESC LIMIT 20').fetchall()
                if len(days) >= 5:
                    counts = [n for _, n in days]
                    med = sorted(counts)[len(counts) // 2]
                    bad = [(d, n) for d, n in days if n < 0.9 * med]
                    rep.add("残日检测(近20交易日)", OK if not bad else FAIL,
                            f"中位 {med} 行/日；低于 90% 的天: {bad if bad else '无'}")
                else:
                    rep.add("残日检测(近20交易日)", INFO, f"样本不足 ({len(days)} 天)")
            except Exception as e:  # noqa: BLE001
                rep.add("残日检测(近20交易日)", WARN, f"{type(e).__name__}: {str(e)[:70]}")

            # 纸面盘残日污染：nav_history 里覆盖率异常的天（数据补齐后由残日守卫自动重建）
            try:
                for fn in ("paper_portfolio.json", "paper_portfolio_rank2.json"):
                    fp = os.path.join(DATA, fn)
                    if not os.path.exists(fp):
                        continue
                    stt = json.load(open(fp, encoding="utf-8"))
                    hist = (stt.get("nav_history") or [])
                    if len(hist) < 3:
                        continue
                    covs = []
                    for h in hist:
                        d8 = str(h.get("date") or "")
                        if not d8:
                            continue
                        n = c.execute(f'SELECT COUNT(DISTINCT code) FROM "{kyear}" WHERE date=?',
                                      (d8,)).fetchone()[0]
                        covs.append((d8, int(n or 0)))
                    if not covs:
                        continue
                    med2 = sorted(x[1] for x in covs)[len(covs) // 2]
                    low = [d for d, n in covs if med2 and n < 0.9 * med2]
                    tag = "v1" if "rank2" not in fn else "rank2"
                    rep.add(f"纸面盘残日 {tag}", OK if not low else WARN,
                            f"{len(covs)} 天记录，中位覆盖 {med2}；残日: {low if low else '无'}"
                            + ("（数据补齐后残日守卫会自动重建）" if low else ""))
            except Exception as e:  # noqa: BLE001
                rep.add("纸面盘残日", WARN, f"{type(e).__name__}: {str(e)[:70]}")
        except Exception as e:  # noqa: BLE001
            rep.add("异常行检查", FAIL, f"{type(e).__name__}: {str(e)[:80]}")

    # ---------------- 6. 管线状态 ----------------
    rep.section("6.管线")
    mp = os.path.join(DATA, "update_marker.json")
    if os.path.exists(mp):
        try:
            mk = json.load(open(mp, encoding="utf-8"))
            state = mk.get("_run_state")
            st = OK if state == "done" else WARN
            rep.add("update_marker", st,
                    f"state={state} ok={mk.get('ok')} started={mk.get('started')} "
                    f"elapsed={mk.get('elapsed')}s skipped={mk.get('skipped')}",
                    {"marker": {k: mk.get(k) for k in
                                ("started", "finished", "elapsed", "ok", "skipped", "_run_state",
                                 "bad_steps", "critical_failed")}})
            fr = mk.get("freshness_recheck") or {}
            rep.add("跑完后复核", OK if fr.get("summary") in (None, "", 0) or not fr.get("stale_tables") else WARN,
                    f"stale_tables={len(fr.get('stale_tables') or [])} "
                    f"ghost={len(fr.get('ghost_dates') or [])} kline_missing={len(fr.get('kline_missing') or [])}")
            au = (mk.get("audit") or {}).get("summary")
            rep.add("启动时缺口审计", INFO, str(au)[:300])
        except Exception as e:  # noqa: BLE001
            rep.add("update_marker", WARN, f"解析失败: {e}")
    else:
        rep.add("update_marker", WARN, "不存在")

    ec = os.path.join(DATA, "logs", "update_daily_exitcodes.log")
    if os.path.exists(ec):
        tail = open(ec, encoding="utf-8", errors="ignore").read().strip().splitlines()[-8:]
        bad = [l for l in tail if "exit=" in l and "exit=0" not in l]
        rep.add("退出码日志", OK if not bad else WARN, f"最近 8 条, 非 0: {len(bad)}; tail={tail[-2:]}")
    else:
        rep.add("退出码日志", WARN, "不存在")

    # ---------------- 7. 接口连通性 ----------------
    rep.section("7.接口连通性")
    probe = {}
    if a.no_net:
        rep.add("探测", INFO, "已跳过 (--no-net)")
    else:
        try:
            import requests
            ua = {"User-Agent": "Mozilla/5.0"}
            for name, url in SOURCES.items():
                t0 = time.time()
                probe[name] = {"status": None, "ms": None, "ok": False}
                # 先走系统代理；失败再绕过代理（本机代理白名单可能漏掉某些东财域名）
                for trust in (True, False):
                    try:
                        s = requests.Session()
                        s.trust_env = trust
                        r = s.get(url, headers=ua, timeout=12)
                        ms = (time.time() - t0) * 1000
                        ok = r.status_code < 500
                        probe[name] = {"status": r.status_code, "ms": round(ms), "ok": ok,
                                       "trust_env": trust}
                        rep.add(f"源 {name}", OK if ok else WARN,
                                f"HTTP {r.status_code} {ms:.0f}ms" + ("" if trust else "（绕过代理）"))
                        break
                    except Exception as e:  # noqa: BLE001
                        if not trust:
                            probe[name]["err"] = f"{type(e).__name__}: {str(e)[:60]}"
                            rep.add(f"源 {name}", WARN,
                                    f"{type(e).__name__}: {str(e)[:60]}")
            # baostock：分钟线唯一主源，走库登录探活
            ok, msg = probe_baostock()
            probe["baostock"] = {"ok": ok, "msg": msg}
            rep.add("源 baostock", OK if ok else WARN, msg)
        except Exception as e:  # noqa: BLE001
            rep.add("探测", WARN, f"requests 不可用: {e}")

    # ---------------- 8. 冗余矩阵 ----------------
    rep.section("8.接口冗余")
    thin = []
    for data, srcs, note in REDUNDANCY:
        up = [s for s in srcs if probe.get(s, {}).get("ok")]
        if a.no_net:
            st = INFO
        else:
            st = OK if len(up) >= 2 else (WARN if len(up) == 1 else FAIL)
        if not a.no_net and len(up) < 2:
            thin.append(data)
        rep.add(f"冗余 {data}", st, f"可用源 {len(up)}/{len(srcs)} {up} | {note}",
                {"sources": srcs, "up": up})
    rep.add("单源数据类型", WARN if thin else OK, f"{len(thin)} 种: {thin}")

    # ---------------- 9. 口径一致性 ----------------
    rep.section("9.口径一致性")
    stray = []
    for dp, dns, fns in os.walk(PROJECTS):
        dns[:] = [d for d in dns if d not in
                  {"node_modules", ".git", "backups", "__pycache__", ".venv", "third_party",
                   "logs", "output", "dist", "target", "build", "site-packages"}]
        if os.path.abspath(dp) == os.path.abspath(DATA):
            continue
        for fn in fns:
            if fn in STRAY_NAMES:
                stray.append(os.path.relpath(os.path.join(dp, fn), PROJECTS))
    rep.add("主库之外的同类库文件", OK if not stray else WARN,
            "无" if not stray else f"{len(stray)} 个: {stray[:6]}")

    # ---------------- 10. 派生表（st_history / limit_event）----------------
    rep.section("10.派生表")
    try:
        lc = sqlite3.connect(ro(dbpath("kline.db")), uri=True, timeout=60)
        has = {r[0] for r in lc.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('st_history','limit_event','suspend_history','trade_day')")}
        if "st_history" not in has:
            rep.add("st_history", FAIL, "表不存在（先跑 scripts/derive_st_history.py）")
        else:
            n_iv = lc.execute("SELECT COUNT(*) FROM st_history").fetchone()[0]
            n_now = lc.execute("SELECT COUNT(DISTINCT code) FROM st_history WHERE end_date='99999999'").fetchone()[0]
            mb_st = lc.execute(
                "SELECT COUNT(*) FROM stock_list WHERE name LIKE '%ST%' AND ("
                "code LIKE '600%' OR code LIKE '601%' OR code LIKE '603%' OR code LIKE '605%' OR "
                "code LIKE '000%' OR code LIKE '001%' OR code LIKE '002%' OR code LIKE '003%')").fetchone()[0]
            inter = lc.execute(
                "SELECT COUNT(*) FROM st_history h WHERE h.end_date='99999999' AND h.code IN "
                "(SELECT code FROM stock_list WHERE name LIKE '%ST%')").fetchone()[0]
            rep.add("st_history", OK if n_now > 0 else FAIL,
                    f"{n_iv} 区间 / 当前 ST {n_now} 只 / 名录主板 ST {mb_st} → 交集 {inter}")
            if mb_st and inter < mb_st * 0.9:
                rep.add("st_history 覆盖", WARN, f"名录 ST 主板 {mb_st} 只，只覆盖 {inter} 只")
        if "limit_event" not in has:
            rep.add("limit_event", FAIL, "表不存在（先跑 scripts/derive_limit_events.py）")
        else:
            n_ev = lc.execute("SELECT COUNT(*) FROM limit_event").fetchone()[0]
            mx_ev = lc.execute("SELECT MAX(date) FROM limit_event").fetchone()[0]
            rep.add("limit_event", OK if n_ev > 0 else FAIL,
                    f"{n_ev:,} 行 / 最新 {mx_ev} / 分布 "
                    f"{lc.execute('SELECT rate, COUNT(*) FROM limit_event GROUP BY rate ORDER BY 2 DESC').fetchall()}")
            try:
                rows = lc.execute("""
                    SELECT m.date, m.lu_count,
                           (SELECT COUNT(*) FROM limit_event e
                             WHERE e.date=m.date AND e.dir='up' AND e.close_hit=1)
                    FROM market_daily m WHERE m.date>='20160101' AND m.lu_count>0
                    ORDER BY m.date""").fetchall()
                if rows:
                    diffs = sorted(abs(r[2] - r[1]) for r in rows)
                    med = diffs[len(diffs) // 2]
                    mae = sum(diffs) / len(diffs)
                    bias = sum(r[2] - r[1] for r in rows) / len(rows)
                    rep.add("派生 vs 东财涨停家数", OK if med <= 8 else WARN,
                            f"{len(rows)} 个可比日: 中位差={med:.1f} 平均差={mae:.1f} "
                            f"偏差={bias:+.1f}（参考 market_daily 自身有零值缺口）")
            except Exception:  # noqa: BLE001
                pass

        # 停牌区间（P0-3）：缺行 ≠ 停牌，这张表是两者的判别依据
        if "suspend_history" not in has:
            rep.add("suspend_history", WARN, "表不存在（先跑 scripts/derive_suspend_history.py）")
        else:
            n_sp = lc.execute("SELECT COUNT(*) FROM suspend_history").fetchone()[0]
            n_code = lc.execute("SELECT COUNT(DISTINCT code) FROM suspend_history").fetchone()[0]
            conf = lc.execute("SELECT COUNT(*) FROM suspend_history WHERE confirmed=1").fetchone()[0]
            ratio = (conf / n_sp) if n_sp else 0
            rep.add("suspend_history",
                    OK if n_sp > 0 and ratio >= 0.7 else WARN,
                    f"{n_sp:,} 区间 / {n_code:,} 只 / 公告佐证 {ratio*100:.0f}%")
            # 残日必须**不**被算成停牌：拿最近一个残日抽查
            try:
                bad = lc.execute(
                    "SELECT COUNT(*) FROM suspend_history WHERE start_date<=? AND end_date>=?",
                    (kl_day, kl_day)).fetchone()[0] if kl_day else 0
                rep.add("停牌 vs 残日 判别", INFO, f"{kl_day} 当日判为停牌 {bad} 只（残日应≈0）")
            except Exception:  # noqa: BLE001
                pass
        lc.close()
    except Exception as e:  # noqa: BLE001
        rep.add("派生表", FAIL, f"{type(e).__name__}: {str(e)[:80]}")

    # ---------------- 11. 指数/股票裸码碰撞（2026-11-04 新增）----------------
    # 背景：裸 6 位码跨市场碰撞（000001 平安银行 / sh000001 上证指数 等），
    # 10-25 换库后仍反复出现；11-01 修了 4,197 行，10-30 又被管线写回 4 行。
    # 抓取侧守卫见 backend/index_collision.py（挂 _bulk_insert_kline）。
    rep.section("11.指数污染")
    try:
        import sys as _sys
        _proj = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if _proj not in _sys.path:
            _sys.path.insert(0, _proj)
        from backend.index_collision import scan_collisions  # noqa: PLC0415
        kc = sqlite3.connect(ro(dbpath("kline.db")), uri=True, timeout=60)
        hits = scan_collisions(kc, years=range(datetime.now().year - 2, datetime.now().year + 1))
        kc.close()
        total = sum(sum(v.values()) for v in hits.values())
        if total:
            detail = "; ".join(f"{bare}:{sum(v.values())}" for bare, v in list(hits.items())[:8])
            rep.add("指数行混入股票裸码", FAIL,
                    f"{total} 行（{detail}）→ 跑 python backend/strategy/fix_index_collision.py --apply")
        else:
            rep.add("指数行混入股票裸码", OK, "近 3 年无污染（抓取侧守卫 backend/index_collision.py 生效）")
    except Exception as e:  # noqa: BLE001
        rep.add("指数行混入股票裸码", INFO, f"检查跳过: {type(e).__name__}: {str(e)[:80]}")

    # ---------------- 汇总 ----------------
    c = rep.counts()
    verdict = FAIL if c[FAIL] else (WARN if c[WARN] else OK)
    elapsed = time.time() - started
    print(f"\n=== 结论: {verdict}  OK={c[OK]} WARN={c[WARN]} FAIL={c[FAIL]} INFO={c[INFO]} "
          f"耗时 {elapsed:.1f}s")
    if c[FAIL]:
        print("--- FAIL 明细 ---")
        for x in rep.checks:
            if x["status"] == FAIL:
                print(f"  {x['section']} / {x['check']}: {x['detail']}")

    result = {"generated_at": datetime.now().isoformat(timespec="seconds"),
              "verdict": verdict, "counts": c, "elapsed_s": round(elapsed, 1),
              "checks": rep.checks, "probe": probe, "freshness": freshness if cal else {}}
    json.dump(result, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[json] -> {a.json}")

    # markdown
    lines = [f"# 数据库周检 {stamp}", "",
             f"- 结论：**{verdict}**  （OK {c[OK]} / WARN {c[WARN]} / FAIL {c[FAIL]} / INFO {c[INFO]}）",
             f"- 生成时间：{result['generated_at']}  耗时 {elapsed:.1f}s", ""]
    cur = None
    for x in rep.checks:
        if x["section"] != cur:
            cur = x["section"]
            lines += ["", f"## {cur}", "", "| 状态 | 检查项 | 详情 |", "|---|---|---|"]
        lines.append(f"| {x['status']} | {x['check']} | {str(x['detail']).replace('|','/')[:180]} |")
    open(a.md, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"[md]   -> {a.md}")
    return 1 if c[FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())
