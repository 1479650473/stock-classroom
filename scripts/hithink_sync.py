# -*- coding: utf-8 -*-
"""同花顺 Market Dumps 增量/全量同步：未复权日K + 复权事件 → 主库。

为什么需要
----------
10-30 接入同花顺时是**手动**跑了一次全量 dump，之后没有挂日常 →
`kline_unadj` 停在 2026-10-29（今天 11-04，最近交易日 11-03），落后 3 个交易日。
本脚本把这件事日常化：

  --mode daily   daily-k-10d（1 MB）+ adjustment-factors（0.3 MB）→ 增量 upsert
  --mode full    daily-k（173 MB 全市场 10 年）+ adjustment-factors → 全量重建 kline_unadj
  --mode auto    （默认）若 kline_unadj 落后 ≤10 个自然日走 daily，否则走 full

产出表
------
  kline_unadj(code,date,open,high,low,close,volume,amount,source)   —— 未复权日K
  adj_event(code,ex_date,dividend_per_share,per_share_bonus,allotment_ratio,allotment_price)

用法
----
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_sync.py --mode auto
  .\\.update-venv\\Scripts\\python.exe scripts\\hithink_sync.py --mode full
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
import time
import json
import urllib.request
from datetime import datetime, timedelta, timezone

from shared_quant_data.increment.identity_guard import (
    IdentityViolation,
    validate_request,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
LOGDIR = os.path.join(ROOT, "data", "logs")
CST = timezone(timedelta(hours=8))
BATCH = 50_000

DDL = [
    """CREATE TABLE IF NOT EXISTS kline_unadj (
        code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL, source TEXT DEFAULT 'hithink',
        PRIMARY KEY (code, date))""",
    "CREATE INDEX IF NOT EXISTS idx_kline_unadj_date ON kline_unadj(date)",
    """CREATE TABLE IF NOT EXISTS adj_event (
        code TEXT, ex_date TEXT, dividend_per_share REAL, per_share_bonus REAL,
        allotment_ratio REAL, allotment_price REAL, source TEXT DEFAULT 'hithink',
        PRIMARY KEY (code, ex_date))""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "hithink_sync.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def d8(ms) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d")


def split_code(thscode: str):
    s = str(thscode or "")
    if "." in s:
        c, ex = s.split(".", 1)
        return c, ex.upper()
    return s, None


def download(kind: str) -> str:
    """签名 + 下载 parquet 到临时目录，返回路径。"""
    from hithink_source import dump_presigned_url
    url = dump_presigned_url(kind)
    dst = os.path.join(tempfile.gettempdir(), f"hithink_{kind}_{datetime.now():%Y%m%d}.parquet")
    if kind.endswith("factors") or "adjust" in kind:
        dst = os.path.join(tempfile.gettempdir(),
                           f"hithink_adj_{datetime.now():%Y%m%d}.parquet")
    tmp = dst + ".part"
    t0 = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=900) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    os.replace(tmp, dst)
    log(f"下载 {kind}: {os.path.getsize(dst)/1048576:.1f} MB, {time.time()-t0:.1f}s")
    return dst


def sync_daily_k(path: str, con, full: bool) -> dict:
    import pyarrow.parquet as pq
    cols = ["thscode", "date_ms", "open_price", "high_price", "low_price",
            "close_price", "volume", "turnover"]
    tbl = pq.read_table(path, columns=cols)
    n = tbl.num_rows
    log(f"daily-k 解析: {n:,} 行 ({'全量重建' if full else '增量 upsert'})")
    c = con.cursor()
    if full:
        # UDC A-01: a destructive full rebuild is outside the A-class authorization.
        raise SystemExit(2)
    t0 = time.time()
    got = 0
    buf = []
    dmin = dmax = None
    # BATCH2: real accounting + safe full-rebuild target
    rejected = []
    added = updated = unchanged = 0
    target = "kline_unadj__rebuild" if full else "kline_unadj"
    existing = {}
    if not full:
        existing = {
            row[0]: tuple(row[1:])
            for row in c.execute(
                "SELECT code || '|' || date, open, high, low, close, volume, amount "
                "FROM kline_unadj"
            )
        }
    if full:
        c.execute("DROP TABLE IF EXISTS kline_unadj__rebuild")
        c.execute(
            "CREATE TABLE kline_unadj__rebuild (code TEXT, date TEXT, open REAL, high REAL, "
            "low REAL, close REAL, volume REAL, amount REAL, "
            "source TEXT DEFAULT 'hithink', PRIMARY KEY (code, date))"
        )
    for batch in tbl.to_batches(max_chunksize=BATCH):
        d = batch.to_pydict()
        for i in range(batch.num_rows):
            # BATCH2: a bare code without an exchange is ambiguous; an index must
            # never be written into the stock table (production defect 000001).
            try:
                request = validate_request(
                    {"request_kind": "STOCK", "symbol": d["thscode"][i], "table": "kline"}
                )
            except IdentityViolation as exc:
                rejected.append({"symbol": str(d["thscode"][i]), "reason": str(exc)})
                continue
            code = request["code"]
            date = d8(d["date_ms"][i])
            dmin = date if dmin is None or date < dmin else dmin
            dmax = date if dmax is None or date > dmax else dmax
            row = (code, date, d["open_price"][i], d["high_price"][i],
                   d["low_price"][i], d["close_price"][i], d["volume"][i],
                   d["turnover"][i])
            previous = existing.get(code + "|" + date)
            if previous is None:
                added += 1
            elif previous == tuple(row[2:]):
                unchanged += 1
            else:
                updated += 1
            buf.append(row)
        if len(buf) >= BATCH:
            c.executemany(
                f"INSERT OR REPLACE INTO {target} (code,date,open,high,low,close,volume,amount) "
                "VALUES (?,?,?,?,?,?,?,?)", buf)
            con.commit()
            got += len(buf)
            buf = []
    if buf:
        c.executemany(
            f"INSERT OR REPLACE INTO {target} (code,date,open,high,low,close,volume,amount) "
            "VALUES (?,?,?,?,?,?,?,?)", buf)
        con.commit()
        got += len(buf)
    total = c.execute("SELECT COUNT(*), COUNT(DISTINCT code), MAX(date) FROM kline_unadj").fetchone()
    log(f"kline_unadj: 写入 {got:,} 行, 库内 {total[0]:,} 行 / {total[1]:,} 只 / max={total[2]} "
        f"({time.time()-t0:.0f}s)")
    report = {
        "run_id": "hithink_sync-" + datetime.now(CST).strftime("%Y%m%dT%H%M%S"),
        "full": bool(full),
        "rows": got,
        "db_rows": total[0],
        "codes": total[1],
        "latest": total[2],
        "range": (dmin, dmax) if dmin else None,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "rejected": rejected,
        "status": ("SUCCESS" if got and not rejected else "PARTIAL" if got else "FAILED"),
    }
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "hithink_sync_run_report.json"), "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    except Exception:  # noqa: BLE001 - reporting must never break ingestion
        pass
    return report


