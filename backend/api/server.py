# -*- coding: utf-8 -*-
"""Web API v2 — create_app factory.

Serves the Tauri/Vue frontend. Binds 127.0.0.1 only (local desktop app).
Heavy work goes through the JobManager; all responses use the uniform envelope.
"""
import os
import sys
import threading

# Make both flat backend modules (data_manager, akshare_source, indicators, ...)
# and package modules (backend.agent.*, backend.trade_engine.*) importable.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BACKEND = os.path.join(_ROOT, "backend")
for _p in (_ROOT, _BACKEND):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 清除代理环境变量(避免 AKShare 走代理失败), 与 app.py 一致
for _k in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"]:
    os.environ.pop(_k, None)

from flask import Flask, Response
from flask_cors import CORS

#: P2 首启宪章写入线程：进程级单例（create_app 多次调用也只起一个线程）。
_FIRST_RUN_LOCK = threading.Lock()
_FIRST_RUN_THREAD: threading.Thread | None = None
_FIRST_RUN_ENV = "SC_COMPANY_FIRST_RUN"


def _start_company_first_run(app):
    """启动首启宪章写入 daemon 线程（不等待运行时 ready，不阻塞 create_app）。

    线程内调用 :func:`backend.company.first_run.wait_and_apply`：轮询运行时
    ``/state`` 到 ready 后幂等写入 company/policy/executor 与 7 个 inbox Source
    配置；结果由 first_run 模块记录，``GET /api/company/first-run`` 可读。
    """
    global _FIRST_RUN_THREAD
    with _FIRST_RUN_LOCK:
        if _FIRST_RUN_THREAD is not None and _FIRST_RUN_THREAD.is_alive():
            return _FIRST_RUN_THREAD
        from backend.company import first_run

        # 先取出函数引用：测试 patch 在 create_app 返回后恢复也不影响已启动线程。
        runner = first_run.wait_and_apply

        def _run() -> None:
            try:
                result = runner(timeout=180.0)
            except Exception as exc:  # noqa: BLE001 - 首启失败只告警，不影响 API
                first_run.record_apply({
                    "applied": False,
                    "runtime_ready": False,
                    "reason": "wait_failed",
                    "steps": [],
                    "error": str(exc)[:300],
                })
                app.logger.warning("公司宪章首启写入异常（不影响 API）: %s", exc)
                return
            summary = result.get("summary") or {}
            if result.get("applied"):
                app.logger.info(
                    "公司宪章首启写入完成：rules=%s books=%s sources=%s",
                    summary.get("rules"), summary.get("books"), summary.get("sources"),
                )
            else:
                app.logger.warning(
                    "公司宪章首启写入未完成：reason=%s steps=%s",
                    result.get("reason"), len(result.get("steps") or []),
                )

        thread = threading.Thread(
            target=_run, name="company-first-run", daemon=True
        )
        _FIRST_RUN_THREAD = thread
        thread.start()
        return thread


def _reset_company_first_run_for_tests() -> None:
    """清空线程单例（测试用；不会终止已在运行的线程）。"""
    global _FIRST_RUN_THREAD
    with _FIRST_RUN_LOCK:
        _FIRST_RUN_THREAD = None


