# -*- coding: utf-8 -*-
"""Agent Gateway 的 MCP server —— 薄包 R+B(读/回测)，默认不暴露交易。

设计对齐 QuantDinger：MCP 是 /api/agent/v1 的可选附加层，不是平行实现。
- token 从环境变量 SC_AGENT_TOKEN 读取(绝不让模型提供凭据)
- 只暴露 R(读) + B(回测)，交易(T)默认不暴露给 MCP
- 走 stdio(默认，IDE/本地)或 streamable-http(远程代理)传输

启动(项目根)：
  SC_AGENT_TOKEN=sc_agent_xxx python -m backend.agent.mcp_server
  # 或 QUANTDINGER_MCP_TRANSPORT=sse / streamable-http 切换
"""
from __future__ import annotations

import os
from typing import Any, Optional

import requests
from mcp.server.mcpserver import MCPServer

BASE_URL = os.environ.get("SC_AGENT_BASE_URL", "http://127.0.0.1:5000")
TOKEN = os.environ.get("SC_AGENT_TOKEN", "").strip()
TRANSPORT = os.environ.get("SC_MCP_TRANSPORT", "stdio").lower()

mcp = MCPServer("stock-classroom-agent")


def _headers() -> dict:
    return {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}


def _call(method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None) -> Any:
    """调用网关并解包 {code, data}。失败抛 RuntimeError。"""
    url = BASE_URL + path
    try:
        if method == "GET":
            r = requests.get(url, headers=_headers(), params=params, timeout=60)
        else:
            r = requests.post(url, headers=_headers(), json=body or {}, params=params, timeout=60)
        payload = r.json()
    except Exception as e:
        raise RuntimeError(f"网关调用失败({path}): {e}")
    if not r.ok or payload.get("code", 0) != 0:
        err = payload.get("error") or payload
        raise RuntimeError(f"{err.get('message', err)}")
    return payload.get("data")


def _wait_job(job_id: str, poll: int = 2, timeout: int = 120) -> dict:
    """轮询异步回测 job 直到结束。"""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = _call("GET", f"/api/agent/v1/jobs/{job_id}")
        if j and j.get("status") in ("succeeded", "failed", "cancelled"):
            return j
        time.sleep(poll)
    raise RuntimeError(f"job {job_id} 超时未完成")


# ── R：宏观 ───────────────────────────────────────────────────────────
@mcp.tool()
def macro_regime() -> dict:
    """全球宏观 regime(整体+类别+每指标最新/变化/趋势/新鲜度)，供生成/修订A股策略时读宏观语境。"""
    return _call("GET", "/api/agent/v1/macro/regime")


@mcp.tool()
def macro_indicators(category: Optional[str] = None) -> list:
    """列出影响A股的宏观指标目录(可选 category: equity/fx/rate/commodity/vol)。"""
    return _call("GET", "/api/agent/v1/macro/indicators", params={"category": category})


# ── R：目录 ───────────────────────────────────────────────────────────
@mcp.tool()
def catalog_stats() -> dict:
    """标的池统计(总数/活跃/板块数)。"""
    return _call("GET", "/api/agent/v1/catalog/stats")


@mcp.tool()
def catalog_sectors() -> list:
    """可用板块枚举(用于 select 校验)。"""
    return _call("GET", "/api/agent/v1/catalog/sectors")


@mcp.tool()
def catalog_select(sector: Optional[str] = None, board: Optional[str] = None,
                   status: Optional[str] = "active", name_kw: Optional[str] = None) -> list:
    """按条件筛标的池(sector/board=sh|sz/status=active|delisted/name_kw)。非法值报错并列出可用板块。"""
    return _call("GET", "/api/agent/v1/catalog/select",
                 params={"sector": sector, "board": board, "status": status, "name_kw": name_kw})


@mcp.tool()
def catalog_describe(code: str) -> dict:
    """单标的元数据(名称/板块/状态/所属粗赛道)。"""
    return _call("GET", f"/api/agent/v1/catalog/describe/{code}")


