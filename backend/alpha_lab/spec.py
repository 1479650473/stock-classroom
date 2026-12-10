# -*- coding: utf-8 -*-
"""Alpha Lab · 研究课题规格（Spec）—— 预注册的唯一载体。

为什么要这一层（而不是让 agent 直接调 pipeline.mine）：
  · 研究结论的可信度来自"先冻结、后看结果"。Spec 一旦 freeze 就**不可修改**，
    任何改动都会改变 hash → 审计直接判 FAIL；
  · 规格里显式写死"训练/样本外切分、embargo、成本、预算、种子数、判定规则"，
    避免事后挑参数；
  · 规格必须能被人一眼读懂（title/hypothesis 是自然语言），agent 与人都填同一张表。

字段全部有范围约束：agent 想"把预算开大一点搜出好结果"会被 validator 挡回去。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from typing import Any, Dict, List

# ─────────────────────────── 约束 ───────────────────────────

WINDOW_MIN_DAYS = 240          # 至少要一年多的日频样本
WINDOW_MAX_CODES = 500
MIN_SEEDS_FOR_VERDICT = 3
DEFAULT_RESERVED_HOLDOUT = {
    "start": "2026-01-01",
    "end": "2026-10-31",
    "note": "预留给最终盲测；搜索/训练/评估都不得进入该区间",
}

# 每个字段的 (下限, 上限) —— 同时用于校验与前端表单
RANGES: Dict[str, tuple] = {
    "universe.codes": (60, 500),
    "universe.min_amount": (1e7, 1e9),
    "window.train_ratio": (0.60, 0.90),
    "window.embargo_days": (1, 40),
    "search.pop": (16, 96),
    "search.gens": (4, 40),
    "search.max_nodes": (4, 20),
    "search.top": (2, 12),
    "evaluation.topk": (10, 50),
    "evaluation.hold": (1, 20),
    "evaluation.cost_one_way_bp": (0, 20),
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SpecError(ValueError):
    """规格不合规：code 供 API 返回，message 给人看。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ─────────────────────────── 默认规格 ───────────────────────────

def default_spec() -> Dict[str, Any]:
    """一个"小而快"的默认课题：3 分钟量级，适合先把闭环跑通。"""
    return {
        "title": "GA 因子搜索 vs 同预算随机搜索（基线对照）",
        "hypothesis": (
            "在 2021-07~2024-12 的 A 股中盘池上，遗传搜索（GA）在训练段选出的公式组合，"
            "其样本外超额应显著高于同预算随机搜索选出的组合；若两者无差异，"
            "说明当前搜索算力下「搜索智能」没有贡献，应回退到随机基线作为参照。"
        ),
        "engine": "ga_numpy",
        "external": {
            # 仅 engine=factor_gpt 时生效
            "mode": "archive",          # archive（复读既有 GPU 档案）| train（真实子进程训练）
            "archive": "",              # archive 模式必填：stock-ml 的 restart 实验目录
            "iters": 100,
            "batch": 192,
            "horizon": 5,
            "device": "auto",           # auto | cpu | cuda
            "timeout_sec": 7200,
        },
        "universe": {
            "codes": 160,
            "min_amount": 5e7,
            "exclude_st": True,
            "include_bj": False,
            "as_of": "2021-07-01",
        },
        "window": {
            "start": "2021-07-01",
            "end": "2025-06-30",
            "train_ratio": 0.8,
            "embargo_days": 10,
        },
        "search": {"pop": 32, "gens": 8, "max_nodes": 10, "seed": 7, "top": 5},
        "evaluation": {
            "topk": 20,
            "hold": 5,
            "cost_one_way_bp": 5.0,
            "sensitivity_bp": [2.0, 5.0, 8.0],
        },
        "baseline": {"kind": "random_same_budget", "unique_budget_ratio": 1.0},
        "seeds": [7, 2026, 3407],
        "decision": {
            "require_beats_random": True,
            # 预注册的**数值门槛**：配对差均值必须超过它（收益单位，0.02 = +2pp）
            "min_mean_diff": 0.0,
            "min_positive_seed_ratio": 0.66,
            "min_oos_days": 120,
            "canary_ic_drop_ratio": 0.5,
            "max_evaluations_per_day": 12.0,
        },
        "reserved_holdout": copy.deepcopy(DEFAULT_RESERVED_HOLDOUT),
        "exploratory": False,
        "notes": "",
    }


