# -*- coding: utf-8 -*-
"""Alpha Lab 蓝图 —— 研究实验室的 REST 接口。

设计：所有"会跑很久"的动作（运行 / 一键研究 / agent 自主循环）都走 **jobman**，
前端用现成的 `/api/jobs/<id>/stream` 看 SSE 进度；冻结（算 manifest）是同步的，
但它只加载一次面板（约 10~40 秒），前端转圈等待即可。

    GET  /api/alpha-lab/meta                 实验室元信息（引擎/参数范围/检查项/统计）
    GET  /api/alpha-lab/studies              课题列表
    POST /api/alpha-lab/studies              创建课题（pre-registration，未冻结）
    GET  /api/alpha-lab/studies/<id>         课题详情（spec+manifest+run+audit+notes）
    POST /api/alpha-lab/studies/<id>/freeze  冻结（算 manifest）
    POST /api/alpha-lab/studies/<id>/run     异步运行（job）
    POST /api/alpha-lab/studies/<id>/reaudit 重新审计（不重跑）
    POST /api/alpha-lab/studies/<id>/note    写研究日志
    GET  /api/alpha-lab/studies/<id>/export  完整导出
    POST /api/alpha-lab/quickstart           创建→冻结→运行→审计 一条龙（job）
    POST /api/alpha-lab/agent/cycle          让 agent 自主跑 N 轮研究（job）
    GET  /api/alpha-lab/health               自检（引擎/数据库/LLM 可用性）
"""
from __future__ import annotations

from flask import Blueprint, request

from .. import jobman
from ..envelope import err, int_arg, ok

bp = Blueprint("alpha_lab", __name__, url_prefix="/api/alpha-lab")


def _svc():
    from backend.alpha_lab import service
    return service


def _map_err(e: Exception):
    code = getattr(e, "code", "error")
    msg = getattr(e, "message", str(e))
    http = {"not_found": 404, "no_result": 404}.get(code, 400)
    return err(http, code, msg, retriable=False)


@bp.route("/meta", methods=["GET"])
def meta():
    try:
        return ok(_svc().meta())
    except Exception as e:
        return _map_err(e)


@bp.route("/studies", methods=["GET"])
def list_studies():
    try:
        limit = int_arg(request.args.get("limit"), 30, 1, 200)
        state = request.args.get("state") or None
        items = _svc().list_studies(limit=limit, state=state)
        return ok({"items": items, "count": len(items)})
    except Exception as e:
        return _map_err(e)


@bp.route("/studies", methods=["POST"])
def create_study():
    body = request.get_json(force=True, silent=True) or {}
    created_by = str(body.pop("created_by", "human") or "human")
    # 兼容前端把表单包在 spec 字段里
    spec = body.get("spec") if isinstance(body.get("spec"), dict) else body
    try:
        st = _svc().create_study(spec, created_by=created_by)
        return ok(st)
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>", methods=["GET"])
def get_study(study_id: int):
    try:
        return ok(_svc().get_study(study_id))
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>/freeze", methods=["POST"])
def freeze(study_id: int):
    try:
        return ok(_svc().freeze_study(study_id))
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>/run", methods=["POST"])
def run(study_id: int):
    try:
        return ok(_svc().submit_run(study_id))
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>/reaudit", methods=["POST"])
def reaudit(study_id: int):
    try:
        return ok(_svc().reaudit(study_id))
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>/note", methods=["POST"])
def add_note(study_id: int):
    body = request.get_json(force=True, silent=True) or {}
    text = str(body.get("text") or "").strip()
    if not text:
        return err(400, "empty_note", "日志内容不能为空", retriable=False)
    author = str(body.get("author") or "human")
    try:
        from backend.alpha_lab import registry as REG
        nid = REG.add_note(study_id, text[:2000], author=author, kind="note")
        return ok({"note_id": nid, "study_id": study_id})
    except Exception as e:
        return _map_err(e)