@mcp.tool()
def catalog_search(keyword: str, limit: int = 30) -> list:
    """按名称关键词搜股票。"""
    return _call("GET", "/api/agent/v1/catalog/search", params={"q": keyword, "limit": limit})


@mcp.tool()
def catalog_boards(limit: int = 20, board_type: Optional[str] = None) -> list:
    """东财行业/概念板块热力(含龙头/涨跌)。board_type: industry|concept。"""
    return _call("GET", "/api/agent/v1/catalog/boards", params={"limit": limit, "type": board_type})


@mcp.tool()
def catalog_leader_of(name: str) -> dict:
    """按板块名找东财板块龙头。"""
    return _call("GET", "/api/agent/v1/catalog/leader-of", params={"name": name})


# ── R：因子 / K线 ─────────────────────────────────────────────────────
@mcp.tool()
def factors(category: Optional[str] = None) -> list:
    """策略契约可用的因子 key(价格/均线/MACD/RSI/布林/派生/布尔/交叉)。"""
    return _call("GET", "/api/agent/v1/factors", params={"category": category})


@mcp.tool()
def klines(code: str, days: int = 180) -> dict:
    """单标的日K(含技术指标enriched)，供策略回测前的数据核查。"""
    return _call("GET", "/api/agent/v1/klines", params={"code": code, "days": days})


# ── R：策略 / 组合 ────────────────────────────────────────────────────
@mcp.tool()
def list_strategies() -> list:
    """列出本 agent 已保存的声明式策略。"""
    return _call("GET", "/api/agent/v1/strategies")


@mcp.tool()
def get_strategy(strategy_id: int) -> dict:
    """取单个声明式策略详情(含契约JSON)。"""
    return _call("GET", f"/api/agent/v1/strategies/{strategy_id}")


@mcp.tool()
def positions() -> dict:
    """模拟账户持仓(组合读数)。"""
    return _call("GET", "/api/agent/v1/positions")


# ── B：回测(异步 -> 轮询) ─────────────────────────────────────────────
@mcp.tool()
def submit_backtest(strategy_id: int, params: Optional[dict] = None) -> dict:
    """提交异步回测，立即返回 {job_id, status}。params 可覆盖 initial_balance/bars。"""
    return _call("POST", "/api/agent/v1/backtest/run",
                 body={"strategy_id": strategy_id, "params": params or {}})


@mcp.tool()
def run_backtest_and_wait(strategy_id: int, params: Optional[dict] = None) -> dict:
    """提交回测并阻塞等待完成，返回指标+最近成交+权益尾部。"""
    j = _call("POST", "/api/agent/v1/backtest/run",
              body={"strategy_id": strategy_id, "params": params or {}})
    return _wait_job(j["job_id"])


@mcp.tool()
def get_job(job_id: str) -> dict:
    """查异步 job 状态/结果。"""
    return _call("GET", f"/api/agent/v1/jobs/{job_id}")


@mcp.tool()
def cancel_job(job_id: str) -> dict:
    """取消未完成的回测 job。"""
    return _call("POST", f"/api/agent/v1/jobs/{job_id}/cancel")

# ── L0：实盘管理（只读）────────────────────────────────────────────────
# 2026-10-22 新增。此前 MCP 的 17 个工具全是"研究"向（宏观/目录/因子/K线/回测），
# 缺"管理实盘策略"的能力。这组工具让 agent 能看见：决策/排雷/账户/持仓/绩效/
# 跨日名次/盘前闸门/因子IC/舆情。定义唯一来源是 backend/agent/live_tools.py。
# 全部 L0 只读：不会改动交易/账户/策略状态。真实下单永不暴露给 MCP。

def _live(tool: str, **args) -> dict:
    body = {k: v for k, v in args.items() if v is not None}
    return _call("POST", f"/api/agent/v1/live/{tool}", body=body)


