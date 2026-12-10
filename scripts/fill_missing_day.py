# -*- coding: utf-8 -*-
"""补齐「某交易日整日缺失的股票」（例如 2026-10-30 只有 5,256 只、缺 315 只）。

做法：以「上一交易日有、当日没有」的代码为待补清单，再并上同花顺 daily-k-10d 参考文件里
当日有而主库没有的代码（更全），然后用管线自己的 update_codes 重拉（10 日窗口）。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\fill_missing_day.py --date 20261030
  .\\.update-venv\\Scripts\\python.exe scripts\\fill_missing_day.py --date 20261030 --apply
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
KLINE = os.path.join(ROOT, "data", "kline.db")
CST = timezone(timedelta(hours=8))


def _drop_bare_index_codes(conn, codes: set, date: str) -> set:
    """剔除「裸码指数行」：若裸码最新收盘价 ≈ 带前缀指数同日收盘价（<0.1%），判为指数行。

    2026-11-06 补数时发现：000016/000300/399001/399006 这类裸码在源站按"股票"拉会失败，
    还会触发 akshare_source 的「连续异常 3 次暂停 300s」。用指数序列精确判定后跳过，
    避免误伤 000001（平安银行）、000688（国城矿业）等真实股票。
    """
    from index_collision import twin_map  # 复用指数孪生映射（KNOWN_TWINS + 主库扫描）

    twins = twin_map(conn)
    bare_last, idx_last = {}, {}
    for bare, prefixed in twins.items():
        row = conn.execute(
            f"SELECT date, close FROM kline_{date[:4]} WHERE code=? ORDER BY date DESC LIMIT 1", (bare,)).fetchone()
        row2 = conn.execute(
            f"SELECT close FROM kline_{date[:4]} WHERE code=? AND date=?", (prefixed, row[0])).fetchone() if row else None
        if row and row2 and row[1]:
            bare_last[bare] = (row[0], float(row[1]))
            idx_last[bare] = float(row2[0])
    drop = set()
    for bare, (dt, px) in bare_last.items():
        if bare not in codes:
            continue
        ipx = idx_last.get(bare)
        if ipx and abs(px - ipx) / max(abs(ipx), 1e-9) < 0.001:
            drop.add(bare)
    return codes - drop


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="YYYYMMDD")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--reference", default=None, help="同花顺 daily-k-10d parquet 路径（可选）")
    a = ap.parse_args()
    d = a.date
    y = d[:4]
    p = os.path.abspath(KLINE).replace("\\", "/")
    con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=120)
    c = con.cursor()
    today = {r[0] for r in c.execute(f"SELECT DISTINCT code FROM kline_{y} WHERE date=?", (d,))}
    # 上一交易日
    prev = c.execute(f"SELECT MAX(date) FROM trade_day WHERE date<?", (d,)).fetchone()[0]
    before = {r[0] for r in c.execute(f"SELECT DISTINCT code FROM kline_{y} WHERE date=?", (prev,))}
    con.close()
    missing = set(before) - today
    print(f"{d}: 主库 {len(today):,} 只 | 上一交易日({prev}) {len(before):,} 只 | 缺 {len(missing)} 只")

    ref_path = a.reference or os.path.join(tempfile.gettempdir(), f"hithink_dk10d_{d}.parquet")
    if os.path.exists(ref_path):
        try:
            import pyarrow.parquet as pq
            tbl = pq.read_table(ref_path, columns=["thscode", "date_ms"])
            ref = set()
            for code, ms in zip(tbl["thscode"].to_pylist(), tbl["date_ms"].to_pylist()):
                if datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y%m%d") == d:
                    ref.add(str(code).split(".")[0])
            extra = ref - today - missing
            print(f"  参考文件 {os.path.basename(ref_path)}: 当日 {len(ref):,} 只 → 额外发现 {len(extra)} 只需补")
            missing |= extra
        except Exception as e:  # noqa: BLE001
            print(f"  参考文件读取失败（忽略）: {type(e).__name__}: {str(e)[:80]}")
    else:
        print(f"  参考文件不存在（{ref_path}），只用主库前后日差异")
    print(f"  最终待补 {len(missing)} 只: {sorted(missing)[:15]}{' …' if len(missing) > 15 else ''}")
    ro = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=120)
    before_n = len(missing)
    missing = _drop_bare_index_codes(ro, missing, prev)
    ro.close()
    if before_n != len(missing):
        print(f"  剔除裸码指数行 {before_n - len(missing)} 只 → 实际待补 {len(missing)} 只")
    if not a.apply:
        print("\n[dry-run] 加 --apply 重拉")
        return 0
    if not missing:
        print("无需补")
        return 0

    from data_manager import update_codes
    t0 = datetime.now()
    res = update_codes(sorted(missing), catch_up_days=10, workers=a.workers)
    print(f"\n结果: {res}")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=120)
    n = con.execute(f"SELECT COUNT(DISTINCT code) FROM kline_{y} WHERE date=?", (d,)).fetchone()[0]
    con.close()
    print(f"补后 {d} 主库股票数: {n:,}（耗时 {(datetime.now()-t0).seconds}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