@bp.route("/studies/<int:study_id>/export", methods=["GET"])
def export(study_id: int):
    try:
        return ok(_svc().export_study(study_id))
    except Exception as e:
        return _map_err(e)


@bp.route("/quickstart", methods=["POST"])
def quickstart():
    """一键：创建 → 冻结 → 运行 → 审计（job）。"""
    body = request.get_json(force=True, silent=True) or {}
    spec = body.get("spec") if isinstance(body.get("spec"), dict) else body
    created_by = str(body.pop("created_by", "human") or "human")

    def _runner(payload, on_progress):
        return _svc().create_freeze_run(payload["spec"], created_by=payload["created_by"],
                                        progress=on_progress)

    job = jobman.submit("alpha_lab_quickstart", _runner,
                        {"spec": spec, "created_by": created_by})
    return ok({"job": job, "hint": "用 /api/jobs/<job_id>/stream 看进度"})


@bp.route("/agent/cycle", methods=["POST"])
def agent_cycle():
    """让研究主管自主跑 N 轮（job）。"""
    body = request.get_json(force=True, silent=True) or {}
    goal = str(body.get("goal") or "")[:300]
    cycles = max(1, min(3, int(body.get("cycles") or 1)))

    def _runner(payload, on_progress):
        from backend.alpha_lab import director
        return director.run_cycle(goal=payload["goal"], cycles=payload["cycles"],
                                  progress=on_progress)

    job = jobman.submit("alpha_lab_agent", _runner, {"goal": goal, "cycles": cycles})
    return ok({"job": job, "cycles": cycles,
               "hint": "agent 只能提出假设并执行；结论由审计门给出，agent 无权宣布成功"})


@bp.route("/schedule", methods=["GET"])
def get_schedule():
    from backend.alpha_lab import schedule as SCH
    return ok(SCH.get_config())


@bp.route("/schedule", methods=["POST"])
def save_schedule():
    from backend.alpha_lab import schedule as SCH
    body = request.get_json(force=True, silent=True) or {}
    try:
        return ok(SCH.save_config(body))
    except Exception as e:
        return _map_err(e)


@bp.route("/schedule/run-now", methods=["POST"])
def schedule_run_now():
    from backend.alpha_lab import schedule as SCH
    try:
        return ok(SCH.run_now())
    except Exception as e:
        return _map_err(e)


@bp.route("/schedule/run-weekly", methods=["POST"])
def schedule_run_weekly():
    from backend.alpha_lab import schedule as SCH
    try:
        return ok(SCH.run_weekly_now())
    except Exception as e:
        return _map_err(e)


@bp.route("/reports", methods=["GET"])
def reports():
    from backend.alpha_lab import schedule as SCH
    return ok({"items": SCH.list_reports(), "dir": SCH.REPORT_DIR})


@bp.route("/reports/<path:name>", methods=["GET"])
def report_detail(name: str):
    from backend.alpha_lab import schedule as SCH
    r = SCH.read_report(name)
    if r is None:
        return err(404, "not_found", "报告不存在", retriable=False)
    return ok(r)


@bp.route("/health", methods=["GET"])
def health():
    from backend.alpha_lab import registry as REG
    from backend.alpha_lab import service as SVC

    checks = {"registry": False, "engine": False, "llm": False, "error": None}
    try:
        REG.ensure_schema()
        checks["registry"] = True
    except Exception as e:
        checks["error"] = f"registry: {e}"
    try:
        m = SVC.meta()
        checks["engine"] = bool(m["engine"]["n_features"]) and m["protocol_version"] == "alpha_lab/v1"
    except Exception as e:
        checks["error"] = f"engine: {e}"
    try:
        from backend.agent.llm_client import LLMClient
        LLMClient()
        checks["llm"] = True
    except Exception:
        checks["llm"] = False   # 无 LLM 时仍可人工/工具驱动，只是没有自主循环

    return ok({
        "ok": checks["registry"] and checks["engine"],
        "checks": checks,
        "note": "llm=false 时 agent 自主循环不可用，但预注册/运行/审计仍可手动完成",
    })