def create_app():
    app = Flask(__name__)
    # 本地桌面应用: 只允许 Tauri webview 与 vite dev origin
    # 注意: Windows 上 Tauri v2 的页面 origin 是 http://tauri.localhost（http，不是 https）
    #       —— 之前只放了 tauri://localhost 与 https://tauri.localhost，
    #       导致打包版里所有请求被 CORS 拦掉（表现为"后端连接不上"）。
    CORS(app, origins=[
        "http://localhost:5173", "http://127.0.0.1:5173",     # vite dev
        "http://tauri.localhost",                             # Windows 打包版
        "tauri://localhost", "https://tauri.localhost",       # macOS / Linux 打包版
        "http://localhost", "http://127.0.0.1",               # 本地 file/端口直连兜底
    ])

    # 全局异常 -> 统一错误信封(避免裸露 HTML 错误页)
    from .envelope import err

    @app.errorhandler(404)
    def _404(e):
        return err(404, "not_found", "接口不存在")

    @app.errorhandler(405)
    def _405(e):
        return err(405, "method_not_allowed", "方法不允许")

    @app.errorhandler(500)
    def _500(e):
        return err(500, "server_error", "服务器内部错误")

    @app.errorhandler(Exception)
    def _unhandled(e):
        return err(500, "unhandled", str(e))

    from .blueprints import system, jobs_bp, market, trade, kline, picks, overview, research, agentops, pipeline
    for mod in (system, jobs_bp, market, trade, kline, picks, overview, research, agentops, pipeline):
        app.register_blueprint(mod.bp)
    # v2 研究交互(回测/因子研究/组合纸面盘/策略对比) — 复用桌面版研究能力
    from .blueprints import research_v2
    app.register_blueprint(research_v2.bp)
    # Agent 操盘台 (SSE tool-calling 聊天)
    from .blueprints import agent_chat
    app.register_blueprint(agent_chat.bp)
    # 自主策略进化闭环 (分阶段 job)
    from .blueprints import optimize
    app.register_blueprint(optimize.bp)
    # AI 定时自主交易 (后台线程)
    from .blueprints import scheduler_bp
    app.register_blueprint(scheduler_bp.bp)
    scheduler_bp.ensure_started()
    # 策略回放器 (K线逐日回放: 买卖点/持仓高亮)
    from .blueprints import replay
    app.register_blueprint(replay.bp)

    # 量化研究工作台 (统一运行记录 + 统一执行引擎 + 跨入口验收)
    from .blueprints import workbench
    app.register_blueprint(workbench.bp)

    # 量化虚拟公司运行时 (dsh 子进程: 状态/健康/启停/profile)
    from .blueprints import agent_runtime as agent_runtime_bp
    app.register_blueprint(agent_runtime_bp.bp)

    # 原生 Harness 引擎（P16：stock-classroom 内 TS 引擎；P0）
    from .blueprints import harness as harness_bp
    app.register_blueprint(harness_bp.bp)
    # 公司自主运行（默认关闭；SC_COMPANY_AUTONOMY=1 或前端开关开启）
    harness_bp.start_autonomy_if_configured()

    # 量化虚拟公司数据面 (Q3 审计视图: 簿/账户/风控/证据/审计/纸面意向, 只读优先)
    from .blueprints import company as company_bp
    app.register_blueprint(company_bp.bp)

    # 统一交易环境 (trading-agent/agent_env 作为唯一权威执行器; 旧 trainer 隔离保留)
    from .blueprints import replay_env
    app.register_blueprint(replay_env.bp)
    # AI 操盘手 (长期自主 LLM 交易员: 专属账户 + 每日决策 + 长期记忆)
    from .blueprints import trader
    app.register_blueprint(trader.bp)
    # 模拟盘可视化 (对接 stock-ml 模拟账户快照)
    from .blueprints import sim
    app.register_blueprint(sim.bp)
    # 实盘操作 (桥接 trade-automation：盘前启动/读持仓资金成交/实时行情/下单/收盘快照)
    from .blueprints import live
    app.register_blueprint(live.bp)
    # 实盘策略决策 (只读展示 pali 的 decision CSV + 排雷 JSON —— 为策略服务)
    from .blueprints import strategy
    app.register_blueprint(strategy.bp)
    # 回测报告（OSkhQuant 风格：基准对比/回撤/每日盈亏/交易明细/个股买卖点）
    from .blueprints import backtest_report
    app.register_blueprint(backtest_report.bp)
    # 舆情雷达（DeepSeek Search API —— 消息面，补「排雷只查基本面」的盲区）
    from .blueprints import news
    app.register_blueprint(news.bp)
    # 因子挖掘 (公式搜索 + 回测奖励, AlphaGPT 式)
    from .blueprints import alpha
    app.register_blueprint(alpha.bp)

    # Alpha-GPT 研究台：只读 stock-ml 的 factor_gpt 产物（独立于上面的本地 alpha 引擎）
    from .blueprints import alpha_gpt
    app.register_blueprint(alpha_gpt.bp)

    # Alpha Lab：把因子研究实验室搬进软件（预注册 → 冻结 → 运行 → 审计 → agent 自主循环）
    from .blueprints import alpha_lab
    app.register_blueprint(alpha_lab.bp)
    # 研究实验室的定时研究线程（每日自动跑一轮 + 每周周报）
    from backend.alpha_lab import schedule as alpha_lab_schedule
    alpha_lab_schedule.ensure_started()
    # 回测/因子报告 (自包含 HTML)
    from .blueprints import report as report_bp
    app.register_blueprint(report_bp.bp)
    # 通知/告警 (任务失败、每日自动化异常、webhook 可选)
    from .blueprints import notify_bp
    app.register_blueprint(notify_bp.bp)
    # ETF (全市场列表/单只K线/多只归一化对比)
    from .blueprints import etf
    app.register_blueprint(etf.bp)
    # 个股资金流日频 (历史查询)
    from .blueprints import fund_flow
    app.register_blueprint(fund_flow.bp)
    # 龙虎榜 + 融资融券
    from .blueprints import lhb_margin
    app.register_blueprint(lhb_margin.bp)
    # 股东户数 / 基金持仓(季度)
    from .blueprints import holder
    app.register_blueprint(holder.bp)
    # 基金套利（LOF 折溢价）
    from .blueprints import fund_arb
    app.register_blueprint(fund_arb.bp)
    # 数据资产总览：库/表体积与新鲜度、数据来源矩阵、管线步骤（「数据」页两个 Tab 的数据面）
    from .blueprints import datahub
    app.register_blueprint(datahub.bp)
    # Agent Gateway v1 (/api/agent/v1) — 能力分级 R/W/B/T + 审计/幂等/限流，供外部 agent/MCP 调用
    from backend.agent.routes import register as register_agent_gateway
    register_agent_gateway(app)
    from backend.agent import store as agent_store
    agent_store.ensure_schema()

    # Prometheus 指标（文本格式）+ JSON 视图（供前端/看板）
    @app.route("/metrics")
    def metrics_endpoint():
        from backend import metrics as _m
        return Response(_m.render_prometheus(_m.collect()), mimetype="text/plain; version=0.0.4")

    @app.route("/api/system/metrics")
    def metrics_json():
        from backend import metrics as _m
        return {"code": 0, "data": _m.collect(), "message": "ok"}

    @app.route("/")
    def root():
        return {"service": "stock-classroom-web", "version": "5.4",
                "hint": "前端由 Tauri/Vue 提供; 这里是 API 服务"}

    # 首启公司库初始化（进程启动时一次，不在请求里建库）：
    # 桌面壳设 SC_COMPANY_AUTO_INIT=1；失败只记日志，不影响 API 启动，
    # 驾驶舱会按 company_unavailable 给出初始化引导。
    if os.environ.get("SC_COMPANY_AUTO_INIT", "").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            from backend.company.bootstrap import ensure_company
            from backend.company import DEFAULT_DB_PATH

            ensure_company(os.environ.get("SC_COMPANY_DB") or DEFAULT_DB_PATH, actor="app-startup")
        except Exception as exc:  # noqa: BLE001 - 启动初始化尽力而为
            app.logger.warning("公司库首启初始化失败（稍后可手动执行）: %s", exc)

    # agent 运行时自动启动 + 看门狗（P0-2，进程启动时一次，不在请求里做）：
    # 桌面壳注入 SC_AGENT_RUNTIME_AUTO_START=1 / SC_AGENT_RUNTIME_WATCHDOG=1；
    # install_watchdog 立即返回（不等待运行时 ready），失败只记日志、不阻塞 API 启动。
    if os.environ.get("SC_AGENT_RUNTIME_AUTO_START") or os.environ.get("SC_AGENT_RUNTIME_WATCHDOG"):
        try:
            from backend.agent_runtime.watchdog import install_watchdog

            install_watchdog()
        except Exception as exc:  # noqa: BLE001 - 自动启动尽力而为
            app.logger.warning("agent 运行时自动启动/看门狗安装失败（不影响 API）: %s", exc)

    # 公司经营调度线程（P0-1）：桌面壳注入 SC_COMPANY_SCHEDULER=1。
    # 按 company.cadence（读不到时回落默认表）在交易日执行盘前/收盘/周度/月度任务；
    # 线程 daemon、内部吞异常，启动失败只记日志，不影响 API。
    if os.environ.get("SC_COMPANY_SCHEDULER", "").strip() == "1":
        try:
            import atexit

            from backend.company.scheduler import scheduler_thread_alive, start_background, stop_background

            if not scheduler_thread_alive():
                start_background()
                atexit.register(stop_background)
                app.logger.info("公司经营调度线程已启动（SC_COMPANY_SCHEDULER=1）")
        except Exception as exc:  # noqa: BLE001 - 调度失败尽力而为
            app.logger.warning("公司经营调度线程启动失败（不影响 API）: %s", exc)

    # 首启公司宪章 / 7 个 inbox Source 配置（P2）：桌面壳注入
    # SC_COMPANY_FIRST_RUN=1（+ SC_COMPANY_INBOX）。daemon 线程先等运行时 ready
    # 再幂等写入；失败只 warning，不阻塞 API 启动。
    if os.environ.get(_FIRST_RUN_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            _start_company_first_run(app)
        except Exception as exc:  # noqa: BLE001 - 首启失败尽力而为
            app.logger.warning("公司宪章首启线程启动失败（不影响 API）: %s", exc)

    return app