# ─────────────────────────── 校验 ───────────────────────────

def _get(d: Dict, path: str, default=None):
    cur: Any = d
    for k in path.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def _need(d: Dict, path: str):
    v = _get(d, path, None)
    if v is None:
        raise SpecError("missing_field", f"缺少字段 {path}")
    return v


def _check_range(spec: Dict, path: str) -> None:
    lo, hi = RANGES[path]
    v = _get(spec, path)
    if v is None:
        raise SpecError("missing_field", f"缺少字段 {path}")
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise SpecError("bad_type", f"{path} 必须是数字")
    if not (lo <= v <= hi):
        raise SpecError("out_of_range", f"{path}={v} 超出允许范围 [{lo}, {hi}]")


def _check_date(spec: Dict, path: str) -> str:
    v = _get(spec, path)
    if not isinstance(v, str) or not _DATE_RE.match(v):
        raise SpecError("bad_date", f"{path} 必须是 YYYY-MM-DD")
    return v


def _days_between(a: str, b: str) -> int:
    from datetime import date
    ya, ma, da = (int(x) for x in a.split("-"))
    yb, mb, db = (int(x) for x in b.split("-"))
    return (date(yb, mb, db) - date(ya, ma, da)).days


def validate_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """校验并返回**规范化副本**（只保留已知字段，防止塞私货）。"""
    if not isinstance(spec, dict):
        raise SpecError("bad_spec", "spec 必须是对象")

    out = default_spec()
    # 逐层覆盖（只允许已知键）
    for key in ("title", "hypothesis", "engine", "exploratory", "notes"):
        if key in spec:
            out[key] = spec[key]

    for section in ("universe", "window", "search", "evaluation", "baseline",
                    "decision", "reserved_holdout", "external"):
        if section in spec:
            if not isinstance(spec[section], dict):
                raise SpecError("bad_section", f"{section} 必须是对象")
            for k, v in spec[section].items():
                if k in out[section]:
                    out[section][k] = v
                # 未知键直接丢弃（不报错，但也不生效）

    if "seeds" in spec:
        out["seeds"] = spec["seeds"]

    # ── 文本 ──
    title = str(out["title"]).strip()
    if not (6 <= len(title) <= 80):
        raise SpecError("bad_title", "title 需要 6~80 字")
    hyp = str(out["hypothesis"]).strip()
    if len(hyp) < 20:
        raise SpecError("weak_hypothesis", "hypothesis 至少 20 字：必须写成可被推翻的具体说法")
    if len(hyp) > 800:
        raise SpecError("bad_hypothesis", "hypothesis 过长（>800 字），请收敛")
    out["title"], out["hypothesis"] = title, hyp

    if out["engine"] not in ("ga_numpy", "factor_gpt"):
        raise SpecError("bad_engine",
                        "engine 只能是 ga_numpy（内置 CPU 遗传搜索）或 factor_gpt（外部 stock-ml）")
    if out["engine"] == "factor_gpt":
        ext = out.get("external") or {}
        if not isinstance(ext, dict):
            raise SpecError("bad_external", "external 必须是对象")
        mode = str(ext.get("mode") or "archive")
        if mode not in ("archive", "train"):
            raise SpecError("bad_external", "external.mode 只能是 archive 或 train")
        out["external"]["mode"] = mode
        if mode == "archive":
            arc = str(ext.get("archive") or "").strip()
            if not arc:
                raise SpecError("bad_external", "archive 模式必须给出 stock-ml restart 档案目录")
            out["external"]["archive"] = arc
        for key, lo, hi in (("iters", 2, 4000), ("batch", 2, 2048)):
            v = int(ext.get(key) or out["external"][key])
            if not (lo <= v <= hi):
                raise SpecError("bad_external", f"external.{key}={v} 超出 [{lo}, {hi}]")
            out["external"][key] = v
        hz = int(ext.get("horizon") or out["external"]["horizon"])
        if not (1 <= hz <= 20):
            raise SpecError("bad_external", "external.horizon 需在 1~20")
        out["external"]["horizon"] = hz
        if str(ext.get("device") or "auto") not in ("auto", "cpu", "cuda"):
            raise SpecError("bad_external", "external.device 只能是 auto/cpu/cuda")
        out["external"]["device"] = str(ext.get("device") or "auto")
        tmo = int(ext.get("timeout_sec") or 7200)
        if not (60 <= tmo <= 28800):
            raise SpecError("bad_external", "external.timeout_sec 需在 60~28800")
        out["external"]["timeout_sec"] = tmo
        if int(out["window"]["embargo_days"]) < hz:
            raise SpecError(
                "bad_external",
                f"外部引擎的标签期是 {hz} 天，window.embargo_days 必须 ≥ {hz}（否则训练段标签会伸进验证段）")

    # ── 数值范围 ──
    for path in RANGES:
        _check_range(out, path)

    # ── 窗口 ──
    start = _check_date(out, "window.start")
    end = _check_date(out, "window.end")
    if _days_between(start, end) < WINDOW_MIN_DAYS:
        raise SpecError("window_too_short",
                        f"窗口至少 {WINDOW_MIN_DAYS} 天（当前 {_days_between(start, end)} 天）")
    holdout = out["reserved_holdout"]
    hs = _check_date({"reserved_holdout": holdout}, "reserved_holdout.start")
    he = _check_date({"reserved_holdout": holdout}, "reserved_holdout.end")
    if _days_between(hs, he) <= 0:
        raise SpecError("bad_holdout", "reserved_holdout 起止顺序不对")
    if end >= hs:
        raise SpecError(
            "touches_holdout",
            f"window.end={end} 不得越过预留盲测起点 {hs}（盲测只能评一次，禁止提前使用）",
        )

    # ── 评估参数 ──
    ev = out["evaluation"]
    sens = ev.get("sensitivity_bp") or []
    if not isinstance(sens, list) or len(sens) < 3:
        raise SpecError("bad_cost_sensitivity", "sensitivity_bp 至少 3 档（成本敏感性是硬性要求）")
    try:
        sens = sorted(float(x) for x in sens)
    except (TypeError, ValueError):
        raise SpecError("bad_cost_sensitivity", "sensitivity_bp 必须是数字数组")
    if any(x < 0 or x > 50 for x in sens):
        raise SpecError("bad_cost_sensitivity", "sensitivity_bp 需要在 0~50bp 之间")
    ev["sensitivity_bp"] = sens
    if float(ev["cost_one_way_bp"]) not in sens:
        raise SpecError("bad_cost_sensitivity",
                        "cost_one_way_bp 必须在 sensitivity_bp 里（否则审计无法对齐）")

    # ── 预算/种子 ──
    seeds = out.get("seeds") or []
    if not isinstance(seeds, list) or not seeds:
        raise SpecError("bad_seeds", "seeds 至少 1 个；要获得 pass 判定需要 >= "
                        f"{MIN_SEEDS_FOR_VERDICT} 个")
    seeds = [int(s) for s in seeds][:8]
    if len(set(seeds)) != len(seeds):
        raise SpecError("bad_seeds", "seeds 有重复")
    out["seeds"] = seeds
    if out["exploratory"] and len(seeds) < MIN_SEEDS_FOR_VERDICT:
        pass  # 探索性研究允许少种子，但永远不能拿 pass
    elif len(seeds) < MIN_SEEDS_FOR_VERDICT:
        raise SpecError("not_enough_seeds",
                        f"非探索性研究至少要 {MIN_SEEDS_FOR_VERDICT} 个种子；"
                        "如果只是想快速看方向，把 exploratory 设为 true")

    # ── 判定规则 ──
    dec = out["decision"]
    # min_mean_diff 用**小数收益单位**（0.02 = +2pp）；写成 2.0 会被判成 200%
    try:
        mmd = float(dec.get("min_mean_diff") or 0.0)
    except (TypeError, ValueError):
        raise SpecError("bad_decision", "min_mean_diff 必须是数字（0.02 表示 +2pp）")
    if not (-0.5 <= mmd <= 0.5):
        raise SpecError(
            "bad_decision",
            f"min_mean_diff={mmd} 超出 [-0.5, 0.5]。注意单位：要求 +2pp 请写 0.02，不是 2.0")
    dec["min_mean_diff"] = mmd
    if not (0.3 <= float(dec["min_positive_seed_ratio"]) <= 1.0):
        raise SpecError("bad_decision", "min_positive_seed_ratio 需在 0.3~1.0")
    if not (0.0 <= float(dec["canary_ic_drop_ratio"]) <= 0.95):
        raise SpecError("bad_decision", "canary_ic_drop_ratio 需在 0~0.95")
    if int(dec["min_oos_days"]) < 60:
        raise SpecError("bad_decision", "min_oos_days 至少 60 天")

    # ── 盲测区间不能谎报 ──
    if _days_between(hs, he) < 60:
        raise SpecError("bad_holdout", "预留盲测区间至少 60 天，否则没有意义")

    out["protocol_version"] = "alpha_lab/v1"
    return out


