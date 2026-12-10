# -*- coding: utf-8 -*-
"""Alpha blueprint — 因子公式挖掘（AlphaGPT 式：公式搜索 + 回测奖励）。

POST /api/alpha/mine              启动一次挖掘 (job，进度走 /api/jobs/<id>/stream)
POST /api/alpha/walkforward       启动滚动窗口验证 (job)
GET  /api/alpha/runs              历史运行列表（默认最近 20 次）
GET  /api/alpha/run/<id>          单次运行详情（含产出的公式与指标）
GET  /api/alpha/meta              可选参数与默认值（前端表单用）
"""
from __future__ import annotations

from flask import Blueprint, request

from ..envelope import ok, err, int_arg
from .. import jobman

bp = Blueprint("alpha", __name__, url_prefix="/api/alpha")

_INT_KEYS = ("codes", "pop", "gens", "max_nodes", "topk", "hold", "top", "folds",
             "train_months", "test_months", "combo")


def _payload(body: dict, kind: str) -> dict:
    p = {"kind": kind}
    for k in _INT_KEYS:
        if body.get(k) is not None:
            try:
                p[k] = int(body[k])
            except (TypeError, ValueError):
                pass
    for k in ("start", "end"):
        if body.get(k):
            p[k] = str(body[k])
    if body.get("train_ratio") is not None:
        try:
            p["train_ratio"] = float(body["train_ratio"])
        except (TypeError, ValueError):
            pass
    return p


def _runner(payload, on_progress):
    from backend.alpha import pipeline as PL
    payload = dict(payload or {})
    kind = payload.pop("kind", "mine")
    if kind == "walkforward":
        return PL.walk_forward(payload, progress=lambda ev: on_progress(ev))
    return PL.mine(payload, progress=lambda ev: on_progress(ev))


@bp.route("/meta", methods=["GET"])
def meta():
    from backend.alpha.pipeline import DEFAULTS
    from backend.alpha.panel import FEATURE_NAMES
    from backend.alpha.dsl import OPS
    return ok({"defaults": DEFAULTS, "features": list(FEATURE_NAMES),
               "operators": list(OPS.keys())})


@bp.route("/mine", methods=["POST"])
def mine():
    body = request.get_json(force=True, silent=True) or {}
    job = jobman.submit("alpha", _runner, _payload(body, "mine"))
    return ok({"job": job})


@bp.route("/walkforward", methods=["POST"])
def walkforward():
    body = request.get_json(force=True, silent=True) or {}
    job = jobman.submit("alpha", _runner, _payload(body, "walkforward"))
    return ok({"job": job})


@bp.route("/composite", methods=["GET"])
def composite():
    """固定权重因子组合的候选池（-1日反转/-5日反转/-远离60日高点/-小市值）。"""
    from backend.alpha import composite as C
    ref = request.args.get("date") or None
    top = int_arg(request.args.get("top"), 12, 1, 50)
    return ok(C.snapshot(ref, top_n=top))


@bp.route("/zoo", methods=["GET"])
def zoo():
    """因子体检榜：factor_zoo.py 产出的全量因子指标（IC/中性化/超额/分段稳定）。"""
    import json as _json
    import os as _os
    from ..paths import DATA_DIR
    path = _os.path.join(str(DATA_DIR), "factor_zoo.json")
    if not _os.path.exists(path):
        return ok({"meta": {}, "factors": [], "hint": "尚未运行 factor_zoo.py"})
    with open(path, encoding="utf-8") as f:
        data = _json.load(f)
    top = int_arg(request.args.get("top"), 200, 1, 500)
    sort = str(request.args.get("sort") or "ic")
    rows = data.get("factors") or []
    if sort == "ic_neutral":
        rows.sort(key=lambda r: -abs(float(r.get("ic_neutral") or 0)))
    elif sort == "ex_ann":
        rows.sort(key=lambda r: -float(r.get("ex_ann") or 0))
    else:
        rows.sort(key=lambda r: -abs(float(r.get("ic") or 0)))
    return ok({"meta": data.get("meta") or {}, "sort": sort, "factors": rows[:top]})


@bp.route("/composite_report", methods=["GET"])
def composite_report():
    """组合因子验证报告（composite_test.py 产出：全期指标 + 10 折样本外）。"""
    import json as _json
    import os as _os
    from ..paths import DATA_DIR
    path = _os.path.join(str(DATA_DIR), "alpha_composite.json")
    if not _os.path.exists(path):
        return ok({"meta": {}, "folds": [], "hint": "尚未运行 composite_test.py"})
    with open(path, encoding="utf-8") as f:
        return ok(_json.load(f))


