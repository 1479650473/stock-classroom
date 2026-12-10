# -*- coding: utf-8 -*-
"""L0 实盘管理工具注册表 —— **只读**，供 Agent 通过 MCP / 应用内 agent 调用。

## 为什么单独建这一个模块
2026-10-22 盘点发现 agent 设施**已有**（`gateway.py` 鉴权审计、`mcp_server.py`、`toolkit.py`），
但 MCP 暴露的 17 个工具全是**研究向**（宏观/目录/因子/回测），
而**"管理实盘策略"所需的能力（决策/排雷/账户/行动卡/舆情/绩效）后端都有，却一条都没暴露**。

本模块就是那个缺口：**一份工具定义，多个消费方**。
- 网关：`/api/agent/v1/live/<tool>`（带 token + 审计）
- MCP：`mcp_server.py` 逐条包装
- 应用内 agent：`toolkit.py` 可直接读 `TOOLS`

## 安全分级（三个运行面共用同一套定义，避免"两套并行、口径不一致"）
- **L0 只读**：本文件全部工具。不会改动任何交易/账户/策略状态。
- L1 幂等计算 / L2 记录 / L3 危险（下单、客户端操作）**不在本文件** —— 真实下单永不暴露给 agent。

## 设计约束
- 每个工具的 `executor` **直接复用 strategy_source / news 的既有函数**，不重新实现业务逻辑
  （口径只有一处，界面上看到的和 agent 看到的一致）
- 返回里带 `_source` 说明数据来源文件，便于 agent 在结论里给出证据链
- 任何异常都转成 `{"error": ...}`，不让 agent 拿到裸堆栈
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import traceback
from typing import Any, Callable

# 允许以 `python -m backend.agent.live_tools` 或包内 import 两种方式运行
try:
    from ..api import strategy_source as ss
except Exception:  # pragma: no cover - 兜底：直接脚本运行时
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from api import strategy_source as ss


def _ok(data: Any, source: str | None = None) -> dict:
    out = data if isinstance(data, dict) else {"value": data}
    if source:
        out.setdefault("_source", source)
    return out


# ── 只读执行器 ────────────────────────────────────────────────────────

def _live_decision(date: str | None = None) -> dict:
    d = ss.load_decision(date)
    if not d.get("available"):
        return {"available": False, "reason": d.get("reason"),
                "_source": "output/sim/decision_*.csv"}
    items = d.get("items") or []
    # 给 agent 精简：只保留有意义的字段 + TopN
    return {
        "available": True,
        "date": d.get("date"),
        "total": len(items),
        "top": items[:15],
        "threshold_rank_pct": 20,
        "_source": f"output/sim/decision_{d.get('date')}.csv",
        "_note": "rank 为池内排名（池=100 只），不是全市场排名",
    }


def _live_action_card() -> dict:
    a = ss.action_plan()
    a["_source"] = "决策CSV + 排雷JSON + AUTO_LOG"
    a["_note"] = "actionable=false 表示无需人工动作；任何下单仍需人工执行"
    return a


def _live_account() -> dict:
    est = ss.account_estimate() or {}
    hist = ss.account_history() or {}
    return {
        "estimate": est,
        "history_days": hist.get("days"),
        "history_items": hist.get("items") or [],
        "_source": "AUTO_LOG.md（每日核对记录，非逐笔实时）",
        "_note": "账户数据取自策略侧每日核对，非实时；实时明细需看券商客户端",
    }


def _live_position() -> dict:
    pos = ss.load_position() or {}
    if not pos.get("code"):
        return {"position": None, "reason": "当前空仓"}
    code = str(pos["code"]).zfill(6)
    dec = ss.load_decision() or {}
    item = next((x for x in (dec.get("items") or [])
                 if str(x.get("code")).zfill(6) == code), None)
    return {
        "position": pos,
        "in_latest_decision": item,
        "decision_date": dec.get("date"),
        "_source": "AUTO_LOG 持仓段 + decision CSV",
    }


def _live_risk_check(code: str | None = None) -> dict:
    d = ss.latest_risk_check() or {}
    if not d.get("available"):
        return {"available": False, "reason": d.get("reason"),
                "_source": "output/risk_check_*.json"}
    items = d.get("items") or []
    if code:
        c = str(code).zfill(6)
        items = [x for x in items if str(x.get("code")).zfill(6) == c]
    return {
        "available": True,
        "risk_date": d.get("risk_date"),
        "depth": d.get("depth"),
        "items": items,
        "_source": d.get("file") or "output/risk_check_*.json",
        "_note": "PASS/CAUTION/REJECT 只覆盖基本面与监管类硬雷，不含消息面",
    }


def _live_performance() -> dict:
    # 注意：account_history() 的 `days` 是**天数(int)**，明细在 `items`；字段名是 total_assets
    # （第一版按 dict 列表写，报 "'int' object is not subscriptable"）
    hist = ss.account_history() or {}
    items = hist.get("items") or []
    if not items:
        return {"available": False, "reason": "无账户核对记录",
                "_source": hist.get("source") or "AUTO_LOG.md"}
    first, last = items[0], items[-1]
    a0 = first.get("total_assets")
    a1 = last.get("total_assets")
    peak, mdd = None, None
    for d in items:
        t = d.get("total_assets")
        if t is None:
            continue
        peak = t if peak is None else max(peak, t)
        if peak:
            dd = t / peak - 1
            mdd = dd if mdd is None else min(mdd, dd)
    return {
        "available": True,
        "days": len(items),
        "start": first.get("date"), "end": last.get("date"),
        "start_total": a0, "end_total": a1,
        "return": (a1 / a0 - 1) if (a0 and a1) else None,
        "max_drawdown": mdd,
        "latest": last,
        "_source": hist.get("source") or "AUTO_LOG 账户核对序列（无插值）",
        "_note": "样本天数很少（个位数），指标只作方向参考，不构成统计结论",
    }


def _live_history(days: int = 30) -> dict:
    days = max(1, min(120, int(days or 30)))
    decs = ss.list_decisions(days)
    hist = ss.account_history() or {}
    return {
        "decision_dates": decs,
        "account_days": hist.get("days"),
        "account_items": hist.get("items") or [],
        "_source": "output/sim/decision_*.csv + AUTO_LOG",
    }


def _live_trend(days: int = 10) -> dict:
    days = max(2, min(30, int(days or 10)))
    t = ss.decision_trend(days)
    t["_source"] = "output/sim/decision_*.csv（跨日 rank）"
    return t


def _live_pipeline_health() -> dict:
    h = ss.pipeline_health()
    h["_note"] = ("expected_decision_date 是「上一交易日」——策略用上一交易日收盘生成决策，"
                  "按今天判断会每个交易日都误报")
    return h


def _live_factor_ic(max_h: int = 10) -> dict:
    max_h = max(1, min(30, int(max_h or 10)))
    d = ss.factor_ic(max_h)
    d["_source"] = "decision CSV 的 rank × classroom kline.db 收盘价"
    return d


def _live_news_search(q: str, count: int = 10) -> dict:
    from ..api.blueprints import news as newsmod
    d = newsmod.search_raw(q, max(1, min(20, int(count or 10))))
    tagged = newsmod.tag_risks(d.get("results") or [])
    return {
        "query": q,
        "cached": d.get("cached", False),
        "items": [newsmod._brief(x) for x in tagged],
        "_source": "DeepSeek Search API",
        "_note": "风险标签是规则打标，会有误报，须核对原文",
    }


def _live_news_briefing(count: int = 6) -> dict:
    from ..api.blueprints import news as newsmod
    count = max(1, min(10, int(count or 6)))
    targets = []
    pos = ss.load_position() or {}
    if pos.get("code"):
        code = str(pos["code"]).zfill(6)
        targets.append({"code": code, "name": pos.get("name") or "",
                        "role": "持仓"})
    dec = ss.load_decision() or {}
    cand = [x for x in (dec.get("items") or []) if x.get("ff_ok")]
    cand.sort(key=lambda x: -(x.get("pred") or 0))
    if cand:
        c = cand[0]
        targets.append({"code": str(c["code"]).zfill(6),
                        "name": c.get("name") or "", "role": "买入候选"})
    out = []
    for t in targets:
        try:
            d = newsmod.stock_news(t["code"], t["name"], count)
            out.append({"code": t["code"], "name": t["name"], "role": t["role"],
                        "total": d["total"], "risk_count": d["risk_count"],
                        "risk_items": [newsmod._brief(x) for x in d["items"] if x["is_risk"]][:5]})
        except Exception as e:
            out.append({"code": t["code"], "name": t.get("name"), "role": t["role"],
                        "error": str(e)})
    return {"stocks": out, "_source": "DeepSeek Search API",
            "_note": "风险标签为规则打标，需核对原文；缓存 30 分钟"}



def _live_reconcile(date: str | None = None) -> dict:
    """成交对账（L1 账本自洽 / L2 现金闭环 / L3 持仓闭环）。"""
    from ..api import fills_reconcile as fr
    import datetime as _dt
    d = (date or "").strip() or _dt.datetime.now().strftime("%Y%m%d")
    if not (d.isdigit() and len(d) == 8):
        return {"error": "date 需为 8 位数字，如 20261023"}
    rep = fr.reconcile(d)
    rep["_source"] = "trade-automation fills_*.jsonl + snapshots + AUTO_LOG"
    rep["_note"] = ("verdict=PASS/FAIL/WARN；SKIP 表示缺数据（不等于对上）。"
                    "L2/L3 需要成交前后的账户快照才能闭环。")
    return rep

# ── 注册表（一份定义，多面消费）──────────────────────────────────────

def _tool(name: str, desc: str, params: dict, fn: Callable[..., Any]) -> dict:
    return {"name": name, "description": desc, "safety": "L0",
            "parameters": params, "executor": fn}


TOOLS: list[dict] = [
    _tool("live_decision",
          "读当日（或指定日）实盘策略决策：池内 rank / pred / ff20 / ff_ok。"
          "rank 为池内排名（池=100 只），不是全市场排名。",
          {"type": "object", "properties": {
              "date": {"type": "string", "description": "8 位日期如 20261021；不传取最新"}},
           "required": []},
          _live_decision),
    _tool("live_action_card",
          "今日行动卡：买入/持仓/卖出结论 + 阻塞原因 + 硬约束 + 盘前闸门。"
          "这是人看的那张卡的机器版，结论口径完全一致。",
          {"type": "object", "properties": {}, "required": []},
          _live_action_card),
    _tool("live_account",
          "真实账户：可用资金/持仓/市值/盈亏/总资产 + 每日核对历史。"
          "取自 AUTO_LOG 核对记录，非逐笔实时。",
          {"type": "object", "properties": {}, "required": []},
          _live_account),
    _tool("live_position",
          "当前持仓详情 + 它在最新决策里的 rank/pred/ff_ok。",
          {"type": "object", "properties": {}, "required": []},
          _live_position),
    _tool("live_risk_check",
          "排雷结果（PASS/CAUTION/REJECT/UNKNOWN）与理由。"
          "只覆盖基本面与监管类硬雷，不含消息面 —— 消息面用 live_news_briefing。",
          {"type": "object", "properties": {
              "code": {"type": "string", "description": "6 位代码，不传返回全部"}},
           "required": []},
          _live_risk_check),
    _tool("live_performance",
          "策略实盘绩效：区间收益、最大回撤、核对天数。样本很少，只作方向参考。",
          {"type": "object", "properties": {}, "required": []},
          _live_performance),
    _tool("live_history",
          "决策文件日期序列 + 账户核对序列，用于追溯。",
          {"type": "object", "properties": {
              "days": {"type": "integer", "description": "最多 120，默认 30"}},
           "required": []},
          _live_history),
    _tool("live_trend",
          "跨日 rank 追踪：个股名次随日期变化 + 均名次/波动/斜率/连在Top。",
          {"type": "object", "properties": {
              "days": {"type": "integer", "description": "2~30，默认 10"}},
           "required": []},
          _live_trend),
    _tool("live_pipeline_health",
          "盘前闸门：今天的决策/排雷是否是「该有的那一天」。"
          "注意 expected_decision_date 是上一交易日（策略用上一交易日收盘生成决策）。",
          {"type": "object", "properties": {}, "required": []},
          _live_pipeline_health),
    _tool("live_factor_ic",
          "因子 IC：rank 与未来 h 个交易日收益的横截面相关性。"
          "因子值取 -rank，故 IC>0 表示排名越靠前收益越高；IC<0 表示短期反转。",
          {"type": "object", "properties": {
              "max_h": {"type": "integer", "description": "最大持有期 1~30，默认 10"}},
           "required": []},
          _live_factor_ic),
    _tool("live_news_search",
          "舆情搜索（DeepSeek Search）。返回标题/摘要/日期/权威度 + 规则打标的风险词。",
          {"type": "object", "properties": {
              "q": {"type": "string", "description": "搜索词"},
              "count": {"type": "integer", "description": "1~20，默认 10"}},
           "required": ["q"]},
          _live_news_search),
    _tool("live_news_briefing",
          "持仓 + 买入候选的舆情简报（风险词命中数 + 风险条目）。",
          {"type": "object", "properties": {
              "count": {"type": "integer", "description": "每只股票取几条 1~10，默认 6"}},
           "required": []},
          _live_news_briefing),
    _tool("live_reconcile",
          "成交自动对账：用 fills 校验账户资金/持仓变动。"
          "L1 账本自洽（数量×价格≈金额）、L2 现金闭环（快照间现金变化 vs 成交推算）、"
          "L3 持仓闭环。verdict=PASS/FAIL，SKIP 表示缺数据不等于对上。",
          {"type": "object", "properties": {
              "date": {"type": "string", "description": "8 位日期，如 20261023；不传取今天"}},
           "required": []},
          _live_reconcile),
]

_BY_NAME = {t["name"]: t for t in TOOLS}


def list_tools() -> list[dict]:
    """给 MCP / 前端列工具用（剔除 executor，不可序列化）。"""
    return [{k: v for k, v in t.items() if k != "executor"} for t in TOOLS]


def call(name: str, args: dict | None = None) -> dict:
    """统一调用入口。任何异常都转成 {error}，不让 agent 拿到裸堆栈。"""
    t = _BY_NAME.get(name)
    if not t:
        return {"error": f"未知工具: {name}", "available_tools": list(_BY_NAME)}
    args = args or {}
    try:
        return t["executor"](**args)
    except TypeError as e:
        return {"error": f"参数错误: {e}",
                "schema": t["parameters"]}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[-800:]}


def _self_test():
    """冒烟：逐个调用（不打印敏感内容），确认没有 import/参数硬伤。"""
    print(f"L0 工具 {len(TOOLS)} 个：")
    for t in TOOLS:
        need = (t["parameters"].get("required") or [])
        if need:
            print(f"  - {t['name']:<22} (需要参数 {need}，跳过执行)")
            continue
        r = call(t["name"])
        flag = "ERR" if (isinstance(r, dict) and r.get("error")) else "ok "
        extra = ""
        if isinstance(r, dict) and r.get("error"):
            extra = "  " + str(r["error"])[:90]
        print(f"  - {t['name']:<22} {flag}{extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
