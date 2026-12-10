# -*- coding: utf-8 -*-
"""黄金 vs 沪深300 对比图（2026-11-06）

数据源：`macro.db` 的 `gold` 序列（伦敦金/COMEX 金价，2008 起）
        与主库 `kline.db` 的 `sh000300`（沪深300）

## 口径
- 共同起点归一（起点=1），对数坐标
- 三面板：净值曲线 / 比价（股/金）/ 回撤
- 黄金为**美元计价**，未做汇率调整 —— 对人民币投资者会有差异，
  但用于判断"两类资产相对强弱"足够（汇率年化波动仅 ~3%，远小于两者差异）
"""
from __future__ import annotations

import json
import os
import sqlite3

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

MDB = r"D:\小光工作区\projects\stock-classroom\data\macro.db"
KDB = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
OUTDIR = r"D:\小光工作区\shared_workspace\reports"
OUT = os.path.join(OUTDIR, "gold_vs_hs300.png")


def load_series_macro(key: str) -> pd.Series:
    con = sqlite3.connect(f"file:{MDB}?mode=ro", uri=True, timeout=30)
    rows = con.execute("SELECT date, value FROM series WHERE key=? ORDER BY date", (key,)).fetchall()
    con.close()
    return pd.Series({pd.Timestamp(str(d)): float(v) for d, v in rows if v is not None}).sort_index()


def load_index(code="sh000300") -> pd.Series:
    import re
    con = sqlite3.connect(f"file:{KDB}?mode=ro", uri=True, timeout=60)
    tabs = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kline_%'").fetchall()
        if re.fullmatch(r"kline_\d{4}", r[0])]
    rows = []
    for t in sorted(tabs):
        try:
            rows += con.execute(f"SELECT date, close FROM {t} WHERE code=? ORDER BY date", (code,)).fetchall()
        except Exception:
            pass
    con.close()
    return pd.Series({pd.Timestamp(str(d)): float(c) for d, c in rows if c}).sort_index()


def stats(nav: pd.Series) -> dict:
    ret = nav.pct_change().dropna()
    years = (nav.index[-1] - nav.index[0]).days / 365.25
    total = nav.iloc[-1] / nav.iloc[0] - 1
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 else np.nan
    dd = nav / nav.cummax() - 1
    vol = ret.std() * np.sqrt(252)
    return {"start": str(nav.index[0].date()), "end": str(nav.index[-1].date()),
            "years": round(float(years), 2), "total_return": float(total),
            "cagr": float(cagr), "max_drawdown": float(dd.min()),
            "volatility": float(vol), "sharpe": float(cagr / vol) if vol > 0 else np.nan}


