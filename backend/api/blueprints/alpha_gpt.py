# -*- coding: utf-8 -*-
"""Alpha-GPT 研究台（只读）—— 把 stock-ml 的 factor_gpt 研究产物接到 stock-classroom 前端。

设计原则：
  1. **只读**：绝不写 stock-ml 目录；只读 `output/factor_gpt/` 下的 JSON。
  2. **容错**：任何文件缺失 → `available: false` + `hint`，不 500、不空崩。
  3. **轻量**：大文件（elites 267KB、h20 detail 295KB）按需读取 + 按 mtime 缓存；
     长序列下采样后再返回（前端只画图，不需要 160 个点以上）。
  4. **诚实**：响应里始终带口径/证据等级字段；H20 前视 bug 现场检测，修没修一看就知道。

路径：`STOCK_ML_HOME`（默认 `D:\\小光工作区\\projects\\stock-ml`）
路由前缀：`/api/alpha-gpt`
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

from flask import Blueprint, request

from ..alpha_gpt_catalog import (CONCLUSIONS, DOCS, EVIDENCE_LEVELS, LOCAL_ENGINE,
                                 METRIC_DEFS, RESEARCH)
from ..envelope import err, int_arg, ok

bp = Blueprint("alpha_gpt", __name__, url_prefix="/api/alpha-gpt")

STOCK_ML_HOME = os.environ.get("STOCK_ML_HOME") or r"D:\小光工作区\projects\stock-ml"
FG_DIR = os.path.join(STOCK_ML_HOME, "output", "factor_gpt")

# ── 读取缓存：按 (路径, mtime, size) 命中，避免每次请求重复解析大 JSON ──
_CACHE: dict[str, tuple[float, str | None, object]] = {}
_CACHE_MAX = 24          # 最多缓存 24 个文件（elites × 6 + 若干评估文件，够用）


def _fg(*parts: str) -> str:
    return os.path.join(FG_DIR, *parts)


def _stat(path: str) -> dict:
    try:
        st = os.stat(path)
        age_h = (time.time() - st.st_mtime) / 3600.0
        return {
            "path": os.path.relpath(path, STOCK_ML_HOME).replace("\\", "/"),
            "exists": True,
            "size_kb": round(st.st_size / 1024, 1),
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "age_hours": round(age_h, 1),
        }
    except OSError:
        return {
            "path": os.path.relpath(path, STOCK_ML_HOME).replace("\\", "/"),
            "exists": False, "size_kb": 0, "mtime": None, "age_hours": None,
        }


def _read_json(path: str):
    """读 JSON（带 mtime 缓存）。失败返回 None 并记录原因。"""
    st = _stat(path)
    if not st["exists"]:
        return None
    try:
        real = os.stat(path)
        key = path
        cached = _CACHE.get(key)
        sig = (real.st_mtime, str(real.st_size))
        if cached and cached[0] == real.st_mtime and cached[1] == sig[1]:
            return cached[2]
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = (real.st_mtime, sig[1], data)
        return data
    except (OSError, ValueError):
        return None


def _missing(what: str, path: str):
    st = _stat(path)
    return ok({"available": False, "hint": f"{what} 尚未生成或不可读", "artifact": st})


def _downsample(seq: list, max_n: int = 200) -> list:
    """等间隔下采样：**恰好** max_n 个点，且保留首尾（形状不失真）。"""
    n = len(seq)
    if n <= max_n:
        return seq
    if max_n <= 1:
        return [seq[-1]]
    idx = [round(i * (n - 1) / (max_n - 1)) for i in range(max_n)]
    return [seq[i] for i in idx]


def _f(v, digits: int = 4):
    """安全浮点（None/NaN/字符串 → None）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x or x in (float("inf"), float("-inf")):
        return None
    return round(x, digits)


# ─────────────────────────── 元信息 ───────────────────────────

