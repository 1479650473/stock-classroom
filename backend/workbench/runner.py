# -*- coding: utf-8 -*-
"""运行编排：统一入口（UI / CLI / Agent）+ 归档 + 产物 + 清单 + 重放。

验收句（P0 文档 §10）：
  同一冻结输入、同一执行协议、同一目标组合，无论来自因子/模型/规则，
  无论由页面、命令行还是 Agent 提交，都产生**一致的规范化成交与账本**；
  重启后可追踪，从归档输入可复现。
"""
from __future__ import annotations

import json
import os
import traceback

from . import adapters, engine, panel, protocol as P, storage, util
from .models import RunRequest, TargetPortfolio

DEFAULT_RUNS_ROOT = os.path.join(
    os.environ.get("SC_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"),
    "workbench_runs")
DEFAULT_DB = os.path.join(os.path.dirname(DEFAULT_RUNS_ROOT), "workbench.db")

OUTPUT_FILES = ("fills.jsonl", "rejects.jsonl", "ledger.csv", "metrics.json",
                "manifest.json", "report.md")


class RequestError(ValueError):
    pass


# ══════════════════════════════════════════════════════════════════
# 0. 请求归一（三个入口共用）
# ══════════════════════════════════════════════════════════════════
def _as_date(x, name: str) -> int:
    try:
        s = str(x).replace("-", "").strip()[:8]
        return int(s)
    except (TypeError, ValueError):
        raise RequestError(f"{name} 非法日期：{x!r}")


def _as_schedule(raw) -> list:
    if not raw:
        return []
    out = []
    for item in raw:
        if isinstance(item, dict):
            d = item.get("signal_date", item.get("date"))
            w = item.get("weights") or {}
            note = item.get("note", "")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            d, w, note = item[0], item[1] or {}, ""
        else:
            raise RequestError(f"schedule 项格式非法：{item!r}")
        weights = {P.norm_code(k): float(v) for k, v in w.items()}
        for k, v in weights.items():
            if v < 0:
                raise RequestError(f"权重为负：{k}={v}")
        if sum(weights.values()) > 1.0 + 1e-6:
            raise RequestError(f"信号日 {d} 权重之和 > 1")
        out.append(TargetPortfolio(_as_date(d, "signal_date"), weights, note))
    return sorted(out, key=lambda t: t.signal_date)


def build_request(payload: dict, submitted_by: str = "unknown") -> RunRequest:
    """把任意入口的 JSON 归一成 RunRequest（**唯一**结构）。"""
    if not isinstance(payload, dict):
        raise RequestError("payload 必须是对象")
    inputs = payload.get("inputs") or {}
    kind = str(payload.get("kind") or "backtest")
    if kind not in ("backtest", "signal_eval", "paper"):
        raise RequestError(f"不支持的 kind：{kind}")
    sv = str(payload.get("strategy_version") or "").strip()
    if not sv:
        raise RequestError("必须提供 strategy_version（否则无法追溯策略身份）")
    universe = payload.get("universe") or []
    if not universe:
        raise RequestError("必须提供显式 universe（D2-A）")
    schedule = _as_schedule(payload.get("schedule"))
    if not schedule:
        raise RequestError("schedule 为空")
    extra = {"inputs": inputs, "with_benchmark": bool(payload.get("with_benchmark"))}
    return RunRequest(
        kind=kind, strategy_version=sv,
        start_date=_as_date(payload.get("start_date"), "start_date"),
        end_date=_as_date(payload.get("end_date"), "end_date"),
        universe=[P.norm_code(c) for c in universe],
        pool_id=str(payload.get("pool_id") or "explicit"),
        schedule=schedule, protocol_version=str(payload.get("protocol_version") or P.PROTOCOL_VERSION),
        slippage_bps=float(payload.get("slippage_bps", P.SLIPPAGE_BPS_CORE)),
        initial_cash=float(payload.get("initial_cash", P.INITIAL_CASH)),
        params=payload.get("params") or {}, force=bool(payload.get("force")),
        submitted_by=submitted_by, extra=extra)