# ─────────────────────────── 冻结 ───────────────────────────

def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def spec_sha256(spec: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest()


def freeze(spec: Dict[str, Any]) -> Dict[str, Any]:
    """返回冻结用的规范化 spec + hash（不含 manifest；manifest 由 manifest.py 补）。"""
    norm = validate_spec(spec)
    return {"spec": norm, "spec_sha256": spec_sha256(norm), "frozen_at": _now()}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ─────────────────────────── 摘要（给 agent / 前端看） ───────────────────────────

def spec_summary(spec: Dict[str, Any]) -> List[Dict[str, str]]:
    """把 spec 压成给人看的 KV 列表。"""
    u, w, s, e, b, d = (spec.get("universe") or {}, spec.get("window") or {},
                        spec.get("search") or {}, spec.get("evaluation") or {},
                        spec.get("baseline") or {}, spec.get("decision") or {})
    return [
        {"k": "引擎", "v": (lambda e, x: (
            f"{e}" if e != "factor_gpt" else
            f"factor_gpt（stock-ml）· {x.get('mode')} · iters {x.get('iters')} × batch {x.get('batch')}"
            f" · h{x.get('horizon')}"))(spec.get("engine"), spec.get("external") or {})},
        {"k": "股票池", "v": f"{u.get('codes')} 只 · 成交额≥{float(u.get('min_amount', 0)) / 1e7:.0f}千万"
                              f" · as_of {u.get('as_of')}"},
        {"k": "窗口", "v": f"{w.get('start')} ~ {w.get('end')}"},
        {"k": "切分", "v": f"训练 {float(w.get('train_ratio', 0)) * 100:.0f}%"
                            f" · 隔离 {w.get('embargo_days')} 天（≥ hold）"},
        {"k": "搜索预算", "v": f"pop {s.get('pop')} × gens {s.get('gens')}"
                               f" · max_nodes {s.get('max_nodes')}"},
        {"k": "评估", "v": f"topk {e.get('topk')} · hold {e.get('hold')}日"
                           f" · 成本 {e.get('cost_one_way_bp')}bp（敏感性 {e.get('sensitivity_bp')}）"},
        {"k": "对照", "v": f"{b.get('kind')} · 唯一预算比 {b.get('unique_budget_ratio')}"},
        {"k": "种子", "v": ", ".join(str(x) for x in spec.get("seeds") or [])},
        {"k": "判定门", "v": (
            f"跑赢随机 ≥{float(d.get('min_positive_seed_ratio', 0)) * 100:.0f}% 种子"
            + (f" · 配对差 ≥{float(d.get('min_mean_diff') or 0) * 100:+.2f}pp"
               if float(d.get('min_mean_diff') or 0) != 0 else "")
            + f" · OOS ≥{d.get('min_oos_days')}天"
            + f" · 因果 canary IC 跌幅 ≥{float(d.get('canary_ic_drop_ratio', 0)) * 100:.0f}%")},
        {"k": "预留盲测", "v": f"{spec.get('reserved_holdout', {}).get('start')} ~ "
                                f"{spec.get('reserved_holdout', {}).get('end')}（未使用）"},
    ]
