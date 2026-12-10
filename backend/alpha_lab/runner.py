# -*- coding: utf-8 -*-
"""Alpha Lab · 执行器 —— 把"冻结的课题"跑成"可审计的证据"。

一次运行做四件事（缺一不可）：
  1. **一致性门**：重算 manifest 与冻结清单比对；数据/代码/口径变了就拒绝运行；
  2. **主搜索**：逐种子跑 GA（在训练段选因子，只用训练段）；
  3. **同预算随机对照**：随机搜索用**完全相同的唯一求值次数**，同样只在训练段选；
  4. **外部检验**：样本外（单次）评估 + 成本敏感性 + 因果 canary。

实现上刻意**不**把所有指标混成一个"总分"：交付的是每个种子的 GA/随机明细，
让审计层（audit.py）按预注册的判定规则下结论，而不是执行器自己说"跑赢了"。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import warnings
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from ..api.paths import DATA_DIR
from ..alpha import panel as P
from ..alpha import pipeline as PL
from ..alpha import reward as R
from ..alpha.dsl import decode, interpret, random_tree
from ..alpha.search import Candidate, GASearch, dedupe

warnings.filterwarnings("ignore", category=RuntimeWarning, module=r"backend\.alpha\.(reward|panel)")
from . import manifest as MF
from . import registry as REG

# 硬上限：防止 agent 把预算开到把机器跑死
MAX_TOTAL_EVALS = 12000


class LabError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _emit(progress: Optional[Callable], msg: str, pct: int, **extra) -> None:
    if progress is None:
        return
    try:
        progress({"msg": msg, "pct": max(0, min(100, int(pct))), **extra})
    except Exception:
        pass


# ─────────────────────────── 上下文 ───────────────────────────

def prepare(spec: Dict[str, Any], bump=None) -> Dict[str, Any]:
    """加载股票池/面板/特征/目标，并算好切分。freeze 与 run 共用。"""
    u, w, ev = spec["universe"], spec["window"], spec["evaluation"]
    if bump:
        bump("选池（as-of 成交额排序，防选择偏误）…", 8)
    codes = P.pick_universe(
        limit=int(u["codes"]), min_amount=float(u["min_amount"]),
        exclude_st=bool(u["exclude_st"]), as_of=str(u["as_of"]),
        include_bj=bool(u["include_bj"]), strict_as_of=True,
    )
    if len(codes) < 30:
        raise LabError("empty_universe", f"股票池只有 {len(codes)} 只，样本不足")
    if bump:
        bump(f"加载面板 {len(codes)} 只 × {w['start']}~{w['end']} …", 12)
    pan = P.load_panel(codes, str(w["start"]), str(w["end"]))
    dates = list(pan["dates"])
    T = len(dates)
    if T < 200:
        raise LabError("window_too_short", f"窗口只有 {T} 个交易日")
    fields = pan["fields"]
    if bump:
        bump("构建 39 个特征 + 前瞻目标 + 交易掩码 …", 16)
    feats = P.build_features(fields)
    target = P.build_target(fields)
    masks = P.trade_masks(fields)
    masks["_tradable"] = feats["_TRADABLE"]
    bench = R.bench_series(target, masks)

    split = P.split_index(dates, float(w["train_ratio"]))
    embargo = int(w["embargo_days"])
    train_end = max(120, split - embargo)
    oos_days = T - split
    if oos_days < int(spec["decision"]["min_oos_days"]):
        raise LabError("oos_too_short",
                       f"样本外只有 {oos_days} 天，低于判定门要求的 "
                       f"{spec['decision']['min_oos_days']} 天")

    b_ann = float(np.prod(1 + bench[:split]) ** (R.TRADING_DAYS / max(1, split)) - 1)
    b_oos = float(np.prod(1 + bench[split:]) ** (R.TRADING_DAYS / max(1, oos_days)) - 1)

    return {
        "spec": spec, "codes": codes, "pan": pan, "dates": dates,
        "fields": fields, "feats": feats, "target": target, "masks": masks, "bench": bench,
        "T": T, "split": split, "train_end": train_end, "oos_days": oos_days,
        "train_sl": slice(0, train_end), "oos_sl": slice(split, T),
        "train_days": train_end, "bench_ann_train": b_ann, "bench_ann_oos": b_oos,
        "topk": int(ev["topk"]), "hold": int(ev["hold"]),
        "cost": float(ev["cost_one_way_bp"]) / 1e4,
    }


# ─────────────────────────── 评估工具 ───────────────────────────

def _train_fn(ctx: Dict, cache: Dict, seen: Optional[set] = None):
    base = PL._eval_factory(ctx["feats"], ctx["target"], ctx["masks"], ctx["train_sl"],
                            ctx["topk"], ctx["hold"], ctx["bench"], cache)
    if seen is None:
        return base

    def wrapped(tokens: List[str]) -> Tuple[float, Dict]:
        seen.add(tuple(tokens))
        return base(tokens)

    return wrapped


def _oos_fn(ctx: Dict, cache: Dict):
    return PL._eval_factory(ctx["feats"], ctx["target"], ctx["masks"], ctx["oos_sl"],
                            ctx["topk"], ctx["hold"], ctx["bench"], cache)


def _sig(ctx: Dict, tokens: List[str]) -> Optional[np.ndarray]:
    return interpret(tokens, ctx["feats"])


def _portfolio(ctx: Dict, cands: List[Candidate], k: int = 3) -> Tuple[Optional[np.ndarray], List[Dict]]:
    """从候选里选互相关 <0.85 的前 k 个，等权合成一个组合信号。"""
    if not cands:
        return None, []
    pool = cands[: max(12, k * 4)]

    def corr(ta: List[str], tb: List[str]) -> float:
        # 注意：search.dedupe 传给 corr_fn 的是 token 列表（不是 Candidate）
        sa, sb = _sig(ctx, ta), _sig(ctx, tb)
        if sa is None or sb is None:
            return 1.0
        return abs(R.signal_correlation(sa, sb))

    kept = dedupe(pool, corr, top=k, max_corr=0.85)
    sigs, rows = [], []
    for c in kept:
        s = _sig(ctx, c.tokens)
        if s is None:
            continue
        sigs.append(s)
        rows.append({"formula": decode(c.tokens), "tokens": c.tokens,
                     "train_fitness": round(float(c.score), 4)})
    if len(sigs) < 2:
        return None, rows
    return R.combine_signals(sigs), rows


def _metrics(m: Dict) -> Dict[str, float]:
    keys = ("fitness", "ic", "ic_ir", "ann", "ex_ann", "sharpe", "ex_sharpe",
            "maxdd", "ex_maxdd", "turnover", "win_rate", "ex_ann_2x_cost",
            "cost_breakeven_bp", "pool_beta", "side_share", "n_days")
    out: Dict[str, float] = {}
    for k in keys:
        v = m.get(k)
        if isinstance(v, (int, float)) and np.isfinite(float(v)):
            out[k] = round(float(v), 4)
    return out


# ─────────────────────────── 因果（确定性） ───────────────────────────

# 因果检查覆盖**全部特征**（2026-11-06 起；原来只抽查 10 个，漏掉了 JUMP 算子这条路径）
_CAUSAL_PROBE_FEATURES: tuple = ()


def causality_check(ctx: Dict[str, Any], tokens: List[str]) -> Dict[str, Any]:
    """确定性因果测试：截断面板重建特征，必须与全量面板逐元素相同。

    只证明"特征层 + 信号层"不用未来数据；标签层（target）本来就是前瞻收益，不在检查范围。
    """
    from ..alpha.panel import FEATURE_NAMES, build_features

    probe = tuple(_CAUSAL_PROBE_FEATURES) or tuple(FEATURE_NAMES)
    fields = ctx["fields"]
    full = ctx["feats"]
    T = int(ctx["T"])
    points = sorted({int(T * 0.5), int(T * 0.8), T - 1})
    rows: List[Dict[str, Any]] = []
    ok = True
    for t in points:
        cut = {k: v[:, : t + 1] for k, v in fields.items()}
        feat_cut = build_features(cut)
        bad_keys: List[str] = []
        for key in probe:
            if key not in feat_cut or key not in full:
                continue
            a = np.asarray(feat_cut[key][:, t], dtype=np.float64)
            b = np.asarray(full[key][:, t], dtype=np.float64)
            if not np.allclose(a, b, rtol=0, atol=0, equal_nan=True):
                bad_keys.append(key)
        sig_cut = interpret(tokens, feat_cut)
        sig_full = interpret(tokens, full)
        sig_equal = True
        if sig_cut is not None and sig_full is not None:
            sig_equal = bool(np.allclose(
                np.asarray(sig_cut[:, t], dtype=np.float64),
                np.asarray(sig_full[:, t], dtype=np.float64),
                rtol=0, atol=0, equal_nan=True))
        elif (sig_cut is None) != (sig_full is None):
            sig_equal = False
        row_ok = (not bad_keys) and sig_equal
        ok = ok and row_ok
        rows.append({"t_index": t, "date": ctx["dates"][t],
                     "features_ok": not bad_keys, "bad_features": bad_keys,
                     "signal_ok": sig_equal})
    return {
        "deterministic": True,
        "ok": ok,
        "points": rows,
        "n_points": len(points),
        "probe_features": list(probe),
        "probe_count": len(probe),
        "note": ("在样本中点/后段/最后一天把面板截断重建特征；"
                 "任何一处与全量面板不一致，说明该特征用了未来数据"),
    }




# ─────────────────────────── 外部引擎：Factor-GPT（stock-ml） ───────────────────────────

def _archive_map(archive: str, spec: Dict[str, Any], study: Dict[str, Any],
                 external_mode: str) -> Dict[str, Any]:
    """把 stock-ml restart 档案（evaluation.json + training_summary.json）映射成 Lab 结果。

    口径说明：外部引擎的"质量"是**验证段排序质量**（checkpoint_validation_quality_auc），
    不是组合收益；因此审计里 A3/A6 只能 warn，判定上限 weak（见 audit.py）。
    """
    ev_path = os.path.join(archive, "evaluation.json")
    ts_path = os.path.join(archive, "training_summary.json")
    smoke = not os.path.exists(ev_path)
    if not os.path.exists(ts_path):
        raise LabError("external_archive_missing",
                       f"档案缺少 training_summary.json / evaluation.json：{archive}")
    evaluation = json.load(open(ev_path, encoding="utf-8")) if not smoke else {}
    training = json.load(open(ts_path, encoding="utf-8"))

    # training_summary: [{seed, arm, raw_proposals, ...}]
    budget: Dict[Any, Dict[str, int]] = {}
    for row in training:
        budget.setdefault(int(row.get("seed")), {})[str(row.get("arm"))] = int(row.get("raw_proposals") or 0)

    seeds = [int(x) for x in spec["seeds"]]
    per_seed: List[Dict[str, Any]] = []
    ev_seeds = evaluation.get("seeds") or {}
    for seed in seeds:
        blk = ev_seeds.get(f"seed{seed}") or {}
        arms = blk.get("arms") or {}
        ga_arm = arms.get("both") or arms.get("rl") or arms.get("frozen") or {}
        rd_arm = arms.get("random") or {}
        ga_auc = ga_arm.get("checkpoint_validation_quality_auc")
        rd_auc = rd_arm.get("checkpoint_validation_quality_auc")
        b = budget.get(seed) or {}
        entry = {
            "seed": seed,
            "ga": {
                "n_eval": int(b.get("both") or b.get("rl") or 0),
                "best": {"formula": f"<external factor_gpt: seed{seed} 完整方法>",
                         "tokens": [],
                         "train": {},
                         "oos": {"quality_auc": round(float(ga_auc), 4) if ga_auc is not None else None}},
                "combo": {"formulas": [], "oos": {}},
                "history": [],
            },
            "random": {
                "n_eval": int(b.get("random") or 0),
                "best": {"formula": f"<external factor_gpt: seed{seed} 随机搜索>",
                         "tokens": [], "train": {},
                         "oos": {"quality_auc": round(float(rd_auc), 4) if rd_auc is not None else None}},
                "combo": {"formulas": [], "oos": {}},
            },
        }
        diff = None
        if ga_auc is not None and rd_auc is not None:
            diff = float(ga_auc) - float(rd_auc)
        if smoke:
            for arm_name, key in (("both", "ga"), ("random", "random")):
                ep = os.path.join(archive, f"seed{seed}", arm_name, "elites.json")
                try:
                    el = json.load(open(ep, encoding="utf-8"))
                    rows = el if isinstance(el, list) else (el.get("elites") or [])
                    if rows:
                        entry[key]["best"]["formula"] = str(
                            rows[0].get("formula") or rows[0].get("expr") or entry[key]["best"]["formula"])
                except (OSError, ValueError, AttributeError):
                    pass
        entry["summary"] = {"ga_ex_ann": ga_auc, "random_ex_ann": rd_auc, "diff": diff}
        per_seed.append(entry)

    diffs = [e["summary"]["diff"] for e in per_seed if e["summary"]["diff"] is not None]
    ga_wins = int(sum(1 for d in diffs if d > 0))
    data_audit = evaluation.get("data_audit") or {}
    protocol = evaluation.get("protocol") or {}
    valid_dates = data_audit.get("validation_dates") or []
    ctx_dates = data_audit.get("context_dates") or []
    oos_days = int(data_audit.get("n_sessions") or 0)

    aggregate = {
        "n_seeds": len(per_seed),
        "seeds": seeds,
        "primary_metric": "验证段排序质量 AUC（外部引擎口径，非组合收益）",
        "ga_minus_random_by_seed": [round(d, 4) for d in diffs],
        "ga_minus_random_mean": round(float(np.mean(diffs)), 4) if diffs else None,
        "ga_minus_random_median": round(float(np.median(diffs)), 4) if diffs else None,
        "ga_wins": ga_wins,
        "random_wins": len(diffs) - ga_wins,
        "oos_days": oos_days,
        "train_days": int(data_audit.get("n_sessions") or 0) * 3,
        "split_date": str(valid_dates[0]) if valid_dates else "",
        "bench_ann_oos": None,
        "bench_ann_train": None,
        "n_eval_ga_total": int(sum(e["ga"]["n_eval"] for e in per_seed)),
        "n_eval_random_total": int(sum(e["random"]["n_eval"] for e in per_seed)),
        "elapsed_sec": float(evaluation.get("elapsed_seconds") or 0.0),
    }

    return {
        "study_id": study.get("id"),
        "spec_sha256": study.get("spec_sha256"),
        "context": {
            "engine": "factor_gpt",
            "external_mode": "train_smoke" if smoke else external_mode,
            "smoke": smoke,
            "external_archive": archive,
            "universe_n": int(data_audit.get("n_stocks") or 0),
            "codes": [],
            "start": str(ctx_dates[0]) if ctx_dates else "",
            "end": str(data_audit.get("labels", {}).get("cutoff")
                      or (valid_dates[-1] if valid_dates else "")
                      or (spec.get("window") or {}).get("end") or ""),
            "split_date": str(valid_dates[0]) if valid_dates else "",
            "train_days": int(data_audit.get("n_sessions") or 0) * 3,
            "oos_days": oos_days,
            "embargo_days": int((spec.get("window") or {}).get("embargo_days") or 0),
            "bench_ann_train": None, "bench_ann_oos": None,
            "topk": protocol.get("valid_topk"),
            "hold": int((spec.get("external") or {}).get("horizon") or 0),
            "cost_one_way_bp": None,
        },
        "manifest_ok": True,
        "per_seed": per_seed,
        "aggregate": aggregate,
        "cost_sensitivity": {"rows": [], "formula": "",
                             "note": "外部引擎成本内置于奖励函数，未提供 2/4/6/8bp 敏感性"},
        "causality": {"external": True, "ok": None,
                      "note": "黑盒外部引擎：无法做确定性截断验证"},
        "canary": {"external": True,
                   "note": "外部引擎未提供标签错位对照"},
        "external_data_audit": data_audit,
        "external_protocol": protocol,
        "elapsed_sec": float(evaluation.get("elapsed_seconds") or 0.0),
        "finished_at": _now(),
    }


def _run_external(study: Dict[str, Any], progress: Optional[Callable]) -> Dict[str, Any]:
    spec = study["spec"]
    ext = spec.get("external") or {}
    mode = str(ext.get("mode") or "archive")
    t0 = time.time()

    def bump(msg: str, pct: int, **extra) -> None:
        _emit(progress, msg, pct, **extra)

    # ⓪ 一致性门：外部引擎也要校验冻结清单（档案/源码变了就拒绝）
    frozen = study.get("manifest") or {}
    if frozen:
        cur = MF.build_manifest(spec, None, None)
        diffs = MF.diff_manifest(frozen, cur)
        if diffs:
            raise LabError("manifest_mismatch",
                           "冻结清单与当前环境不一致，拒绝运行：\n- " + "\n- ".join(diffs[:6]))

    # ① archive：复读既有 GPU 档案（本机无 GPU 也能完整走审计流程）
    if mode == "archive":
        archive = str(ext.get("archive") or "")
        bump(f"读取外部档案 {archive} …", 10)
        if not os.path.isdir(archive):
            raise LabError("external_archive_missing", f"档案目录不存在：{archive}")
        res = _archive_map(archive, spec, study, "archive")
        bump("映射外部引擎结果（质量 AUC / 预算）…", 60)
        res["elapsed_sec"] = round(time.time() - t0, 2)
        bump("外部结果映射完成，进入审计", 95, **{"aggregate": res["aggregate"]})
        return res

    # ② train：真实子进程（需要 GPU；smoke = 小样本 CPU 只验证管线）
    from . import engines as ENG
    st = ENG.engine_status("factor_gpt")
    iters = int(ext.get("iters") or 100)
    batch = int(ext.get("batch") or 192)
    smoke = iters <= 3 and batch <= 32
    if not st["available"] and not smoke:
        raise LabError("engine_unavailable",
                       "引擎 factor_gpt 不可用：\n- " + "\n- ".join(st.get("missing") or [])
                       + "\n建议：" + str(st.get("how_to_fix") or ""))
    if smoke and not st["available"]:
        bump("smoke 模式：CPU 小样本只验证管线，结果不可用于研究结论", 8)
    device = str(ext.get("device") or "auto")
    if device == "auto":
        device = "cuda" if (st.get("torch") or {}).get("cuda") else "cpu"
    if smoke:
        device = "cpu"
    ws = os.path.join(str(DATA_DIR), "alpha_lab_workspaces", f"study_{study.get('id')}")
    train_root = os.path.join(ws, "train")
    os.makedirs(train_root, exist_ok=True)
    env = dict(os.environ)
    env["FG_DATA_DIR"] = ENG.FACTOR_GPT_DATA
    env["FG_OUT_DIR"] = os.path.join(ws, "out")
    py = sys.executable

    def _run(cmd: List[str], tag: str, pct_base: int, pct_span: int) -> None:
        import subprocess
        bump(f"{tag} …", pct_base)
        p = subprocess.Popen(cmd, cwd=ENG.FACTOR_GPT_DIR, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, encoding="utf-8", errors="replace")
        n = 0
        for line in p.stdout or []:
            n += 1
            if n % 20 == 0:
                _emit(progress, f"{tag}：{line.strip()[:90]}", pct_base + min(pct_span - 2, n // 20))
        code = p.wait(timeout=int(ext.get("timeout_sec") or 7200))
        if code != 0:
            raise LabError("external_run_failed", f"{tag} 退出码 {code}")
        bump(f"{tag} 完成", pct_base + pct_span)

    bump("外部引擎训练（pilot_train：完整方法 + 同预算随机）…", 10)
    _run([py, "pilot_train.py", "--seeds", ",".join(str(x) for x in spec["seeds"]),
          "--arms", "both,random", "--iters", str(iters), "--batch", str(batch),
          "--horizon", str(int(ext.get("horizon") or 5)), "--out", train_root,
          "--device", device], "训练", 10, 55)

    if smoke:
        bump("smoke 模式：跳过评估，仅验证训练连通性", 90)
    else:
        bump("外部引擎评估（pilot_evaluate）…", 70)
        _run([py, "pilot_evaluate.py", "--root", train_root, "--data-dir", ENG.FACTOR_GPT_DATA,
              "--horizon", str(int(ext.get("horizon") or 5)), "--iters", str(iters),
              "--batch", str(batch), "--device", device], "评估", 70, 25)

    res = _archive_map(train_root, spec, study, "train")
    res["elapsed_sec"] = round(time.time() - t0, 2)
    return res


# ─────────────────────────── 主流程 ───────────────────────────

def run_study(study: Dict[str, Any], progress: Optional[Callable] = None) -> Dict[str, Any]:
    spec = study["spec"]
    if spec.get("engine") == "factor_gpt":
        return _run_external(study, progress)
    frozen = study.get("manifest") or {}
    t0 = time.time()

    def bump(msg: str, pct: int, **extra) -> None:
        _emit(progress, msg, pct, **extra)

    seeds = [int(s) for s in spec["seeds"]]
    sc = spec["search"]
    est = (int(sc["pop"]) * int(sc["gens"])) * len(seeds) * 2
    if est > MAX_TOTAL_EVALS:
        raise LabError("budget_too_large",
                       f"预计 {est} 次求值，超过单课题上限 {MAX_TOTAL_EVALS}；请缩小 pop/gens/种子数")

    # ── 1) 一致性门 ──
    bump("校验冻结清单（数据 / 代码 / 口径）…", 3)
    ctx = prepare(spec, bump=None)
    cur = MF.build_manifest(spec, ctx["pan"], ctx["codes"])
    diffs = MF.diff_manifest(frozen, cur)
    if diffs:
        raise LabError("manifest_mismatch",
                       "冻结清单与当前环境不一致，拒绝运行（请重新预注册）：\n- "
                       + "\n- ".join(diffs[:8]))
    bump(f"一致 ✓ 股票池 {len(ctx['codes'])} 只 · {ctx['dates'][0]}~{ctx['dates'][-1]} · "
         f"训练 {ctx['train_days']} 日 / 样本外 {ctx['oos_days']} 日", 8,
         universe=len(ctx["codes"]), split_date=ctx["dates"][ctx["split"]])

    # ── 2) 主搜索（GA）──
    per_seed: List[Dict[str, Any]] = []
    ga_evals: List[int] = []
    for i, seed in enumerate(seeds):
        base_pct = 10 + int(38 * i / len(seeds))
        bump(f"种子 {seed}：GA 搜索（pop {sc['pop']} × gens {sc['gens']}）…", base_pct, seed=seed)
        cache: Dict = {}
        seen: set = set()
        fn = _train_fn(ctx, cache, seen)
        ga = GASearch(features=tuple(P.FEATURE_NAMES), evaluate_fn=fn,
                      population=int(sc["pop"]), generations=int(sc["gens"]),
                      max_nodes=int(sc["max_nodes"]), seed=seed, verbose=False)

        def on_gen(best: Candidate, _seed=seed, _base=base_pct, _gens=int(sc["gens"])):
            pct = _base + int(38 / len(seeds) * 0.9)
            _emit(progress, f"种子 {_seed}：最优 fitness {best.score:.3f} · "
                            f"训练超额年化 {best.metrics.get('ex_ann', 0) * 100:+.1f}%",
                  pct, seed=_seed, best_formula=decode(best.tokens))

        ga.on_generation = on_gen
        res = ga.run()
        ga_evals.append(len(seen))
        top = res.best[: int(sc["top"])]
        oos_cache: Dict = {}
        oos = _oos_fn(ctx, oos_cache)
        # 只用训练段分数选出的"冠军" → 在样本外评一次
        best = top[0]
        best_oos = oos(best.tokens)[1]
        # 组合（同样只用训练段信息挑）
        sig_p, combo_rows = _portfolio(ctx, res.best)
        combo_oos = R.evaluate(sig_p, ctx["target"], ctx["masks"], ctx["oos_sl"],
                               top_k=ctx["topk"], cost_one_way=ctx["cost"],
                               bench_daily=ctx["bench"], hold=ctx["hold"]) if sig_p is not None else {}
        train_metrics = _metrics(best.metrics or {})
        per_seed.append({
            "seed": seed,
            "ga": {
                "n_eval": len(seen),
                "best": {"formula": decode(best.tokens), "tokens": best.tokens,
                         "train": train_metrics, "oos": _metrics(best_oos)},
                "top": [{"formula": decode(c.tokens), "tokens": c.tokens,
                         "train_fitness": round(float(c.score), 4)} for c in top],
                "combo": {"formulas": combo_rows, "oos": _metrics(combo_oos) if combo_oos else {}},
                "history": [round(float(x), 4) for x in res.history],
            },
        })

    # ── 3) 同预算随机对照 ──
    for i, entry in enumerate(per_seed):
        seed = entry["seed"]
        budget = entry["ga"]["n_eval"]
        base_pct = 50 + int(25 * i / len(per_seed))
        bump(f"种子 {seed}：随机搜索（同预算 {budget} 次唯一求值）…", base_pct, seed=seed)
        cache: Dict = {}
        seen: set = set()
        fn = _train_fn(ctx, cache, seen)
        rng = np.random.default_rng(seed * 7919 + 17)
        feats = tuple(P.FEATURE_NAMES)
        cands: List[Candidate] = []
        attempts = 0
        max_attempts = budget * 25
        while len(seen) < budget and attempts < max_attempts:
            attempts += 1
            toks = random_tree(rng, feats, int(sc["max_nodes"]))
            if tuple(toks) in seen:
                continue
            fit, mt = fn(toks)
            cands.append(Candidate(toks, fit, mt))
            if len(cands) % 40 == 0:
                _emit(progress, f"种子 {seed}：随机 {len(seen)}/{budget}", base_pct, seed=seed)
        cands.sort(key=lambda c: -c.score)
        oos_cache: Dict = {}
        oos = _oos_fn(ctx, oos_cache)
        best = cands[0] if cands else None
        best_oos = oos(best.tokens)[1] if best else {}
        sig_p, combo_rows = _portfolio(ctx, cands)
        combo_oos = R.evaluate(sig_p, ctx["target"], ctx["masks"], ctx["oos_sl"],
                               top_k=ctx["topk"], cost_one_way=ctx["cost"],
                               bench_daily=ctx["bench"], hold=ctx["hold"]) if sig_p is not None else {}
        entry["random"] = {
            "n_eval": len(seen),
            "best": {"formula": decode(best.tokens) if best else "",
                     "tokens": best.tokens if best else [],
                     "train": _metrics(best.metrics or {}) if best else {},
                     "oos": _metrics(best_oos) if best_oos else {}},
            "combo": {"formulas": combo_rows, "oos": _metrics(combo_oos) if combo_oos else {}},
        }

    # ── 4) 成本敏感性 + 因果 canary（用 GA 冠军公式）──
    bump("成本敏感性（3 档）+ 因果 canary …", 78)
    ga_best_tokens = per_seed[0]["ga"]["best"]["tokens"]
    sig = _sig(ctx, ga_best_tokens)
    cost_rows = []
    if sig is not None:
        for bp in spec["evaluation"]["sensitivity_bp"]:
            m = R.evaluate(sig, ctx["target"], ctx["masks"], ctx["oos_sl"],
                           top_k=ctx["topk"], cost_one_way=float(bp) / 1e4,
                           bench_daily=ctx["bench"], hold=ctx["hold"])
            cost_rows.append({"bp": float(bp), **_metrics(m)})

    bump("确定性因果检查（截断面板重建特征）…", 82)
    causality = causality_check(ctx, ga_best_tokens)

    canary: Dict[str, Any] = {}
    if sig is not None:
        base_m = R.evaluate(sig, ctx["target"], ctx["masks"], ctx["oos_sl"],
                            top_k=ctx["topk"], cost_one_way=ctx["cost"],
                            bench_daily=ctx["bench"], hold=ctx["hold"])
        # 把标签整体前移一天（相当于"未来收益错位"）：因果因子的 IC 应显著下降
        target_shift = np.roll(ctx["target"], -1, axis=1)
        lab_m = R.evaluate(sig, target_shift, ctx["masks"], ctx["oos_sl"],
                           top_k=ctx["topk"], cost_one_way=ctx["cost"],
                           bench_daily=ctx["bench"], hold=ctx["hold"])
        # 把信号整体前移一天（人为注入一天前视）：IC 应显著上升，说明指标能识别前视
        sig_shift = np.roll(sig, -1, axis=1)
        look_m = R.evaluate(sig_shift, ctx["target"], ctx["masks"], ctx["oos_sl"],
                            top_k=ctx["topk"], cost_one_way=ctx["cost"],
                            bench_daily=ctx["bench"], hold=ctx["hold"])
        ic_base = abs(float(base_m.get("ic", 0.0)))
        ic_lab = abs(float(lab_m.get("ic", 0.0)))
        ic_look = abs(float(look_m.get("ic", 0.0)))
        drop = (1.0 - ic_lab / ic_base) if ic_base > 1e-9 else 0.0
        # 统计型错位对照：只作旁证。样本外天数少时 IC 标准误很大（≈1/√N），
        # 用它下结论会误伤弱信号；真正的因果判定用上面的确定性截断测试。
        canary = {
            "ic_base": round(ic_base, 5), "ic_label_shift": round(ic_lab, 5),
            "ic_sig_lookahead": round(ic_look, 5),
            "drop_ratio": round(float(drop), 4),
            "lookahead_gain": round(float(ic_look - ic_base), 5),
            "noise_floor": round(float(1.0 / np.sqrt(max(1, ctx["oos_days"]))), 4),
            "formula": decode(ga_best_tokens),
            "note": "统计旁证：|ΔIC| 小于 noise_floor 时视为噪声，不参与判定",
        }

    # ── 5) 聚合 ──
    bump("汇总 GA vs 随机 …", 92)
    diffs_ex: List[float] = []
    diffs_combo: List[float] = []
    for e in per_seed:
        ga_ex = e["ga"]["combo"]["oos"].get("ex_ann")
        if ga_ex is None:
            ga_ex = e["ga"]["best"]["oos"].get("ex_ann")
        rd_ex = e["random"]["combo"]["oos"].get("ex_ann")
        if rd_ex is None:
            rd_ex = e["random"]["best"]["oos"].get("ex_ann")
        e["summary"] = {"ga_ex_ann": ga_ex, "random_ex_ann": rd_ex,
                        "diff": (ga_ex - rd_ex) if (ga_ex is not None and rd_ex is not None) else None}
        if e["summary"]["diff"] is not None:
            diffs_ex.append(float(e["summary"]["diff"]))
        diffs_combo.append(float(e["summary"]["diff"] or 0.0))

    ga_wins = int(sum(1 for d in diffs_ex if d > 0))
    aggregate = {
        "n_seeds": len(per_seed),
        "seeds": seeds,
        "primary_metric": "样本外超额年化（组合优先，无组合则单公式）",
        "ga_minus_random_by_seed": [round(d, 4) for d in diffs_ex],
        "ga_minus_random_mean": round(float(np.mean(diffs_ex)), 4) if diffs_ex else None,
        "ga_minus_random_median": round(float(np.median(diffs_ex)), 4) if diffs_ex else None,
        "ga_wins": ga_wins,
        "random_wins": len(diffs_ex) - ga_wins,
        "oos_days": ctx["oos_days"],
        "train_days": ctx["train_days"],
        "split_date": ctx["dates"][ctx["split"]],
        "bench_ann_oos": round(ctx["bench_ann_oos"], 4),
        "bench_ann_train": round(ctx["bench_ann_train"], 4),
        "n_eval_ga_total": int(sum(ga_evals)),
        "n_eval_random_total": int(sum(e["random"]["n_eval"] for e in per_seed)),
        "elapsed_sec": round(time.time() - t0, 1),
    }

    _emit(progress, f"完成：{aggregate['n_eval_ga_total'] + aggregate['n_eval_random_total']} 次求值，"
                    f"用时 {aggregate['elapsed_sec']}s", 98, **{"aggregate": aggregate})

    return {
        "study_id": study.get("id"),
        "spec_sha256": study.get("spec_sha256"),
        "context": {
            "universe_n": len(ctx["codes"]), "codes": ctx["codes"],
            "start": ctx["dates"][0], "end": ctx["dates"][-1],
            "split_date": ctx["dates"][ctx["split"]], "train_days": ctx["train_days"],
            "oos_days": ctx["oos_days"], "embargo_days": spec["window"]["embargo_days"],
            "bench_ann_train": round(ctx["bench_ann_train"], 4),
            "bench_ann_oos": round(ctx["bench_ann_oos"], 4),
            "topk": ctx["topk"], "hold": ctx["hold"],
            "cost_one_way_bp": spec["evaluation"]["cost_one_way_bp"],
        },
        "manifest_ok": True,
        "per_seed": per_seed,
        "aggregate": aggregate,
        "cost_sensitivity": {"rows": cost_rows,
                             "formula": canary.get("formula", "")},
        "causality": causality,
        "canary": canary,
        "elapsed_sec": round(time.time() - t0, 1),
        "finished_at": _now(),
    }
