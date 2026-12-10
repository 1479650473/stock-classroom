# -*- coding: utf-8 -*-
"""二级债基指数代理 vs 沪深300（2026-11-05）

## 目标指数
用户指定：**万得混合债券型二级指数（885007.WI）**
→ Wind 商业授权数据，本地库中不存在，也不能落库（合规红线）。

## 代理构造（比 80/20 合成更接近真实）
Wind 885007 的编制是：混合债券型二级基金、按规模加权、净值总回报。
我们无法复现「规模加权」和「精确分类」，但可以用**真实债基净值**做等权代理：

- 样本：`fund_arb.db` 中 10 只债券型 LOF
- 剔除 `501300 美元债LOF`（美元债不属于境内二级债基范畴）
- 其余 9 只：每日净值增长率等权平均 → 累计成指数（起点=1）
- 起点取共同可得首日（约 2016-11-28）

## 已知偏差（必须声明）
1. **等权 ≠ 规模加权**：小基金权重被高估
2. **分类不精确**：9 只里含纯债（161820/164810/166016），会使代理的
   权益暴露**低于**真实二级债基（Wind 885007 平均股票仓位约 10–15%）
   → 代理的波动与收益预期都略低于 885007
3. 样本只有 9 只，远小于 Wind 指数成分数量

## 输出
- PNG：沪深300 vs 债基代理（净值 + 比值 + 回撤 三面板）
- JSON：统计与相关性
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
FDB = r"D:\小光工作区\projects\stock-classroom\data\fund_arb.db"
OUTDIR = r"D:\小光工作区\shared_workspace\reports"
OUT = os.path.join(OUTDIR, "bondfund_proxy_vs_hs300.png")

BOND_LOFS = ["161119", "161716", "161820", "162108", "164509",
             "164810", "164814", "166008", "166016"]   # 剔除 501300 美元债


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
    return pd.Series({pd.Timestamp(str(d)): float(c) for d, c in rows if c}).sort_index()


def load_growth(codes):
    """读**日增长率**(%)——单位净值不含分红，长期会严重失真。

    实测：直接用 nav 计算，164509 显示 −32%（债基不可能），
    原因是分红导致单位净值下折。growth 列已包含分红再投，故用它复利。
    """
    con = sqlite3.connect(f"file:{FDB}?mode=ro", uri=True, timeout=30)
    out = {}
    for c in codes:
        rows = con.execute(
            "SELECT nav_date, growth FROM fund_nav WHERE code=? ORDER BY nav_date", (c,)).fetchall()
        if rows:
            s = pd.Series({pd.Timestamp(str(d)): float(v) / 100.0
                           for d, v in rows if v is not None}).sort_index()
            out[c] = s
    con.close()
    return out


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
            "volatility": float(vol),
            "sharpe": float(cagr / vol) if vol > 0 else np.nan}


def main():
    g = load_growth(BOND_LOFS)
    print(f"  债基样本: {len(g)} 只（用日增长率复利，含分红）")
    mat = pd.DataFrame(g).sort_index().dropna(how="any")
    print(f"  严格对齐区间: {mat.index[0].date()} ~ {mat.index[-1].date()}  {len(mat)} 个净值日")
    for c in BOND_LOFS:
        if c in g:
            tot = float((1 + g[c]).prod() - 1)
            print(f"    {c}  区间累计 {tot:+.1%}")
    idx_ret = mat.mean(axis=1)               # 等权
    bond_idx = (1 + idx_ret).cumprod()
    bond_idx = bond_idx / bond_idx.iloc[0]

    hs = load_index("sh000300")
    hs = hs[(hs.index >= bond_idx.index[0]) & (hs.index <= bond_idx.index[-1])]
    hs = hs / hs.iloc[0]

    # 对齐到共同交易日（净值日是基金披露日，可能少于交易日）
    common = hs.index.intersection(bond_idx.index)
    hs, bond_idx = hs.loc[common], bond_idx.loc[common]
    print(f"  最终共同样本: {len(common)} 个交易日  {common[0].date()} ~ {common[-1].date()}")

    st_h, st_b = stats(hs), stats(bond_idx)
    ratio = hs / bond_idx
    # 日收益相关性
    corr = float(np.corrcoef(hs.pct_change().dropna(), bond_idx.pct_change().dropna())[0, 1])

    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(16, 11), sharex=True,
        gridspec_kw={"height_ratios": [2.6, 1.0, 0.9], "hspace": 0.09})

    c_h, c_b = "#C8A24A", "#3E7CB1"
    ax1.plot(hs.index, hs.values, color=c_h, lw=1.7,
             label=f"沪深300   累计 {st_h['total_return']:+.0%}  CAGR {st_h['cagr']:+.2%}  回撤 {st_h['max_drawdown']:.0%}")
    ax1.plot(bond_idx.index, bond_idx.values, color=c_b, lw=1.9,
             label=f"二级债基代理（9只债基等权）  累计 {st_b['total_return']:+.0%}  CAGR {st_b['cagr']:+.2%}  回撤 {st_b['max_drawdown']:.1%}")
    ax1.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.6)
    ax1.set_yscale("log")
    lo = min(hs.min(), bond_idx.min()) * 0.95
    hi = max(hs.max(), bond_idx.max()) * 1.08
    ticks = [t for t in (0.8, 1, 1.2, 1.5, 2, 2.5, 3) if lo <= t <= hi]
    ax1.set_yticks(ticks); ax1.set_yticklabels([f"{t:g}" for t in ticks])
    ax1.set_ylim(lo, hi); ax1.minorticks_off()
    ax1.set_ylabel("累计净值（共同起点=1，对数）", fontsize=11)
    ax1.set_title(
        f"沪深300 vs 二级债基指数代理（目标指数：万得混合债券型二级 885007.WI）\n"
        f"{common[0].date()} ~ {common[-1].date()}   "
        f"CAGR 差 {st_h['cagr']-st_b['cagr']:+.2%}   回撤差 {st_h['max_drawdown']-st_b['max_drawdown']:+.1%}   "
        f"日收益相关性 {corr:.2f}   （代理为 9 只债基等权，非 Wind 原指数）",
        fontsize=12.5, pad=14, loc="left")
    ax1.grid(alpha=0.25, lw=0.6)
    ax1.legend(loc="upper left", frameon=False, fontsize=9.5, prop={"family": "Microsoft YaHei"})

    # 比值：股/债（用户假设里"两线接近"的量化指标）
    ax2.plot(ratio.index, ratio.values, color="#8a6d1f", lw=1.4)
    ax2.axhline(1.0, color="#888", lw=0.8, ls="--", alpha=0.7)
    ax2.set_ylabel("股/债 比值", fontsize=10)
    ax2.grid(alpha=0.25, lw=0.6)
    ax2.text(0.005, 0.06, "比值 ≈1 = 两线接近（用户假设的触发点）", transform=ax2.transAxes,
             fontsize=9, color="#666")
    ax2.set_yscale("log")
    ax2.set_yticks([0.7, 0.85, 1.0, 1.2, 1.5, 1.8])
    ax2.set_yticklabels(["0.7", "0.85", "1", "1.2", "1.5", "1.8"])
    ax2.minorticks_off()

    # 回撤
    for nav, color, nm in ((hs, c_h, "沪深300"), (bond_idx, c_b, "债基代理")):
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
    json.dump({"target_index": "885007.WI 万得混合债券型二级指数（无本地数据，用代理）",
               "proxy": {"method": "9只债基LOF日增长率(growth,含分红)等权复利累计",
                         "codes": BOND_LOFS, "excluded": ["501300 美元债LOF"]},
               "window": [str(common[0].date()), str(common[-1].date())],
               "stats": {"hs300": st_h, "bond_proxy": st_b},
               "daily_corr": corr,
               "caveats": ["等权≠规模加权", "含3只纯债→权益暴露低于真实二级债基",
                           "样本仅9只", "非 Wind 885007 原序列"]},
              open(meta, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  ✅ 统计: {meta}")
    print("\n  %-18s %10s %10s %10s %10s" % ("", "累计", "CAGR", "最大回撤", "年化波动"))
    for nm, s in (("沪深300", st_h), ("二级债基代理", st_b)):
        print("  %-18s %+9.0f%% %+9.2f%% %+9.1f%% %9.1f%%" % (
            nm, s["total_return"] * 100, s["cagr"] * 100,
            s["max_drawdown"] * 100, s["volatility"] * 100))
    print(f"\n  日收益相关性: {corr:.3f}")
    print(f"  股/债比值区间: {ratio.min():.2f} ~ {ratio.max():.2f}  （当前 {ratio.iloc[-1]:.2f}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