def main():
    gold = load_series_macro("gold")
    hs = load_index("sh000300")
    print(f"  黄金: {gold.index[0].date()} ~ {gold.index[-1].date()}  {len(gold)} 条")
    print(f"  沪深300: {hs.index[0].date()} ~ {hs.index[-1].date()}  {len(hs)} 条")

    common = gold.index.intersection(hs.index)
    g = gold.loc[common] / gold.loc[common].iloc[0]
    s = hs.loc[common] / hs.loc[common].iloc[0]
    ratio = s / g
    print(f"  共同样本: {len(common)} 个交易日  {common[0].date()} ~ {common[-1].date()}")

    st_g, st_s = stats(g), stats(s)
    corr = float(np.corrcoef(g.pct_change().dropna(), s.pct_change().dropna())[0, 1])

    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(16, 11), sharex=True,
        gridspec_kw={"height_ratios": [2.6, 1.0, 0.9], "hspace": 0.09})

    c_g, c_s = "#D4A017", "#C0504D"
    ax1.plot(g.index, g.values, color=c_g, lw=1.8,
             label=f"黄金   累计 {st_g['total_return']:+.0%}  CAGR {st_g['cagr']:+.2%}  回撤 {st_g['max_drawdown']:.0%}  波动 {st_g['volatility']:.1%}")
    ax1.plot(s.index, s.values, color=c_s, lw=1.5,
             label=f"沪深300   累计 {st_s['total_return']:+.0%}  CAGR {st_s['cagr']:+.2%}  回撤 {st_s['max_drawdown']:.0%}  波动 {st_s['volatility']:.1%}")
    ax1.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.6)
    ax1.set_yscale("log")
    lo = min(g.min(), s.min()) * 0.92
    hi = max(g.max(), s.max()) * 1.1
    ticks = [t for t in (0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6, 8) if lo <= t <= hi]
    ax1.set_yticks(ticks); ax1.set_yticklabels([f"{t:g}" for t in ticks])
    ax1.set_ylim(lo, hi); ax1.minorticks_off()
    ax1.set_ylabel("累计净值（共同起点=1，对数）", fontsize=11)
    ax1.set_title(
        f"黄金 vs 沪深300  {common[0].date()} ~ {common[-1].date()}\n"
        f"CAGR 差 {st_g['cagr']-st_s['cagr']:+.2%}   回撤差 {st_g['max_drawdown']-st_s['max_drawdown']:+.1%}   "
        f"日收益相关性 {corr:.2f}   （黄金为美元计价，未做汇率调整）",
        fontsize=13, pad=14, loc="left")
    ax1.grid(alpha=0.25, lw=0.6)
    ax1.legend(loc="upper left", frameon=False, fontsize=9.5, prop={"family": "Microsoft YaHei"})
    for nav, color in ((g, c_g), (s, c_s)):
        ax1.scatter([nav.index[-1]], [nav.iloc[-1]], color=color, s=26, zorder=4)
        ax1.annotate(f"{nav.iloc[-1]:.2f}×", (nav.index[-1], nav.iloc[-1]),
                     textcoords="offset points", xytext=(6, 0), fontsize=10, color=color, va="center")

    ax2.plot(ratio.index, ratio.values, color="#6B4E9B", lw=1.4)
    ax2.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.7)
    ax2.set_yscale("log")
    ax2.set_ylabel("股/金 比价", fontsize=10)
    ax2.grid(alpha=0.25, lw=0.6)
    ax2.text(0.005, 0.06, "比价下行 = 黄金跑赢股票；上行 = 股票跑赢黄金",
             transform=ax2.transAxes, fontsize=9, color="#666")
    ax2.set_yticks([0.2, 0.3, 0.5, 0.7, 1.0, 1.5])
    ax2.set_yticklabels(["0.2", "0.3", "0.5", "0.7", "1", "1.5"])
    ax2.minorticks_off()

    for nav, color, nm in ((g, c_g, "黄金"), (s, c_s, "沪深300")):
        dd = (nav / nav.cummax() - 1) * 100
        ax3.plot(dd.index, dd.values, color=color, lw=1.1, label=nm)
    ax3.axhline(0, color="#888", lw=0.7)
    ax3.set_ylabel("回撤 %", fontsize=10)
    ax3.grid(alpha=0.25, lw=0.6)
    ax3.legend(loc="lower left", frameon=False, fontsize=9, prop={"family": "Microsoft YaHei"})
    ax3.xaxis.set_major_locator(mdates.YearLocator())
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    plt.setp(ax3.get_xticklabels(), fontsize=9)

    os.makedirs(OUTDIR, exist_ok=True)
    fig.savefig(OUT, dpi=130, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print(f"\n  ✅ 图: {OUT}")

    meta = os.path.splitext(OUT)[0] + ".json"
    json.dump({"window": [str(common[0].date()), str(common[-1].date())],
               "stats": {"gold": st_g, "hs300": st_s}, "daily_corr": corr,
                              "note": "黄金为美元计价（macro.db: gold），未做汇率调整"},
              open(meta, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  ✅ 统计: {meta}")
    print("\n  %-10s %12s %10s %10s %10s %8s" % ("", "累计", "CAGR", "最大回撤", "年化波动", "夏普"))
    for nm, s_ in (("黄金", st_g), ("沪深300", st_s)):
        print("  %-10s %+11.0f%% %+9.2f%% %+9.1f%% %9.1f%% %8.2f" % (
            nm, s_["total_return"] * 100, s_["cagr"] * 100,
            s_["max_drawdown"] * 100, s_["volatility"] * 100, s_["sharpe"]))
    print(f"\n  日收益相关性: {corr:.3f}")
    print(f"  股/金比价区间: {ratio.min():.2f} ~ {ratio.max():.2f}  当前 {ratio.iloc[-1]:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
