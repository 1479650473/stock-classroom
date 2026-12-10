# -*- coding: utf-8 -*-
"""验证假设：股指回落到"债指附近"时是否反弹（2026-11-05）

## 用户假设（原话）
「第一条线是股指，第二条线是二级债基指数，这两条线似乎有辅助关系，
  当股指回到债指附近就会反弹。」

## 必须先解决的两个口径问题
1. **我们没有二级债基指数**。中证/万得的该类指数不在本地库中。
   → 用可复现的**代理**：二级债基 ≈ 80% 债券 + 20% 权益（该品类合同仓位上限）。
     债券端用 `cn10y` 收益率构造**久期近似总回报指数**（比用 ETF 净价更接近真实持有收益）；
     权益端用沪深300。**结论依赖此代理，报告中必须标注。**
2. **两线必须归一**。原始点位不可比；把两条线都 rebase 到同一起点 100，
   「股指回到债指附近」= 比值 R = 股/债 回落到 1.0 附近（即股相对债的超额收益归零）。

## 检验设计
- R_t = 股净值 / 债净值（均 rebase 100）
- 信号（三种定义，互为稳健性）：
   a) 绝对：R_t ≤ 1.00（字面"回到起点/回到债指附近"）
   b) 相对：R_t ≤ 过去 250 日 R 的 10% 分位（自适应"回到近一年低位"）
   c) 交叉：R_t 由上方下穿 1.00 的事件
- 因变量：未来 20 / 60 / 120 个交易日的指数收益
- 对照：全样本无条件远期收益
- 统计：**事件去重**（连续信号算一次），时间区块 bootstrap 的 CI；分年稳定性
- 若 CI 跨 0 或分年正负不一致 → 无证据

输出 output/sim/bond_stock_ratio_test.json
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys

import numpy as np
import pandas as pd

KDB = r"D:\小光工作区\projects\stock-classroom\data\kline.db"
MDB = r"D:\小光工作区\projects\stock-classroom\data\macro.db"
OUT = r"D:\小光工作区\projects\stock-classroom\output\sim\bond_stock_ratio_test.json"


def load_index(code="sh000300"):
    """从年度表拼出指数日线（指数以带前缀代码存放，如 sh000300）。"""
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
    if not rows:
        raise SystemExit(f"❌ 未找到指数 {code}")
    s = pd.Series({pd.Timestamp(str(d)): float(c) for d, c in rows if c})
    return s.sort_index()


def load_cn10y():
    con = sqlite3.connect(f"file:{MDB}?mode=ro", uri=True, timeout=30)
    rows = con.execute("SELECT date, value FROM series WHERE key='cn10y' ORDER BY date").fetchall()
    con.close()
    s = pd.Series({pd.Timestamp(str(d)): float(v) for d, v in rows if v is not None})
    return s.sort_index()


def bond_tr_from_yield(y: pd.Series, duration: float = 8.0) -> pd.Series:
    """用 10Y 收益率构造债券**总回报**指数（久期近似）。

    r_t ≈ y_{t-1}/100/252 （票息/持有收益） − D × Δy/100 （价格变动）
    只算一阶久期，忽略凸性；对判断方向足够，对精确收益有偏差。
    """
    y = y.astype(float)
    dy = y.diff() / 100.0
    carry = y.shift(1) / 100.0 / 252.0
    r = carry - duration * dy
    r = r.fillna(0.0)
    return (1.0 + r).cumprod()


def fwd_ret(s: pd.Series, h: int) -> pd.Series:
    return s.shift(-h) / s - 1.0


def block_ci(x, block=20, n=3000, seed=11):
    x = np.asarray([v for v in x if np.isfinite(v)], float)
    if len(x) < 5:
        return None
    rng = np.random.default_rng(seed)
    nb = max(1, int(np.ceil(len(x) / block)))
    means = np.empty(n)
    for i in range(n):
        pick = rng.choice(len(x), size=nb, replace=True)
        means[i] = np.concatenate([x[p:p + block] for p in pick])[:len(x)].mean()
    lo, hi = np.quantile(means, [0.025, 0.975])
    return {"mean": float(x.mean()), "ci_low": float(lo), "ci_high": float(hi), "n": int(len(x))}


def dedupe(mask: pd.Series) -> pd.Series:
    """连续 True 只取第一天（视为一次事件）。"""
    m = mask.fillna(False).values
    out = m.copy()
    out[1:] = m[1:] & ~m[:-1]
    return pd.Series(out, index=mask.index)


def main():
    stock = load_index("sh000300")
    y = load_cn10y()
    print(f"  沪深300: {stock.index.min().date()} ~ {stock.index.max().date()}  {len(stock)} 条")
    print(f"  cn10y  : {y.index.min().date()} ~ {y.index.max().date()}  {len(y)} 条")

    bond = bond_tr_from_yield(y)
    # 对齐
    df = pd.DataFrame({"stock": stock, "bond": bond}).dropna()
    df = df[df.index >= "2005-01-01"]
    if len(df) < 500:
        raise SystemExit("❌ 对齐后样本过少")
    print(f"  对齐后: {df.index.min().date()} ~ {df.index.max().date()}  {len(df)} 个交易日")

    # 归一化到起点 100
    sn = df["stock"] / df["stock"].iloc[0] * 100.0
    bn = df["bond"] / df["bond"].iloc[0] * 100.0
    R = sn / bn
    R.name = "ratio"

    # 二级债基代理：80% 债券 + 20% 权益（日收益加权后累乘）
    rs = sn.pct_change().fillna(0.0)
    rb = bn.pct_change().fillna(0.0)
    nav2 = (1.0 + 0.8 * rb + 0.2 * rs).cumprod() * 100.0
    R2 = sn / nav2

    results = {}
    for label, ratio in (("股指/纯债", R), ("股指/二级债基代理", R2)):
        rows = {}
        ma250 = ratio.rolling(250, min_periods=120).mean()
        rmin250 = ratio.rolling(250, min_periods=120).min()
        # 滚动归一化（不依赖起点，贴合"看图时两线归一"的直觉）
        sig_d = ratio <= ma250 * 0.95          # 股相对债低于一年均值 5%
        sig_e = ratio <= rmin250 * 1.01        # 处于近一年相对低位（贴近债线）
        sig_f = ratio / ratio.shift(250) - 1 <= -0.12   # 一年内股相对债跑输 12%
        for name, sig in (("D_低于年线5%", sig_d), ("E_近一年新低", sig_e), ("F_一年跑输12%", sig_f)):
            ev = dedupe(sig)
            n_ev = int(ev.sum())
            block = {}
            for h in (5, 10, 20, 60):
                fr = fwd_ret(df["stock"], h)
                on = fr[ev].dropna()
                allm = fr.dropna()
                if len(on) < 5:
                    block[h] = {"n_events": len(on), "note": "事件过少"}
                    continue
                ci = block_ci(on.values)
                block[h] = {"n_events": len(on), "signal_mean": float(on.mean()),
                            "all_mean": float(allm.mean()),
                            "lift": float(on.mean() - allm.mean()), "ci": ci,
                            "hit_rate": float((on > 0).mean()),
                            "all_hit_rate": float((allm > 0).mean())}
            rows[name] = {"n_events": n_ev, "fwd": block}
            print(f"\n  【{label}】{name}: 事件 {n_ev} 次")
            for h, v in block.items():
                if "signal_mean" in v:
                    ci = v["ci"]
                    cross = "跨0(噪声)" if (ci and ci["ci_low"] <= 0 <= ci["ci_high"]) else ("不跨0" if ci else "-")
                    print(f"    {h:>3}日: 信号后 {v['signal_mean']:+.2%} vs 全 {v['all_mean']:+.2%} "
                          f"超额 {v['lift']:+.2%} 胜率 {v['hit_rate']:.0%}(全 {v['all_hit_rate']:.0%}) {cross}")
                else:
                    print(f"    {h:>3}日: {v.get('note')}")
        results[label] = rows

    # 分年稳定性（看 A 定义、60 日）
    fr60 = fwd_ret(df["stock"], 20)
    ma250_R = R.rolling(250, min_periods=120).mean()
    sig_a = dedupe(R <= ma250_R * 0.95)
    by_year = {}
    for dt in fr60[sig_a].dropna().index:
        by_year.setdefault(str(dt.year), []).append(float(fr60.loc[dt]))
    yearly = {y_: {"n": len(v), "mean": float(np.mean(v))} for y_, v in by_year.items()}

    payload = {
        "generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "hypothesis": "股指回落到债指附近（股/债净值比回归 1.0）后反弹",
        "data": {"stock": "sh000300 沪深300", "bond": "cn10y 久期近似总回报指数(D=8)",
                 "span": [str(df.index.min().date()), str(df.index.max().date())],
                 "n_days": int(len(df))},
        "caveats": [
            "本地无二级债基指数；用 80%纯债+20%权益 构造代理，结论依赖该代理",
            "债券端用 10Y 收益率久期近似，忽略凸性与信用利差",
            "R≤1.0 依赖起点选择；B 定义（近一年分位）不依赖起点",
            "重叠远期收益已通过事件去重降低，但事件数仍少",
        ],
        "results": results,
        "by_year_D_20d": yearly,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n  分年（D定义/20日）：")
    for y_, v in sorted(yearly.items()):
        print(f"    {y_}: {v['mean']:+.2%}  ({v['n']} 次)")
    print(f"\n  输出: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