def sync_adj_event(path: str, con) -> dict:
    import pyarrow.parquet as pq
    cols = ["thscode", "ex_date_ms", "dividend_per_share", "per_share_bonus",
            "allotment_ratio", "allotment_price"]
    tbl = pq.read_table(path, columns=cols)
    # 同一 (code, ex_date) 可能多条 → 求和聚合（与 hithink_import.py 一致）
    agg: dict = {}
    rejected: list = []
    duplicate_groups = 0
    for b in tbl.to_batches(max_chunksize=BATCH):
        d = b.to_pydict()
        for i in range(b.num_rows):
            try:
                request = validate_request(
                    {"request_kind": "STOCK", "symbol": d["thscode"][i]}
                )
            except IdentityViolation as exc:
                rejected.append({"symbol": str(d["thscode"][i]), "reason": str(exc)})
                continue
            code = request["code"]
            if not code:
                continue
            k = (code, d8(d["ex_date_ms"][i]))
            dv = float(d["dividend_per_share"][i] or 0)
            bn = float(d["per_share_bonus"][i] or 0)
            ar = float(d["allotment_ratio"][i] or 0)
            ap = float(d["allotment_price"][i] or 0)
            cur = agg.get(k)
            if cur is None:
                agg[k] = [dv, bn, ar, ap]
            else:
                duplicate_groups += 1
                if cur[2] + ar > 0 and ar > 0:
                    cur[3] = (cur[2] * cur[3] + ar * ap) / (cur[2] + ar)
                cur[0] += dv
                cur[1] += bn
                cur[2] += ar
    rows = [(c, d, v[0], v[1], v[2], v[3]) for (c, d), v in agg.items()]
    con.executemany(
        "INSERT OR REPLACE INTO adj_event "
        "(code,ex_date,dividend_per_share,per_share_bonus,allotment_ratio,allotment_price) "
        "VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    stat = con.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(ex_date), MAX(ex_date) "
                       "FROM adj_event").fetchone()
    log(f"adj_event: 原始 {tbl.num_rows:,} 条 → 去重 {len(rows):,} 条；库内 {stat[0]:,} 行 / "
        f"{stat[1]:,} 只 / {stat[2]} ~ {stat[3]}")
    report = {
        "raw": tbl.num_rows,
        "deduped": len(rows),
        "db_rows": stat[0],
        "rejected": rejected,
        "duplicate_groups": duplicate_groups,
        "status": ("SUCCESS" if not rejected else "PARTIAL"),
    }
    globals()["LAST_ADJ_EVENT_REPORT"] = report
    return report


def current_lag_days(con) -> int | None:
    try:
        mx = con.execute("SELECT MAX(date) FROM kline_unadj").fetchone()[0]
        if not mx:
            return None
        d = datetime.strptime(str(mx)[:8], "%Y%m%d")
        return (datetime.now() - d).days
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("auto", "daily", "full"), default="auto")
    a = ap.parse_args()
    os.makedirs(LOGDIR, exist_ok=True)
    con = sqlite3.connect(KLINE, timeout=900)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()

    lag = current_lag_days(con)
    mode = a.mode
    if mode == "auto":
        mode = "full" if (lag is None or lag > 12) else "daily"
        log(f"auto: kline_unadj 落后 {lag} 天 → 选择 {mode}")
    log(f"══ 同花顺 dump 同步开始 mode={mode} ══")
    t0 = time.time()
    try:
        adj_path = download("adjustment-factors")
        events = sync_adj_event(adj_path, con)
        if mode == "full":
            k_path = download("daily-k")
            kres = sync_daily_k(k_path, con, full=True)
        else:
            k_path = download("daily-k-10d")
            kres = sync_daily_k(k_path, con, full=False)
        log(f"══ 完成 mode={mode} 耗时 {time.time()-t0:.0f}s | kline_unadj max={kres['latest']} ══")
        try:
            os.remove(adj_path)
            os.remove(k_path)
        except Exception:  # noqa: BLE001
            pass
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 同步失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
