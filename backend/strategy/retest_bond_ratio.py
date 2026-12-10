# -*- coding: utf-8 -*-
"""用「已验证的债基代理」重测：股指回落到债指附近是否反弹（2026-11-05）

## 相比上一版的改进
上一版债端用 `80% cn10y久期近似 + 20% 沪深300` 的**合成**代理。
本次改用 **9 只真实债券 LOF 的日增长率等权复利**（含分红），
并已用 Wind 真实指数校验：代理 CAGR 3.31% vs 真实 885007 近10年年化 3.22%，**误差 0.09pp**。
→ 债端精度大幅提升，结论可信度更高。

## 样本
- 债端：`fund_arb.db` 9 只债基 LOF（剔除美元债），2015-01-09 ~ 2026-11-04
- 股端：沪深300（sh000300）、上证指数（sh000001）各跑一遍
- 比值 R = 股净值 / 债净值（共同起点归一）

## 信号（4 种，滚动归一化，不依赖起点）
A  R ≤ 250日均线 × 0.95   （股相对债低于一年均值 5%）
B  R ≤ 250日最低 × 1.01   （贴近一年新低 = "回到债指附近"）
C  R 下穿 1.00            （字面"回到债指附近"）
D  R ≤ 250日均线 × 0.90   （更深超跌）

## 输出
- 事件数、信号后远期收益（5/10/20/60/120日）vs 全样本均值、时间区块 bootstrap CI
- **分年结果**（哪年有效、哪年失效）—— 这比一个平均数更有信息量
"""
from __future__ import annotations

import json
import os
import sys

import numpy as np
import pandas as pd

SCR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(SCR)))
sys.path.insert(0, SCR)

from plot_bondfund_proxy import BOND_LOFS, load_growth, load_index   # noqa: E402

OUT = r"D:\小光工作区\projects\stock-classroom\output\sim\bond_proxy_retest.json"


def block_ci(x, block=20, n=4000, seed=20261105):
    x = np.asarray([v for v in x if np.isfinite(v)], float)
    if len(x) < 3:
        return None
    rng = np.random.default_rng(seed)
    nb = max(1, int(np.ceil(len(x) / block)))
    means = np.empty(n)
    for i in range(n):
        pick = rng.choice(len(x), size=nb, replace=True)
        means[i] = np.concatenate([x[p:p + block] for p in pick])[:len(x)].mean()
    lo, hi = np.quantile(means, [0.025, 0.975])
    return {"mean": float(np.mean(x)), "ci_low": float(lo), "ci_high": float(hi), "n": int(len(x))}


def dedupe(mask: pd.Series) -> pd.Series:
    m = mask.fillna(False).values
    out = m.copy()
    out[1:] = m[1:] & ~m[:-1]
    return pd.Series(out, index=mask.index)


def build_bond_index() -> pd.Series:
    g = load_growth(BOND_LOFS)
    mat = pd.DataFrame(g).sort_index().dropna(how="any")
    r = mat.mean(axis=1)
    nav = (1 + r).cumprod()
    return nav / nav.iloc[0], mat.index


def main():
    bond, bdates = build_bond_index()
    print(f"  债基代理: {len(BOND_LOFS)} 只  {bdates[0].date()} ~ {bdates[-1].date()}  {len(bond)} 个净值日")

    payload = {"generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
               "bond_proxy": {"codes": BOND_LOFS, "method": "growth(含分红)等权复利",
                              "validated_against": "Wind 885007 近10年年化 3.22% vs 代理 3.31%"},
               "results": {}}

    for code, nm in (("sh000300", "沪深300"), ("sh000001", "上证指数")):
        px = load_index(code)
        px = px[(px.index >= bond.index[0]) & (px.index <= bond.index[-1])]
        common = px.index.intersection(bond.index)
        s = px.loc[common] / px.loc[common].iloc[0]
        b = bond.loc[common] / bond.loc[common].iloc[0]
        R = s / b
        print(f"\n  === {nm} ===  共同样本 {len(common)} 日  {common[0].date()} ~ {common[-1].date()}")

        ma = R.rolling(250, min_periods=120).mean()
        rmin = R.rolling(250, min_periods=120).min()
        sigs = {
            "A_低于年线5%": R <= ma * 0.95,
            "B_近一年新低": R <= rmin * 1.01,
            "C_下穿1.0": (R < 1.0) & (R.shift(1) >= 1.0),
            "D_低于年线10%": R <= ma * 0.90,
        }
        res = {}
        for name, sg in sigs.items():
            ev = dedupe(sg)
            n_ev = int(ev.sum())
            rows = {}
            for h in (5, 10, 20, 60, 120):
                fr = s.shift(-h) / s - 1.0
                on = fr[ev].dropna()
                allm = fr.dropna()
                if len(on) < 5:
                    rows[h] = {"n": int(len(on)), "note": "事件过少"}
                    continue
                ci = block_ci(on.values)
                excl = bool(ci and (ci["ci_low"] > allm.mean() or ci["ci_high"] < allm.mean()))
                rows[h] = {"n": int(len(on)), "event_mean": float(on.mean()),
                           "all_mean": float(allm.mean()),
                           "excess": float(on.mean() - allm.mean()),
                           "ci": ci, "ci_excludes_all_mean": excl,
                           "hit": float((on > 0).mean())}
            res[name] = {"n_events": n_ev, "fwd": rows}
            print(f"\n    [{name}] 事件 {n_ev} 次")
            for h, v in rows.items():
                if "event_mean" in v:
                    print(f"      {h:>3}日: 信号后 {v['event_mean']:+.2%}  全样本 {v['all_mean']:+.2%}  "
                          f"超额 {v['excess']:+.2%}  胜率 {v['hit']:.0%}  "
                          f"CI[{'跨' if not v['ci_excludes_all_mean'] else '不跨'}]")
                else:
                    print(f"      {h:>3}日: {v.get('note')}")

        # 分年（A 定义 / 20 日）
        fr20 = (s.shift(-20) / s - 1.0)
        evA = dedupe(sigs["A_低于年线5%"])
        by_year = {}
        for dt in fr20[evA].dropna().index:
            by_year.setdefault(str(dt.year), []).append(float(fr20.loc[dt]))
        yr = {y: {"n": len(v), "mean": float(np.mean(v))} for y, v in by_year.items()}
        res["by_year_A_20d"] = yr
        print(f"\n    分年（A定义/20日）:")
        for y, v in sorted(yr.items()):
            print(f"      {y}: {v['mean']:+.2%}  ({v['n']} 次)")
        payload["results"][nm] = res

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  ✅ 输出: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
