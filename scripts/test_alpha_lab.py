# -*- coding: utf-8 -*-
"""Alpha Lab 端到端自测：预注册 → 冻结 → 真实运行 → 审计 → API → agent 工具。

用法（cwd = stock-classroom）：
    python scripts/test_alpha_lab.py              # 完整跑一次小实验（约 1~3 分钟）
    python scripts/test_alpha_lab.py --smoke      # 只测 spec/API/tools，不跑训练

判据：审计必须产出 A1~A9 九项检查，且 verdict ∈ {pass, weak, fail}；
      manifest 一致性校验必须生效（故意改 spec 后应拒绝运行）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))

FAIL = []


def check(name: str, cond: bool, detail: str = ""):
    if not cond:
        FAIL.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")
    else:
        print(f"  [PASS] {name}")


def tiny_spec() -> dict:
    return {
        "title": "自测：GA vs 同预算随机（小预算）",
        "hypothesis": (
            "在小股票池/小预算（pop16×gens4）下，GA 的样本外超额不应显著高于同预算随机搜索；"
            "若 GA−随机 的配对差均值 ≤0，则说明预算太小时搜索智能没有贡献，"
            "后续实验不应把'加大预算'当作默认改进方向。"
        ),
        "universe": {"codes": 80, "min_amount": 5e7, "exclude_st": True,
                     "include_bj": False, "as_of": "2021-01-01"},
        "window": {"start": "2021-01-01", "end": "2024-06-30",
                   "train_ratio": 0.8, "embargo_days": 10},
        "search": {"pop": 16, "gens": 4, "max_nodes": 8, "top": 4},
        "evaluation": {"topk": 20, "hold": 5, "cost_one_way_bp": 5.0,
                       "sensitivity_bp": [2.0, 5.0, 8.0]},
        "seeds": [7, 2026, 3407],
        "decision": {"require_beats_random": True, "min_positive_seed_ratio": 0.66,
                     "min_oos_days": 100, "canary_ic_drop_ratio": 0.5,
                     "max_evaluations_per_day": 12.0},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args()

    from backend.alpha_lab import registry as REG
    from backend.alpha_lab import service as SVC
    from backend.alpha_lab import spec as SPEC
    from backend.alpha_lab import tools as TOOLS

    print("== 1) spec 校验 ==")
    spec = tiny_spec()
    norm = SPEC.validate_spec(spec)
    check("规格通过校验", bool(norm.get("spec_sha256") is None))  # validate 不返回 hash
    h1 = SPEC.spec_sha256(norm)
    norm2 = SPEC.validate_spec(json.loads(json.dumps(spec)))
    check("同规格 hash 稳定", h1 == SPEC.spec_sha256(norm2))

    bad = json.loads(json.dumps(spec))
    bad["window"]["end"] = "2026-06-30"       # 越过预留盲测
    try:
        SPEC.validate_spec(bad)
        check("越过盲测被拒绝", False, "居然通过了")
    except SPEC.SpecError as e:
        check("越过盲测被拒绝", e.code == "touches_holdout", e.code)

    bad2 = json.loads(json.dumps(spec))
    bad2["seeds"] = [7]
    bad2["exploratory"] = False
    try:
        SPEC.validate_spec(bad2)
        check("少于 3 种子被拒绝", False)
    except SPEC.SpecError as e:
        check("少于 3 种子被拒绝", e.code == "not_enough_seeds", e.code)

    print("== 2) 元信息 / 工具 ==")
    m = SVC.meta()
    check("引擎特征 39 个", m["engine"]["n_features"] == 39, str(m["engine"]["n_features"]))
    check("审计检查 10 项", len(m["audit_checks"]) == 10, str(len(m["audit_checks"])))
    r = TOOLS.call("alpha_lab_meta", {})
    check("工具 alpha_lab_meta 可用", "engine" in r, str(r)[:120])
    r = TOOLS.call("alpha_lab_list_studies", {"limit": 3})
    check("工具 alpha_lab_list_studies 可用", "items" in r)

    if a.smoke:
        print("\n== smoke 模式：跳过训练 ==")
        return 0 if not FAIL else 1

    print("== 3) 创建 + 冻结 ==")
    t0 = time.time()
    st = SVC.create_study(spec, created_by="test")
    check("创建课题", st["state"] == "proposed", st["state"])
    st = SVC.freeze_study(st["id"])
    man = st.get("manifest") or {}
    check("冻结后状态 frozen", st["state"] == "frozen", st["state"])
    check("manifest 有 spec_sha256", bool(man.get("spec_sha256")))
    check("manifest 有窗口哈希", bool(((man.get("data") or {}).get("window") or {}).get("close_sha")))
    check("manifest 有股票池哈希", bool((man.get("protocol") or {}).get("universe_sha256")))
    print(f"    冻结耗时 {time.time() - t0:.1f}s · 股票池 {man['protocol']['universe_n']} 只")

    print("== 4) 运行（真实训练 + 随机对照）==")
    t0 = time.time()
    last = {"pct": -1}

    def on_prog(p):
        if p.get("pct", 0) - last["pct"] >= 20:
            last["pct"] = p.get("pct", 0)
            print(f"    [{p.get('pct')}%] {p.get('msg', '')[:90]}")

    out = SVC.run_sync(st["id"], progress=on_prog)
    res, audit = out["result"], out["audit"]
    print(f"    运行耗时 {time.time() - t0:.1f}s")

    aggr = res.get("aggregate") or {}
    print("    —— 结果摘要 ——")
    print(f"    GA−随机 配对差均值 {aggr.get('ga_minus_random_mean')}")
    print(f"    种子胜率 {aggr.get('ga_wins')}/{aggr.get('n_seeds')} · 样本外 {aggr.get('oos_days')} 天")
    print(f"    逐种子差 {aggr.get('ga_minus_random_by_seed')}")
    print(f"    canary {res.get('canary')}")

    check("有 per_seed 结果", len(res.get("per_seed") or []) == 3, str(len(res.get("per_seed") or [])))
    check("GA 与随机预算对称" ,
          all(abs(e["random"]["n_eval"] / max(1, e["ga"]["n_eval"]) - 1) < 0.05
              for e in res["per_seed"]))
    check("成本敏感性 3 档", len((res.get("cost_sensitivity") or {}).get("rows") or []) == 3)
    check("审计有 10 项检查", len(audit.get("checks") or []) == 10, str(len(audit.get("checks") or [])))
    cz = res.get("causality") or {}
    check("确定性因果检查有结果", bool(cz.get("deterministic")), str(cz)[:120])
    check("特征层因果通过", bool(cz.get("ok")),
          str([p for p in cz.get("points") or [] if not p.get("features_ok")])[:200])
    check("审计判定合法", audit.get("verdict") in ("pass", "weak", "fail"), str(audit.get("verdict")))
    print(f"    审计：{audit.get('verdict_label')} — {audit.get('reason')[:140]}")
    for c in audit.get("checks") or []:
        print(f"      {c['id']} [{c['level']:4s}] {c['name']}: {c['detail'][:110]}")

    print("== 5) 数据落库 & 读取 ==")
    detail = SVC.get_study(st["id"])
    check("study 状态 audited", detail["state"] == "audited", detail["state"])
    check("有审计记录", len(detail.get("audits") or []) >= 1)
    check("有研究日志", len(detail.get("notes") or []) >= 2, str(len(detail.get("notes") or [])))

    print("== 6) manifest 防漂移（改 spec 后应拒绝运行）==")
    st2 = SVC.create_study(spec, created_by="test")
    SVC.freeze_study(st2["id"])
    REG_frozen = (SVC.get_study(st2["id"]) or {}).get("manifest") or {}
    # 直接篡改 DB 里的 spec（模拟"冻结后偷偷改参数"）
    import sqlite3
    con = sqlite3.connect(REG.DB_PATH)
    try:
        mutated = json.loads(json.dumps(spec))
        mutated["search"]["pop"] = 20
        con.execute("UPDATE study SET spec_json=? WHERE id=?",
                    (json.dumps(mutated, ensure_ascii=False), st2["id"]))
        con.commit()
    finally:
        con.close()
    try:
        SVC.run_sync(st2["id"])
        check("篡改规格被拒绝", False, "居然跑起来了")
    except Exception as e:
        check("篡改规格被拒绝", getattr(e, "code", "") == "manifest_mismatch",
              f"{getattr(e, 'code', '')}: {str(e)[:120]}")

    print("== 7) 外部引擎（Factor-GPT 档案复读）==")
    from backend.alpha_lab import engines as ENG
    st_eng = ENG.engine_status("factor_gpt")
    check("外部引擎能力探测", st_eng["id"] == "factor_gpt" and "missing" in st_eng,
          f"available={st_eng['available']} can_archive={st_eng.get('can_archive')}")
    if st_eng.get("can_archive") and st_eng.get("archives"):
        arc = st_eng["archives"][-1]["path"]
        ext_spec = SPEC.default_spec()
        ext_spec.update({
            "title": "外部引擎自测：Factor-GPT 完整方法 vs 同预算随机",
            "hypothesis": ("在 stock-ml restart 档案的验证段上，完整方法的验证段质量 AUC 应高于"
                           "同预算随机搜索（raw proposals 相同）；若三个种子至少两个为正且均值>0，"
                           "才认为有增量，否则说明该口径下完整方法无增量。"),
            "engine": "factor_gpt",
            "external": {"mode": "archive", "archive": arc},
            "evaluation": {"topk": 20, "hold": 20, "cost_one_way_bp": 5.0,
                           "sensitivity_bp": [2.0, 5.0, 8.0]},
            "window": {"start": "2018-01-02", "end": "2023-12-31",
                       "train_ratio": 0.8, "embargo_days": 25},
        })
        est = SVC.create_study(ext_spec, created_by="test")
        check("创建外部引擎课题", est["state"] == "proposed", f"#{est['id']}")
        est = SVC.freeze_study(est["id"])
        check("冻结外部引擎课题（档案指纹）", bool(est.get("manifest")))
        ext_out = SVC.run_sync(est["id"])
        ea = ext_out["audit"]
        checks_map = {c["id"]: c for c in ea["checks"]}
        check("外部引擎审计产出 A1~A10", len(ea["checks"]) == 10)
        check("外部引擎 A1 预算对称", checks_map["A1"]["level"] == "pass")
        check("外部引擎 A3 只能 warn", checks_map["A3"]["level"] == "warn")
        check("外部引擎 A6 只能 warn", checks_map["A6"]["level"] == "warn")
        check("外部引擎 A5 用其自带数据审计", "外部引擎自带数据审计" in checks_map["A5"]["detail"])
        check("外部引擎判定不高于 weak",
              ea["verdict"] in ("weak", "fail"), str(ea["verdict"]))
        check("外部引擎结果口径是质量 AUC",
              "质量 AUC" in str(ext_out["result"]["aggregate"].get("primary_metric")))
    else:
        print("  [SKIP] 没有可用的 stock-ml 档案")

    print("== 7b) 外部引擎 train 路径（CPU smoke，仅验证管线）==")
    smoke_spec = SPEC.default_spec()
    smoke_spec.update({
        "title": "外部引擎训练管线 smoke 验证",
        "hypothesis": ("只验证 Factor-GPT 训练管线能否被本软件安全调用：若两个 arm 的 raw_proposals"
                       "相等且产出 training_summary.json，则接入层可用；质量不做解读。"),
        "engine": "factor_gpt",
        "external": {"mode": "train", "archive": "", "iters": 2, "batch": 16,
                     "horizon": 5, "device": "cpu", "timeout_sec": 900},
        "evaluation": {"topk": 20, "hold": 5, "cost_one_way_bp": 5.0,
                       "sensitivity_bp": [2.0, 5.0, 8.0]},
        "window": {"start": "2018-01-02", "end": "2023-12-31",
                   "train_ratio": 0.8, "embargo_days": 25},
        "seeds": [7],
        "exploratory": True,
    })
    sst = SVC.create_study(smoke_spec, created_by="test")
    sst = SVC.freeze_study(sst["id"])
    sout = SVC.run_sync(sst["id"])
    sres, sa = sout["result"], sout["audit"]
    check("train 路径跑通（子进程）",
          sres["context"].get("external_mode") == "train_smoke",
          str(sres["context"].get("external_mode")))
    check("smoke 预算对称", sres["aggregate"]["n_eval_ga_total"] == sres["aggregate"]["n_eval_random_total"]
          and sres["aggregate"]["n_eval_ga_total"] > 0,
          f"{sres['aggregate']['n_eval_ga_total']}/{sres['aggregate']['n_eval_random_total']}")
    check("smoke 审计不产生证据结论", sa["verdict"] == "weak",
          f"{sa['verdict']}: {sa['reason'][:60]}")
    _form = str(sres["per_seed"][0]["ga"]["best"].get("formula") or "")
    check("smoke 从 elites 取到代表公式", bool(_form), _form[:60])

    print("== 8) 预注册数值门槛（min_mean_diff）==")
    bad = SPEC.default_spec()
    bad["decision"]["min_mean_diff"] = 2.0
    try:
        SPEC.validate_spec(bad)
        check("2.0 被拒绝（单位错误）", False, "居然通过")
    except SPEC.SpecError as e:
        check("2.0 被拒绝（单位错误）", e.code == "bad_decision", str(e)[:80])
    from backend.alpha_lab import director as DIR
    fixed = DIR._sanitize_agent_spec(bad)
    check("sanitize 把 2.0 修正为 0.02", abs(fixed["decision"]["min_mean_diff"] - 0.02) < 1e-9,
          str(fixed["decision"]["min_mean_diff"]))
    check("修正留痕", "修正" in fixed.get("notes", ""))

    print("== 9) 定时研究 / 周报 ==")
    from backend.alpha_lab import schedule as SCH
    cfg = SCH.get_config()
    check("调度配置可读", "at" in cfg and "next_run" in cfg, str(cfg["next_run"]))
    # 测试会改真实配置 → 先备份，测完还原（否则会把用户的定时任务关掉）
    _orig = {k: cfg.get(k) for k in ("enabled", "at", "cycles", "goal",
                                     "weekly_enabled", "weekly_weekday", "weekly_at")}
    saved = SCH.save_config({"enabled": False, "at": "02:30", "cycles": 1})
    check("调度配置可写", saved["at"] == "02:30" and saved["enabled"] is False)
    SCH.save_config(_orig)
    check("调度配置已还原", SCH.get_config()["enabled"] == _orig["enabled"],
          f"enabled={_orig['enabled']}")
    wpath = SCH.write_weekly_report()
    check("周报生成", bool(wpath) and wpath.endswith(".md"), os.path.basename(wpath))
    reps = SCH.list_reports()
    check("报告列表", any(r["kind"] == "weekly" for r in reps), f"{len(reps)} 份")
    check("报告可读", (SCH.read_report(reps[0]["name"]) or {}).get("name") == reps[0]["name"])
    check("报告拒绝路径穿越", SCH.read_report("../../etc/passwd") is None)

    print("== 10) HTTP 接口 ==")
    from backend.api.server import create_app
    app = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()

    def api(path, method="GET", body=None):
        r = c.post(path, json=body) if method == "POST" else c.get(path)
        j = r.get_json()
        return r.status_code, j

    code, j = api("/api/alpha-lab/meta")
    check("GET /meta", code == 200 and j.get("code") == 0)
    code, j = api("/api/alpha-lab/studies?limit=5")
    check("GET /studies", code == 200 and len(j["data"]["items"]) >= 1)
    code, j = api(f"/api/alpha-lab/studies/{st['id']}")
    check("GET /studies/<id>", code == 200 and j["data"]["id"] == st["id"])
    code, j = api("/api/alpha-lab/studies", "POST", {"spec": spec, "created_by": "test"})
    check("POST /studies", code == 200 and j["data"]["state"] == "proposed")
    code, j = api("/api/alpha-lab/health")
    check("GET /health", code == 200 and j["data"]["ok"] is True)
    code, j = api("/api/alpha-lab/meta")
    check("GET /meta 含引擎能力", any(e["id"] == "factor_gpt" for e in j["data"]["engines"]))
    code, j = api("/api/alpha-lab/schedule")
    check("GET /schedule", code == 200 and "next_run" in j["data"])
    code, j = api("/api/alpha-lab/reports")
    check("GET /reports", code == 200 and isinstance(j["data"]["items"], list))
    code, j = api("/api/alpha-lab/reports/..%2F..%2Fetc%2Fpasswd")
    check("GET /reports 拒绝穿越", code == 404)

    print()
    if FAIL:
        print(f"❌ {len(FAIL)} 项失败")
        for f in FAIL:
            print("   -", f[0], f[1])
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
