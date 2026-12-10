# -*- coding: utf-8 -*-
"""数据治理第四步：生成「旧回测结果使用清单」，标记数据口径与是否需要重算。

背景：`kline_daily` 是前复权(qfq)。所有基于它跑出来的历史回测结果都受
「价格不是当时可交易价 + 历史随未来分红变化」影响，**不能直接与新环境(env-v2)结果比较**。

本脚本**只读**，扫描已落盘的结果文件，按文件名/内容推断产出方，给出处置建议。

处置分类：
  RECOMPUTE  必须用未复权价重算，重算前不得引用
  REVIEW     取决于是否参与收益计算，人工确认
  KEEP       与价格口径无关（费率/事件统计/基金套利），可保留
  REBUILD    可再生的缓存/派生数据，直接重建即可

用法：
  python scripts/audit_legacy_results.py --md ../trading-agent/docs/LEGACY_RESULTS_INVENTORY.md
  python scripts/audit_legacy_results.py --json ../trading-agent/docs/legacy_results.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 文件名模式 → (处置, 产出方/相关代码, 说明)
RULES = [
    ("ab_short_filter", ("RECOMPUTE", "strategy/*回测*", "分组回测收益，成交价用 qfq")),
    ("new_factors", ("RECOMPUTE", "strategy/factor_selector.py", "因子分组收益，用 qfq")),
    ("factor_zoo", ("RECOMPUTE", "strategy/factor_selector.py", "因子库评估，用 qfq")),
    ("alpha_walkforward", ("RECOMPUTE", "alpha/*", "走查回测净值，用 qfq")),
    ("alpha_ml_hgb", ("RECOMPUTE", "alpha/*", "ML 截面回测，用 qfq")),
    ("composite_by_year", ("RECOMPUTE", "strategy/*", "分年度组合收益，用 qfq")),
    ("weighting_test", ("RECOMPUTE", "strategy/*", "权重方案对比收益，用 qfq")),
    ("timing_test", ("RECOMPUTE", "strategy/*", "择时回测，用 qfq")),
    ("portfolio_cost_grid", ("RECOMPUTE", "strategy/verify_portfolio_*", "组合成本网格，用 qfq")),
    ("cycle_test", ("RECOMPUTE", "strategy/cycle_test.py", "多周期回放，用 qfq")),
    ("event_study", ("REVIEW", "strategy/*", "事件研究：若算超额收益则受影响")),
    ("llm_vs_mech", ("RECOMPUTE", "trader/*", "LLM vs 机械组合收益对比，用 qfq")),
    ("llm_picks_vs_sys1", ("RECOMPUTE", "trader/sys1.py", "选股对比收益，用 qfq")),
    ("backup_replay", ("RECOMPUTE", "trader/replay.py", "回放档案，逐日价格来自 qfq")),
    ("smb_result", ("RECOMPUTE", "alpha/smb.py", "SMB 组合回测，用 qfq")),
    ("smb_nobj", ("RECOMPUTE", "alpha/smb.py", "同上")),
    ("smb_bj", ("RECOMPUTE", "alpha/smb.py", "同上")),
    ("zj_sell_test", ("REVIEW", "strategy/*", "卖出规则测试，若含收益则受影响")),
    ("lof_premium_arb", ("KEEP", "fund/arb.py", "LOF 折溢价套利，价格来自基金净值/场内价，不走 kline_daily")),
    ("paper_runs", ("REBUILD", "paper_worker.py", "纸面盘运行记录：可用未复权重跑生成")),
    ("alpha_universe_cache", ("REBUILD", "alpha/*", "股票池缓存，可重建")),
    ("hs300", ("KEEP", "data_manager.py", "指数日线快照，指数无复权问题")),
    ("trade_calendar", ("KEEP", "data_manager.py", "交易日历，与价格无关")),
]


def classify(name: str):
    for pat, info in RULES:
        if pat in name:
            return info
    return ("REVIEW", "未知", "未能从文件名推断产出方，需人工确认")


def peek(path: str) -> dict:
    """尽量从结果文件里取到区间/样本数等元信息。"""
    try:
        if os.path.getsize(path) > 5 * 1024 * 1024:
            return {"note": "文件较大，未解析"}
        with open(path, encoding="utf-8", errors="ignore") as f:
            d = json.load(f)
        if isinstance(d, dict):
            keys = list(d.keys())[:12]
            info = {"top_keys": keys}
            for k in ("start", "start_date", "from", "begin"):
                if k in d:
                    info["range_start"] = str(d[k])[:10]
                    break
            for k in ("end", "end_date", "to", "finish"):
                if k in d:
                    info["range_end"] = str(d[k])[:10]
                    break
            return info
        if isinstance(d, list):
            return {"list_len": len(d)}
    except Exception as e:                                        # noqa: BLE001
        return {"parse_error": str(e)[:80]}
    return {}


def scan():
    items = []
    targets = []
    for base in ("data/experiments", "data"):
        d = os.path.join(ROOT, base)
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p) or not name.endswith(".json"):
                continue
            if base == "data" and name in ("trade_calendar.json",):
                pass
            rel = os.path.relpath(p, ROOT).replace("\\", "/")
            if rel in {x["file"] for x in targets}:
                continue      # data/experiments 已收过
            verdict, producer, why = classify(name)
            targets.append({
                "file": rel,
                "size_kb": round(os.path.getsize(p) / 1024, 1),
                "mtime": datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d"),
                "verdict": verdict,
                "producer": producer,
                "reason": why,
                "price_basis": "qfq（若涉及股价）",
                "meta": peek(p),
            })
    # data/experiments 优先，data 根目录只收非重复项
    seen = set()
    for t in targets:
        if t["file"] in seen:
            continue
        seen.add(t["file"])
        items.append(t)
    order = {"RECOMPUTE": 0, "REVIEW": 1, "REBUILD": 2, "KEEP": 3}
    items.sort(key=lambda x: (order.get(x["verdict"], 9), x["file"]))
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", default=None)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()

    items = scan()
    counts = {}
    for it in items:
        counts[it["verdict"]] = counts.get(it["verdict"], 0) + 1

    print(f"扫描到 {len(items)} 个结果文件")
    for k in ("RECOMPUTE", "REVIEW", "REBUILD", "KEEP"):
        print(f"  {k:10s} {counts.get(k, 0)}")

    payload = {"generated_at": datetime.now().isoformat(timespec="seconds"),
               "counts": counts, "items": items}
    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print("已写入", a.json)

    if a.md:
        lines = ["# 旧回测结果使用清单（数据治理第四步）", "",
                 f"生成时间：{payload['generated_at']}", "",
                 "> 这些结果**全部基于前复权(qfq)** 的 `kline_daily`。前复权价格不是当时可交易价，",
                 "> 且会随未来分红变化。**重算完成前不得引用，也不得与 env-v2 的结果直接比较。**", "",
                 "## 汇总", "", "| 处置 | 数量 | 含义 |", "|---|---|---|",
                 f"| RECOMPUTE | {counts.get('RECOMPUTE',0)} | 必须用未复权价重算 |",
                 f"| REVIEW | {counts.get('REVIEW',0)} | 需人工确认是否含收益计算 |",
                 f"| REBUILD | {counts.get('REBUILD',0)} | 可再生的缓存/运行记录，直接重建 |",
                 f"| KEEP | {counts.get('KEEP',0)} | 与股价复权无关，可保留 |", "",
                 "## 明细", "",
                 "| 文件 | 大小KB | 生成日期 | 处置 | 相关代码 | 口径 | 说明 |",
                 "|---|---|---|---|---|---|---|"]
        for it in items:
            lines.append(f"| `{it['file']}` | {it['size_kb']} | {it['mtime']} | "
                         f"**{it['verdict']}** | {it['producer']} | {it['price_basis']} | {it['reason']} |")
        lines += ["", "## 重算顺序建议", "",
                  "1. 先迁 `backend/trader/bars.py` / `context.py` / `replay.py`（统一取价入口）",
                  "2. 再迁 `backend/paper_worker.py`、`backend/alpha/paper_portfolio.py`（结算）",
                  "3. 然后重跑 `strategy/verify_*`（5 个）与 `factor_engine/*`（选股）",
                  "4. 最后重跑 `alpha/*`（截面研究）",
                  "",
                  "重算完成后，新结果必须带 `price_basis=raw` 标记；",
                  "旧结果保留供审计，**不得与新结果拼接成一条曲线或一张对比表**。"]
        os.makedirs(os.path.dirname(os.path.abspath(a.md)), exist_ok=True)
        with open(a.md, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        print("已写入", a.md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