@bp.route("/health", methods=["GET"])
def health():
    """数据源健康度：stock-ml 目录是否可读 + 关键产物是否存在 + 新鲜度。"""
    seeds = _elite_seeds()
    arts = {
        "elites": {s: _stat(_fg(s, "elites.json")) for s in seeds},
        "train_log": {s: _stat(_fg(s, "train_log.json")) for s in seeds},
        "eval_summary": _stat(_fg("eval", "summary.json")),
        "eval_compare": _stat(_fg("eval_p1", "compare.json")),
        "eval_budget_curve": _stat(_fg("eval_p1", "budget_curve.json")),
        "eval_horizon": _stat(_fg("eval_p1", "horizon_experiment.json")),
        "eval_horizon_robust": _stat(_fg("eval_p1", "horizon_robustness.json")),
        "eval_diagnosis": _stat(_fg("eval", "factor_diagnosis.json")),
        "eval_neutralize": _stat(_fg("eval", "neutralize.json")),
        "eval_portfolio": _stat(_fg("eval", "portfolio.json")),
        "audit_summary": _stat(_fg("audit", "summary.json")),
        "h20_detail": _stat(_fg("eval_p1", "h20_strategy_detail.json")),
        "h20_holdings": _stat(_fg("eval_p1", "h20_holdings.json")),
        "h20_tradability": _stat(_fg("eval_p1", "h20_tradability.json")),
        "ml_baseline": _stat(_fg("eval_p1", "ml_baseline.json")),
        "search_analysis": _stat(_fg("eval_p1", "search_analysis.json")),
        "h20_stage1": _stat(_fg("eval_p1", "compare_h20_stage1.json")),
        "h20_stage2": _stat(_fg("eval_p1", "compare_h20_stage2.json")),
    }
    roots_ok = os.path.isdir(FG_DIR)
    return ok({
        "stock_ml_home": STOCK_ML_HOME,
        "factor_gpt_dir": FG_DIR,
        "readable": roots_ok,
        "hint": None if roots_ok else "未找到 output/factor_gpt：请确认 STOCK_ML_HOME 或先跑 factor_gpt",
        "seeds": seeds,
        "artifacts": arts,
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


@bp.route("/status", methods=["GET"])
def status():
    """研究状态与结论（来自人工维护的目录模块，不是自动推断）。"""
    health_data = {
        "elites_seeds": len(_elite_seeds()),
        "factor_gpt_readable": os.path.isdir(FG_DIR),
    }
    return ok({
        "research": RESEARCH,
        "conclusions": CONCLUSIONS,
        "docs": DOCS,
        "local_engine": LOCAL_ENGINE,
        "evidence_levels": EVIDENCE_LEVELS,
        "metric_defs": METRIC_DEFS,
        "health": health_data,
    })


# ─────────────────────────── 精英因子库 ───────────────────────────

def _default_seed(seeds: list[str]) -> str:
    """默认展示的种子：优先 H20 的 400-iter 基线，否则取目录名最后一个。"""
    for prefer in ("seed7_h20", "seed2026_h20", "seed3407_h20"):
        if prefer in seeds:
            return prefer
    return seeds[-1]


def _elite_seeds() -> list[str]:
    """扫描 output/factor_gpt/*/elites.json，按目录名排序（seed7, seed2026, ...）。"""
    if not os.path.isdir(FG_DIR):
        return []
    out = []
    for name in sorted(os.listdir(FG_DIR)):
        p = os.path.join(FG_DIR, name, "elites.json")
        if os.path.isfile(p):
            out.append(name)
    return out


def _normalize_elite(seed: str, idx: int, rec: dict) -> dict:
    return {
        "id": f"{seed}:{idx}",
        "seed": seed,
        "rank": idx + 1,
        "formula": rec.get("formula"),
        "reward": _f(rec.get("reward"), 4),
        "ic": _f(rec.get("ic"), 5),
        "ic_std": _f(rec.get("ic_std"), 5),
        "icir": _f(rec.get("icir"), 4),
        "ic_raw": _f(rec.get("ic_raw"), 5),
        "icir_raw": _f(rec.get("icir_raw"), 4),
        "long": _f(rec.get("long"), 4),
        "long_win": _f(rec.get("long_win"), 4),
        "turnover": _f(rec.get("turnover"), 4),
        "coverage": _f(rec.get("coverage"), 4),
        "unique": _f(rec.get("unique"), 4),
        "seg_min": _f(rec.get("seg_min"), 4),
        "orient": _f(rec.get("orient"), 1),
        "n_days": rec.get("n_days"),
        "status": rec.get("status"),
        "len": rec.get("len"),
        "max_sim": _f(rec.get("max_sim"), 4),
        "tokens": rec.get("tokens"),
    }



def sample_random_excess(summary: dict):
    """随机基线 Top20 的测试段超额中位数（eval/summary.json 的 random.picked）。"""
    picked = ((summary.get("random") or {}).get("picked")) or []
    vals = []
    for p in picked:
        v = ((p or {}).get("test") or {}).get("excess")
        if isinstance(v, (int, float)):
            vals.append(float(v))
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def _calibration(seed: str) -> dict | None:
    """样本内 → 样本外 的对照条：把"因子库里这些漂亮指标"和"测试段真实结果"并排放。

    数据来源：
      · 搜索段中位指标：当前 seed 的 elites.json（即因子库展示的那批数）
      · 验证段 / 测试段：eval/summary.json（seed 7 的 5 日评估口径；随机基线同口径）
    说明：验证段指标来自与训练不同的时段，但仍在"已用于研究决策"的区间内；
          测试段 2024–2026 也已污染，只是这里仍作为"最接近样本外"的参照。
    """
    base = None
    # 当前 seed 直接映射到评估 seed（seed7_h20 → 7 等）
    m = re.match(r"seed(\d+)", seed)
    eval_seed = m.group(1) if m else None
    summary = _read_json(_fg("eval", "summary.json"))
    if isinstance(summary, dict) and eval_seed and eval_seed in (summary.get("seeds") or {}):
        es = summary["seeds"][eval_seed]
        picked = es.get("picked") or []

        def _median(path: str):
            vals = []
            for p in picked:
                cur = p
                for k in path.split("."):
                    cur = (cur or {}).get(k) if isinstance(cur, dict) else None
                if isinstance(cur, (int, float)):
                    vals.append(float(cur))
            if not vals:
                return None
            vals.sort()
            n = len(vals)
            return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

        rnd = (summary.get("random") or {}).get("picked") or []

        def _rmedian(key: str):
            vals = []
            for p in rnd:
                v = ((p or {}).get("valid") or {}).get(key)
                if isinstance(v, (int, float)):
                    vals.append(float(v))
            if not vals:
                return None
            vals.sort()
            n2 = len(vals)
            return vals[n2 // 2] if n2 % 2 else (vals[n2 // 2 - 1] + vals[n2 // 2]) / 2
        base = {
            "eval_seed": eval_seed,
            "n_picked": len(picked),
            "validation": {
                "ic_median": _f(_median("valid.ic"), 5),
                "icir_median": _f(_median("valid.icir"), 4),
                "excess_z_median": _f(_median("valid.long"), 4),
                "daily_win_median": _f(_median("valid.long_win"), 4),
            },
            "test": {
                "ann_median": _f(_median("test.ann"), 4),
                "excess_median": _f(_median("test.excess"), 4),
                "mdd_median": _f(_median("test.mdd"), 4),
                "beat_bench": _f(es.get("test_beat_bench"), 4),
            },
            "random_baseline": {
                "validation_ic_median": _f(_rmedian("ic"), 5),
                "validation_daily_win_median": _f(_rmedian("long_win"), 4),
                "test_excess_median": _f(_f(sample_random_excess(summary)), 4),
                "beat_bench": _f((summary.get("random") or {}).get("beat_bench"), 4),
            },
            "note": (
                "左边是因子库同款指标（搜索段样本内）；中间是验证段；右边是测试段。"
                "注意：验证段日胜率 67.6% 看着很好，但随机基线在验证段的日胜率也有 66.7%；"
                "而测试段 GPT 组合的 beat_bench = 0/20，随机基线 55%。"
            ),
        }

    # 搜索段中位数：来自 elites.json（与因子库展示的数同源）
    raw = _read_json(_fg(seed, "elites.json"))
    if isinstance(raw, list) and raw:
        def med(key):
            vs = sorted(float(r[key]) for r in raw
                        if isinstance(r.get(key), (int, float)))
            if not vs:
                return None
            n = len(vs)
            return vs[n // 2] if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2
        search = {
            "n": len(raw),
            "ic_median": _f(med("ic"), 5),
            "icir_median": _f(med("icir"), 4),
            "excess_z_median": _f(med("long"), 4),
            "daily_win_median": _f(med("long_win"), 4),
            "turnover_median": _f(med("turnover"), 4),
        }
    else:
        search = None

    if not search and not base:
        return None
    return {
        "search_segment": search,
        "out_of_sample": base,
        "warnings": [
            "「日胜率」= Top10% 组合当天跑赢同池等权基准的天数占比，基准线≈50%，不是赚钱概率。",
            "「超额z」= 标准化超额（除以当日横截面离散度），0.09 是 0.09 个标准差，不是 +9%。",
            "上表全部来自搜索段（2010–2020），属样本内；测试段同批因子的结果是负超额。",
        ],
    }


# 排序取值器（返回数值或 None）。方向在排序时内建，None 永远排最后。
_SORT_GETTERS = {
    "reward": lambda r: r["reward"],
    "ic": lambda r: r["ic"],
    "icir": lambda r: r["icir"],
    "long": lambda r: r["long"],
    "long_win": lambda r: r["long_win"],
    "turnover": lambda r: r["turnover"],
    "coverage": lambda r: r["coverage"],
    "seg_min": lambda r: r["seg_min"],
    "len": lambda r: r["len"],
}


@bp.route("/elites", methods=["GET"])
def elites():
    """精英因子查询：seed / 搜索 / 过滤 / 排序 / 分页。

    query: seed, q, sort(reward|ic|icir|long|long_win|turnover|coverage|seg_min|len),
           order(desc|asc), limit(1-400), offset, min_ic, max_turnover, min_coverage,
           status(ok|...), max_len
    """
    seeds = _elite_seeds()
    if not seeds:
        return _missing("精英因子库", _fg("seed7_h20", "elites.json"))

    seed = request.args.get("seed") or _default_seed(seeds)
    if seed not in seeds:
        return err(404, "unknown_seed", f"没有种子 {seed} 的 elites.json，可选：{', '.join(seeds)}")
    raw = _read_json(_fg(seed, "elites.json"))
    if not isinstance(raw, list):
        return _missing("精英因子库", _fg(seed, "elites.json"))

    rows = [_normalize_elite(seed, i, r) for i, r in enumerate(raw)]
    total = len(rows)

    # 过滤
    q = (request.args.get("q") or "").strip().lower()
    status_f = (request.args.get("status") or "").strip()
    min_ic = request.args.get("min_ic")
    max_turnover = request.args.get("max_turnover")
    min_coverage = request.args.get("min_coverage")
    max_len = request.args.get("max_len")

    def keep(r: dict) -> bool:
        if q and q not in (r["formula"] or "").lower():
            return False
        if status_f and r["status"] != status_f:
            return False
        try:
            if min_ic not in (None, "") and abs(r["ic"] or 0) < float(min_ic):
                return False
            if max_turnover not in (None, "") and (r["turnover"] or 0) > float(max_turnover):
                return False
            if min_coverage not in (None, "") and (r["coverage"] or 0) < float(min_coverage):
                return False
            if max_len not in (None, "") and (r["len"] or 0) > int(max_len):
                return False
        except (TypeError, ValueError):
            return True
        return True

    filtered = [r for r in rows if keep(r)]
    sort_key = request.args.get("sort") or "reward"
    order = (request.args.get("order") or "desc").lower()
    desc = order != "asc"
    getter = _SORT_GETTERS.get(sort_key, _SORT_GETTERS["reward"])

    def _key(r: dict):
        v = getter(r)
        if v is None:
            return (1, 0.0)                     # None 永远排最后（升/降序都一样）
        return (0, -float(v) if desc else float(v))

    filtered.sort(key=_key)

    limit = int_arg(request.args.get("limit"), 50, 1, 400)
    offset = int_arg(request.args.get("offset"), 0, 0, 100_000)
    page = filtered[offset:offset + limit]

    # facets（在**过滤前**统计，便于前端显示"全库分布"）
    from collections import Counter
    facets = {
        "seeds": {s: sum(1 for r in rows) if s == seed else None for s in seeds},
        "len": dict(sorted(Counter(r["len"] for r in rows).items())),
        "status": dict(Counter(r["status"] for r in rows)),
        "orient": dict(Counter(str(r["orient"]) for r in rows)),
    }
    # 各 seed 的总数（轻量：只看长度，不解析内容？需要解析——改为按需统计）
    for s in seeds:
        if s == seed:
            facets["seeds"][s] = total
            continue
        data = _read_json(_fg(s, "elites.json"))
        facets["seeds"][s] = len(data) if isinstance(data, list) else None

    return ok({
        "available": True,
        "seed": seed,
        "seeds": seeds,
        "calibration": _calibration(seed),
        "metric_defs": METRIC_DEFS,
        "artifact": _stat(_fg(seed, "elites.json")),
        "total": total,
        "filtered": len(filtered),
        "offset": offset,
        "limit": limit,
        "sort": sort_key,
        "order": order,
        "facets": facets,
        "items": page,
    })


@bp.route("/elite", methods=["GET"])
def elite_detail():
    """单个精英因子详情（含同 seed 前若干名的对照，便于看"它的邻居多强"）。"""
    seeds = _elite_seeds()
    seed = request.args.get("seed") or (_default_seed(seeds) if seeds else "")
    rid = request.args.get("id") or ""
    if not seed or seed not in seeds:
        return err(404, "unknown_seed", f"未知种子 {seed}")
    raw = _read_json(_fg(seed, "elites.json"))
    if not isinstance(raw, list):
        return _missing("精英因子库", _fg(seed, "elites.json"))
    try:
        idx = int(rid.split(":")[-1]) if ":" in rid else int(rid)
    except (TypeError, ValueError):
        return err(400, "bad_id", "id 形如 seed7_h20:12 或 12")
    if idx < 0 or idx >= len(raw):
        return err(404, "not_found", f"索引越界（0-{len(raw) - 1}）")
    rec = _normalize_elite(seed, idx, raw[idx])
    # 邻居：按 reward 排名前后各 3 个
    ranked = sorted(range(len(raw)), key=lambda i: -(raw[i].get("reward") or 0))
    pos = ranked.index(idx)
    neigh = []
    for j in ranked[max(0, pos - 3):pos] + ranked[pos + 1:pos + 4]:
        n = _normalize_elite(seed, j, raw[j])
        neigh.append({"id": n["id"], "rank": n["rank"], "reward": n["reward"],
                      "ic": n["ic"], "formula": n["formula"]})
    return ok({
        "available": True,
        "seed": seed,
        "record": rec,
        "reward_rank": pos + 1,
        "total": len(raw),
        "neighbors": neigh,
        "artifact": _stat(_fg(seed, "elites.json")),
    })


# ─────────────────────────── 搜索诊断 ───────────────────────────

def _log_seeds() -> list[str]:
    """有 train_log.json 的种子目录（与 elites 可能不同步，各自扫描）。"""
    if not os.path.isdir(FG_DIR):
        return []
    return [n for n in sorted(os.listdir(FG_DIR))
            if os.path.isfile(os.path.join(FG_DIR, n, "train_log.json"))]


@bp.route("/train-log", methods=["GET"])
def train_log():
    """搜索训练曲线（reward / IC / ICIR / 每轮新增与精英数）。"""
    all_seeds = _log_seeds()
    seeds = _elite_seeds()
    seed = request.args.get("seed") or (_default_seed(seeds) if seeds else "")
    if seed not in all_seeds and all_seeds:
        seed = all_seeds[-1]
    path = _fg(seed, "train_log.json")
    raw = _read_json(path)
    if not isinstance(raw, list):
        return _missing("训练日志", path)
    max_points = int_arg(request.args.get("points"), 160, 20, 400)
    picked = _downsample(raw, max_points)
    points = [{
        "iter": r.get("iter"),
        "reward_mean": _f(r.get("reward_mean"), 4),
        "reward_max": _f(r.get("reward_max"), 4),
        "best_reward": _f(r.get("best_reward"), 4),
        "best_ic": _f(r.get("best_ic"), 5),
        "best_icir": _f(r.get("best_icir"), 4),
        "n_new": r.get("n_new"),
        "n_elite": r.get("n_elite"),
        "replay": r.get("replay"),
        "sec": _f(r.get("sec"), 2),
        "best_formula": r.get("best_formula"),
    } for r in picked]
    last = raw[-1] if raw else {}
    return ok({
        "available": True,
        "seed": seed,
        "seeds": all_seeds,
        "n_iters": len(raw),
        "downsampled": len(points),
        "final": {
            "iter": last.get("iter"),
            "best_reward": _f(last.get("best_reward"), 4),
            "best_ic": _f(last.get("best_ic"), 5),
            "best_icir": _f(last.get("best_icir"), 4),
            "best_formula": last.get("best_formula"),
            "elapsed_sec": _f(last.get("sec"), 1),
        },
        "points": points,
        "artifact": _stat(path),
    })


@bp.route("/search-analysis", methods=["GET"])
def search_analysis():
    """搜索质量：唯一率 / 熵 / 族数 / 随机基线方向检验。"""
    path = _fg("eval_p1", "search_analysis.json")
    d = _read_json(path)
    if not isinstance(d, dict):
        return _missing("搜索分析", path)
    seeds = {k: v for k, v in d.items() if isinstance(v, dict) and "unique_rate" in v}
    return ok({
        "available": True,
        "seeds": seeds,
        "bh_direction": d.get("bh_direction"),
        "artifact": _stat(path),
    })


# ─────────────────────── GPT vs 随机对照 ───────────────────────

def _seed_block(seed: str, gpt: dict, random: dict) -> dict:
    def metrics(x: dict):
        m = (x or {}).get("metrics") or {}
        return {
            "ann": _f(m.get("ann"), 4),
            "bench": _f(m.get("bench"), 4),
            "excess": _f(m.get("excess"), 4),
            "sharpe": _f(m.get("sharpe"), 4),
            "n": m.get("n"),
        }
    return {"seed": seed, "gpt": metrics(gpt), "random": metrics(random),
            "gpt_formulas": (gpt or {}).get("formulas") or [],
            "random_formulas": (random or {}).get("formulas") or []}


@bp.route("/compare", methods=["GET"])
def compare():
    """GPT vs 随机搜索：配对检验、分年、预算曲线、ML 基线。"""
    cmp_path = _fg("eval_p1", "compare.json")
    d = _read_json(cmp_path)
    budget = _read_json(_fg("eval_p1", "budget_curve.json")) or {}
    ml = _read_json(_fg("eval_p1", "ml_baseline.json")) or {}
    legacy = _read_json(_fg("eval", "summary.json")) or {}
    if not isinstance(d, dict) or not d.get("gpt"):
        return _missing("GPT vs 随机对照", cmp_path)

    seeds = [s for s in d.get("gpt", {}) if s in (d.get("random") or {})]
    blocks = [_seed_block(s, d["gpt"].get(s, {}), d["random"].get(s, {})) for s in seeds]

    pairs = {}
    for s in seeds:
        p = (d.get("pairs") or {}).get(s) or {}
        pairs[s] = {
            "mean_diff": _f(p.get("mean_diff"), 6),
            "ci_low": _f(p.get("ci_low"), 6),
            "ci_high": _f(p.get("ci_high"), 6),
            "win_rate": _f(p.get("win_rate"), 4),
            "n_periods": p.get("n_periods"),
            "gpt_better": (p.get("mean_diff") or 0) > 0,
            "significant": bool(p.get("ci_low") is not None and p.get("ci_high") is not None
                                and (p["ci_low"] > 0 or p["ci_high"] < 0)),
        }

    # 分年：by_year[year][seed] = {gpt:{...}, random:{...}}
    by_year = []
    for year, per_seed in sorted((d.get("by_year") or {}).items()):
        if not isinstance(per_seed, dict):
            continue
        row = {"year": year, "seeds": {}}
        for s, blk in per_seed.items():
            if isinstance(blk, dict):
                row["seeds"][s] = {
                    "gpt": {k: _f(v, 4) for k, v in (blk.get("gpt") or {}).items()},
                    "random": {k: _f(v, 4) for k, v in (blk.get("random") or {}).items()},
                }
        by_year.append(row)

    # H20 阶段对照（stage1 / stage2）
    def h20_stage(fname: str):
        raw = _read_json(_fg("eval_p1", fname)) or {}
        out = {}
        for s, blk in raw.items():
            if not isinstance(blk, dict):
                continue
            costs = blk.get("costs") or {}
            out[s] = {
                "gpt_budget": blk.get("gpt_budget"),
                "random_budget": blk.get("random_budget"),
                "costs": {str(k): {
                    "gpt_excess": _f((v or {}).get("gpt_excess"), 4)
                    if isinstance(v, dict) else None,
                    "random_excess": _f((v or {}).get("random_excess"), 4)
                    if isinstance(v, dict) else None,
                    "gpt": {kk: _f(vv, 4) for kk, vv in (v or {}).get("gpt", {}).items()}
                    if isinstance(v, dict) else None,
                    "random": {kk: _f(vv, 4) for kk, vv in (v or {}).get("random", {}).items()}
                    if isinstance(v, dict) else None,
                } for k, v in costs.items()},
                "gpt_picked": blk.get("gpt_picked") or [],
                "random_picked": blk.get("random_picked") or [],
            }
        return out

    return ok({
        "available": True,
        "n_seeds": len(seeds),
        "blocks": blocks,
        "pairs": pairs,
        "by_year": by_year,
        "budget_curve": budget.get("rows") or [],
        "budget_curve_n_max": budget.get("n_max"),
        "ml_baseline": ml.get("results") or {},
        "ml_train_n": ml.get("n_train"),
        "legacy_eval": {
            "summary": legacy.get("summary") or {},
            "random": {k: v for k, v in (legacy.get("random") or {}).items()
                       if not isinstance(v, list)},
            "note": "eval/summary.json 是 5 日切分的旧评估，仅供追溯",
        },
        "h20_stage1": h20_stage("compare_h20_stage1.json"),
        "h20_stage2": h20_stage("compare_h20_stage2.json"),
        "artifacts": {
            "compare": _stat(cmp_path),
            "budget_curve": _stat(_fg("eval_p1", "budget_curve.json")),
            "ml_baseline": _stat(_fg("eval_p1", "ml_baseline.json")),
        },
    })


# ─────────────────────── 持有期与 H20 组合 ───────────────────────

@bp.route("/horizon", methods=["GET"])
def horizon():
    """持有期实验：信号衰减、分组收益、成本敏感性、错位检验、稳健性。"""
    path = _fg("eval_p1", "horizon_experiment.json")
    d = _read_json(path)
    rob = _read_json(_fg("eval_p1", "horizon_robustness.json")) or {}
    if not isinstance(d, dict):
        return _missing("持有期实验", path)

    cost_rows = []
    for key, v in sorted((d.get("cost") or {}).items()):
        if not isinstance(v, dict):
            continue
        cost_rows.append({
            "key": key,
            "hold": v.get("hold"),
            "cost": _f(v.get("cost"), 4),
            "n": v.get("n"),
            "ann_net": _f(v.get("ann_net"), 4),
            "ann_gross": _f(v.get("ann_gross"), 4),
            "bench": _f(v.get("bench"), 4),
            "excess_net": _f(v.get("excess_net"), 4),
            "excess_gross": _f(v.get("excess_gross"), 4),
            "sharpe": _f(v.get("sharpe"), 4),
            "mdd": _f(v.get("mdd"), 4),
            "turnover": _f(v.get("turnover"), 4),
            "ann_cost": _f(v.get("ann_cost"), 4),
        })

    # bootstrap 逐持有期单列出来，前端用它判断"正超额是否显著"
    bootstrap = {}
    for h in ("y5", "y10", "y20"):
        b = (rob.get(h) or {}).get("bootstrap") if isinstance(rob, dict) else None
        if isinstance(b, dict):
            bootstrap[h] = {
                "mean": _f(b.get("mean"), 6),
                "ci_low": _f(b.get("ci_low"), 6),
                "ci_high": _f(b.get("ci_high"), 6),
                "win": _f(b.get("win"), 4),
                "significant": bool(
                    b.get("ci_low") is not None and b.get("ci_high") is not None
                    and (b["ci_low"] > 0 or b["ci_high"] < 0)
                ),
            }

    return ok({
        "available": True,
        "signal_decay": d.get("signal_decay") or {},
        "group": d.get("group") or {},
        "backtest": d.get("backtest") or {},
        "cost": cost_rows,
        "stagger": d.get("stagger") or {},
        # stagger 的 amm 口径把 h 日收益当每日收益复利 → 年化数值不可引用，只作方向参考
        "stagger_note": {
            "valid": False,
            "reason": (
                "该实验把 h 日持有收益当作每日收益逐日复利再年化，"
                "会得到 1000%+ 级别的荒谬年化值；数值不可引用，只能作为方向旁证。"
            ),
            "source": "horizon_experiment.py · run_hold_daily + stagger 段",
        },
        "bootstrap": bootstrap,
        "horizon_ic_rank_corr": d.get("horizon_ic_rank_corr") or {},
        "robustness": rob,
        "artifacts": {
            "horizon": _stat(path),
            "robustness": _stat(_fg("eval_p1", "horizon_robustness.json")),
        },
    })


_BUG_LINE = re.compile(r"hist\s*=\s*ic\[[^\]]*\]")
_FIX_LINE = re.compile(r"hist\s*=\s*hist_slice\(|hist\s*=\s*ic\[.*HOLD|hist\s*=\s*ic\[.*LAG")


def _h20_bug_state() -> dict:
    """现场检测 H20 前视 bug 状态。

    判定优先级（从上到下，谁先有结论用谁）：
      1. **产物 config.lookahead_fixed**（最权威 —— 数据是不是在修复后算出来的）
      2. 代码里是否已把 IC 历史按持有期滞后（兼容旧 `hist = ic[...]` 与新 `hist_slice(...)`）
      3. 都拿不到 → unknown（前端按"不可引用"处理）
    """
    cfg = (_read_json(_fg("eval_p1", "h20_strategy_detail.json")) or {}).get("config") or {}
    detail_art = _stat(_fg("eval_p1", "h20_strategy_detail.json"))
    src_path = os.path.join(STOCK_ML_HOME, "project", "linglai", "factor_gpt", "h20_strategy.py")
    src_art = _stat(src_path)

    base = {
        "artifact": detail_art,
        "source": src_art,
        "config": {
            "lookahead_fixed": cfg.get("lookahead_fixed"),
            "ic_lag": cfg.get("ic_lag"),
            "effective_lag": cfg.get("effective_lag"),
            "ic_scope": cfg.get("ic_scope"),
            "drop_label_filter": cfg.get("drop_label_filter"),
        },
        "expected_fix": "hist = ic[:, max(0, i - WINDOW - LAG):max(0, i - LAG)]，LAG = HOLD",
    }

    code_state = {"known": False, "fixed": None}
    if src_art["exists"]:
        try:
            text = open(src_path, encoding="utf-8").read()
            if _FIX_LINE.search(text):
                code_state = {"known": True, "fixed": True}
            elif _BUG_LINE.search(text):
                bad = _BUG_LINE.search(text).group(0)
                code_state = {"known": True, "fixed": False, "line": bad}
        except OSError:
            pass

    artifact_fixed = cfg.get("lookahead_fixed")
    if artifact_fixed is not None:
        fixed = bool(artifact_fixed)
        return {
            **base,
            "known": True,
            "present": not fixed,
            "fixed": fixed,
            "evidence": "artifact_config",
            "present_label": ("已修复（数据为修复后重跑）" if fixed
                              else "未修复（数据含前视）"),
            "code": code_state,
        }
    if code_state["fixed"] is not None:
        return {
            **base,
            "known": True,
            "present": not code_state["fixed"],
            "fixed": code_state["fixed"],
            "evidence": "source_code",
            "present_label": ("代码已修复（但产物可能是旧的，需重跑确认）"
                              if code_state["fixed"] else "未修复（前视存在）"),
            "code": code_state,
        }
    return {
        **base,
        "known": False,
        "present": None,
        "fixed": None,
        "evidence": "none",
        "hint": "既没有 config.lookahead_fixed，也认不出代码结构；按「不可引用」处理",
        "code": code_state,
    }


def _h20_before_fix() -> dict | None:
    """修复前的指标（上游保留了可复现 bug 的产物）。用于展示"前视贡献了多少假超额"。"""
    for name in ("h20_strategy_detail_reproduce_bug.json",
                 "h20_strategy_detail_BUGGY_lookahead.json"):
        d = _read_json(_fg("eval_p1", name))
        if isinstance(d, dict) and isinstance(d.get("metrics"), dict):
            return {
                "source": f"output/factor_gpt/eval_p1/{name}",
                "config": {k: v for k, v in (d.get("config") or {}).items()
                           if k in ("lookahead_fixed", "ic_lag", "ic_scope")},
                "metrics": {k: _f(v, 4) for k, v in d["metrics"].items()},
            }
    return None


@bp.route("/h20", methods=["GET"])
def h20():
    """H20 基础因子组合：配置、指标、逐期明细、持仓结构、可交易性 + 前视 bug 现场检测。"""
    detail_path = _fg("eval_p1", "h20_strategy_detail.json")
    d = _read_json(detail_path)
    hold = _read_json(_fg("eval_p1", "h20_holdings.json")) or {}
    trad = _read_json(_fg("eval_p1", "h20_tradability.json")) or {}
    if not isinstance(d, dict):
        return _missing("H20 组合明细", detail_path)

    rows = d.get("rows") or []
    # 逐期：只保留画图/表格必需字段，top_codes 只留前 8 个
    periods = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        periods.append({
            "date": r.get("date"),
            "ret_gross": _f(r.get("ret_gross"), 4),
            "ret_net": _f(r.get("ret_net"), 4),
            "bench": _f(r.get("bench"), 4),
            "turnover": _f(r.get("turnover"), 4),
            "n_hold": r.get("n_hold"),
            "top_codes": (r.get("top_codes") or [])[:8],
        })
    # 净值曲线（复利；从 1 起）
    nav, bnav, g = [], [], 1.0
    b0 = 1.0
    for r in periods:
        g *= 1.0 + (r["ret_net"] or 0.0)
        b0 *= 1.0 + (r["bench"] or 0.0)
        nav.append(round(g, 5))
        bnav.append(round(b0, 5))

    cur_metrics = {k: _f(v, 4) for k, v in (d.get("metrics") or {}).items()}
    before = _h20_before_fix()
    before_metrics = (before or {}).get("metrics") or {}
    delta = None
    if before_metrics.get("excess") is not None and cur_metrics.get("excess") is not None:
        delta = {
            "excess_before": before_metrics["excess"],
            "excess_after": cur_metrics["excess"],
            "lookahead_contribution": round(before_metrics["excess"] - cur_metrics["excess"], 4),
            "note": "差值 = 前视 bug 制造的虚假超额（修复前 − 修复后）",
        }

    return ok({
        "available": True,
        "config": d.get("config") or {},
        "metrics": cur_metrics,
        "metrics_before_fix": before,
        "fix_delta": delta,
        "lookahead_bug": _h20_bug_state(),
        "periods": periods,
        "nav": nav,
        "bench_nav": bnav,
        "holdings": {
            "periods": hold.get("periods") or [],
            "top_held": (hold.get("top_held") or [])[:20],
        },
        "tradability": trad,
        "artifacts": {
            "detail": _stat(detail_path),
            "holdings": _stat(_fg("eval_p1", "h20_holdings.json")),
            "tradability": _stat(_fg("eval_p1", "h20_tradability.json")),
        },
    })


# ─────────────────────────── 数据审计 ───────────────────────────

@bp.route("/audit", methods=["GET"])
def audit():
    """数据审计：异常总数/比例、按 flag、按年份、异常最多的代码、标签异常。"""
    path = _fg("audit", "summary.json")
    d = _read_json(path)
    if not isinstance(d, dict):
        return _missing("数据审计", path)

    def norm_flags(raw: dict) -> list:
        # 原始 key 形如 "first_day;" / "jump;level_shift;" —— 拆开并求和
        agg: dict[str, int] = {}
        for k, v in (raw or {}).items():
            for part in str(k).split(";"):
                part = part.strip()
                if part:
                    agg[part] = agg.get(part, 0) + int(v or 0)
        return [{"flag": k, "count": v} for k, v in sorted(agg.items(), key=lambda x: -x[1])]

    return ok({
        "available": True,
        "n_rows": d.get("n_rows"),
        "n_codes": d.get("n_codes"),
        "n_anomalies": d.get("n_anomalies"),
        "anomaly_rate": _f(d.get("anomaly_rate"), 8),
        "by_flag": norm_flags(d.get("by_flag") or {}),
        "by_year": [{"year": k, "count": v}
                    for k, v in sorted((d.get("by_year") or {}).items())],
        "top_codes": [{"code": k, "count": v}
                      for k, v in (d.get("top_codes") or {}).items()],
        "n_label_anomalies": d.get("n_label_anomalies"),
        "artifact": _stat(path),
        "caveat": "异常只作筛查标记，不自动剔除；处理口径见 FACTOR_GPT_DATA_AUDIT_PLAN.md",
    })


@bp.route("/diagnosis", methods=["GET"])
def diagnosis():
    """因子诊断：验证段 → 测试段的 IC 迁移（Spearman）、因子表、中性化前后对照。"""
    dpath = _fg("eval", "factor_diagnosis.json")
    d = _read_json(dpath)
    neu_path = _fg("eval", "neutralize.json")
    neu = _read_json(neu_path) or {}
    if not isinstance(d, dict):
        return _missing("因子诊断", dpath)
    rows = d.get("rows") or []
    return ok({
        "available": True,
        "spearman_valid_test_ic": _f(d.get("spearman_valid_test_ic"), 5),
        "spearman_valid_reward_test_excess": _f(d.get("spearman_valid_reward_test_excess"), 5),
        "n_factors": len(rows),
        "rows": [{
            "factor": r.get("factor"),
            "valid_ic": _f(r.get("valid_ic"), 5),
            "valid_icir": _f(r.get("valid_icir"), 4),
            "valid_reward": _f(r.get("valid_reward"), 4),
            "valid_orient": _f(r.get("valid_orient"), 1),
            "test_ic": _f(r.get("test_ic"), 5),
            "test_icir": _f(r.get("test_icir"), 4),
            "test_ic_oriented": _f(r.get("test_ic_oriented"), 5),
            "test_ann": _f(r.get("test_ann"), 4),
            "test_excess": _f(r.get("test_excess"), 4),
            "test_sharpe": _f(r.get("test_sharpe"), 4),
            "test_mdd": _f(r.get("test_mdd"), 4),
        } for r in rows],
        "neutralize": {
            "style_names": neu.get("style_names") or [],
            "single_summary": {k: _f(v, 4) for k, v in (neu.get("single_summary") or {}).items()},
            "gpt_summary": {k: _f(v, 4) for k, v in (neu.get("gpt_summary") or {}).items()},
            "gpt_top20": [{
                "formula": g.get("formula"),
                "raw_excess": _f(g.get("raw_excess"), 4),
                "neu_excess": _f(g.get("neu_excess"), 4),
                "raw_ann": _f(g.get("raw_ann"), 4),
                "neu_ann": _f(g.get("neu_ann"), 4),
                "neu_ic": _f(g.get("neu_ic"), 5),
            } for g in (neu.get("gpt_top20") or [])],
        } if neu else {"available": False},
        "artifacts": {"diagnosis": _stat(dpath), "neutralize": _stat(neu_path)},
        "caveat": (
            "验证段 IC 能预测测试段 IC（排序能力稳定），但验证段 reward 对测试段超额的解释力弱得多 —— "
            "这正是「搜索奖励 ≠ 可交易收益」的直接证据。"
        ),
    })


@bp.route("/portfolio", methods=["GET"])
def portfolio():
    """组合窗口实验（因子组合 × 回看窗口）在 2024 / 2025–26 两段的表现。"""
    path = _fg("eval", "portfolio.json")
    d = _read_json(path)
    if not isinstance(d, dict):
        return _missing("组合实验", path)
    return ok({
        "available": True,
        "n_factors": d.get("n_factors"),
        "best_2024": d.get("best_2024") or {},
        "rows": [{
            "name": r.get("name"), "window": r.get("window"),
            "ann_2024": _f(r.get("ann_2024"), 4), "excess_2024": _f(r.get("excess_2024"), 4),
            "sharpe_2024": _f(r.get("sharpe_2024"), 4), "mdd_2024": _f(r.get("mdd_2024"), 4),
            "ann_2526": _f(r.get("ann_2526"), 4), "excess_2526": _f(r.get("excess_2526"), 4),
            "sharpe_2526": _f(r.get("sharpe_2526"), 4), "mdd_2526": _f(r.get("mdd_2526"), 4),
        } for r in (d.get("rows") or [])],
        "artifact": _stat(path),
        "caveat": "「2024 表现最好的窗口」在 2025–26 未必持续 —— 窗口选择本身是过拟合来源。",
    })