# ══════════════════════════════════════════════════════════════════
# 1. 三个入口（薄封装，全部走 submit_run）
# ══════════════════════════════════════════════════════════════════
def submit_from_http(payload: dict, **kw) -> dict:
    return submit_run(build_request(payload, submitted_by="ui"), **kw)


def submit_from_cli(payload: dict, **kw) -> dict:
    return submit_run(build_request(payload, submitted_by="cli"), **kw)


def submit_from_agent(tool_args: dict, **kw) -> dict:
    return submit_run(build_request(tool_args, submitted_by="agent"), **kw)


# ══════════════════════════════════════════════════════════════════
# 2. 提交运行
# ══════════════════════════════════════════════════════════════════
def submit_run(req: RunRequest, *, db_path: str | None = None,
               runs_root: str | None = None, data_db: str | None = None,
               engine_commit: str | None = None) -> dict:
    db_path = db_path or DEFAULT_DB
    runs_root = runs_root or DEFAULT_RUNS_ROOT
    con = storage.connect(db_path)
    try:
        storage.ensure_schema(con)
        idem = storage.idempotency_key(req.identity())
        if not req.force:
            old = storage.find_by_idempotency(con, idem)
            if old:
                return {"run_id": old["run_id"], "reused": True, "status": old["status"],
                        "run_dir": old["run_dir"],
                        "note": "idempotency_key 命中，返回既有运行（force=true 可新建）"}
        # force=true 表示"显式要求新建一次运行"，因此不占用幂等键
        # （SQLite UNIQUE 允许多个 NULL；基准身份仍写入 manifest 便于追溯）
        idem_key = None if req.force else idem
        run_id = util.new_run_id()
        run_dir = os.path.join(runs_root, run_id)
        os.makedirs(run_dir, exist_ok=True)
        storage.create_run(
            con, run_id, kind=req.kind, protocol_id=req.protocol_version,
            engine_version=P.ENGINE_VERSION, engine_commit=engine_commit or _git_commit(),
            strategy_version=req.strategy_version, snapshot_id="",
            pool_id=req.pool_id, n_codes=len(req.universe),
            initial_cash=req.initial_cash, slippage_bps=req.slippage_bps,
            params=req.params, run_dir=run_dir, idem_key=idem_key,
            submitted_by=req.submitted_by)
        req.extra["idempotency_base"] = idem
        storage.add_event(con, run_id, "info", f"提交方式={req.submitted_by} "
                                               f"kind={req.kind} 策略={req.strategy_version}")
        try:
            summary = _execute(con, run_id, run_dir, req, data_db)
            storage.finish_run(con, run_id, "succeeded",
                               archive_sha256=summary.get("archive_sha256"))
            storage.add_event(con, run_id, "info", "运行完成")
            summary["reused"] = False
            summary["status"] = "succeeded"
            return summary
        except Exception as e:  # noqa: BLE001
            storage.finish_run(con, run_id, "failed",
                               error=f"{type(e).__name__}: {e}")
            storage.add_event(con, run_id, "error", traceback.format_exc()[-2000:])
            raise
    finally:
        con.close()


