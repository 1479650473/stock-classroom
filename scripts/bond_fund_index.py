# -*- coding: utf-8 -*-
"""自建「二级债基等权指数」（混合债券型二级基金）→ bond.db.bond_index。

## 为什么自建
官方口径的「混合债券型二级基金指数」拿不到稳定源（2026-11-05 实测）：
- 中证官网基金指数系列（H110xx）接口被 WAF 拦（403，连首页预热后仍拦）；
- 同花顺自编 701008「混合债券型二级基金指数」的公开 K 线接口 404；
- 东财/新浪指数接口不收录该指数。
但基金净值是公开且稳定的：东财 `fund_open_fund_info_em`（累计净值走势）0.61s/只，
全市场当日净值 `fund_open_fund_daily_em` 一次请求 2.4 万只。

## 口径
- 样本：`fund_arb.db.fund_purchase` 中 `ftype='债券型-混合二级'` 的基金（2026-11-05 为 2,001 只），
  按去掉末尾 A/B/C/E/I 份额后缀的基金名去重（A/C 是同一只基金的份额，不能重复计权）。
- 收益：用**累计净值**（含分红再投），fund_ret_t = acc_nav_t / acc_nav_{t-1} - 1
- 指数：等权，日收益 = 当日有净值且前一日也有净值的基金的平均收益；index_t = index_{t-1} × (1+ret)
  基点 1000；起始日 = 首个样本数 ≥100 的日期（早于此样本太少，指数无意义）。
- `bond_index.volume` 复用为**当日参与计算的基金数**（透明记录覆盖度）。

## 已知偏差（必须在文档中标注）
- **幸存者偏差**：只含当前存续的二级债基，已清盘/转型的基金不在样本 → 指数收益偏高。
- 份额去重按名称后缀，可能误合并/误拆（如 "债券A" 与 "债券C" 合并正确，"债券" 无后缀单独算）。
- 基金申购/赎回费、T+1 确认等交易成本未计入。

## 用法
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_fund_index.py --mode build   # 首次/重建（约 5-8 分钟）
  .\\.update-venv\\Scripts\\python.exe scripts\\bond_fund_index.py --mode daily   # 每日（1 次请求，约 15s）

原始净值缓存在 `output/bond_fund_nav/<code>.json`，可断点续跑。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import sys
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOND_DB = os.path.join(ROOT, "data", "bond.db")
FUND_DB = os.path.join(ROOT, "data", "fund_arb.db")
CACHE = os.path.join(ROOT, "output", "bond_fund_nav")
LOGDIR = os.path.join(ROOT, "data", "logs")
INDEX_CODE = "SELF_2BOND"
INDEX_NAME = "二级债基等权指数（自建）"
MIN_FUNDS = 100
WORKERS = 5

DDL = [
    """CREATE TABLE IF NOT EXISTS bond_index_meta (
        code TEXT PRIMARY KEY, name TEXT, method TEXT, source TEXT, updated_at TEXT)""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "bond_fund_index.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def share_stem(name: str) -> str:
    """去掉末尾份额后缀（A/C/E/I/H 等），用于 A/C 份额去重。"""
    n = str(name).strip()
    m = re.match(r"^(.*?)([A-Za-z])$", n)
    if m and m.group(2).upper() in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        return m.group(1)
    return n


def load_universe(con_fund) -> list[tuple[str, str]]:
    rows = con_fund.execute(
        "SELECT code, name FROM fund_purchase WHERE ftype='债券型-混合二级' ORDER BY code").fetchall()
    seen, out = set(), []
    for code, name in rows:
        stem = share_stem(name)
        if stem in seen:
            continue
        seen.add(stem)
        out.append((code, name))
    return out


def fetch_nav(code: str, retries: int = 3) -> list[tuple[str, float]] | None:
    """单只基金累计净值走势（带缓存）。返回 [(YYYYMMDD, acc_nav)] 升序。"""
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, f"{code}.json")
    if os.path.exists(p) and os.path.getsize(p) > 2:
        try:
            data = json.load(open(p, encoding="utf-8"))
            return [(d, float(v)) for d, v in data]
        except Exception:  # noqa: BLE001
            pass
    import akshare as ak
    for attempt in range(retries):
        try:
            df = ak.fund_open_fund_info_em(symbol=code, indicator="累计净值走势")
            if df is None or len(df) == 0:
                return None
            out = []
            for _, r in df.iterrows():
                d = str(r["净值日期"]).replace("-", "")[:8]
                try:
                    v = float(r["累计净值"])
                except Exception:  # noqa: BLE001
                    continue
                if v > 0:
                    out.append((d, v))
            out.sort()
            json.dump(out, open(p, "w", encoding="utf-8"))
            return out
        except Exception:  # noqa: BLE001
            time.sleep(1.2 * (attempt + 1))
    return None


