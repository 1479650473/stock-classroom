# -*- coding: utf-8 -*-
"""Alpha Lab · 服务层 —— 把 spec / 冻结 / 运行 / 审计串成一次完整研究。

调用方有三类：REST 蓝图（人点按钮）、agent 工具集（对话里调）、director（自主循环）。
三者走**同一条**代码路径，保证"人跑的"和"agent 跑的"口径完全一致。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from ..api import jobman
from . import audit as AUD
from . import engines as ENG
from . import manifest as MF
from . import registry as REG
from . import runner as RUN
from . import spec as SPEC


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class LabServiceError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ─────────────────────────── 课题生命周期 ───────────────────────────

def create_study(payload: Dict[str, Any], created_by: str = "human") -> Dict[str, Any]:
    try:
        norm = SPEC.validate_spec(payload)
    except SPEC.SpecError as e:
        raise LabServiceError(e.code, e.message)
    st = REG.create_study(norm, created_by=created_by)
    REG.add_note(st["id"], f"课题创建（{created_by}）：{norm['title']}", created_by, "create")
    return REG.get_study(st["id"])  # type: ignore[return-value]


def freeze_study(study_id: int) -> Dict[str, Any]:
    st = REG.get_study(study_id, with_children=False)
    if not st:
        raise LabServiceError("not_found", f"课题 {study_id} 不存在")
    if st["state"] not in ("proposed", "frozen", "failed"):
        raise LabServiceError("bad_state", f"当前状态 {st['state']} 不能冻结")
    spec = st["spec"]
    if spec.get("engine") == "factor_gpt":
        # 外部引擎：不加载本地面板，指纹换成"档案 + 外部源码"
        man = MF.build_manifest(spec, None, None)
    else:
        # 冻结时把股票池/窗口数据也指纹化 —— 这一步约 5~30 秒（选池首次更慢）
        ctx = RUN.prepare(spec)
        man = MF.build_manifest(spec, ctx["pan"], ctx["codes"])
    sha = SPEC.spec_sha256(spec)
    REG.freeze_study(study_id, man, sha)
    wd = (man.get("data") or {}).get("window") or {}
    REG.add_note(
        study_id,
        f"冻结：spec {sha[:12]} · 股票池 {man['protocol']['universe_n']} 只 · "
        f"窗口 {wd.get('first_date')}~{wd.get('last_date')}（{wd.get('n_dates')} 日）· "
        f"特征 {man['protocol']['n_features']} 个",
        "system", "freeze")
    return REG.get_study(study_id)  # type: ignore[return-value]


def _run_and_audit(study: Dict[str, Any], progress: Optional[Callable] = None) -> Dict[str, Any]:
    """同步执行：跑 → 审计 → 落库。异常时把状态置 failed 并记账。"""
    sid = int(study["id"])
    run_id = REG.add_run(sid, "full")
    REG.set_state(sid, "running")
    try:
        result = RUN.run_study(study, progress=progress)
        REG.finish_run(run_id, "done", result)
        audit = AUD.audit_result(study["spec"], result,
                                 universe_codes=(result.get("context") or {}).get("codes"))
        REG.save_audit(sid, audit, audit["verdict"])
        agg = result.get("aggregate") or {}
        REG.set_state(sid, "audited", verdict=audit["verdict"],
                      reason=audit["reason"], finished=True)
        REG.add_note(
            sid,
            f"运行完成：GA−随机 配对差均值 "
            f"{(agg.get('ga_minus_random_mean') or 0) * 100:+.2f}pp，"
            f"种子胜率 {agg.get('ga_wins')}/{agg.get('n_seeds')}；"
            f"审计判定 {audit['verdict_label']}（{audit['n_fail']} 项失败 / {audit['n_warn']} 项告警）",
            "system", "run")
        return {"result": result, "audit": audit, "run_id": run_id}
    except Exception as e:
        code = getattr(e, "code", "error")
        msg = getattr(e, "message", str(e))
        REG.finish_run(run_id, "error", None, f"{code}: {msg}")
        REG.set_state(sid, "failed", verdict="fail", reason=msg[:400])
        REG.add_note(sid, f"运行失败：{code}: {msg}", "system", "error")
        raise


def _fast_precheck(st: Dict[str, Any]) -> None:
    """提交前快速检查（不加载面板）：规格 hash + 引擎代码指纹。

    数据窗口哈希较慢，留给 job 内部再查；这里先把最常见的"代码改了"挡在 API 层，
    返回可读的 400，而不是让用户等一个注定失败的 job。
    """
    frozen = st.get("manifest") or {}
    if not frozen:
        raise LabServiceError("no_manifest", "课题缺少冻结清单，无法运行")
    cur_spec = SPEC.spec_sha256(st["spec"])
    if frozen.get("spec_sha256") and frozen["spec_sha256"] != cur_spec:
        raise LabServiceError("manifest_mismatch", "规格被改动过，拒绝运行（请重新预注册）")
    cur_code = MF.code_manifest()
    fe = (frozen.get("code") or {}).get("engine_files") or {}
    ce = cur_code.get("engine_files") or {}
    diffs = [rel for rel, h in fe.items() if h != ce.get(rel)]
    if diffs:
        raise LabServiceError(
            "manifest_mismatch",
            "引擎代码已变化，冻结课题拒绝运行（研究口径不可漂移）："
            + "、".join(diffs[:6]) + "；请重新预注册一个新课题")


def submit_run(study_id: int) -> Dict[str, Any]:
    """异步执行（jobman），前端用 /api/jobs/<id>/stream 看进度。"""
    st = REG.get_study(study_id, with_children=False)
    if not st:
        raise LabServiceError("not_found", f"课题 {study_id} 不存在")
    if st["state"] == "proposed":
        raise LabServiceError("not_frozen", "课题还没冻结：先冻结（预注册）才能运行")
    _fast_precheck(st)

    def _runner(payload: Dict, on_progress: Callable):
        fresh = REG.get_study(int(payload["study_id"]), with_children=False)
        return _run_and_audit(fresh, progress=on_progress)

    job = jobman.submit("alpha_lab", _runner, {"study_id": study_id})
    return {"job": job, "study_id": study_id}


def run_sync(study_id: int, progress: Optional[Callable] = None) -> Dict[str, Any]:
    st = REG.get_study(study_id, with_children=False)
    if not st:
        raise LabServiceError("not_found", f"课题 {study_id} 不存在")
    if not st.get("manifest"):
        raise LabServiceError("not_frozen", "课题还没冻结")
    _fast_precheck(st)
    return _run_and_audit(st, progress=progress)


def reaudit(study_id: int) -> Dict[str, Any]:
    """对最近一次成功运行重新审计（例如审计代码修了 bug 之后）。"""
    st = REG.get_study(study_id, with_children=False)
    if not st:
        raise LabServiceError("not_found", f"课题 {study_id} 不存在")
    result = REG.latest_result(study_id)
    if not result:
        raise LabServiceError("no_result", "该课题还没有成功运行的结果")
    audit = AUD.audit_result(st["spec"], result,
                             universe_codes=(result.get("context") or {}).get("codes"))
    REG.save_audit(study_id, audit, audit["verdict"])
    REG.set_state(study_id, "audited", verdict=audit["verdict"], reason=audit["reason"])
    REG.add_note(study_id, f"重新审计：{audit['verdict_label']}", "system", "audit")
    return audit


# ─────────────────────────── 一键：创建 → 冻结 → 运行 ───────────────────────────

def create_freeze_run(payload: Dict[str, Any], created_by: str = "human",
                      progress: Optional[Callable] = None) -> Dict[str, Any]:
    st = create_study(payload, created_by=created_by)
    st = freeze_study(st["id"])
    out = _run_and_audit(st, progress=progress)
    return {"study": REG.get_study(st["id"]), **out}


# ─────────────────────────── 读 ───────────────────────────

def list_studies(limit: int = 50, state: Optional[str] = None) -> List[Dict[str, Any]]:
    return REG.list_studies(limit=limit, state=state)


def get_study(study_id: int) -> Dict[str, Any]:
    st = REG.get_study(study_id)
    if not st:
        raise LabServiceError("not_found", f"课题 {study_id} 不存在")
    return st


def meta() -> Dict[str, Any]:
    """实验室元信息：默认规格、字段范围、当前引擎/数据环境、注册表统计。"""
    from ..alpha.panel import FEATURE_NAMES
    from ..alpha.reward import TRADING_DAYS

    man = MF.build_manifest(SPEC.default_spec(), None, None)
    return {
        "protocol_version": "alpha_lab/v1",
        "engine": {
            "id": "ga_numpy",
            "name": "CPU 遗传搜索（backend/alpha，纯 numpy）",
            "features": list(FEATURE_NAMES),
            "n_features": len(FEATURE_NAMES),
            "trading_days": TRADING_DAYS,
            "label": "open[t+1] → open[t+1+hold]",
            "benchmark": "同日可交易股票等权",
        },
        "ranges": {k: list(v) for k, v in SPEC.RANGES.items()},
        "default_spec": SPEC.default_spec(),
        "default_summary": SPEC.spec_summary(SPEC.default_spec()),
        "reserved_holdout": SPEC.DEFAULT_RESERVED_HOLDOUT,
        "limits": {"max_total_evals": RUN.MAX_TOTAL_EVALS,
                   "min_seeds_for_verdict": SPEC.MIN_SEEDS_FOR_VERDICT},
        "env": {
            "code": man["code"]["git_head"],
            "engine_sha": man["code"]["engine_files"],
            "python": man["env"]["python"],
            "numpy": man["env"]["numpy"],
            "data_dir": (man["data"] or {}).get("data_dir"),
        },
        "registry": REG.stats(),
        "engines": ENG.list_engines(),
        "audit_checks": [
            {"id": "A1", "name": "预算对称", "desc": "GA 与随机搜索的唯一求值次数一致（±5%）"},
            {"id": "A2", "name": "切分与隔离", "desc": "embargo_days ≥ hold，样本外天数 ≥ 门槛"},
            {"id": "A3", "name": "成本敏感性", "desc": "至少 3 档成本，且随成本单调"},
            {"id": "A4", "name": "多种子覆盖", "desc": "≥3 个种子，禁止只报最好种子"},
            {"id": "A5", "name": "数据完整性", "desc": "扫股票池的指数串行与价格跳变"},
            {"id": "A6", "name": "因果检查（确定性）",
             "desc": "截断面板重建特征，与全量面板逐元素比对；不一致即说明用了未来数据"},
            {"id": "A7", "name": "多重检验压力", "desc": "总求值 / 样本外天数 的可信度提示"},
            {"id": "A8", "name": "证据强度", "desc": "GA vs 随机 配对差 + 种子胜率"},
            {"id": "A9", "name": "预留盲测未动用", "desc": "窗口不得侵入预留盲测区间"},
            {"id": "A10", "name": "绝对超额提示", "desc": "GA 组合样本外是否跑赢等权基准（非审计项）"},
        ],
        "server_time": _now(),
    }


def export_study(study_id: int) -> Dict[str, Any]:
    """完整导出（含 manifest / 结果 / 审计 / 日志），用于归档与复现。"""
    return get_study(study_id)
