# -*- coding: utf-8 -*-
"""工作台 API（页面入口）。

设计原则（P0 文档）：
  · 页面只是一个**提交口**，与 CLI / Agent 共用 `runner.submit_run`。
  · 报告只读 `runs/<run_id>/` 产物，**不在 API 层重算任何数字**。
  · 只暴露工作台自己的运行，不接管旧 `/api/research/*`、`/api/backtest/*`。

端点：
  GET  /api/workbench/health          协议与引擎版本
  GET  /api/workbench/runs            运行列表
  GET  /api/workbench/runs/<run_id>   运行详情（含 manifest/metrics/产物清单/事件）
  POST /api/workbench/runs            提交一次运行（同步；重活后续接 jobman）
  POST /api/workbench/replay/<run_id> 仅用归档重放比对
  GET  /api/workbench/acceptance      读取最近一次 P2 验收报告
"""
from __future__ import annotations

import json
import os

from flask import Blueprint, request

from ..envelope import err, ok
from backend.workbench import protocol as P, runner, storage

bp = Blueprint("workbench", __name__, url_prefix="/api/workbench")


def _db():
    return runner.DEFAULT_DB


def _acceptance_path() -> str:
    from backend.api.paths import DATA_DIR
    return os.path.join(DATA_DIR, "workbench_acceptance", "P2_ACCEPTANCE_REPORT.json")


@bp.route("/health", methods=["GET"])
def health():
    return ok({"protocol_version": P.PROTOCOL_VERSION,
               "engine_version": P.ENGINE_VERSION,
               "lot": P.LOT, "initial_cash": P.INITIAL_CASH,
               "slippage_bps_core": P.SLIPPAGE_BPS_CORE,
               "reject_reasons": list(P.REJECT_REASONS)})


@bp.route("/runs", methods=["GET"])
def list_runs():
    limit = int(request.args.get("limit", 50))
    status = request.args.get("status")
    con = storage.connect(_db())
    try:
        storage.ensure_schema(con)
        return ok({"runs": storage.list_runs(con, limit=limit, status=status)})
    finally:
        con.close()


@bp.route("/runs/<run_id>", methods=["GET"])
def get_run(run_id: str):
    con = storage.connect(_db())
    try:
        storage.ensure_schema(con)
        row = storage.get_run(con, run_id)
        if not row:
            return err(404, "not_found", f"未找到 run {run_id}")
        man = None
        run_dir = row.get("run_dir")
        if run_dir and os.path.exists(os.path.join(run_dir, "manifest.json")):
            with open(os.path.join(run_dir, "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
        row["manifest"] = man
        return ok(row)
    finally:
        con.close()


@bp.route("/runs", methods=["POST"])
def submit():
    body = request.get_json(force=True, silent=True) or {}
    try:
        out = runner.submit_from_http(body)
        return ok(out)
    except runner.RequestError as e:
        return err(400, "bad_request", str(e))
    except Exception as e:  # noqa: BLE001
        return err(500, "run_failed", f"{type(e).__name__}: {e}")


@bp.route("/replay/<run_id>", methods=["POST"])
def replay(run_id: str):
    con = storage.connect(_db())
    try:
        storage.ensure_schema(con)
        row = storage.get_run(con, run_id)
        if not row:
            return err(404, "not_found", f"未找到 run {run_id}")
        run_dir = row.get("run_dir")
    finally:
        con.close()
    if not run_dir or not os.path.isdir(run_dir):
        return err(410, "gone", "运行目录不存在，无法重放")
    try:
        return ok(runner.replay_run(run_dir))
    except Exception as e:  # noqa: BLE001
        return err(500, "replay_failed", f"{type(e).__name__}: {e}")


@bp.route("/acceptance", methods=["GET"])
def acceptance():
    p = _acceptance_path()
    if not os.path.exists(p):
        return err(404, "not_found",
                   "尚未生成验收报告；运行 `python -m backend.workbench.cli acceptance`")
    with open(p, encoding="utf-8") as f:
        rep = json.load(f)
    return ok({"all_ok": rep.get("all_ok"),
               "case": rep.get("case"),
               "hand_computed_ok": (rep.get("hand_computed") or {}).get("all_ok"),
               "adapter_parity_ok": (rep.get("adapter_parity") or {}).get("all_ok"),
               "entry_parity_ok": (rep.get("entry_parity") or {}).get("all_ok"),
               "report": rep})
