# -*- coding: utf-8 -*-
"""统一交易环境 API —— 用 trading-agent 的 `agent_env.TradingEnv` 做唯一权威执行器。

## 定位

这是「决策链路」的唯一执行入口。它替换掉旧的 `trainer` 玩具实现（无限杠杆 / 无法平仓 /
未来数据直通），旧实现保留为**隔离兼容模式**，不再用于任何模型验收成绩。

## 无未来泄漏（不可妥协）

- 服务端内部持有整条历史序列，但 **`/bars` 只返回 `bars[cursor-window+1 : cursor+1]`**；
- 响应统一带 `revealed_through`（已揭示到哪一天），客户端可据此断言；
- 动作只能通过 `step` 推进，**没有任何接口能一次性拿到未来 K 线**；
- 模型推理走 `env.sequence()`，该方法只切片到 `cursor`（`agent_env` 单测已锁死）。

## 功能开关

`SC_TRADING_ENV=new`（默认）→ 走本模块；`legacy` → 前端显式切到旧 trainer。
**不允许新旧混用同一份成绩**：本模块的所有响应都带 `"engine": "env-v2"` 标记，
旧接口带 `"engine": "legacy-trainer"`，报告侧按 engine 分组，禁止拼接。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from flask import Blueprint, request

from ..envelope import err, ok, int_arg

bp = Blueprint("replay_env", __name__, url_prefix="/api/replay/env")

# ── 依赖注入（trading-agent 不在 stock-classroom 内）──
_TA_HOME = os.environ.get("TRADING_AGENT_HOME") or r"D:\小光工作区\projects\trading-agent"
_IMPORT_ERR = None
try:
    if _TA_HOME not in sys.path:
        sys.path.insert(0, _TA_HOME)
    from agent_env.env import DataStore, TradingEnv            # noqa: E402
    from agent_env.rules import load_rules                     # noqa: E402
    _ENV_OK = True
except Exception as e:                                          # noqa: BLE001
    _ENV_OK = False
    _IMPORT_ERR = f"{type(e).__name__}: {e}"

_store = None
_rules = None
_prewarmed = {"done": False}


def _prewarm_coverage():
    """后台预热数据湖覆盖度（18M 行全表扫描第一次要 ~15s，别让 UI 首次请求干等）。"""
    try:
        from backend import raw_price_source as raw
        raw.coverage()
        _prewarmed["done"] = True
    except Exception:                                            # noqa: BLE001
        pass


if _ENV_OK:
    threading.Thread(target=_prewarm_coverage, daemon=True,
                     name="replay_env_prewarm").start()


def _get_store():
    global _store, _rules
    if _store is None:
        _store = DataStore()
        _rules = load_rules()
    return _store, _rules


# ── 会话 ──
_sessions: dict = {}
_lock = threading.Lock()
_next_id = 1
_TTL = 6 * 3600
_last_cleanup = 0.0


def _cleanup():
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < 3600:
        return
    _last_cleanup = now
    with _lock:
        for sid in [s for s, v in _sessions.items() if now - v["last_used"] > _TTL]:
            _sessions.pop(sid, None)


def _session(sid: int):
    _cleanup()
    s = _sessions.get(sid)
    if s:
        s["last_used"] = time.time()
    return s


def _engine_tag():
    return {"engine": "env-v2", "authoritative": True}


def _guess_code(raw: str) -> str:
    return "".join(ch for ch in str(raw or "") if ch.isdigit()).zfill(6)[:6]


@bp.route("/flag", methods=["GET"])
def flag():
    """前端启动时问一句：该走新环境还是旧 trainer。"""
    return ok({
        "engine": "env-v2",
        "mode": os.environ.get("SC_TRADING_ENV", "new"),
        "available": _ENV_OK,
        "error": _IMPORT_ERR,
        "legacy_mode_isolated": True,
        "note": "旧 trainer 仅作隔离对照，其成绩不得与新环境成绩合并比较",
    })


@bp.route("/health", methods=["GET"])
def health():
    if not _ENV_OK:
        return err(503, "env_unavailable", _IMPORT_ERR or "agent_env 导入失败", retriable=True)
    try:
        store, rules = _get_store()
        import json
        from backend import raw_price_source as raw
        cov = raw.coverage()
        return ok({
            "ok": True,
            "data_lake": cov,
            "protocol_version": rules["protocol_version"],
            "initial_cash": rules["account"]["initial_cash"],
            "lot": rules["account"]["lot"],
            "fees": rules["fees"],
            "engine": "env-v2",
        })
    except Exception as e:                                       # noqa: BLE001
        return err(500, "health_failed", str(e))


_MODELS_CACHE = {"at": 0.0, "items": None}
_MODELS_TTL = 120.0


def _ckpt_kind(path: str, run_name: str = "") -> str:
    """判定权重用途，决定 UI 能否把它当决策模型。

    历史 PPO 权重（R2 时期）的 checkpoint **没有** action_mode 元数据，
    所以不能只看元数据——先用命名约定，再用元数据兜底：
      · A_*                   → 阶段 A 监督编码器（policy head 未训练，不可决策）
      · R3_A_gru_shared       → 同上（R3 的共享初始化）
      · B_* / R3A_* / R3AN_* / R3B_* / R3E* → PPO 权重（可决策）
      · 其它命名              → 读 checkpoint：有 action_mode/slippage_mode 为 ppo，
                               有 epoch 无 iter 为 supervised，否则 other
    """
    if run_name.startswith("A_") or run_name.startswith("R3_A"):
        return "supervised"
    if run_name.startswith(("B_", "R3A_", "R3AN_", "R3B_", "R3E")):
        return "ppo"
    try:
        import torch
        ck = torch.load(path, map_location="cpu")
        if isinstance(ck, dict):
            if ck.get("action_mode") or ck.get("slippage_mode"):
                return "ppo"
            if "epoch" in ck and "action_mode" not in ck:
                return "supervised"
    except Exception:                                            # noqa: BLE001
        pass
    return "other"


@bp.route("/models", methods=["GET"])
def models():
    """列出可用的冻结模型（trading-agent/runs/*/model*.pt）。

    两个维度：
      · `kind`   —— 技术可用性：ppo（可决策）/ supervised（阶段A编码器，policy head 未训练）/ other
      · `status` —— 实验状态：main 主线 / control 对照 / superseded 已被取代 /
                    failed 已判定失败 / supervised 不可用
    默认**只返回 main + control**（可用的、当前口径有效的）；
    传 `?include=all` 才返回归档模型（被取代/失败），供追溯与对照。
    """
    want_all = request.args.get("include") == "all"
    full = _MODELS_CACHE["items"]
    if full is None or time.time() - _MODELS_CACHE["at"] >= _MODELS_TTL:
        full = _scan_models()
        _MODELS_CACHE["items"] = full
        _MODELS_CACHE["at"] = time.time()

    active_status = ("main", "control")
    items = full if want_all else [x for x in full if x["status"] in active_status]
    counts = {s: sum(1 for x in full if x["status"] == s)
              for s in ("main", "control", "superseded", "failed", "supervised")}
    return ok({"items": items, "count": len(items),
               "total": len(full), "hidden": len(full) - len(items),
               "include_all": want_all,
               "status_counts": counts,
               "usable_count": sum(1 for x in items if x["usable"])})


def _scan_models():
    runs_dir = os.path.join(_TA_HOME, "runs")
    out = []
    if os.path.isdir(runs_dir):
        for name in sorted(os.listdir(runs_dir)):
            d = os.path.join(runs_dir, name)
            if not os.path.isdir(d):
                continue
            # 跳过残缺/归档目录（如 _partial_*、以 _ 或 . 开头）
            if name.startswith(("_", ".")):
                continue
            for f in ("model_final.pt", "model.pt"):
                p = os.path.join(d, f)
                if os.path.exists(p):
                    kind = _ckpt_kind(p, name)
                    status, note = _run_status(name, kind)
                    out.append({
                        "id": f"{name}/{f}",
                        "run": name,
                        "kind": kind,
                        "status": status,
                        "status_note": note,
                        "usable": kind == "ppo",
                        "file": f,
                        "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                               time.localtime(os.path.getmtime(p))),
                        "size_kb": round(os.path.getsize(p) / 1024, 1),
                    })
                    break
    order = {"main": 0, "control": 1, "superseded": 2, "failed": 3, "supervised": 4}
    out.sort(key=lambda x: (order.get(x["status"], 9), x["run"]))
    return out


# 模型实验线的状态登记表。新增实验必须在此登记，否则归为 other 且默认不展示。
_STATUS_RULES = (
    ("R3A_gru", "main", "R3 主线（R3-A 二进制动作，历史基线）"),
    ("R3AN_gru", "control", "R3-A notional 口径对照（同架构/同种子重训）"),
    ("R3B_gru", "failed", "R3-B 四级目标仓位分支，0/5 种子未胜出，已判定失败"),
    ("B_cost5", "superseded", "R2 成本实验（price 口径下实际≈0bp），已被 R3-A 取代"),
    ("B_ppo", "superseded", "R2 早期试跑/冒烟权重，已被 R3 取代"),
)


def _run_status(run_name: str, kind: str) -> tuple:
    """按实验线登记表给出 (status, note)。未登记的一律不默认展示，避免误用。"""
    if kind == "supervised":
        return "supervised", "阶段A监督权重：policy head 未训练，不可当决策模型"
    for prefix, status, note in _STATUS_RULES:
        if run_name.startswith(prefix):
            return status, note
    return "superseded", "未登记的实验线（默认隐藏，需人工确认）"


@bp.route("/start", methods=["POST"])
def start():
    if not _ENV_OK:
        return err(503, "env_unavailable", _IMPORT_ERR or "")
    global _next_id
    body = request.get_json(force=True, silent=True) or {}
    code = _guess_code(body.get("code"))
    start_date = str(body.get("start_date") or "").replace("-", "")
    if not code or len(code) < 6 or not start_date:
        return err(400, "bad_request", "需要 code 与 start_date(YYYYMMDD)", retriable=False)
    policy = body.get("policy") or "manual"
    if policy not in ("manual", "model"):
        return err(400, "bad_policy", "policy 只能是 manual / model", retriable=False)
    slippage = body.get("slippage_bps")
    risk = body.get("risk_max_dd")
    try:
        store, rules = _get_store()
        slippage = float(rules["fees"]["slippage_bps"] if slippage is None else slippage)
        env = TradingEnv(store, window=int(body.get("window", 120)),
                         slippage_bps=slippage,
                         risk_max_dd=(None if risk is None else float(risk)))
        obs = env.reset(code, start_date)
    except Exception as e:                                       # noqa: BLE001
        return err(400, "start_failed", str(e)[:200], retriable=False)

    net = norm = None
    if policy == "model":
        model_id = body.get("model_id")
        if not model_id:
            return err(400, "missing_model", "policy=model 时必须给 model_id", retriable=False)
        try:
            from scripts.blind_test import load_model
            mp = os.path.join(_TA_HOME, "runs", *model_id.split("/"))
            net, norm, ck = load_model(mp)
            model_info = {"id": model_id, "enc": ck.get("enc")}
        except Exception as e:                                   # noqa: BLE001
            return err(400, "model_load_failed", str(e)[:200], retriable=False)
    else:
        model_info = None

    with _lock:
        sid = _next_id
        _next_id += 1
        _sessions[sid] = {"env": env, "policy": policy, "net": net, "norm": norm,
                          "code": code, "last_used": time.time(),
                          "engine": "env-v2"}
    return ok({
        **_engine_tag(),
        "session_id": sid,
        "code": code,
        "start_date": env.bars[env.cursor]["date"],
        "end_date": env.bars[-1]["date"],
        "policy": policy,
        "model": model_info,
        "slippage_bps": slippage,
        "risk_max_dd": env.risk_max_dd,
        "observation": _obs_payload(env),
    })


def _obs_payload(env) -> dict:
    """观测载荷 —— 只包含已揭示的数据。"""
    obs = env._obs()
    bars = obs["bars"]
    return {
        "code": obs["code"],
        "date": obs["date"],
        "cursor": env.cursor,
        "n_bars_total": obs["n_bars_total"],
        "revealed_through": obs["date"],
        "legal_actions": obs["legal_actions"],
        "account": obs["account"],
        "bars": [{"date": env.bars[env.cursor - (len(bars) - 1 - i)]["date"],
                  "open": float(r[0]), "high": float(r[1]), "low": float(r[2]),
                  "close": float(r[3]), "volume": float(r[4]), "amount": float(r[5])}
                 for i, r in enumerate(bars)],
        "progress": round(env.cursor / max(len(env.bars) - 1, 1), 6),
        "done": env.cursor >= len(env.bars) - 1,
    }


@bp.route("/<int:sid>/bars", methods=["GET"])
def bars(sid: int):
    """**只返回已揭示区间**。参数 limit 仅控制回看根数，不可能越过 cursor。"""
    s = _session(sid)
    if not s:
        return err(404, "not_found", "会话不存在或已过期", retriable=False)
    env = s["env"]
    limit = int_arg(request.args.get("limit", ""), 120, 1, 500)
    t = env.cursor
    lo = max(0, t - limit + 1)
    items = [{"date": b["date"], "open": b["open"], "high": b["high"],
              "low": b["low"], "close": b["close"], "volume": b["volume"],
              "amount": b["amount"]} for b in env.bars[lo:t + 1]]
    return ok({"items": items, "revealed_through": env.bars[t]["date"],
               "cursor": t, "n_bar": len(items), **_engine_tag()})


@bp.route("/<int:sid>/step", methods=["POST"])
def step(sid: int):
    s = _session(sid)
    if not s:
        return err(404, "not_found", "会话不存在或已过期", retriable=False)
    env = s["env"]
    body = request.get_json(force=True, silent=True) or {}
    action = str(body.get("action") or "").upper()

    if action == "AUTO":
        if s["policy"] != "model" or s["net"] is None:
            return err(400, "not_model_session", "manual 会话不能 AUTO", retriable=False)
        import numpy as np
        import torch
        from models.net import ACTION_MASK, ACTION_NAMES
        seq = env.sequence(60)
        x = torch.from_numpy(s["norm"].transform(seq[None].astype(np.float32)))
        holding = env.account.position.qty > 0
        mask = ACTION_MASK[1 if holding else 0].unsqueeze(0)
        probs = s["net"](x, mask)["action_probs"][0]
        action = ACTION_NAMES[int(probs.argmax())]
        chosen_prob = {ACTION_NAMES[i]: round(float(probs[i]), 4) for i in range(4)}
    else:
        chosen_prob = None
        if action not in ("BUY", "WAIT", "HOLD", "SELL"):
            return err(400, "bad_action", "action ∈ BUY/WAIT/HOLD/SELL/AUTO", retriable=False)

    try:
        obs, reward, done, info = env.step(action)
    except Exception as e:                                       # noqa: BLE001
        return err(500, "step_failed", str(e)[:200])
    payload = {
        **_engine_tag(),
        "action": action,
        "action_prob": chosen_prob,
        "reward": round(float(reward), 8),
        "done": bool(done),
        "info": {k: v for k, v in info.items() if k != "dividend"},
        "observation": _obs_payload(env),
        "settlement": env.settlement() if done else None,
    }
    if info.get("dividend"):
        payload["info"]["dividend"] = info["dividend"]
    return ok(payload)


@bp.route("/<int:sid>/settle", methods=["POST"])
def settle(sid: int):
    s = _session(sid)
    if not s:
        return err(404, "not_found", "会话不存在或已过期", retriable=False)
    return ok({**_engine_tag(), "settlement": s["env"].settlement()})


@bp.route("/<int:sid>", methods=["DELETE"])
def end(sid: int):
    with _lock:
        _sessions.pop(sid, None)
    return ok({"engine": "env-v2", "ended": True})
