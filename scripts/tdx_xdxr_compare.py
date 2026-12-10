# -*- coding: utf-8 -*-
"""用通达信 xdxr（gbbq 除权除息）校验我们的 adj_event，并检验差异是否解释 qfq 偏差。

背景：
  * 主库 qfq 是东财口径；我们已能用「hithink 未复权价 + hithink 复权事件」按比例模型
    复现到中位 0.0000%（全市场 5,506 只 / 1,035 万交易日），63% 的票 p95<0.002%。
  * 但 4.4% 的票 p95>1%（最差 000564 35%、600734 34%、605117 26%）。
  * 通达信 xdxr 是**独立第三方**的除权除息数据（fenhong 单位=元/10股，
    songzhuangu/peigu 单位=股/10股），可直接校验 hithink 的事件是否漏/多/错。

用法（独立 venv）:
  .\.tdx-venv\Scripts\python.exe scripts\tdx_xdxr_compare.py --sample 200
  .\.tdx-venv\Scripts\python.exe scripts\tdx_xdxr_compare.py --codes 000564,600734,605117
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
SERVERS = [("124.71.187.122", 7709), ("180.153.18.170", 7709), ("115.238.56.198", 7709)]


def ro(p=KLINE):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def market_of(code: str) -> int:
    if code[0] in "69":
        return 1
    if code[:2] in ("43", "83", "87", "92"):
        return 2
    return 0


def connect():
    from tdxpy.hq import TdxHq_API
    for host, port in SERVERS:
        api = TdxHq_API(heartbeat=False)
        try:
            if api.connect(host, port, time_out=5):
                # 确认真的能用
                if api.get_finance_info(1, "600519"):
                    print(f"连接 {host}:{port} ✓")
                    return api
                api.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return None


def tdx_events(api, code: str):
    """返回 [(ex_date 'YYYYMMDD', div_per_share, bonus_per_share, allot_ratio, allot_px)]"""
    mk = market_of(code)
    raw = api.get_xdxr_info(mk, code) or []
    out = []
    for r in raw:
        if r.get("category") != 1:      # 只要除权除息
            continue
        y, m, d = r.get("year"), r.get("month"), r.get("day")
        if not (y and m and d):
            continue
        out.append((f"{int(y):04d}{int(m):02d}{int(d):02d}",
                    (r.get("fenhong") or 0) / 10.0,          # 元/10股 → 元/股
                    (r.get("songzhuangu") or 0) / 10.0,      # 股/10股 → 股/股
                    (r.get("peigu") or 0) / 10.0,
                    r.get("peigujia") or 0.0))
    return sorted(out)


def hithink_events(con, code: str):
    return {r[0]: (r[1] or 0.0, r[2] or 0.0, r[3] or 0.0, r[4] or 0.0) for r in con.execute(
        "SELECT ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price "
        "FROM adj_event WHERE code=?", (code,))}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=200)
    ap.add_argument("--codes", default=None)
    ap.add_argument("--tol", type=float, default=0.01, help="每股分红容差（元）")
    a = ap.parse_args()
    con = sqlite3.connect(ro(), uri=True, timeout=60)
    if a.codes:
        codes = [c.strip() for c in a.codes.split(",") if c.strip()]
    else:
        codes = [r[0] for r in con.execute(
            "SELECT DISTINCT code FROM kline_unadj ORDER BY code LIMIT ?", (a.sample,))]
    api = connect()
    if api is None:
        print("无可用 TDX 服务器")
        return 1

    n_ok = n_diff = n_err = 0
    diffs = []
    for i, code in enumerate(codes, 1):
        try:
            te = tdx_events(api, code)
        except Exception as e:  # noqa: BLE001
            n_err += 1
            if n_err <= 3:
                print(f"  {code}: TDX ERR {type(e).__name__}: {str(e)[:80]}")
            continue
        he = hithink_events(con, code)
        tmap = {e[0]: e[1:] for e in te}
        # 只比 2016 之后（我们 unadj 覆盖范围）
        tmap = {k: v for k, v in tmap.items() if k >= "20160101"}
        hmap = {k: v for k, v in he.items() if k >= "20160101"}
        missing = sorted(set(tmap) - set(hmap))       # TDX 有、hithink 没有
        extra = sorted(set(hmap) - set(tmap))         # hithink 有、TDX 没有
        value_diff = []
        for k in sorted(set(tmap) & set(hmap)):
            td, hd = tmap[k], hmap[k]
            if abs(td[0] - hd[0]) > a.tol or abs(td[1] - hd[1]) > 1e-6 or abs(td[2] - hd[2]) > 1e-6:
                value_diff.append((k, td, hd))
        if missing or extra or value_diff:
            n_diff += 1
            diffs.append((code, missing, extra, value_diff))
        else:
            n_ok += 1
        if i % 100 == 0:
            print(f"  {i}/{len(codes)} … ok={n_ok} diff={n_diff} err={n_err}", flush=True)

    print(f"\n=== TDX xdxr vs hithink adj_event（{len(codes)} 只，2016 年后）===")
    print(f"  一致 {n_ok}  有差异 {n_diff}  取数失败 {n_err}")
    print(f"\n  差异样例（最多 12 只）:")
    for code, missing, extra, vd in diffs[:12]:
        print(f"    {code}: 缺 {missing[:4]}  多 {extra[:4]}")
        for k, td, hd in vd[:2]:
            print(f"        {k} TDX(div,bonus,ar,px)={td} HITHINK={hd}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
