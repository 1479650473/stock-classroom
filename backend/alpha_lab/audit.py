# -*- coding: utf-8 -*-
"""Alpha Lab · 审计门 —— 把"跑完了"变成"能不能引用"。

审计不是打分，而是**逐条硬性检查**，每条都写清"查了什么、结果是什么、为什么这样判"。
判定分三档：pass（通过口径审计，可进下一轮）/ weak（有瑕疵，只能当探索）/ fail（不可引用）。

刻意设计的几个点：
  · **A1 预算对称**：GA 和随机必须花一样多的"唯一求值"钱，否则比较无效；
  · **A2 切分完整性**：embargo_days ≥ hold，否则训练段尾部的标签会伸进样本外（前视）；
  · **A5 数据完整性**：直接扫股票池里的"指数串行"（000001/399006…），这是本项目真实踩过的坑；
  · **A6 因果 canary**：把标签前移一天，因果因子的 IC 应该塌掉；塌不掉说明指标/实现有问题；
  · **A8 证据强度**：GA vs 随机 的配对差 + 种子胜率，按预注册门槛判定，不许事后改门槛。
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any, Dict, List, Optional

import numpy as np

from ..api.paths import KLINE_DB

# 已知会被"裸码存成股票"的指数（2026-11-01 实测确认）
INDEX_PAIRS = [
    ("000001", "sh000001", "上证指数"),
    ("399001", "sz399001", "深证成指"),
    ("399006", "sz399006", "创业板指"),
    ("000300", "sh000300", "沪深300"),
    ("000016", "sh000016", "上证50"),
    ("000688", "sh000688", "科创50"),
]


def _ck(cid: str, name: str, level: str, detail: str,
        evidence: Optional[Dict] = None, weight: str = "required") -> Dict[str, Any]:
    """weight: required（失败即 fail）/ advisory（失败只降级为 weak）"""
    return {"id": cid, "name": name, "level": level, "detail": detail,
            "evidence": evidence or {}, "weight": weight}


# ─────────────────────────── 数据完整性 ───────────────────────────

def scan_data_integrity(codes: List[str], start: str, end: str) -> Dict[str, Any]:
    """扫股票池里的两类问题：指数串行、价格跳变。返回统计。"""
    s, e = start.replace("-", ""), end.replace("-", "")
    out = {"n_codes": len(codes), "index_collisions": [], "jump_suspects": [],
           "scanned": True, "error": None}
    try:
        con = sqlite3.connect(KLINE_DB)
        try:
            ph = ",".join("?" for _ in codes)
            # ① 指数串行：同一段日期上与带前缀指数序列高度一致，说明裸码里混了指数
            for bare, prefixed, cn in INDEX_PAIRS:
                if bare not in codes:
                    continue
                rows = con.execute(
                    f"SELECT a.date, a.close, b.close FROM kline_daily a "
                    f"JOIN kline_daily b ON a.date=b.date "
                    f"WHERE a.code=? AND b.code=? AND a.date>=? AND a.date<=?",
                    (bare, prefixed, s, e)).fetchall()
                if len(rows) < 20:
                    continue
                same = 0
                for _, ca, cb in rows:
                    try:
                        ca, cb = float(ca), float(cb)
                    except (TypeError, ValueError):
                        continue
                    if cb and abs(ca / cb - 1.0) < 0.001:
                        same += 1
                ratio = same / len(rows)
                if ratio > 0.8:
                    out["index_collisions"].append({
                        "code": bare, "prefixed": prefixed, "name": cn,
                        "match_ratio": round(ratio, 3), "n_days": len(rows)})

            # ② 价格跳变：窗口内 max/min 比例异常（单代码 8 倍以上）
            for code in codes:
                r = con.execute(
                    "SELECT MIN(close), MAX(close), COUNT(*) FROM kline_daily "
                    "WHERE code=? AND date>=? AND date<=? AND close>0",
                    (code, s, e)).fetchone()
                if not r or not r[2] or r[2] < 30:
                    continue
                lo, hi, n = float(r[0] or 0), float(r[1] or 0), int(r[2])
                if lo > 0 and hi / lo > 8.0:
                    out["jump_suspects"].append(
                        {"code": code, "ratio": round(hi / lo, 1), "n_days": n})
        finally:
            con.close()
    except Exception as e:  # 数据层异常不应让审计崩
        out["scanned"] = False
        out["error"] = f"{type(e).__name__}: {e}"
    return out


# ─────────────────────────── 主审计 ───────────────────────────

def audit_result(spec: Dict[str, Any], result: Dict[str, Any],
                 universe_codes: Optional[List[str]] = None) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    dec = spec.get("decision") or {}
    ev = spec.get("evaluation") or {}
    win = spec.get("window") or {}
    aggr = result.get("aggregate") or {}
    ctx = result.get("context") or {}
    per_seed = result.get("per_seed") or []
    is_external = ctx.get("engine") == "factor_gpt"
    is_smoke = is_external and ctx.get("external_mode") == "train_smoke"

    # ── A1 预算对称 ──
    pairs = [(int(e["ga"]["n_eval"]), int(e["random"]["n_eval"])) for e in per_seed
             if "random" in e]
    if not pairs:
        checks.append(_ck("A1", "预算对称", "fail", "没有随机对照结果，无法证明 GA 不是靠更多预算"))
    else:
        ratios = [r / max(1, g) for g, r in pairs]
        worst = max(abs(x - 1.0) for x in ratios)
        level = "pass" if worst <= 0.05 else "fail"
        checks.append(_ck(
            "A1", "预算对称",
            level,
            f"逐种子的 随机唯一求值 / GA唯一求值 = "
            f"{', '.join(f'{x:.3f}' for x in ratios)}（要求偏差 ≤5%）",
            {"pairs": [{"ga": g, "random": r} for g, r in pairs], "worst_dev": round(worst, 4)}))

    # ── A2 切分完整性 ──
    hold = int(ctx.get("hold") or ev.get("hold") or 1)
    embargo = int(ctx.get("embargo_days") if ctx.get("embargo_days") is not None
                  else win.get("embargo_days") or 0)
    oos_days = int(ctx.get("oos_days") or 0)
    min_oos = int(dec.get("min_oos_days") or 60)
    ok_embargo = embargo >= hold
    ok_oos = oos_days >= min_oos
    if is_smoke:
        checks.append(_ck(
            "A2", "切分与隔离", "warn",
            "smoke（train_smoke）：小样本只验证管线，未做样本外评估；不参与证据判定",
            {"smoke": True, "embargo": embargo, "hold": hold}))
    else:
        checks.append(_ck(
            "A2", "切分与隔离",
            "pass" if (ok_embargo and ok_oos) else "fail",
            f"embargo {embargo} 天 vs 标签期 {hold} 天（要求 embargo ≥ hold）"
            f"{' ✓' if ok_embargo else ' ✗ 训练段标签会伸进样本外'}；"
            f"样本外 {oos_days} 天 vs 门槛 {min_oos} 天{' ✓' if ok_oos else ' ✗'}",
            {"embargo": embargo, "hold": hold, "oos_days": oos_days, "min_oos_days": min_oos}))

    # ── A3 成本敏感性 ──
    rows = ((result.get("cost_sensitivity") or {}).get("rows")) or []
    bps = [float(r.get("bp")) for r in rows if r.get("bp") is not None]
    spec_bps = [float(x) for x in (ev.get("sensitivity_bp") or [])]
    has_all = set(spec_bps).issubset(set(bps))
    if is_external:
        checks.append(_ck(
            "A3", "成本敏感性", "warn",
            "外部引擎把成本内置于奖励函数（stock-ml 口径 0.3% 单边），不提供 2/4/6/8bp 扫描；"
            "本项无法独立验证 → 外部引擎判定上限 weak",
            {"external": True, "note": (result.get("cost_sensitivity") or {}).get("note")}))
    elif not rows:
        checks.append(_ck("A3", "成本敏感性", "fail", "缺少成本敏感性结果"))
    else:
        exs = [float(r.get("ex_ann") or 0.0) for r in rows]
        monotone = all(exs[i] >= exs[i + 1] - 1e-9 for i in range(len(exs) - 1))
        level = "pass" if (has_all and monotone) else "warn"
        detail = (f"{len(rows)} 档成本："
                  + " · ".join(f"{r['bp']:.0f}bp→{float(r.get('ex_ann') or 0) * 100:+.2f}%"
                               for r in rows))
        if not has_all:
            detail += f"（缺档：{sorted(set(spec_bps) - set(bps))}）"
        if not monotone:
            detail += "；⚠ 成本升高但超额未单调下降，检查成本口径"
        checks.append(_ck("A3", "成本敏感性", level, detail,
                          {"rows": rows, "spec_bps": spec_bps, "monotone": monotone}))

    # ── A4 多种子 ──
    n_seeds = len(per_seed)
    min_seeds = 3
    if is_smoke:
        checks.append(_ck(
            "A4", "多种子覆盖", "warn",
            f"smoke 只跑 {n_seeds} 个种子验证管线；正式研究需 ≥{min_seeds} 个",
            {"n_seeds": n_seeds, "smoke": True}))
    else:
        checks.append(_ck(
            "A4", "多种子覆盖",
            "pass" if n_seeds >= min_seeds else "fail",
            f"{n_seeds} 个种子（判定门槛 ≥{min_seeds}）；结论不能只报最好的一个种子",
            {"n_seeds": n_seeds}))

    # ── A5 数据完整性 ──
    ext_da = result.get("external_data_audit") or {}
    if is_external and ext_da:
        labels = ext_da.get("labels") or {}
        pol = int(labels.get("excluded_legacy_index_pollution_rows") or 0)
        ok_sha = bool(labels.get("source_sha256_code_date_open"))
        level = "pass" if (ok_sha and pol == 0) else "warn"
        checks.append(_ck(
            "A5", "数据完整性", level,
            f"外部引擎自带数据审计：标签源 sha={str(labels.get('source_sha256_code_date_open'))[:12]}…，"
            f"排除指数污染行 {pol}，会话 {ext_da.get('n_sessions')} 天 / 股票 {ext_da.get('n_stocks')} 只；"
            f"特征边界：{str(ext_da.get('feature_boundary'))[:80]}",
            {"external_data_audit": {k: ext_da.get(k) for k in
                                     ("n_sessions", "n_stocks", "n_common_training_stocks")}}))
        di = {"scanned": False, "index_collisions": [], "jump_suspects": []}
    else:
        di = scan_data_integrity(universe_codes or [], str(win.get("start")), str(win.get("end")))
    n_col = len(di.get("index_collisions") or [])
    n_jump = len(di.get("jump_suspects") or [])
    if is_external and ext_da:
        pass
    elif not di.get("scanned"):
        checks.append(_ck("A5", "数据完整性", "warn",
                          f"数据扫描失败（{di.get('error')}），无法确认股票池干净",
                          di, weight="advisory"))
    elif n_col:
        checks.append(_ck("A5", "数据完整性", "fail",
                          f"股票池里发现 {n_col} 个指数串行（如 "
                          + ", ".join(f"{c['code']}≈{c['name']}" for c in di["index_collisions"][:3])
                          + "），必须先修数据",
                          di))
    else:
        level = "pass" if n_jump == 0 else "warn"
        detail = "未发现指数串行 ✓"
        if n_jump:
            detail += f"；{n_jump} 只股票窗口内价格极差 >8×，建议人工核对"
        checks.append(_ck("A5", "数据完整性", level, detail, di, weight="advisory"))

    # ── A6 因果（确定性截断测试）──
    cz = result.get("causality") or {}
    can = result.get("canary") or {}
    if is_external:
        checks.append(_ck(
            "A6", "因果检查", "warn",
            "黑盒外部引擎（stock-ml factor_gpt）无法做确定性截断验证；"
            "只能依赖其自带 data_audit 与协议文档 → 外部引擎判定上限 weak",
            {"external": True}))
    elif not cz:
        checks.append(_ck("A6", "因果检查", "fail", "缺少确定性因果检查结果"))
    else:
        ok = bool(cz.get("ok"))
        bad = [p for p in cz.get("points") or [] if not (p.get("features_ok") and p.get("signal_ok"))]
        detail = (f"截断面板重建特征 ×{cz.get('n_points')} 个时点，"
                  f"探针特征 {len(cz.get('probe_features') or [])} 个 + 信号列逐元素比对："
                  + ("全部一致 ✓（特征层/信号层不含未来数据）" if ok
                     else f"发现 {len(bad)} 处不一致 ✗：" +
                          ", ".join(f"{p['date']}({','.join(p.get('bad_features') or []) or 'signal'})"
                                    for p in bad[:3])))
        if cz.get("note"):
            detail += f"。{cz['note']}"
        checks.append(_ck("A6", "因果检查", "pass" if ok else "fail", detail, cz))

    # ── A7 多重检验压力（advisory）──
    n_eval = int(aggr.get("n_eval_ga_total") or 0) + int(aggr.get("n_eval_random_total") or 0)
    per_day = n_eval / max(1, int(aggr.get("oos_days") or 1))
    cap = float(dec.get("max_evaluations_per_day") or 12.0)
    checks.append(_ck(
        "A7", "多重检验压力",
        "pass" if per_day <= cap else "warn",
        f"总求值 {n_eval} 次 / 样本外 {aggr.get('oos_days')} 天 = {per_day:.1f} 次/天"
        f"（建议 ≤{cap:.0f}）；求值越多，样本外'看起来显著'越容易是运气",
        {"n_eval": n_eval, "per_day": round(per_day, 2), "cap": cap},
        weight="advisory"))

    # ── A8 证据强度 ──
    mean_diff = aggr.get("ga_minus_random_mean")
    wins = int(aggr.get("ga_wins") or 0)
    ratio = wins / max(1, n_seeds)
    min_ratio = float(dec.get("min_positive_seed_ratio") or 0.66)
    min_mean = float(dec.get("min_mean_diff") or 0.0)
    require_beat = bool(dec.get("require_beats_random", True))
    if is_smoke:
        checks.append(_ck(
            "A8", "证据强度", "warn",
            "smoke 训练管线验证：两个 arm 预算已对齐，但未做评估 → 不产生证据强度结论",
            {"smoke": True, "ga_n_eval": aggr.get("n_eval_ga_total"),
             "random_n_eval": aggr.get("n_eval_random_total")}))
    elif mean_diff is None:
        checks.append(_ck("A8", "证据强度", "fail", "缺少 GA vs 随机 的配对结果"))
    else:
        if (not require_beat):
            level = "warn" if mean_diff > 0 else "pass"
            detail = f"预注册不要求跑赢随机；配对差均值 {mean_diff * 100:+.2f}pp"
        elif mean_diff <= min_mean:
            # 预注册数值门槛优先：没达到就是负结果，胜率再好看也不能翻案
            level = "fail"
            unit = "分" if is_external else "pp"
            mul = 1 if is_external else 100
            detail = (f"配对差均值 {mean_diff * mul:+.2f}{unit} ≤ 预注册门槛 {min_mean * mul:+.2f}{unit}："
                      f"未达到增量判据，按规则结论为负")
        elif ratio >= min_ratio:
            level = "pass"
            unit = "分" if is_external else "pp"
            mul = 1 if is_external else 100
            thr = (f"，门槛 ≥{min_mean * mul:+.2f}{unit}" if min_mean != 0 else "")
            detail = (f"配对差均值 {mean_diff * mul:+.3f}{unit}，种子胜率 {wins}/{n_seeds}"
                      f"（≥{min_ratio * 100:.0f}%）{thr} ✓")
        else:
            level = "warn"
            detail = (f"配对差均值 {mean_diff * (1 if is_external else 100):+.2f}"
                      f"{'分' if is_external else 'pp'} 高于门槛，但胜率 {wins}/{n_seeds} "
                      f"未达 {min_ratio * 100:.0f}% → 结论不稳")
        checks.append(_ck("A8", "证据强度", level, detail,
                          {"mean_diff": mean_diff, "wins": wins, "n_seeds": n_seeds,
                           "min_ratio": min_ratio}))

    # ── 盲测未动用 ──
    holdout = spec.get("reserved_holdout") or {}
    used = bool(ctx.get("end")) and str(ctx.get("end")) >= str(holdout.get("start") or "9999")
    checks.append(_ck(
        "A9", "预留盲测未动用",
        "fail" if used else "pass",
        f"预留盲测 {holdout.get('start')}~{holdout.get('end')}；本次窗口止于 "
        f"{ctx.get('end')} → {'已侵入盲测！' if used else '未触碰 ✓'}",
        {"holdout": holdout, "window_end": ctx.get("end")}))

    # ── 绝对收益（决定"能不能当候选"，与 A8 的机制证据是两件事）──
    abs_ex = None
    try:
        vals = []
        for e in per_seed:
            v = (e.get("ga", {}).get("combo", {}).get("oos", {}) or {}).get("ex_ann")
            if v is None:
                v = (e.get("ga", {}).get("best", {}).get("oos", {}) or {}).get("ex_ann")
            if isinstance(v, (int, float)):
                vals.append(float(v))
        abs_ex = round(float(np.mean(vals)), 4) if vals else None
    except Exception:
        abs_ex = None
    if is_external:
        checks.append(_ck("A10", "绝对超额（非审计项，仅提示）", "info",
                          "外部引擎评估的是验证段排序质量（非组合收益），没有绝对收益口径",
                          {"external": True}, weight="advisory"))
    else:
        checks.append(_ck(
        "A10", "绝对超额（非审计项，仅提示）",
        "pass" if (abs_ex is None or abs_ex > 0) else "warn",
        (f"GA 组合样本外绝对超额均值 {abs_ex * 100:+.2f}%" if abs_ex is not None
         else "无绝对超额数据")
        + ("" if (abs_ex is None or abs_ex > 0) else "：连基准都没跑赢，只能作为机制证据"),
        {"abs_excess_mean": abs_ex}, weight="advisory"))

    # ── 汇总判定 ──
    fails = [c for c in checks if c["level"] == "fail" and c["weight"] == "required"]
    req_warns = [c for c in checks if c["level"] == "warn" and c["weight"] == "required"]
    adv_warns = [c for c in checks if c["level"] == "warn" and c["weight"] == "advisory"]
    exploratory = bool(spec.get("exploratory"))
    if fails:
        verdict = "fail"
        reason = "审计未通过：" + "；".join(f"{c['id']} {c['name']}" for c in fails)
    elif exploratory:
        verdict = "weak"
        reason = "探索性研究（exploratory=true）：即使数据好看也不能作为结论引用"
    elif req_warns:
        verdict = "weak"
        reason = "有硬性告警：" + "；".join(f"{c['id']} {c['name']}" for c in req_warns)
    elif abs_ex is not None and abs_ex <= 0:
        verdict = "weak"
        reason = (f"机制上 GA 跑赢随机，但样本外绝对超额为 {abs_ex * 100:+.2f}%"
                  "（连等权基准都没跑赢）→ 只能作为机制证据，不能进入候选池")
    else:
        verdict = "pass"
        reason = ("通过口径审计：预算对称、切分隔离、因果检查、多种子、证据强度均满足预注册门槛。"
                  "注意：这只代表【可进入下一轮】，不代表有可交易 alpha。")
    if is_smoke and verdict == "pass":
        verdict = "weak"
        reason = "smoke 连通性验证：管线可用，但没有证据强度结论（不进入候选池）"
    if is_external and verdict == "pass":
        verdict = "weak"
        reason = ("外部引擎（factor_gpt）结果：机制与证据强度满足，但 A3 成本敏感性 / A6 因果检查"
                  "无法独立验证 → 判定上限 weak，不能进入候选池")
    if adv_warns:
        reason += "（另有提示项：" + "；".join(f"{c['id']} {c['name']}" for c in adv_warns) + "）"

    return {
        "checks": checks,
        "verdict": verdict,
        "reason": reason,
        "verdict_label": {"pass": "通过审计（可进下一轮）",
                          "weak": "证据不足（仅探索）",
                          "fail": "未通过（不可引用）"}[verdict],
        "n_fail": len(fails),
        "n_warn": len(req_warns) + len(adv_warns),
        "audited_at": _now(),
        "disclaimer": "本审计只校验研究口径，不构成任何投资结论。",
    }


def _now() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")
