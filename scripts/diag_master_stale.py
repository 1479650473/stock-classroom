# -*- coding: utf-8 -*-
"""验证「主库 qfq 少施加最近一次除权」：直接向东财重新拉一次 qfq，与主库同日期比对。

若新拉的数据与我们的「未复权×因子」一致、而主库不一致 → 主库该股数据陈旧，重新抓取即可修复。
"""
import os
import sqlite3
import sys

ROOT = r"D:\小光工作区\projects\stock-classroom"
KLINE = os.path.join(ROOT, "data", "kline.db")
p = os.path.abspath(KLINE).replace("\\", "/")
con = sqlite3.connect("file:/" + p + "?mode=ro", uri=True, timeout=60)

codes = sys.argv[1:] or ["600219", "600380", "600518", "600734", "600179"]
try:
    sys.path[:0] = [ROOT, os.path.join(ROOT, "backend")]
    from akshare_source import ak_fetch_kline  # noqa: E402
except Exception as e:  # noqa: BLE001
    print(f"无法导入 akshare_source: {e}")
    raise SystemExit(1)

for code in codes:
    try:
        rows_out = ak_fetch_kline(code, days=5000)
    except Exception as e:  # noqa: BLE001
        print(f"{code}: 拉取失败 {type(e).__name__}: {str(e)[:100]}")
        continue
    if not rows_out:
        print(f"{code}: 空")
        continue
    fresh = {r[1][:8]: float(r[5]) for r in rows_out if r[1]}
    years = sorted({d[:4] for d in fresh})
    mq = {}
    for y in years:
        try:
            for d, c in con.execute(f"SELECT date,close FROM kline_{y} WHERE code=?", (code,)):
                mq[d] = c
        except sqlite3.OperationalError:
            pass
    common = sorted(set(fresh) & set(mq))
    if not common:
        print(f"{code}: 无重叠日期（fresh {len(fresh)} 行 / 主库 {len(mq)} 行）")
        continue
    diffs = sorted(abs(fresh[d] / mq[d] - 1) for d in common if mq[d])
    d0 = common[0]
    print(f"{code}: 重叠 {len(common)} 日 | 首日 {d0} 新拉={fresh[d0]} 主库={mq[d0]} | "
          f"中位差 {diffs[len(diffs)//2]*100:.4f}% max {diffs[-1]*100:.4f}%")
    # 差异最大的 3 天
    worst = sorted(common, key=lambda d: -abs(fresh[d] / mq[d] - 1))[:3]
    for d in worst:
        print(f"    {d}: 新拉={fresh[d]} 主库={mq[d]} 差 {abs(fresh[d]/mq[d]-1)*100:.2f}%")
con.close()
