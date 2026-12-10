# -*- coding: utf-8 -*-
"""多指数收益线叠加对比（2026-11-05）

对比沪深300（sh000300）与上证指数（sh000001）。

## 关键口径
- 两条线**必须从共同起点归一**：取两者数据交集的首日 rebase 到 1.0。
  否则起点不同会让"谁涨得多"完全失真。
- 沪深300 基日 2004-12-31（2005-04-08 发布），库内 2002 起为**回溯编制**数据；
  上证指数库内起点更早。共同起点由两者交集决定。
- 对数坐标：长期对比中线性坐标会让早期差异被压缩。

输出：PNG + 对比统计 JSON
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

KDB = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
OUTDIR = r"D:\小光工作区\shared_workspace\reports"
OUT = os.path.join(OUTDIR, "index_compare_hs300_vs_sse.png")

SERIES = [
    ("sh000300", "沪深300", "#C8A24A"),
    ("sh000001", "上证指数", "#4A90C8"),
]


def load_index(code):
    con = sqlite3.connect(f"file:{KDB}?mode=ro", uri=True, timeout=60)
    tabs = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kline_%'").fetchall()
        if re.fullmatch(r"kline_\d{4}", r[0])]
    rows = []
    for t in sorted(tabs):
        try:
            rows += con.execute(
                f"SELECT date, close FROM {t} WHERE code=? ORDER BY date", (code,)).fetchall()
        except Exception:
            pass
    con.close()
    s = pd.Series({pd.Timestamp(str(d)): float(c) for d, c in rows if c})
    return s.sort_index()


def stats(nav: pd.Series) -> dict:
    ret = nav.pct_change().dropna()
    years = (nav.index[-1] - nav.index[0]).days / 365.25
    total = nav.iloc[-1] / nav.iloc[0] - 1
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 else np.nan
    dd = nav / nav.cummax() - 1
    vol = ret.std() * np.sqrt(252)
    return {"start": str(nav.index[0].date()), "end": str(nav.index[-1].date()),
            "days": int(len(nav)), "years": round(float(years), 2),
            "total_return": float(total), "cagr": float(cagr),
            "max_drawdown": float(dd.min()), "volatility": float(vol),
            "sharpe": float(cagr / vol) if vol > 0 else np.nan,
            "win_days": float((ret > 0).mean())}


def main():
    raw = {}
    for code, nm, _c in SERIES:
        s = load_index(code)
        if s.empty:
            raise SystemExit(f"❌ 未找到 {code}")
        raw[nm] = s
        print(f"  {nm}: {s.index[0].date()} ~ {s.index[-1].date()}  {len(s)} 条")

    # 共同起点 = 最晚的起点
    start = max(s.index[0] for s in raw.values())
    end = min(s.index[-1] for s in raw.values())
    print(f"\n  共同区间: {start.date()} ~ {end.date()}")

    navs, sts = {}, {}
    for nm, s in raw.items():
        s = s[(s.index >= start) & (s.index <= end)]
        nav = s / s.iloc[0]
        navs[nm] = nav
        sts[nm] = stats(nav)

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(16, 9.2), sharex=True,
        gridspec_kw={"height_ratios": [3.0, 1.1], "hspace": 0.08})

    for _code, nm, color in SERIES:
        nav = navs[nm]
        s = sts[nm]
        ax1.plot(nav.index, nav.values, color=color, lw=1.7, zorder=3,
                 label=f"{nm}   累计 {s['total_return']:+.0%}   CAGR {s['cagr']:+.2%}   "
                       f"回撤 {s['max_drawdown']:.0%}")
        # 回撤子图
        dd = nav / nav.cummax() - 1
        ax2.plot(dd.index, dd.values * 100, color=color, lw=1.2, alpha=0.9)

    ax1.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.7, zorder=1)
    # 终值标注
    for _code, nm, color in SERIES:
        nav = navs[nm]
        ax1.scatter([nav.index[-1]], [nav.iloc[-1]], color=color, s=26, zorder=4)
        ax1.annotate(f"{nav.iloc[-1]:.2f}×", (nav.index[-1], nav.iloc[-1]),
                     textcoords="offset points", xytext=(6, 0), fontsize=10,
                     color=color, va="center")

    a, b = sts["沪深300"], sts["上证指数"]
    winner = "沪深300" if a["total_return"] > b["total_return"] else "上证指数"
    spread = abs(a["total_return"] - b["total_return"])
    ax1.set_title(
        f"沪深300 vs 上证指数（共同起点归一，起点=1）   {sts['沪深300']['start']} ~ {sts['沪深300']['end']}\n"
        f"累计差 {spread:.0%}（{winner} 胜）   "
        f"CAGR 差 {a['cagr']-b['cagr']:+.2%}   "
        f"回撤差 {a['max_drawdown']-b['max_drawdown']:+.1%}   "
        f"波动 300={a['volatility']:.1%} / 上证={b['volatility']:.1%}",
        fontsize=13, pad=14, loc="left")
    ax1.set_ylabel("累计净值（共同起点 = 1，对数坐标）", fontsize=11)
    ax1.grid(alpha=0.25, lw=0.6)
    ax1.legend(loc="upper left", frameon=False, fontsize=10,
               prop={"family": "Microsoft YaHei"})

    lo = min(nav.min() for nav in navs.values()) * 0.95
    hi = max(nav.max() for nav in navs.values()) * 1.08
    ax1.set_yscale("log")
    ticks = [t for t in (0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6) if lo <= t <= hi]
    ax1.set_yticks(ticks)
    ax1.set_yticklabels([f"{t:g}" for t in ticks])
    ax1.set_ylim(lo, hi)
    ax1.minorticks_off()
    ax1.set_xlim(start, end)

    ax2.axhline(0, color="#888", lw=0.7)
    ax2.set_ylabel("回撤 %", fontsize=10)
    ax2.grid(alpha=0.25, lw=0.6)
    ax2.set_ylim(min(ax2.get_ylim()[0], -5), 3)
    ax2.xaxis.set_major_locator(mdates.YearLocator())
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    plt.setp(ax2.get_xticklabels(), fontsize=9)

    os.makedirs(OUTDIR, exist_ok=True)
    fig.savefig(OUT, dpi=130, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print(f"\n  ✅ 图: {OUT}")

    meta = os.path.splitext(OUT)[0] + ".json"
    json.dump({"common_window": [str(start.date()), str(end.date())],
               "stats": sts}, open(meta, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"  ✅ 统计: {meta}")

    print("\n  %-10s %10s %10s %10s %10s %8s" % ("指数", "累计", "CAGR", "最大回撤", "年化波动", "夏普"))
    for nm in ("沪深300", "上证指数"):
        s = sts[nm]
        print("  %-10s %+9.0f%% %+9.2f%% %+9.1f%% %9.1f%% %8.2f" % (
            nm, s["total_return"] * 100, s["cagr"] * 100,
            s["max_drawdown"] * 100, s["volatility"] * 100, s["sharpe"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
