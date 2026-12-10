# -*- coding: utf-8 -*-
"""Alpha Lab · agent 工具集 —— 让对话里的 agent 能在软件内做因子研究。

设计原则：
  · **先预注册再跑**：propose → freeze → run 三步分开；工具层不提供"直接跑一个公式"的捷径，
    因为那正是历史上伪造 alpha 的入口；
  · **异步**：训练类工具返回 job_id，agent 用 alpha_lab_job_status 轮询，不阻塞对话；
  · **只读结论**：agent 不能改审计判定、不能改已冻结规格；只能创建新课题。

注册方式：`backend/agent/toolkit.py` 末尾把 TOOLS / call 挂进 _TOOLS 与 _DISPATCH。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..api import jobman
from . import director
from . import registry as REG
from . import service as SVC
from .spec import spec_summary

TOOLS: List[Dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "alpha_lab_meta",
        "description": ("Alpha Lab 元信息：内置搜索引擎（CPU 遗传搜索）、可用特征、参数范围、"
                        "默认规格、审计检查项（A1~A9）、当前注册表统计。做研究前先看这个。")}},
    {"type": "function", "function": {
        "name": "alpha_lab_list_studies",
        "description": "列出已注册的研究课题（含状态/审计判定/创建者）。",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "最多返回几条，默认 20"},
            "state": {"type": "string",
                      "description": "可选过滤：proposed/frozen/running/audited/failed"}}}}},
    {"type": "function", "function": {
        "name": "alpha_lab_get_study",
        "description": ("看一个课题的完整内容：冻结规格、manifest、逐种子 GA/随机明细、"
                        "审计检查 A1~A9、研究日志。"),
        "parameters": {"type": "object", "properties": {
            "study_id": {"type": "integer", "description": "课题 id"}},
            "required": ["study_id"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_propose_study",
        "description": ("创建一个**未运行**的研究课题（预注册）。必须给出可证伪的假设。"
                        "创建后还需要 alpha_lab_freeze 才算预注册完成。"),
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "标题（6~80字）"},
            "hypothesis": {"type": "string",
                           "description": "可证伪假设（≥20字），写清阈值与失败含义"},
            "codes": {"type": "integer", "description": "股票池数量 60~500（建议 150~220）"},
            "pop": {"type": "integer", "description": "GA 种群 16~96（建议 ≤48）"},
            "gens": {"type": "integer", "description": "GA 代数 4~40（建议 ≤12）"},
            "hold": {"type": "integer", "description": "持有期（日）1~20"},
            "topk": {"type": "integer", "description": "组合持股数 10~50"},
            "window_start": {"type": "string", "description": "YYYY-MM-DD"},
            "window_end": {"type": "string", "description": "YYYY-MM-DD，必须 ≤2025-12-31"},
            "seeds": {"type": "array", "items": {"type": "integer"},
                      "description": "至少 3 个种子；不传默认 [7,2026,3407]"}},
            "required": ["title", "hypothesis"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_freeze",
        "description": ("冻结课题：校验规格 + 计算 manifest（数据窗口哈希/代码指纹/口径）。"
                        "冻结后规格不可改；数据或代码变了会被拒绝运行。约 10~40 秒。"),
        "parameters": {"type": "object", "properties": {
            "study_id": {"type": "integer"}}, "required": ["study_id"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_run",
        "description": ("异步运行已冻结课题：GA 搜索 + 同预算随机对照 + 样本外评估 + 成本敏感性 "
                        "+ 因果 canary，完成后自动审计。返回 job_id，用 alpha_lab_job_status 轮询。"),
        "parameters": {"type": "object", "properties": {
            "study_id": {"type": "integer"}}, "required": ["study_id"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_job_status",
        "description": "查询 Alpha Lab 任务状态/进度/结果（job_id 从 run 或 start_agent_cycle 得到）。",
        "parameters": {"type": "object", "properties": {
            "job_id": {"type": "string"}}, "required": ["job_id"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_audit",
        "description": "对课题最近一次结果重新跑审计（不重跑实验），返回 A1~A9 与判定。",
        "parameters": {"type": "object", "properties": {
            "study_id": {"type": "integer"}}, "required": ["study_id"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_note",
        "description": "给课题写一条研究日志（append-only，用于记录判断与下一步）。",
        "parameters": {"type": "object", "properties": {
            "study_id": {"type": "integer"},
            "text": {"type": "string", "description": "日志内容（≤2000字）"}},
            "required": ["study_id", "text"]}}},
    {"type": "function", "function": {
        "name": "alpha_lab_start_agent_cycle",
        "description": ("让研究主管 agent 自主跑一轮完整研究（写规格→冻结→训练→审计→写日志）。"
                        "异步返回 job_id；约 1~4 分钟/轮。这是「让 AI 自己做研究」的入口，"
                        "但结论仍要过审计门，agent 无权宣布成功。"),
        "parameters": {"type": "object", "properties": {
            "goal": {"type": "string", "description": "本轮研究目标（可空）"},
            "cycles": {"type": "integer", "description": "轮数 1~3，默认 1"}}}}},
    {"type": "function", "function": {
        "name": "alpha_lab_engines",
        "description": ("查看研究引擎能力：内置 ga_numpy 是否可用；外部 Factor-GPT 能否训练（需 GPU）、"
                        "是否有可复读的 GPU 档案、缺什么。开外部引擎课题前先查这个。"),
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "alpha_lab_reports",
        "description": ("查看定时研究产出的简报（daily/weekly）。不传 name 时列出最近报告；"
                        "传 name 返回正文。报告是只读的历史记录，不能修改。"),
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "报告文件名，如 weekly_2026-W45.md"},
            "limit": {"type": "integer", "description": "列表条数，默认 10"}}}}},
    {"type": "function", "function": {
        "name": "alpha_lab_schedule_status",
        "description": ("查看每日自动研究/周报的配置与下次运行时间（只读）。"
                        "要改定时配置必须由人类在界面里操作，agent 不能改。"),
        "parameters": {"type": "object", "properties": {}}}},
]


def _spec_from_args(args: Dict[str, Any]) -> Dict[str, Any]:
    from .spec import default_spec
    spec = default_spec()
    spec["title"] = str(args.get("title") or "").strip()
    spec["hypothesis"] = str(args.get("hypothesis") or "").strip()
    if args.get("codes") is not None:
        spec["universe"]["codes"] = int(args["codes"])
    if args.get("pop") is not None:
        spec["search"]["pop"] = int(args["pop"])
    if args.get("gens") is not None:
        spec["search"]["gens"] = int(args["gens"])
    if args.get("hold") is not None:
        spec["evaluation"]["hold"] = int(args["hold"])
    if args.get("topk") is not None:
        spec["evaluation"]["topk"] = int(args["topk"])
    if args.get("window_start"):
        spec["window"]["start"] = str(args["window_start"])
        spec["universe"]["as_of"] = str(args["window_start"])
    if args.get("window_end"):
        spec["window"]["end"] = str(args["window_end"])
    if args.get("seeds"):
        spec["seeds"] = [int(x) for x in args["seeds"]]
    return spec


def _do_meta(**_) -> Dict[str, Any]:
    m = SVC.meta()
    return {k: m[k] for k in ("protocol_version", "engine", "ranges", "default_spec",
                              "default_summary", "limits", "registry")}


def _do_list_studies(limit: int = 20, state: str | None = None, **_) -> Dict[str, Any]:
    items = SVC.list_studies(limit=int(limit or 20), state=state or None)
    return {"items": items, "count": len(items)}


def _do_get_study(study_id: int, **_) -> Dict[str, Any]:
    return SVC.get_study(int(study_id))


def _do_propose_study(**args) -> Dict[str, Any]:
    spec = _spec_from_args(args)
    st = SVC.create_study(spec, created_by="agent")
    return {"study_id": st["id"], "state": st["state"],
            "next": "调用 alpha_lab_freeze(study_id) 完成预注册",
            "spec_summary": [f"{x['k']}: {x['v']}" for x in
                             spec_summary(st["spec"])]}


def _do_freeze(study_id: int, **_) -> Dict[str, Any]:
    st = SVC.freeze_study(int(study_id))
    man = st.get("manifest") or {}
    return {"study_id": st["id"], "state": st["state"],
            "spec_sha256": st.get("spec_sha256"),
            "universe_n": (man.get("protocol") or {}).get("universe_n"),
            "window": (man.get("data") or {}).get("window"),
            "next": "调用 alpha_lab_run(study_id) 开始运行"}


def _do_run(study_id: int, **_) -> Dict[str, Any]:
    out = SVC.submit_run(int(study_id))
    return {"study_id": out["study_id"], "job": out["job"],
            "next": "用 alpha_lab_job_status(job_id) 轮询；完成后 alpha_lab_get_study 看审计"}


def _do_job_status(job_id: str, **_) -> Dict[str, Any]:
    rec = jobman.get(str(job_id))
    if not rec:
        return {"error": "job 不存在或已过期（保留 6 小时）"}
    return {
        "job_id": rec.get("job_id"), "kind": rec.get("kind"), "status": rec.get("status"),
        "error": rec.get("error"),
        "result": rec.get("result") if rec.get("status") in ("succeeded", "failed") else None,
    }


def _do_audit(study_id: int, **_) -> Dict[str, Any]:
    return SVC.reaudit(int(study_id))


def _do_note(study_id: int, text: str, **_) -> Dict[str, Any]:
    REG.add_note(int(study_id), str(text)[:2000], "agent", "note")
    return {"ok": True, "study_id": int(study_id)}


def _do_agent_cycle(goal: str = "", cycles: int = 1, **_) -> Dict[str, Any]:
    def _runner(payload: Dict, on_progress):
        return director.run_cycle(goal=payload.get("goal") or "",
                                  cycles=int(payload.get("cycles") or 1),
                                  progress=on_progress)

    job = jobman.submit("alpha_lab_agent", _runner,
                        {"goal": goal or "", "cycles": max(1, min(3, int(cycles or 1)))})
    return {"job": job,
            "note": "研究主管已开跑；用 alpha_lab_job_status 轮询。"
                    "注意：agent 只能提出假设并执行，不能修改审计判定。"}


def _do_engines(**_) -> Dict[str, Any]:
    from . import engines as ENG
    items = ENG.list_engines()
    return {"engines": [{"id": e["id"], "name": e["name"], "available": e["available"],
                         "trainable": e.get("trainable"), "can_archive": e.get("can_archive"),
                         "archives": [a["name"] for a in (e.get("archives") or [])],
                         "missing": e.get("missing") or [],
                         "how_to_fix": e.get("how_to_fix")} for e in items],
            "note": "外部引擎判定上限 weak（A3/A6 对黑盒不可验证），这是纪律不是缺陷。"}


def _do_reports(name: str | None = None, limit: int = 10, **_) -> Dict[str, Any]:
    from . import schedule as SCH
    if name:
        r = SCH.read_report(str(name))
        if r is None:
            return {"error": f"报告不存在：{name}"}
        return r
    return {"items": SCH.list_reports()[: max(1, min(50, int(limit or 10)))],
            "dir": SCH.REPORT_DIR}


def _do_schedule_status(**_) -> Dict[str, Any]:
    from . import schedule as SCH
    cfg = SCH.get_config()
    return {k: cfg.get(k) for k in ("enabled", "at", "cycles", "goal",
                                    "weekly_enabled", "weekly_weekday", "weekly_at",
                                    "next_run", "last_run_day", "last_weekly_week")}


_DISPATCH = {
    "alpha_lab_meta": _do_meta,
    "alpha_lab_list_studies": _do_list_studies,
    "alpha_lab_get_study": _do_get_study,
    "alpha_lab_propose_study": _do_propose_study,
    "alpha_lab_freeze": _do_freeze,
    "alpha_lab_run": _do_run,
    "alpha_lab_job_status": _do_job_status,
    "alpha_lab_audit": _do_audit,
    "alpha_lab_note": _do_note,
    "alpha_lab_start_agent_cycle": _do_agent_cycle,
    "alpha_lab_engines": _do_engines,
    "alpha_lab_reports": _do_reports,
    "alpha_lab_schedule_status": _do_schedule_status,
}

SLOW_TOOLS = {"alpha_lab_freeze", "alpha_lab_run", "alpha_lab_start_agent_cycle"}


def call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    fn = _DISPATCH.get(name)
    if fn is None:
        return {"error": f"未知 Alpha Lab 工具: {name}"}
    try:
        return fn(**(args or {}))
    except Exception as e:
        code = getattr(e, "code", "error")
        msg = getattr(e, "message", str(e))
        return {"error": f"{code}: {msg}"}