def _execute(con, run_id: str, run_dir: str, req: RunRequest,
             data_db: str | None) -> dict:
    # ── 输入：归档模式（离线/验收）或主库模式 ──
    inputs_cfg = (req.extra or {}).get("inputs") or {}
    mode = inputs_cfg.get("mode", "db")
    storage.add_event(con, run_id, "info", f"输入模式={mode}")
    if mode == "archive":
        src = inputs_cfg.get("archive_dir")
        if not src or not os.path.isdir(src):
            raise RequestError(f"归档目录不存在：{src}")
        inputs = panel.from_archive(src)
        if req.schedule:
            inputs.schedule = req.schedule
        inputs.source = dict(inputs.source or {})
        inputs.source["mode"] = "archive"
        inputs.source["origin_archive"] = os.path.basename(os.path.abspath(src))
    else:
        db = data_db or _default_kline_db()
        inputs = panel.from_db(db, req.universe, req.start_date, req.end_date,
                               schedule=req.schedule, universe=req.universe)
        inputs.source["mode"] = "db"

    # ── 冻结输入 ──
    files = panel.to_archive(inputs, run_dir)
    arch = util.read_json(os.path.join(run_dir, "inputs", "ARCHIVE_SHA256"))
    archive_digest = arch["digest"]
    for rel, sha in sorted(files.items()):
        p = os.path.join(run_dir, rel.replace("/", os.sep))
        storage.add_input(con, run_id, rel, p, sha,
                          os.path.getsize(p) if os.path.exists(p) else 0)
    snapshot_id = f"snap-{req.start_date}-{archive_digest[:8]}"
    con.execute("UPDATE run SET snapshot_id=? WHERE run_id=?", (snapshot_id, run_id))
    con.commit()
    storage.add_event(con, run_id, "info", f"输入已归档 snapshot={snapshot_id}")

    # ── 执行（与重放共用同一函数，保证产物可复现）──
    result, metrics, bench = compute_run(
        inputs, start=req.start_date, end=req.end_date,
        initial_cash=req.initial_cash, slippage_bps=req.slippage_bps,
        with_benchmark=bool((req.extra or {}).get("with_benchmark")),
        run_id=run_id)

    # ── 产物 ──
    art = {}
    art["fills.jsonl"] = (util.write_jsonl(os.path.join(run_dir, "fills.jsonl"),
                                           [_fill_dict(f) for f in result.fills]), "fills.jsonl")
    art["rejects.jsonl"] = (util.write_jsonl(os.path.join(run_dir, "rejects.jsonl"),
                                             [_reject_dict(r) for r in result.rejects]),
                            "rejects.jsonl")
    art["ledger.csv"] = (util.write_csv(os.path.join(run_dir, "ledger.csv"),
                                        [_ledger_dict(r) for r in result.ledger],
                                        ["date", "cash", "market_value", "nav", "n_positions",
                                         "commission", "transfer", "stamp", "slippage",
                                         "turnover", "n_fills", "n_rejects"]), "ledger.csv")
    art["metrics.json"] = (util.write_json(os.path.join(run_dir, "metrics.json"), metrics),
                           "metrics.json")
    art["report.md"] = (util.write_text(os.path.join(run_dir, "report.md"),
                                        report_markdown(result, result.metrics)), "report.md")

    manifest = {
        "run_id": run_id,
        "created_at": util.now_str(),
        "protocol_version": req.protocol_version,
        "engine_version": P.ENGINE_VERSION,
        "engine_commit": _git_commit(),
        "request": {
            "kind": req.kind, "strategy_version": req.strategy_version,
            "pool_id": req.pool_id, "n_codes": len(inputs.universe),
            "universe_digest": util.digest_obj(sorted(inputs.universe)),
            "start_date": req.start_date, "end_date": req.end_date,
            "initial_cash": req.initial_cash, "slippage_bps": req.slippage_bps,
            "params": req.params, "submitted_by": req.submitted_by,
            "force": req.force, "with_benchmark": bool((req.extra or {}).get("with_benchmark")),
            "idempotency_base": (req.extra or {}).get("idempotency_base"),
        },
        "snapshot": {"snapshot_id": snapshot_id, "archive_digest": archive_digest,
                     "archive_files": arch["files"],
                     "db_fingerprint": inputs.source.get("db"),
                     "mode": inputs.source.get("mode")},
        "artifacts": {k: {"sha256": v[0], "file": v[1]} for k, v in art.items()},
        "metrics": metrics,
        "benchmark": bench,
        "diagnostics": result.diagnostics,
        "invariants": result.invariants,
        "final_positions": result.final_positions,
        "final_cash": result.final_cash,
        "reproduce": f"python -m backend.workbench.cli replay --run-dir {run_dir}",
    }
    art["manifest.json"] = (util.write_json(os.path.join(run_dir, "manifest.json"), manifest),
                            "manifest.json")
    for name, (sha, rel) in art.items():
        p = os.path.join(run_dir, rel)
        storage.add_artifact(con, run_id, name, p, sha,
                             os.path.getsize(p) if os.path.exists(p) else 0)
    for k, v in result.metrics.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            storage.add_metric(con, run_id, f"strategy.{k}", float(v))
    if bench:
        for k, v in (bench.get("metrics") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                storage.add_metric(con, run_id, f"benchmark.{k}", float(v))

    return {
        "run_id": run_id, "run_dir": run_dir, "snapshot_id": snapshot_id,
        "archive_sha256": archive_digest, "metrics": metrics,
        "n_fills": len(result.fills), "n_rejects": len(result.rejects),
        "invariants": result.invariants, "diagnostics": result.diagnostics,
        "result_digest": result_digest(result),
    }


def compute_run(inputs, *, start, end, initial_cash, slippage_bps,
                with_benchmark, run_id):
    """**唯一**的"引擎 + 基准"计算路径：运行与重放共用，保证产物可复现。"""
    md = inputs.market_data()
    result = engine.run(md, inputs.schedule, start, end,
                        initial_cash=initial_cash, slippage_bps=slippage_bps,
                        corporate_actions=inputs.corporate_actions, run_id=run_id)
    bench = None
    if with_benchmark:
        b_sched = adapters.equal_weight_benchmark_schedule(
            md, [t.signal_date for t in inputs.schedule], universe=inputs.universe)
        if b_sched:
            md_b = inputs.market_data()
            bench_res = engine.run(md_b, b_sched, start, end,
                                   initial_cash=initial_cash,
                                   slippage_bps=slippage_bps,
                                   corporate_actions=inputs.corporate_actions,
                                   run_id=run_id + "-bench")
            bench = {"metrics": dict(bench_res.metrics),
                     "n_fills": len(bench_res.fills),
                     "n_periods": len(b_sched),
                     "schedule_digest": util.digest_obj(
                         [[t.signal_date, sorted(t.weights.items())] for t in b_sched])}
    metrics = {"strategy": dict(result.metrics), "benchmark": bench,
               "metric_definition_version": result.metrics.get("definitions", {}).get(
                   "metric_definition_version", "wb-metrics-v0")}
    return result, metrics, bench


# ══════════════════════════════════════════════════════════════════
# 3. 规范化输出与重放
# ══════════════════════════════════════════════════════════════════
def _fill_dict(f) -> dict:
    return {"fill_date": f.fill_date, "signal_date": f.signal_date, "code": f.code,
            "side": f.side, "qty": f.qty, "price": round(f.price, 4),
            "notional": round(f.notional, 6), "commission": round(f.commission, 6),
            "transfer": round(f.transfer, 6), "stamp": round(f.stamp, 6),
            "slippage": round(f.slippage, 10), "cash_after": round(f.cash_after, 6),
            "reason": f.reason}


def _reject_dict(r) -> dict:
    return {"fill_date": r.fill_date, "signal_date": r.signal_date, "code": r.code,
            "side": r.side, "want_qty": r.want_qty, "reason": r.reason,
            "context": r.context}


def _ledger_dict(r) -> dict:
    return {"date": r.date, "cash": round(r.cash, 6),
            "market_value": round(r.market_value, 6), "nav": round(r.nav, 6),
            "n_positions": r.n_positions, "commission": round(r.commission, 6),
            "transfer": round(r.transfer, 6), "stamp": round(r.stamp, 6),
            "slippage": round(r.slippage, 10), "turnover": round(r.turnover, 8),
            "n_fills": r.n_fills, "n_rejects": r.n_rejects}


def canonical_result(result) -> dict:
    """跨入口一致性对比用：不含 run_id / 时间等易变字段。"""
    return {
        "fills": [_fill_dict(f) for f in result.fills],
        "rejects": [_reject_dict(r) for r in result.rejects],
        "ledger": [_ledger_dict(r) for r in result.ledger],
        "metrics": {k: v for k, v in result.metrics.items() if k != "definitions"},
        "final_positions": dict(sorted(result.final_positions.items())),
        "final_cash": round(result.final_cash, 6),
        "diagnostics": dict(sorted(result.diagnostics.items())),
        "invariants": result.invariants,
    }


def result_digest(result) -> str:
    return util.digest_obj(canonical_result(result))


def replay_run(run_dir: str) -> dict:
    """**只用归档**重跑，并与已存产物比对。不读主库、不联网。"""
    manifest = util.read_json(os.path.join(run_dir, "manifest.json"))
    inputs = panel.from_archive(run_dir)
    req = manifest["request"]
    result, metrics, _bench = compute_run(
        inputs, start=int(req["start_date"]), end=int(req["end_date"]),
        initial_cash=float(req["initial_cash"]),
        slippage_bps=float(req["slippage_bps"]),
        with_benchmark=bool(req.get("with_benchmark")),
        run_id=manifest["run_id"])
    files = _localize_for_compare(run_dir, result, metrics)
    report = {"run_id": manifest["run_id"], "files": {}, "all_equal": True}
    for name, sha in files.items():
        old = manifest.get("artifacts", {}).get(name, {}).get("sha256")
        cur = os.path.join(run_dir, "_replay")
        p = os.path.join(cur, name)
        new_sha = util.sha256_file(p) if os.path.exists(p) else None
        equal = (old == new_sha)
        report["files"][name] = {"manifest_sha256": old, "replay_sha256": new_sha,
                                 "equal": equal}
        report["all_equal"] = report["all_equal"] and equal
    report["archive_digest_equal"] = (
        manifest.get("snapshot", {}).get("archive_digest")
        == util.read_json(os.path.join(run_dir, "inputs", "ARCHIVE_SHA256"))["digest"])
    report["all_equal"] = report["all_equal"] and report["archive_digest_equal"]
    report["result_digest"] = result_digest(result)
    return report


def _localize_for_compare(run_dir: str, result, metrics: dict | None = None) -> dict:
    """把重放结果写到 run_dir/_replay 下，返回 {文件名: 路径}。"""
    d = os.path.join(run_dir, "_replay")
    os.makedirs(d, exist_ok=True)
    metrics = metrics if metrics is not None else {"strategy": dict(result.metrics),
                                                  "benchmark": None}
    out = {}
    out["fills.jsonl"] = util.write_jsonl(os.path.join(d, "fills.jsonl"),
                                          [_fill_dict(f) for f in result.fills])
    out["rejects.jsonl"] = util.write_jsonl(os.path.join(d, "rejects.jsonl"),
                                            [_reject_dict(r) for r in result.rejects])
    out["ledger.csv"] = util.write_csv(os.path.join(d, "ledger.csv"),
                                       [_ledger_dict(r) for r in result.ledger],
                                       ["date", "cash", "market_value", "nav", "n_positions",
                                        "commission", "transfer", "stamp", "slippage",
                                        "turnover", "n_fills", "n_rejects"])
    out["metrics.json"] = util.write_json(os.path.join(d, "metrics.json"), metrics)
    out["report.md"] = util.write_text(os.path.join(d, "report.md"),
                                       report_markdown(result, result.metrics))
    return out


def _git_commit() -> str:
    try:
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out = subprocess.run(["git", "-C", root, "rev-parse", "--short=12", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _default_kline_db() -> str:
    from backend.api.paths import KLINE_DB
    return KLINE_DB

def report_markdown(result, metrics: dict) -> str:
    """人读报告：只读引擎产物，不重算任何数字（协议 §9）。"""
    keys = ("total_return", "annualized", "mdd", "sharpe", "n_days", "final_nav",
            "mean_turnover", "fees_total", "slippage_total", "n_fills", "n_rejects")
    lines = [f"# 运行报告 {result.run_id}", "",
             f"- 协议：{result.protocol_version} · 引擎：{result.engine_version}",
             f"- 区间：{result.start_date} ~ {result.end_date}",
             f"- 初始资金：{result.initial_cash:,.2f}",
             f"- 股票池：{len(result.universe)} 只", "",
             "## 指标（由引擎结算，报告层不重算）", "",
             "| 指标 | 值 |", "|---|---|"]
    for k in keys:
        v = metrics.get(k)
        lines.append(f"| {k} | {v} |")
    lines += ["", "## 账户不变量", "", "```json",
              util.canonical_json(result.invariants), "```", "",
              "## 诊断", "", "```json", util.canonical_json(result.diagnostics), "```"]
    return "\n".join(lines)
