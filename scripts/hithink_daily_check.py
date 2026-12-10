# -*- coding: utf-8 -*-
"""日K 第二源校验：用同花顺 `daily-k-10d` dump 与主库最近 10 个交易日对账。

为什么要它：周检一直报「日K 只有一个源（akshare）」这一 WARN。现在有同花顺官方 dump，
每天收盘后拉一次 1 MB 的增量文件，与主库逐日逐股比对，就能：
  * 发现主库缺行（某日少了几十只）；
  * 发现价格异常（|相对差| 超阈值的个股）；
  * 把「单源」风险降为「双源可交叉验证」。

输出 `output/db_maintenance/daily_k_check_YYYYMMDD.json`，有问题时写日志 WARNING。

用法: .\\.update-venv\\Scripts\\python.exe scripts\\hithink_daily_check.py
（依赖 pyarrow → 用系统 Python 或装了 pyarrow 的解释器跑；本脚本自带友好提示）
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
OUTDIR = os.path.join(ROOT, "output", "db_maintenance")
LOGDIR = os.path.join(ROOT, "data", "logs")


# UDC P0 fix: console 为 GBK 时 emoji/特殊字符会抛 UnicodeEncodeError，令校验脚本崩溃并污染
# 任务返回码（2026-12-03 DeriveDaily 返回 1 的直接原因）。最小修复：只在输出层做 errors="replace"。
try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:  # noqa: BLE001
    pass


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    os.makedirs(LOGDIR, exist_ok=True)
    with open(os.path.join(LOGDIR, "hithink_daily_check.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> int:
    os.makedirs(OUTDIR, exist_ok=True)
    try:
        import pyarrow.parquet as pq
    except Exception:  # noqa: BLE001
        log("SKIP: 缺 pyarrow（用 C:\\Python314\\python.exe 跑本脚本）")
        return 0
    from hithink_source import dump_presigned_url

    stamp = datetime.now().strftime("%Y%m%d")
    dst = os.path.join(tempfile.gettempdir(), f"hithink_dk10d_{stamp}.parquet")
    t0 = time.time()
    url = dump_presigned_url("daily-k-10d")
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dst + ".part", "wb") as f:
        f.write(r.read())
    os.replace(dst + ".part", dst)
    log(f"下载 daily-k-10d: {os.path.getsize(dst)/1048576:.1f} MB, {time.time()-t0:.1f}s")

    tbl = pq.read_table(dst, columns=["thscode", "date_ms", "close_price"])
    from datetime import timedelta, timezone
    CST = timezone(timedelta(hours=8))

    def d8(ms):
        return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d")

    ref = {}
    for b in tbl.to_batches(max_chunksize=100000):
        d = b.to_pydict()
        for i in range(b.num_rows):
            code = str(d["thscode"][i]).split(".")[0]
            ref[(code, d8(d["date_ms"][i]))] = d["close_price"][i]
    dates = sorted({k[1] for k in ref})
    log(f"parquet {len(ref):,} 条 / {len(dates)} 个交易日: {dates[0]} ~ {dates[-1]}")

    con = sqlite3.connect(f"file:{os.path.abspath(KLINE).replace(chr(92), '/')}?mode=ro",
                          uri=True, timeout=120)
    c = con.cursor()
    issues = []
    per_date = []
    for d in dates:
        y = d[:4]
        try:
            have = {r[0]: r[1] for r in c.execute(
                f"SELECT code, close FROM kline_{y} WHERE date=?", (d,))}
        except sqlite3.OperationalError:
            have = {}
        want = {k[0]: v for k, v in ref.items() if k[1] == d}
        miss = sorted(set(want) - set(have))
        rel = sorted(abs(have[k] / want[k] - 1) for k in (set(want) & set(have))
                     if have.get(k) and want.get(k))
        med = rel[len(rel) // 2] if rel else 0.0
        # 只在**最新交易日**判价格异常：主库是前复权（基准=最新），
        # 最新日因子恒为 1，qfq 应等于未复权价；更早的日期若有除权，两者本来就不同。
        bad = []
        if d == dates[-1]:
            bad = [k for k in (set(want) & set(have))
                   if have.get(k) and want.get(k) and abs(have[k] / want[k] - 1) > 0.02]
        per_date.append({"date": d, "ref": len(want), "have": len(have),
                         "missing": len(miss), "median_rel": round(med, 6),
                         "bad_prices": len(bad)})
        if len(miss) > 5:
            issues.append(f"{d} 缺 {len(miss)} 只（样例 {miss[:5]}）")
        if med > 0.002:
            issues.append(f"{d} 价格中位相对差 {med*100:.3f}%")
        if len(bad) > 3:
            issues.append(f"{d} 价格异常 {len(bad)} 只（>2%）")
    con.close()

    rep = {"generated_at": datetime.now().isoformat(timespec="seconds"),
           "dates": dates, "total_ref_rows": len(ref), "per_date": per_date,
           "issues": issues}
    p = os.path.join(OUTDIR, f"daily_k_check_{stamp}.json")
    json.dump(rep, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for row in per_date:
        log(f"  {row['date']}: 参考{row['ref']} 主库{row['have']} 缺{row['missing']} "
            f"中位差{row['median_rel']*100:.4f}% 异常{row['bad_prices']}")
    if issues:
        log(f"⚠️ 日K 双源校验发现 {len(issues)} 个问题: {issues[:6]}")
    else:
        log("✅ 日K 双源校验通过（最近 10 交易日与同花顺一致）")
    log(f"报告 → {p}")
    return 0 if not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())