def build(con) -> dict:
    con_fund = sqlite3.connect(FUND_DB, timeout=120)
    universe = load_universe(con_fund)
    con_fund.close()
    log(f"样本（去重份额后）: {len(universe)} 只")

    t0 = time.time()
    navs: dict[str, list[tuple[str, float]]] = {}
    fail = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(fetch_nav, code): code for code, _ in universe}
        for i, f in enumerate(as_completed(futs), 1):
            code = futs[f]
            try:
                data = f.result()
            except Exception:  # noqa: BLE001
                data = None
            if data:
                navs[code] = data
            else:
                fail += 1
            if i % 200 == 0:
                log(f"  净值进度 {i}/{len(universe)} 成功 {len(navs)} 失败 {fail} 耗时 {time.time()-t0:.0f}s")
    log(f"净值拉取完成: 成功 {len(navs)} / {len(universe)}，失败 {fail}，耗时 {time.time()-t0:.0f}s")

    # 逐基金日收益 → 逐日等权平均
    day_ret: dict[str, list[float]] = {}
    for code, series in navs.items():
        prev = None
        for d, v in series:
            if prev is not None and prev > 0:
                day_ret.setdefault(d, []).append(v / prev - 1.0)
            prev = v

    dates = sorted(day_ret)
    level = 1000.0
    started = False
    rows = []
    for d in dates:
        rets = day_ret[d]
        if not started:
            if len(rets) < MIN_FUNDS:
                continue
            started = True
            ret = 0.0
        else:
            ret = statistics.fmean(rets)
        level *= (1.0 + ret)
        rows.append((INDEX_CODE, d, level, level, level, level, len(rets)))

    con.execute("DELETE FROM bond_index WHERE code=?", (INDEX_CODE,))
    con.executemany(
        "INSERT OR REPLACE INTO bond_index (code,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
        rows)
    con.execute(
        "INSERT OR REPLACE INTO bond_index_meta (code,name,method,source,updated_at) VALUES (?,?,?,?,?)",
        (INDEX_CODE, INDEX_NAME,
         "等权；累计净值日收益；A/C 份额按名称去重；volume=当日参与基金数",
         "akshare fund_open_fund_info_em（东财）", datetime.now().isoformat(timespec="seconds")))
    con.commit()
    log(f"指数构建完成: {len(rows)} 天，{rows[0][1] if rows else '-'} ~ {rows[-1][1] if rows else '-'}，"
        f"末日 {rows[-1][3]:.2f}（{rows[-1][6]} 只）")
    return {"days": len(rows), "start": rows[0][1] if rows else None,
            "end": rows[-1][1] if rows else None, "funds": len(navs), "fail": fail}


def daily_update(con) -> dict:
    """用东财全市场当日净值（1 次请求）追加当日指数点。"""
    import akshare as ak
    con_fund = sqlite3.connect(FUND_DB, timeout=120)
    universe = load_universe(con_fund)
    con_fund.close()
    codes = {c for c, _ in universe}

    t0 = time.time()
    df = ak.fund_open_fund_daily_em()
    log(f"全市场当日净值: {len(df)} 行, {time.time()-t0:.1f}s")
    # 列名形如 '2026-11-05-累计净值' / '2026-11-04-累计净值'
    dcols = [c for c in df.columns if str(c).endswith("-累计净值")]
    if len(dcols) < 2:
        raise RuntimeError(f"净值批量接口列异常: {list(df.columns)[:6]}")
    cols = sorted(dcols)          # 升序：前一日、当日
    prev_col, cur_col = cols[0], cols[-1]
    d_prev = str(prev_col)[:10].replace("-", "")
    d_cur = str(cur_col)[:10].replace("-", "")

    last = con.execute("SELECT date, close FROM bond_index WHERE code=? ORDER BY date DESC LIMIT 1",
                       (INDEX_CODE,)).fetchone()
    if last and str(last[0]) >= d_cur:
        log(f"指数已是最新（{last[0]}），跳过")
        return {"skipped": True, "latest": last[0]}
    if not last:
        raise RuntimeError("自建指数历史不存在，请先 --mode build")

    rets = []
    for _, r in df.iterrows():
        code = str(r.get("基金代码") or "")
        if code not in codes:
            continue
        try:
            p = float(r[prev_col])
            c = float(r[cur_col])
        except Exception:  # noqa: BLE001
            continue
        if p > 0 and c > 0:
            rets.append(c / p - 1.0)
    if len(rets) < 20:
        log(f"!! 当日有效样本过少（{len(rets)}），不更新")
        return {"error": "too_few", "n": len(rets)}
    ret = statistics.fmean(rets)
    if str(last[0]) == d_prev:
        new_level = float(last[1]) * (1.0 + ret)
    else:
        # 与上一指数点之间有缺口（漏跑）：只能按单日收益近似，标注 gaps
        new_level = float(last[1]) * (1.0 + ret)
        log(f"!! 指数上一日 {last[0]} 与净值日期 {d_prev} 不连续，按单日收益近似")
    con.execute(
        "INSERT OR REPLACE INTO bond_index (code,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
        (INDEX_CODE, d_cur, new_level, new_level, new_level, new_level, len(rets)))
    con.commit()
    log(f"指数更新: {d_cur} = {new_level:.2f}（{len(rets)} 只，日收益 {ret*100:+.3f}%）")
    return {"date": d_cur, "level": round(new_level, 2), "funds": len(rets), "ret_pct": round(ret * 100, 3)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("build", "daily"), default="daily")
    a = ap.parse_args()
    con = sqlite3.connect(BOND_DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()
    try:
        res = build(con) if a.mode == "build" else daily_update(con)
        log(f"完成 mode={a.mode}: {res}")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