@bp.route("/factor-analysis", methods=["GET"])
def factor_analysis():
    """单因子分析（Alphalens 风格）：分位组合 / 多空 / IC 衰减 / 成本敏感性。

    结果按 (factor, sign, codes, start, end, quantiles) 缓存到 data/，当天重复调用不重算。
    """
    import json as _json
    import os as _os
    from ..paths import DATA_DIR
    factor = str(request.args.get("factor") or "RET20")
    sign = float(request.args.get("sign") or 1)
    codes = int_arg(request.args.get("codes"), 300, 50, 2000)
    quantiles = int_arg(request.args.get("quantiles"), 10, 5, 20)
    start = str(request.args.get("start") or "2016-01-01")
    end = str(request.args.get("end") or "2025-12-31")
    cache = _os.path.join(str(DATA_DIR), f"factor_analysis_{factor}_{'p' if sign > 0 else 'n'}_{codes}_{quantiles}.json")
    if _os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = _json.load(f)
            if data.get("meta", {}).get("end") == end.replace("-", ""):
                return ok(data)
        except Exception:
            pass
    from backend.alpha import factor_analysis as FA
    res = FA.analyze(factor, sign, codes=codes, start=start, end=end, quantiles=quantiles)
    if res.get("error"):
        return err(400, "bad_factor", res["error"], retriable=False)
    try:
        with open(cache, "w", encoding="utf-8") as f:
            _json.dump(res, f, ensure_ascii=False)
    except Exception:
        pass
    return ok(res)


@bp.route("/paper", methods=["GET"])
def paper_portfolio_status():
    """组合纸面盘状态（K=20/H=10 中盘域，每日 1/H 分仓、单边 10bp 成本）。

    为什么有它：所有组合结论都是回测；纸面盘每天按同一规则往前跑，积累**前瞻**记录。
    """
    from ...alpha.paper_portfolio import status as _st
    tag = (request.args.get("tag") or "").strip().replace("/", "").replace("..", "")[:32]
    return ok(_st(tag))


@bp.route("/smb", methods=["GET"])
def smb():
    """规模因子（SMB）月度策略结果：主策略指标、成本曲线、多维度对比、最近持仓。"""
    import json as _json
    import os as _os
    from ..paths import DATA_DIR
    path = _os.path.join(str(DATA_DIR), "smb_result.json")
    if not _os.path.exists(path):
        return ok({"hint": "尚未生成（先运行 python -m backend.alpha.smb）"})
    with open(path, encoding="utf-8") as f:
        d = _json.load(f)
    st = d.get("strategy") or {}
    keep = {"meta": d.get("meta"), "smb": d.get("smb"), "cost_curve": d.get("cost_curve"),
            "variants": d.get("variants"), "tilt_compare": d.get("tilt_compare"),
            "benchmark": d.get("benchmark_equal_weight"),
            "summary": {"ann": st.get("ann"), "sharpe": st.get("sharpe"), "maxdd": st.get("maxdd"),
                        "month_win": st.get("month_win"), "t_stat": st.get("t_stat"),
                        "total": st.get("total"), "months": st.get("months")},
            "recent_picks": (st.get("picks") or [])[-12:],
            "years": st.get("years"),
            "comparison_no_bj": d.get("comparison_no_bj")}
    return ok(keep)


@bp.route("/allocation", methods=["GET"])
def allocation():
    """通用组合构建：多条腿（策略/ETF）→ 相关性、固定配比、自动最优配比。

    参数：legs=smb,etf:511010,etf:511260（逗号分隔）；grid=两腿网格步长。
    """
    from backend.alpha import allocation as AL
    legs = str(request.args.get("legs") or "smb,etf:511010")
    specs = [s.strip() for s in legs.split(",") if s.strip()]
    grid = float(request.args.get("grid") or 0.05)
    rolling = str(request.args.get("rolling") or "") in ("1", "true", "yes")
    window = int_arg(request.args.get("window"), 36, 12, 120)
    try:
        res = AL.build(specs, grid=grid, rolling=rolling, window=window)
    except SystemExit as e:
        return err(400, "bad_legs", str(e), retriable=False)
    except Exception as e:
        return err(500, "allocation_failed", str(e)[:200], retriable=False)
    res["available"] = AL.available_legs()
    return ok(res)


def _jump_affected() -> set:
    """历史运行里哪些用了修复前的 JUMP（时间轴全局 zscore，含前视）。

    2026-11-06 发现并修复。清单由 data/alpha_jump_affected.json 维护，
    前端据此给这些运行打「含前视算子」标签，避免旧指标被误引用。
    """
    import json as _json
    import os as _os
    from ..paths import DATA_DIR
    path = _os.path.join(str(DATA_DIR), "alpha_jump_affected.json")
    if not _os.path.exists(path):
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            d = _json.load(f)
        return set(int(x) for x in (d.get("affected_run_ids") or []))
    except Exception:
        return set()


@bp.route("/runs", methods=["GET"])
def runs():
    from backend.alpha import store
    kind = request.args.get("kind") or None
    limit = int_arg(request.args.get("limit"), 20, 1, 200)
    items = store.list_runs(limit=limit, kind=kind)
    affected = _jump_affected()
    for it in items:                       # 列表里不带大字段，减小响应
        it.pop("history", None)
        it["jump_affected"] = int(it.get("id") or 0) in affected
    return ok({"items": items})


@bp.route("/run/<int:rid>", methods=["GET"])
def run_detail(rid: int):
    from backend.alpha import store
    d = store.get_run(rid)
    if d is None:
        return err(404, "not_found", "运行不存在", retriable=False)
    return ok(d)
