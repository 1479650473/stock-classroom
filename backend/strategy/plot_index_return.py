# -*- coding: utf-8 -*-
"""绘制沪深300收益线（2026-11-05）

数据源：主库 kline.db 年度表中的 `sh000300`（指数以带前缀代码存放）。
输出：PNG + 关键统计（年化、最大回撤、波动、分年收益）。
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
OUT = os.path.join(OUTDIR, "hs300_return_curve.png")


def load_index(code="sh000300"):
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
            "max_drawdown": float(dd.min()),
            "volatility": float(vol),
            "sharpe": float(cagr / vol) if vol > 0 else np.nan,
            "positive_day_ratio": float((ret > 0).mean())}


def by_year(nav: pd.Series) -> dict:
    out = {}
    for y, g in nav.groupby(nav.index.year):
        if len(g) > 1:
            out[str(y)] = float(g.iloc[-1] / g.iloc[0] - 1)
    return out


def main():
    px = load_index()
    print(f"  沪深300: {px.index[0].date()} ~ {px.index[-1].date()}  {len(px)} 条")
    nav = px / px.iloc[0]          # 净值化（起点 1.0）
    st = stats(nav)
    yr = by_year(nav)
    print("  " + "  ".join(f"{k}={v:.4f}" if isinstance(v, float) else f"{k}={v}"
                           for k, v in st.items() if k in ("total_return", "cagr", "max_drawdown", "volatility")))

    # 分段配色：牛熊用背景带区分（简版：按回撤>15%标灰）
    dd = nav / nav.cummax() - 1
    bear = dd < -0.40

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(16, 9), sharex=True,
        gridspec_kw={"height_ratios": [3.0, 1.0], "hspace": 0.08})

    # ── 主图：收益线 ──
    ax1.plot(nav.index, nav.values, color="#C8A24A", lw=1.8, zorder=3, label="沪深300 净值（起点=1）")
    ax1.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.7, zorder=1)
    # 大回撤区间浅灰底
    for grp in _runs(bear):
        ax1.axvspan(grp[0], grp[1], color="#333", alpha=0.10, zorder=0, lw=0)
    # 终值标注
    ax1.scatter([nav.index[-1]], [nav.iloc[-1]], color="#C8A24A", s=28, zorder=4)
    ax1.annotate(f"{nav.iloc[-1]:.2f}×", (nav.index[-1], nav.iloc[-1]),
                 textcoords="offset points", xytext=(6, 4), fontsize=10, color="#8a6d1f")
    ax1.set_ylabel("累计净值（起点 = 1）", fontsize=11)
    ax1.set_title(
        f"沪深300 收益线  {st['start']} ~ {st['end']}\n"
        f"累计 {st['total_return']:+.1%}   年化 CAGR {st['cagr']:+.2%}   "
        f"最大回撤 {st['max_drawdown']:.1%}   年化波动 {st['volatility']:.1%}   "
        f"夏普 {st['sharpe']:.2f}",
        fontsize=13, pad=14, loc="left")
    ax1.grid(alpha=0.25, lw=0.6)
    ax1.legend(loc="upper left", frameon=False, fontsize=10, prop={"family": "Microsoft YaHei"})
    ax1.set_yscale("log")
    lo = float(nav.min()) * 0.95
    hi = float(nav.max()) * 1.06
    ticks = [t for t in (0.5, 0.75, 1, 1.5, 2, 3, 4, 5) if lo <= t <= hi]
    ax1.set_yticks(ticks)
    ax1.set_yticklabels([f"{t:g}" for t in ticks])
    ax1.set_ylim(lo, hi)
    ax1.minorticks_off()
    ax1.text(0.995, 0.06, "深灰底 = 距前高回撤 >40%（熊市区间）", transform=ax1.transAxes,
             ha="right", va="bottom", fontsize=9, color="#666")

    # ── 下图：回撤 ──
    ax2.fill_between(dd.index, dd.values * 100, 0, color="#C0504D", alpha=0.45, lw=0)
    ax2.plot(dd.index, dd.values * 100, color="#A03A37", lw=0.9)
    ax2.set_ylabel("回撤 %", fontsize=10)
    ax2.grid(alpha=0.25, lw=0.6)
    ax2.set_ylim(min(dd.min() * 100 * 1.15, -5), 2)
    imin = dd.idxmin()
    ax2.annotate(f"最深 {st['max_drawdown']:.1%}\n{imin.date()}",
                 (imin, dd.min() * 100), textcoords="offset points", xytext=(8, 10),
                 fontsize=9, color="#A03A37")

    ax1.set_xlim(nav.index[0], nav.index[-1])
    ax2.xaxis.set_major_locator(mdates.YearLocator())
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    plt.setp(ax2.get_xticklabels(), rotation=0, fontsize=9)

    os.makedirs(OUTDIR, exist_ok=True)
    fig.savefig(OUT, dpi=130, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print(f"  ✅ 图已保存: {OUT}")

    meta = os.path.splitext(OUT)[0] + ".json"
    json.dump({"index": "sh000300 沪深300", "stats": st, "by_year": yr},
              open(meta, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  ✅ 统计: {meta}")
    print("\n  分年收益:")
    for y, v in yr.items():
        print(f"    {y}: {v:+7.2%}")
    return 0


def _runs(mask: pd.Series):
    """把布尔序列切成连续区间 [(start,end), ...]。"""
    out, start = [], None
    for dt, v in mask.items():
        if v and start is None:
            start = dt
        elif not v and start is not None:
            out.append((start, dt)); start = None
    if start is not None:
        out.append((start, mask.index[-1]))
    return out


if __name__ == "__main__":
    raise SystemExit(main())
