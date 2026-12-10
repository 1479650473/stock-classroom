# -*- coding: utf-8 -*-
"""历史 K 线补齐：把每只股票的历史拉到**上市起点**（不只 2010）。

原理（本次实测发现）：`update_codes(catch_up_days=N)` 里的 N 是"要保留的最后 N 根 bar"，
内部先按 `N*2+30` 自然日算起点，再 `tail(N)` 截断。所以传 4000 只能回到 2010；
传 **8000** 才能回到 1990s（实测：600000→1999-11-10、600519→2001-08-27 = 茅台上市日）。

安全性：
  * 走既有 `update_codes`（内层 3 源回退 + 重试 + 超时兜底），不手写抓取；
  * INSERT OR REPLACE 幂等，重复跑无副作用；
  * 分块 + 进度落盘，中断可续跑（已是最新的会自然跳过重抓？不会，但幂等）。
  * 收盘后跑更稳（交易日 9:30-15:00 之间源会返回未收盘 bar 的风险由 akshare 端规避，
    实测盘中不会写入当天 bar）。

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\backfill_kline_history.py --days 8000 --workers 8
  .\\.update-venv\\Scripts\\python.exe scripts\\backfill_kline_history.py --codes 600000,000001
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]

KLINE = os.path.join(ROOT, "data", "kline.db")
OUTDIR = os.path.join(ROOT, "output", "db_maintenance")


def _ro(p):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode=ro"


def all_codes() -> list:
    """股票池 = stock_list ∪ kline 历史里出现过的全部 6 位代码（含已退市）。"""
    codes = set()
    con = sqlite3.connect(_ro(KLINE), uri=True, timeout=120)
    try:
        for (c,) in con.execute("SELECT code FROM stock_list"):
            if c and len(c) == 6 and c.isdigit():
                codes.add(c)
        tabs = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kline_[0-9][0-9][0-9][0-9]'")]
        for t in tabs:
            for (c,) in con.execute(f'SELECT DISTINCT code FROM "{t}"'):
                if c and len(c) == 6 and c.isdigit():
                    codes.add(c)
    finally:
        con.close()
    return sorted(codes)


def short_codes(min_rows: int = 1500, since: str = "20100101",
                exclude_bse: bool = True, active_since: str = "20250101") -> list:
    """找出"历史明显偏短"的代码（用于重试被限流漏掉的）。

    重要：**按最近活跃度排序（活跃的在前）**。
    原因：退市/停牌票会让三源各连续失败 3 次 → `_src_bad()` 熔断 300s →
    后续几千只"一次真实请求都不发"就判失败（T-DATA-04 同一机制）。
    把可能无数据的票排在最后，才不会拖垮整批。
    """
    con = sqlite3.connect(_ro(KLINE), uri=True, timeout=300)
    try:
        rows = con.execute(
            "SELECT code, COUNT(*) n, MAX(date) last FROM kline_daily WHERE date>=? "
            "GROUP BY code HAVING n < ?", (since, min_rows)).fetchall()
    finally:
        con.close()
    BSE = ("920", "430", "830", "870", "43", "83", "87")
    act, inact = [], []
    for code, n, last in rows:
        if not (code and len(code) == 6 and code.isdigit()):
            continue
        if exclude_bse and code[:3] in BSE:
            continue
        (act if str(last or "") >= active_since else inact).append(code)
    return sorted(act) + sorted(inact)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=8000, help="保留最后 N 根 bar（8000≈到上市）")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--chunk", type=int, default=400)
    ap.add_argument("--codes", default=None, help="逗号分隔，只跑指定代码")
    ap.add_argument("--auto-short", type=int, default=0,
                    help="只跑「自 2010 起行数 < N」的代码（重试被限流漏掉的）")
    a = ap.parse_args()
    os.makedirs(OUTDIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    logp = os.path.join(OUTDIR, f"backfill_kline_{stamp}.log")

    if a.codes:
        codes = [c.strip() for c in a.codes.split(",")]
    elif a.auto_short:
        codes = short_codes(a.auto_short)
        print(f"自动筛选: 自 2010 起行数 < {a.auto_short} 的代码 {len(codes):,} 只（已排除北交所）")
    else:
        codes = all_codes()
    print(f"待补代码 {len(codes):,} 只 | 窗口 {a.days} 根 | workers={a.workers}")

    from data_manager import update_codes  # noqa: E402
    try:
        from akshare_source import reset_source_health  # noqa: E402
    except Exception:  # noqa: BLE001
        reset_source_health = None

    t_all = time.time()
    total = {"updated": 0, "skipped": 0, "errors": 0, "rows": 0, "elapsed": 0.0}
    n_breaker_reset = 0
    with open(logp, "w", encoding="utf-8") as lg:
        def w(msg):
            print(msg, flush=True)
            lg.write(msg + "\n")
            lg.flush()

        w(f"# backfill {datetime.now():%Y-%m-%d %H:%M} | codes={len(codes)} days={a.days}")
        for i in range(0, len(codes), a.chunk):
            part = codes[i:i + a.chunk]
            t0 = time.time()
            try:
                r = update_codes(part, catch_up_days=a.days, workers=a.workers)
            except Exception as e:  # noqa: BLE001
                w(f"[{i:>5}-{i+len(part):>5}] FATAL {type(e).__name__}: {str(e)[:150]}")
                continue
            # 熔断级联自愈（T-DATA-04 同源问题）：单块失败率过高 → 清熔断 + 重试一次
            err = int(r.get("errors") or 0)
            if err and err / max(len(part), 1) > 0.30:
                if reset_source_health:
                    reset_source_health()
                    n_breaker_reset += 1
                time.sleep(5)
                try:
                    r2 = update_codes(part, catch_up_days=a.days, workers=max(2, a.workers // 2))
                    w(f"     ↳ 失败率 {err}/{len(part)} 过高 → 清熔断重试: "
                      f"updated={r2.get('updated')} errors={r2.get('errors')}")
                    if int(r2.get("updated") or 0) > int(r.get("updated") or 0):
                        r = r2
                except Exception as e:  # noqa: BLE001
                    w(f"     ↳ 重试异常 {type(e).__name__}: {str(e)[:100]}")
            for k in ("updated", "skipped", "errors"):
                total[k] += int(r.get(k) or 0)
            total["rows"] += int(r.get("rows_added") or 0)
            el = time.time() - t0
            done = i + len(part)
            avg = (time.time() - t_all) / max(done, 1)
            eta = avg * (len(codes) - done)
            w(f"[{done:>5}/{len(codes)}] {el:5.1f}s 累加 updated={total['updated']:,} "
              f"rows={total['rows']:,} errors={total['errors']:,} | ETA {eta/60:.1f}min")
            time.sleep(1.5)
        total["elapsed"] = round(time.time() - t_all, 1)
        w(f"# DONE {total} | 熔断重置 {n_breaker_reset} 次")

    # 结果报告
    rep = {"generated_at": datetime.now().isoformat(timespec="seconds"),
           "days": a.days, "workers": a.workers, "n_codes": len(codes),
           "result": total, "log": logp}
    json.dump(rep, open(os.path.join(OUTDIR, f"backfill_kline_{stamp}.json"), "w",
                        encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n完成: {total}")
    print(f"日志: {logp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