@mcp.tool()
def live_decision(date: Optional[str] = None) -> dict:
    """读实盘策略决策：池内 rank / pred / ff20 / ff_ok。date 传 8 位如 20261021，不传取最新。
    注意 rank 是【池内(100只)排名】，不是全市场排名。"""
    return _live("live_decision", date=date)


@mcp.tool()
def live_action_card() -> dict:
    """今日行动卡：买入/持仓/卖出结论 + 阻塞原因 + 硬约束 + 盘前闸门。
    这是人看到的那张卡的机器版，口径完全一致。actionable=false 表示无需人工动作。"""
    return _live("live_action_card")


@mcp.tool()
def live_account() -> dict:
    """真实账户：可用资金/持仓/市值/盈亏/总资产 + 每日核对历史。
    取自 AUTO_LOG 每日核对记录，非逐笔实时。"""
    return _live("live_account")


@mcp.tool()
def live_position() -> dict:
    """当前持仓详情 + 它在最新决策里的 rank/pred/ff_ok。"""
    return _live("live_position")


@mcp.tool()
def live_risk_check(code: Optional[str] = None) -> dict:
    """排雷结果（PASS/CAUTION/REJECT/UNKNOWN）与理由。只覆盖基本面与监管硬雷，
    不含消息面 —— 消息面用 live_news_briefing。code 传 6 位如 002659。"""
    return _live("live_risk_check", code=code)


@mcp.tool()
def live_performance() -> dict:
    """实盘绩效：区间收益、最大回撤、核对天数。样本天数很少，只作方向参考。"""
    return _live("live_performance")


@mcp.tool()
def live_history(days: int = 30) -> dict:
    """决策文件日期序列 + 账户核对序列，用于追溯。days 1~120。"""
    return _live("live_history", days=days)


@mcp.tool()
def live_trend(days: int = 10) -> dict:
    """跨日 rank 追踪：个股名次随日期变化 + 均名次/波动/斜率/连在 Top。days 2~30。"""
    return _live("live_trend", days=days)


@mcp.tool()
def live_pipeline_health() -> dict:
    """盘前闸门：今天的决策/排雷是否是「该有的那一天」。
    注意 expected_decision_date 是【上一交易日】——策略用上一交易日收盘生成决策。"""
    return _live("live_pipeline_health")


@mcp.tool()
def live_factor_ic(max_h: int = 10) -> dict:
    """因子 IC：rank 与未来 h 个交易日收益的横截面相关性。因子值取 -rank，
    故 IC>0 = 排名越靠前收益越高（正向有效）；IC<0 = 短期反转。max_h 1~30。"""
    return _live("live_factor_ic", max_h=max_h)


@mcp.tool()
def live_news_search(q: str, count: int = 10) -> dict:
    """舆情搜索（DeepSeek Search）。返回标题/摘要/日期/权威度 + 规则打标的风险词。
    风险标签是规则匹配，会有误报，须核对原文。"""
    return _live("live_news_search", q=q, count=count)


@mcp.tool()
def live_news_briefing(count: int = 6) -> dict:
    """持仓 + 买入候选的舆情简报（风险词命中数 + 风险条目）。count 1~10。"""
    return _live("live_news_briefing", count=count)
@mcp.tool()
def live_reconcile(date: Optional[str] = None) -> dict:
    """成交自动对账：用 fills 校验账户资金/持仓变动。
    L1 账本自洽（数量×价格≈金额）、L2 现金闭环（快照间现金变化 vs 成交推算）、
    L3 持仓闭环。verdict=PASS/FAIL；SKIP 表示缺数据，**不等于对上**。date 传 8 位如 20261023。"""
    return _live("live_reconcile", date=date)

def main():
    if not TOKEN:
        import sys
        print("ERROR: 请设置环境变量 SC_AGENT_TOKEN(用 backend.agent.cli issue 签发)", file=sys.stderr)
        return 1
    if TRANSPORT in ("sse", "streamable-http"):
        host = os.environ.get("SC_MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("SC_MCP_PORT", "8765"))
        mcp.run(transport=TRANSPORT, host=host, port=port)
    else:
        mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
