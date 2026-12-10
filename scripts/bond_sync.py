# -*- coding: utf-8 -*-
"""可转债数据接入：要素表 + 日K + 债券指数 → `data/bond.db`。

## 数据源（实测 2026-11-05，akshare 1.18.64）
| 数据 | akshare 接口 | 实测 |
|---|---|---|
| 转债要素/比价（东财） | `bond_cov_comparison()` | 317 行 × 20 列，5.4s，含转股价/转股价值/溢价率/纯债价值/强赎回售条款/上市日 |
| 实时全表（新浪） | `bond_zh_hs_cov_spot()` | 326 行 × 15 列，1.2s，含开高低收量额（可构造当日日K）|
| 单只历史日K（新浪） | `bond_zh_hs_cov_daily(symbol='sh113050')` | 978 行，0.7s —— **无 start/end 参数，只能拉全历史**，且"大量抓取容易封 IP" |
| 债券指数（新浪） | `stock_zh_index_daily('sh000832')` | 中证转债 1,529 行 / 国债指数 5,787 行 / 企债指数 4,271 行 |

## 模式
- `--mode daily`（默认，~10s）：东财比价表 + 新浪实时全表 + 3 条债券指数
  * 更新 `bond_list` 要素
  * 用实时全表的开高低收量额写**当日** `bond_daily` 行（东财比价表没有成交量）
  * 债券指数每次全量 upsert（1.2 万行，很便宜）
- `--mode full`（~6-9 分钟）：逐只拉新浪全历史日K
  * 新浪风控：串行 + 0.25s 间隔 + 失败重试 2 次
- `--mode auto`：`bond_daily` 行数 < 1 万 或 最新日期落后 > 10 天 → full，否则 daily

## 表（data/bond.db）
- `bond_list`   转债要素（最新估值/条款/正股）
- `bond_daily`  转债日K（OHLC + 成交量/成交额，价格单位=元/张，面值 100）
- `bond_index`  债券指数（中证转债 sh000832 / 国债指数 sh000012 / 企债指数 sh000013）

用法：
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_sync.py --mode auto
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_sync.py --mode full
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

# 债券指数：优先东方财富（stock_zh_index_daily_em，更新到当天），新浪作回退 ——
# 实测新浪 sh000832 停在 2018-12、sh000013 停在 2020-12（已停更），不能作为日常源。
INDEX_LIST = [
    ("sh000832", "中证转债"),
    ("sh000012", "国债指数"),
    ("sh000013", "企债指数"),
    ("sz399997", "中证全债"),
]

DDL = [
    """CREATE TABLE IF NOT EXISTS bond_list (
        code TEXT PRIMARY KEY, symbol TEXT, name TEXT,
        trade REAL, change_pct REAL,
        underlying_code TEXT, underlying_name TEXT, underlying_price REAL,
        conv_price REAL, conv_value REAL, premium_rate REAL,
        pure_bond_premium REAL, pure_bond_value REAL,
        put_trigger REAL, call_trigger REAL, maturity_redeem REAL,
        conv_start_date TEXT, list_date TEXT, apply_date TEXT,
        updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS bond_daily (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL, source TEXT DEFAULT 'akshare',
        PRIMARY KEY (code, date))""",
    "CREATE INDEX IF NOT EXISTS idx_bond_daily_date ON bond_daily(date)",
    """CREATE TABLE IF NOT EXISTS bond_index (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
        PRIMARY KEY (code, date))""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "bond_sync.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def symbol_of(code: str) -> str | None:
    """裸 6 位转债码 → 带交易所前缀的新浪 symbol。"""
    c = str(code).strip()
    if not (len(c) == 6 and c.isdigit()):
        return None
    if c[:3] in ("110", "111", "113", "118", "132"):
        return "sh" + c
    if c[:3] in ("123", "127", "128", "120", "125"):
        return "sz" + c
    return None


def num(v):
    try:
        if v is None or v == "" or v == "-":
            return None
        return float(v)
    except Exception:  # noqa: BLE001
        return None


# ─────────────────────────── 要素表 ───────────────────────────
def sync_list(con) -> dict:
    import akshare as ak
    t0 = time.time()
    df = ak.bond_cov_comparison()
    cols = {
        "转债代码": "code", "转债名称": "name", "转债最新价": "trade", "转债涨跌幅": "change_pct",
        "正股代码": "underlying_code", "正股名称": "underlying_name", "正股最新价": "underlying_price",
        "转股价": "conv_price", "转股价值": "conv_value", "转股溢价率": "premium_rate",
        "纯债溢价率": "pure_bond_premium", "纯债价值": "pure_bond_value",
        "回售触发价": "put_trigger", "强赎触发价": "call_trigger", "到期赎回价": "maturity_redeem",
        "开始转股日": "conv_start_date", "上市日期": "list_date", "申购日期": "apply_date",
    }
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("转债代码") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            continue
        rec = {k: r.get(k) for k in cols}
        rows.append((
            code, symbol_of(code), str(rec.get("转债名称") or "").strip(),
            num(rec.get("转债最新价")), num(rec.get("转债涨跌幅")),
            str(rec.get("正股代码") or "").strip(), str(rec.get("正股名称") or "").strip(),
            num(rec.get("正股最新价")),
            num(rec.get("转股价")), num(rec.get("转股价值")), num(rec.get("转股溢价率")),
            num(rec.get("纯债溢价率")), num(rec.get("纯债价值")),
            num(rec.get("回售触发价")), num(rec.get("强赎触发价")), num(rec.get("到期赎回价")),
            str(rec.get("开始转股日") or ""), str(rec.get("上市日期") or ""),
            str(rec.get("申购日期") or ""), now,
        ))
    con.executemany(
        """INSERT OR REPLACE INTO bond_list
           (code,symbol,name,trade,change_pct,underlying_code,underlying_name,underlying_price,
            conv_price,conv_value,premium_rate,pure_bond_premium,pure_bond_value,
            put_trigger,call_trigger,maturity_redeem,conv_start_date,list_date,apply_date,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    con.commit()
    log(f"bond_list: {len(rows)} 只（东财比价表 {len(df)} 行, {time.time()-t0:.1f}s）")
    return {"listed": len(rows)}


# ─────────────────────────── 当日日K（实时全表）───────────────────────────
def sync_spot_today(con, trade_date: str) -> dict:
    import akshare as ak
    t0 = time.time()
    try:
        df = ak.bond_zh_hs_cov_spot()
    except Exception as e:  # noqa: BLE001
        log(f"!! spot 拉取失败: {type(e).__name__}: {str(e)[:120]}")
        return {"spot": 0, "error": str(e)[:100]}
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("code") or "").strip()
        sym = str(r.get("symbol") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            continue
        trade = num(r.get("trade"))
        volume = num(r.get("volume")) or 0
        if not trade or trade <= 0 or volume <= 0:
            continue                       # 未成交/停牌/定向转债（价格为 0）
        rows.append((code, trade_date,
                     num(r.get("open")) or trade, num(r.get("high")) or trade,
                     num(r.get("low")) or trade, trade,
                     volume, num(r.get("amount")), "akshare_spot"))
    con.executemany(
        "INSERT OR REPLACE INTO bond_daily (code,date,open,high,low,close,volume,amount,source) "
        "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    log(f"bond_daily[{trade_date}]: 写入 {len(rows)} 只（spot {len(df)} 行, {time.time()-t0:.1f}s）")
    return {"spot": len(df), "rows": len(rows)}


# ─────────────────────────── 债券指数 ───────────────────────────
def _fetch_index(code: str):
    """返回 (df, source)。优先东财（更新到当天），回退新浪。"""
    import akshare as ak
    try:
        df = ak.stock_zh_index_daily_em(symbol=code)
        if df is not None and len(df):
            return df, "em"
    except Exception:  # noqa: BLE001
        pass
    df = ak.stock_zh_index_daily(symbol=code)
    return df, "sina"


def sync_index(con) -> dict:
    total = 0
    skipped = []
    for code, name in INDEX_LIST:
        try:
            df, src = _fetch_index(code)
            rows = [(code, str(r["date"]).replace("-", "")[:8], num(r["open"]), num(r["high"]),
                     num(r["low"]), num(r["close"]), num(r["volume"])) for _, r in df.iterrows()]
            last = max(r[1] for r in rows)
            # 停更的指数（最新日期落后今天 30 天以上）不入库，避免"看起来有数据其实过时"
            from datetime import datetime as _dt
            lag = (_dt.now() - _dt.strptime(last, "%Y%m%d")).days
            if lag > 30:
                skipped.append(f"{code}({name}) 最新{last} 落后{lag}天")
                log(f"!! bond_index[{code} {name}] 源停更：最新 {last}（落后 {lag} 天）→ 跳过")
                continue
            # 每个指数整段替换（同 code 不混源：新浪老数据与东财新数据口径略有差异）
            con.execute("DELETE FROM bond_index WHERE code=?", (code,))
            con.executemany(
                "INSERT OR REPLACE INTO bond_index (code,date,open,high,low,close,volume) "
                "VALUES (?,?,?,?,?,?,?)", rows)
            con.commit()
            total += len(rows)
            log(f"bond_index[{code} {name}]: {len(rows)} 行（{src}）最新 {last}")
        except Exception as e:  # noqa: BLE001
            log(f"!! bond_index[{code}] 失败: {type(e).__name__}: {str(e)[:100]}")
    return {"index_rows": total, "index_skipped": skipped}


# ─────────────────────────── 历史日K（逐只，新浪）───────────────────────────
def sync_history(con, codes=None, sleep_s: float = 0.25) -> dict:
    import akshare as ak
    if codes is None:
        codes = [r[0] for r in con.execute(
            "SELECT code FROM bond_list WHERE symbol IS NOT NULL ORDER BY code")]
    log(f"全历史日K：{len(codes)} 只，串行 + {sleep_s}s 间隔（新浪风控）")
    ok = fail = rows_added = 0
    errs = []
    for i, code in enumerate(codes, 1):
        sym = symbol_of(code)
        if not sym:
            continue
        for attempt in range(3):
            try:
                df = ak.bond_zh_hs_cov_daily(symbol=sym)
                if df is None or len(df) == 0:
                    raise ValueError("空结果")
                rows = [(code, str(r["date"]).replace("-", "")[:8], num(r["open"]),
                         num(r["high"]), num(r["low"]), num(r["close"]), num(r["volume"]),
                         None, "akshare_cov") for _, r in df.iterrows()]
                con.executemany(
                    "INSERT OR REPLACE INTO bond_daily "
                    "(code,date,open,high,low,close,volume,amount,source) VALUES (?,?,?,?,?,?,?,?,?)",
                    rows)
                con.commit()
                ok += 1
                rows_added += len(rows)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    fail += 1
                    errs.append(f"{code}:{type(e).__name__}")
                else:
                    time.sleep(1.5 * (attempt + 1))
        time.sleep(sleep_s)
        if i % 50 == 0:
            log(f"  进度 {i}/{len(codes)}  ok={ok} fail={fail} rows={rows_added:,}")
    stat = con.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) "
                       "FROM bond_daily").fetchone()
    log(f"历史日K完成: ok={ok} fail={fail} 写入 {rows_added:,} | 库内 {stat[0]:,} 行 / "
        f"{stat[1]:,} 只 / {stat[2]} ~ {stat[3]}")
    return {"ok": ok, "fail": fail, "rows": rows_added, "db_rows": stat[0],
            "codes": stat[1], "latest": stat[3], "errors": errs[:10]}


def bond_daily_stat(con):
    try:
        return con.execute("SELECT COUNT(*), MAX(date) FROM bond_daily").fetchone()
    except Exception:  # noqa: BLE001
        return (0, None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("auto", "daily", "full"), default="auto")
    ap.add_argument("--sleep", type=float, default=0.25)
    args = ap.parse_args()
    os.makedirs(LOGDIR, exist_ok=True)
    con = sqlite3.connect(BOND_DB, timeout=300)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()

    n, last = bond_daily_stat(con)
    today = datetime.now().strftime("%Y%m%d")
    mode = args.mode
    if mode == "auto":
        lag = None
        if last:
            try:
                lag = (datetime.strptime(today, "%Y%m%d") - datetime.strptime(str(last)[:8], "%Y%m%d")).days
            except Exception:  # noqa: BLE001
                lag = None
        mode = "full" if (n < 10_000 or lag is None or lag > 10) else "daily"
        log(f"auto: bond_daily {n:,} 行 / 最新 {last} / 落后 {lag} 天 → 选择 {mode}")

    log(f"══ 可转债同步开始 mode={mode} ══")
    t0 = time.time()
    try:
        res = {"mode": mode}
        res.update(sync_list(con))
        res.update(sync_index(con))
        if mode == "full":
            res.update(sync_history(con, sleep_s=args.sleep))
        else:
            res.update(sync_spot_today(con, today))
            # 日更也顺手补"新上市债"的历史（首次出现且已上市 >=2 天的 code 拉一次全历史）。
            # 过滤未上市：list_date 为空/'-'/未来 → 新浪必然没有日K，反复重试只会拖慢日常任务
            # （2026-11-05 实测 6 只失败全属于此类：申菱 list_date=明日、华海定转/中鼎转03 无上市日）。
            try:
                cand = con.execute(
                    """SELECT l.code, l.list_date FROM bond_list l
                       LEFT JOIN bond_daily d ON d.code=l.code
                       WHERE d.code IS NULL AND l.symbol IS NOT NULL LIMIT 80""").fetchall()
                cutoff = (datetime.now() - timedelta(days=2)).strftime("%Y%m%d")
                new_codes = [c for c, ld in cand
                             if ld and str(ld).strip() not in ("-", "") and str(ld)[:8] <= cutoff][:40]
            except Exception:  # noqa: BLE001
                new_codes = []
            if new_codes:
                log(f"  补新债历史 {len(new_codes)} 只")
                res["history_new"] = sync_history(con, codes=new_codes, sleep_s=args.sleep)
        log(f"══ 完成 mode={mode} 耗时 {time.time()-t0:.0f}s | {res} ══")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 同步失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
