# -*- coding: utf-8 -*-
"""Alpha-GPT 蓝图自测（Flask test client，不启服务）。

用法（cwd = stock-classroom）：
    python scripts/test_alpha_gpt_api.py
    python scripts/test_alpha_gpt_api.py --verbose
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

from backend.api.server import create_app  # noqa: E402

FAIL = []


def get(client, path, **params):
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    url = path + (("?" + qs) if qs else "")
    r = client.get(url)
    j = r.get_json()
    if r.status_code != 200 or not j or j.get("code") != 0:
        FAIL.append((url, r.status_code, str(j)[:200]))
        return None
    return j["data"]


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    if not cond:
        FAIL.append((name, detail))
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail and not cond else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    app = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()

    print("== /health ==")
    d = get(c, "/api/alpha-gpt/health")
    check("health 可读", d is not None)
    if d:
        check("factor_gpt 目录可读", d["readable"] is True, d.get("hint"))
        seeds = d["seeds"]
        check("发现种子目录", len(seeds) >= 1, str(seeds))
        check("elites 存在", all(d["artifacts"]["elites"][s]["exists"] for s in seeds))
        print(f"    seeds={seeds}")
        print(f"    stock_ml_home={d['stock_ml_home']}")

    print("== /status ==")
    d = get(c, "/api/alpha-gpt/status")
    check("status 可读", d is not None)
    if d:
        check("结论条数 >= 5", len(d["conclusions"]) >= 5, str(len(d["conclusions"])))
        check("每条结论有 source", all(x.get("source") for x in d["conclusions"]))
        check("证据等级齐全", len(d["evidence_levels"]) >= 5)
        check("文档目录 >= 8", len(d["docs"]) >= 8)
        check("red_lines 非空", len(d["research"]["red_lines"]) >= 3)
        print(f"    状态={d['research']['state_label']}  判定={d['research']['verdict']}")
        print(f"    结论={len(d['conclusions'])} 文档={len(d['docs'])}")

    print("== /elites ==")
    d = get(c, "/api/alpha-gpt/elites", limit=5)
    check("elites 可读", d is not None)
    if d:
        check("返回 5 条", len(d["items"]) == 5, str(len(d["items"])))
        it = d["items"][0]
        for k in ("id", "seed", "rank", "formula", "reward", "ic", "icir",
                  "turnover", "coverage", "seg_min", "len", "status"):
            check(f"字段 {k}", k in it, str(list(it.keys())))
        check("facets 有 seeds", "seeds" in d["facets"] and d["facets"]["seeds"])
        print(f"    seed={d['seed']} total={d['total']} facets.len={d['facets']['len']}")

    print("== /elites 过滤/排序/分页 ==")
    d1 = get(c, "/api/alpha-gpt/elites", sort="turnover", order="asc", limit=3)
    d2 = get(c, "/api/alpha-gpt/elites", sort="ic", order="desc", limit=3)
    d3 = get(c, "/api/alpha-gpt/elites", q="STD5", limit=3)
    d4 = get(c, "/api/alpha-gpt/elites", limit=3, offset=10)
    if d1 and d2 and d3 and d4:
        check("turnover 升序", d1["items"][0]["turnover"] <= d1["items"][-1]["turnover"] or len(d1["items"]) == 1)
        check("ic 降序", d2["items"][0]["ic"] >= d2["items"][-1]["ic"] or len(d2["items"]) == 1)
        check("q 搜索命中", all("std5" in (x["formula"] or "").lower() for x in d3["items"]))
        check("offset 生效", d4["items"][0]["rank"] == 11, str(d4["items"][0]["rank"]))
        print(f"    turnover升序首={d1['items'][0]['turnover']} ic降序首={d2['items'][0]['ic']} q命中={d3['filtered']}")

    print("== /elite 详情 ==")
    if d:
        rid = d["items"][0]["id"]
        det = get(c, "/api/alpha-gpt/elite", seed=d["seed"], id=rid)
        check("detail 可读", det is not None)
        if det:
            check("detail 有邻居", len(det["neighbors"]) >= 1, str(len(det["neighbors"])))
            check("reward_rank 合理", 1 <= det["reward_rank"] <= det["total"])
            print(f"    id={rid} rank={det['reward_rank']} neighbors={len(det['neighbors'])}")

    print("== /train-log ==")
    d = get(c, "/api/alpha-gpt/train-log", points=60)
    check("train-log 可读", d is not None)
    if d:
        check("下采样 <= 60", d["downsampled"] <= 60, str(d["downsampled"]))
        check("有 final", d["final"].get("best_formula") is not None)
        print(f"    iters={d['n_iters']} 下采样={d['downsampled']} best_reward={d['final']['best_reward']}")

    print("== /search-analysis ==")
    d = get(c, "/api/alpha-gpt/search-analysis")
    check("search-analysis 可读", d is not None)
    if d:
        check("有 bh_direction", d["bh_direction"] is not None)
        print(f"    seeds={list(d['seeds'].keys())} bh={d['bh_direction']}")

    print("== /compare ==")
    d = get(c, "/api/alpha-gpt/compare")
    check("compare 可读", d is not None)
    if d:
        check("blocks 非空", len(d["blocks"]) >= 2, str(len(d["blocks"])))
        check("pairs 非空", len(d["pairs"]) >= 2)
        check("budget_curve 4 档", len(d["budget_curve"]) == 4, str(len(d["budget_curve"])))
        check("by_year 非空", len(d["by_year"]) >= 2)
        check("ml_baseline 非空", bool(d["ml_baseline"]))
        b = d["blocks"][0]
        check("block 有 gpt/random 指标", b["gpt"].get("ann") is not None and b["random"].get("ann") is not None)
        print(f"    seed={b['seed']} gpt_excess={b['gpt']['excess']} random_excess={b['random']['excess']}")
        print(f"    pairs={ {k: (v['mean_diff'], v['gpt_better']) for k, v in d['pairs'].items()} }")
        print(f"    budget={[(r['budget'], r['excess']) for r in d['budget_curve']]}")

    print("== /horizon ==")
    d = get(c, "/api/alpha-gpt/horizon")
    check("horizon 可读", d is not None)
    if d:
        check("cost 行 12", len(d["cost"]) == 12, str(len(d["cost"])))
        check("有 stagger", bool(d["stagger"]))
        check("有 signal_decay", bool(d["signal_decay"]))
        print(f"    cost 档={[r['key'] for r in d['cost'][:3]]}...")
        print(f"    y20 回测 excess_net={d['backtest']['y20']['excess_net']} stagger y20 gross={d['stagger']['y20']['excess_gross']}")

    print("== /h20 ==")
    d = get(c, "/api/alpha-gpt/h20")
    check("h20 可读", d is not None)
    if d:
        check("periods >= 20", len(d["periods"]) >= 20, str(len(d["periods"])))
        check("nav 长度与 periods 一致", len(d["nav"]) == len(d["periods"]))
        check("lookahead_bug 有检测结果", d["lookahead_bug"].get("present") is not None,
              str(d["lookahead_bug"]))
        check("有修复前后对照", d.get("fix_delta") is not None, str(d.get("fix_delta")))
        check("metrics 有 excess", d["metrics"].get("excess") is not None)
        print(f"    config={d['config']}")
        print(f"    metrics={d['metrics']}")
        print(f"    lookahead_bug={d['lookahead_bug'].get('present_label')} "
              f"(line {d['lookahead_bug'].get('line_no')})")
        print(f"    tradability raw/tradable excess={d['tradability'].get('raw',{}).get('excess')}"
              f"/{d['tradability'].get('tradable',{}).get('excess')}")

    print("== /audit ==")
    d = get(c, "/api/alpha-gpt/audit")
    check("audit 可读", d is not None)
    if d:
        check("by_flag 合并后正常", all(";" not in x["flag"] for x in d["by_flag"]))
        check("n_rows > 0", (d["n_rows"] or 0) > 0)
        print(f"    rows={d['n_rows']} codes={d['n_codes']} anomalies={d['n_anomalies']} "
              f"rate={d['anomaly_rate']}")
        print(f"    by_flag={d['by_flag']}")

    print("== /diagnosis ==")
    d = get(c, "/api/alpha-gpt/diagnosis")
    check("diagnosis 可读", d is not None)
    if d:
        check("rows 71", len(d["rows"]) == 71, str(len(d["rows"])))
        check("spearman 有值", d["spearman_valid_test_ic"] is not None)
        check("neutralize 有数据", bool(d["neutralize"].get("gpt_summary")))
        print(f"    spearman IC={d['spearman_valid_test_ic']} reward={d['spearman_valid_reward_test_excess']}")
        print(f"    neutralize gpt={d['neutralize']['gpt_summary']}")

    print("== /portfolio ==")
    d = get(c, "/api/alpha-gpt/portfolio")
    check("portfolio 可读", d is not None)
    if d:
        check("rows 15", len(d["rows"]) == 15, str(len(d["rows"])))
        print(f"    n_factors={d['n_factors']} best_2024={d['best_2024'].get('name')} window={d['best_2024'].get('window')}")

    print("== 404 / 边界 ==")
    r = c.get("/api/alpha-gpt/elites?seed=不存在的种子")
    check("未知 seed 返回 404", r.status_code == 404, str(r.status_code))
    r = c.get("/api/alpha-gpt/elite?id=99999")
    check("越界 id 返回 404", r.status_code == 404, str(r.status_code))
    r = c.get("/api/alpha-gpt/elites?limit=9999")
    check("limit 被夹紧", r.get_json()["data"]["limit"] <= 400)
    r = c.get("/api/alpha-gpt/train-log?points=5")
    check("points 下限夹紧", r.get_json()["data"]["downsampled"] >= 20)

    print()
    if FAIL:
        print(f"❌ {len(FAIL)} 项失败")
        for f in FAIL:
            print("   -", f[0], f[1] if len(f) > 1 else "")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
