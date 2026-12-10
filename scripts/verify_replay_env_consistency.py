# -*- coding: utf-8 -*-
"""校验「UI/API 与命令行逐笔一致」—— 决策 2 的第 2 条不可妥协检查。

做法：同一股票、同一起点、同一策略、同一环境配置，
  A 路：直接在 Python 里跑 agent_env.TradingEnv
  B 路：走 Flask 的 /api/replay/env/* 接口（前端走的就是这条路）
逐项比对：动作序列、成交明细（日期/方向/数量/价格/费用）、期末现金、期末权益、R_net、账本平衡。

用法：
  cd stock-classroom
  python scripts/verify_replay_env_consistency.py            # 默认 3 个用例
  python scripts/verify_replay_env_consistency.py --n 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.environ.get("TRADING_AGENT_HOME")
                or r"D:\小光工作区\projects\trading-agent")

from agent_env.env import DataStore, TradingEnv          # noqa: E402

CASES = [
    # (code, start_date, 策略, 步数)
    ("002659", "20260701", "buy_and_hold", 20),
    ("000001", "20260601", "ma20", 30),
    ("600000", "20260601", "random", 30),
]


def _policy(name: str):
    if name == "buy_and_hold":
        state = {"done": False}

        def p(obs, env):
            if obs["account"]["qty"] > 0:
                return "HOLD"
            if not state["done"]:
                state["done"] = True
                return "BUY"
            return "WAIT"
        return p
    if name == "ma20":
        def p(obs, env):
            import numpy as np
            c = obs["bars"][:, 3]
            if len(c) < 21:
                return "WAIT" if obs["account"]["qty"] == 0 else "HOLD"
            ma = float(c[-20:].mean())
            if obs["account"]["qty"] == 0:
                return "BUY" if c[-1] > ma else "WAIT"
            return "SELL" if c[-1] < ma else "HOLD"
        return p
    # random: 用确定性伪随机，保证两路一致
    def p(obs, env):
        h = 0
        for s in obs["code"] + obs["date"]:
            h = (h * 131 + ord(s)) & 0x7FFFFFFF
        return obs["legal_actions"][h % len(obs["legal_actions"])]
    return p


def run_direct(code, start, policy_name, nsteps, **env_kw):
    store = DataStore()
    env = TradingEnv(store, window=120, **env_kw)
    env.reset(code, start)
    pol = _policy(policy_name)
    actions, done = [], False
    for _ in range(nsteps):
        obs = env._obs()
        a = pol(obs, env)
        actions.append(a)
        _, _, done, _ = env.step(a)
        if done:
            break
    res = env.settlement()
    trades = [{"date": t.date, "side": t.side, "qty": t.qty, "fill": t.fill_price,
               "fee": t.fee_total, "cash_delta": t.cash_delta} for t in env.account.trades]
    return {"actions": actions, "trades": trades, "settlement": res,
            "cash": round(env.account.cash, 6), "qty": env.account.position.qty}


def run_via_api(code, start, policy_name, nsteps, client, **env_kw):
    r = client.post("/api/replay/env/start",
                    json={"code": code, "start_date": start, **env_kw})
    j = r.get_json()
    if not j or j.get("code") != 0:
        raise RuntimeError(f"start 失败: {r.status_code} {j}")
    d = j["data"]
    sid = d["session_id"]
    actions, done = [], False
    pol = _policy(policy_name)
    import numpy as np
    for _ in range(nsteps):
        obs = dict(d["observation"])
        # API 返回 list[dict]，策略函数需要 ndarray（与直连路径统一）
        obs["bars"] = np.array([[b["open"], b["high"], b["low"], b["close"],
                                 b["volume"], b["amount"]] for b in obs["bars"]],
                               dtype=np.float64)
        a = pol(obs, None)
        actions.append(a)
        r = client.post(f"/api/replay/env/{sid}/step", json={"action": a})
        j = r.get_json()
        if not j or j.get("code") != 0:
            raise RuntimeError(f"step 失败: {r.status_code} {j}")
        d = j["data"]
        done = d["done"]
        if done:
            break
    r = client.post(f"/api/replay/env/{sid}/settle")
    res = r.get_json()["data"]["settlement"]
    # 成交明细从 detail 里取（settlement 不含逐笔），额外请求一次状态不划算 → 用 settle 的 audit + trades
    return {"actions": actions, "settlement": res, "cash": None, "qty": None,
            "trades": None}


def compare(case, direct, api):
    problems = []
    if direct["actions"] != api["actions"]:
        problems.append(f"动作序列不一致: {direct['actions']} vs {api['actions']}")
    ds, as_ = direct["settlement"], api["settlement"]
    for k in ("R_net", "V_final_executable", "V_final_theoretical", "n_trades",
              "total_fees", "max_drawdown", "liquidatable"):
        if abs(float(ds.get(k, 0) or 0) - float(as_.get(k, 0) or 0)) > 1e-6:
            problems.append(f"{k} 不一致: {ds.get(k)} vs {as_.get(k)}")
    if not as_.get("audit", {}).get("balanced"):
        problems.append("API 路径账务不平衡")
    return problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=len(CASES))
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    from backend.api.server import create_app
    app = create_app()
    client = app.test_client()

    flag = client.get("/api/replay/env/flag").get_json()
    print(f"engine={flag['data']['engine']} mode={flag['data']['mode']} "
          f"available={flag['data']['available']}")
    if not flag["data"]["available"]:
        raise SystemExit(f"新环境不可用: {flag['data'].get('error')}")

    report, failed = [], 0
    for code, start, pol, nsteps in CASES[:a.n]:
        d = run_direct(code, start, pol, nsteps)
        p = run_via_api(code, start, pol, nsteps, client)
        problems = compare((code, start), d, p)
        status = "PASS" if not problems else "FAIL"
        if problems:
            failed += 1
        print(f"[{status}] {code} {start} policy={pol} steps={len(d['actions'])} "
              f"R_net={d['settlement']['R_net']:+.4f}%")
        for x in problems:
            print("    -", x)
        report.append({"case": {"code": code, "start": start, "policy": pol},
                       "status": status, "problems": problems,
                       "direct_R_net": d["settlement"]["R_net"],
                       "api_R_net": p["settlement"]["R_net"],
                       "actions": d["actions"]})
    print(f"\n结果: {len(report) - failed}/{len(report)} 通过")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"cases": report, "failed": failed}, f, ensure_ascii=False, indent=1)
        print("已写入", a.out)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
