# -*- coding: utf-8 -*-
"""交叉检验：股债比值信号 × 股票趋势状态（2026-11-06）

## 为什么做这个
单信号检验已证明「股债比值跌到低位 → 反弹」不成立（8 组中 3 组显著更差）。
但分年结果显示：2017/2020（牛市转换年）有效，2018/2022/2026（熊市起点年）失效。
→ 假设：**信号必须叠加趋势状态才有意义**：回调 vs 下跌趋势中继。

## 设计
股端：沪深300；债端：9 只债基 growth 等权复利（已验证，误差 0.09pp）
- 比值信号 S：R ≤ 250日均线 × 0.95（股相对债偏低）
- 趋势状态 T：close > MA20 且 MA20 > MA60 → 上升；否则 → 下降
- 四象限：(S,T) / (S,¬T) / (¬S,T) / (¬S,¬T)
- 远期 20/60 日收益，时间区块 bootstrap；每象限事件去重
判断：只有某象限超额**显著为正**且**分年稳定**，才算找到可用组合。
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

OUT = r"D:\小光工作区\projects\stock-classroom\output\sim\ratio_trend_cross.json"


def block_ci(x, block=20, n=4000, seed=7):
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
    return {"mean": float(np.mean(x)), "ci_low": float(lo), "ci_high": float(hi)}


def dedupe(mask: pd.Series) -> pd.Series:
    m = mask.fillna(False).values
    out = m.copy()
    out[1:] = m[1:] & ~m[:-1]
    return pd.Series(out, index=mask.index)


def main():
    g = load_growth(BOND_LOFS)
    mat = pd.DataFrame(g).sort_index().dropna(how="any")
    bond = (1 + mat.mean(axis=1)).cumprod()
    bond = bond / bond.iloc[0]

    px = load_index("sh000300")
    common = px.index.intersection(bond.index)
    s = px.loc[common] / px.loc[common].iloc[0]
    b = bond.loc[common] / bond.loc[common].iloc[0]
    R = s / b
    print(f"  样本: {len(common)} 日  {common[0].date()} ~ {common[-1].date()}")

    ma_r = R.rolling(250, min_periods=120).mean()
    sig = R <= ma_r * 0.95                      # 比值偏低
    ma20 = s.rolling(20).mean()
    ma60 = s.rolling(60).mean()
    up = (s > ma20) & (ma20 > ma60)             # 趋势向上
    down = ~up

    quads = {
        "① 比值低 + 趋势上（回调）": dedupe(sig & up),
        "② 比值低 + 趋势下（下跌中继）": dedupe(sig & down),
        "③ 比值高 + 趋势上": dedupe(~sig & up),
        "④ 比值高 + 趋势下": dedupe(~sig & down),
    }

    payload = {"generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
               "window": [str(common[0].date()), str(common[-1].date())], "quads": {}}
    print("\n  %-28s %6s %10s %10s %10s %s" % ("象限", "事件", "20日", "60日", "20日超额", "CI(20日)"))
    for name, ev in quads.items():
        r20 = (s.shift(-20) / s - 1.0)
        r60 = (s.shift(-60) / s - 1.0)
        a20 = float((s.shift(-20) / s - 1.0).dropna().mean())
        a60 = float((s.shift(-60) / s - 1.0).dropna().mean())
        on20 = r20[ev].dropna()
        on60 = r60[ev].dropna()
        if len(on20) < 3:
            print("  %-28s %6d  事件过少" % (name, len(on20)))
            continue
        ci20 = block_ci(on20.values)
        excl = bool(ci20 and (ci20["ci_low"] > a20 or ci20["ci_high"] < a20))
        print("  %-28s %6d %9.2f%% %9.2f%% %+9.2fpp  %s" % (
            name, len(on20), on20.mean() * 100, (on60.mean() if len(on60) else float('nan')) * 100,
            (on20.mean() - a20) * 100,
            "不跨(显著)" if excl else "跨0(噪声)"))
        payload["quads"][name] = {
            "n_events": int(len(on20)),
            "fwd20_mean": float(on20.mean()), "fwd60_mean": float(on60.mean()) if len(on60) else None,
            "all20_mean": a20, "all60_mean": a60,
            "excess20": float(on20.mean() - a20),
            "ci20": ci20, "ci_excludes_all": excl,
            "hit20": float((on20 > 0).mean()),
        }

    print(f"\n  全样本 20日均值 {a20:+.2%}  60日均值 {a60:+.2%}")

    # 分年：只看象限①（用户假设的最优组合）
    ev1 = quads["① 比值低 + 趋势上（回调）"]
    r20 = (s.shift(-20) / s - 1.0)
    by_year = {}
    for dt in r20[ev1].dropna().index:
        by_year.setdefault(str(dt.year), []).append(float(r20.loc[dt]))
    yr = {y: {"n": len(v), "mean": float(np.mean(v))} for y, v in by_year.items()}
    payload["quad1_by_year"] = yr
    print("\n  象限① 分年（20日）:")
    for y, v in sorted(yr.items()):
        print(f"    {y}: {v['mean']:+.2%}  ({v['n']} 次)")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  ✅ 输出: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
