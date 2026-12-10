# -*- coding: utf-8 -*-
"""量化研究工作台（workbench）—— 统一运行记录 + 统一执行引擎的最小闭环。

对外入口（三个平等入口，全部走 `runner.submit_run`）：
  · 页面/API : `submit_from_http(payload)`
  · 命令行   : `submit_from_cli(payload)`（或 `python -m backend.workbench.cli run`）
  · Agent    : `submit_from_agent(tool_args)`

文档：`docs/workbench/{P0_ENTRY_MAP,P0_PROTOCOL_v0,P0_MIGRATION_PLAN,DECISIONS}.md`
"""
from .engine import EngineError, MarketData, run as run_engine
from .models import RunRequest, TargetPortfolio
from .runner import (RequestError, build_request, replay_run, submit_from_agent,
                     submit_from_cli, submit_from_http, submit_run)

__all__ = [
    "EngineError", "MarketData", "run_engine",
    "RunRequest", "TargetPortfolio",
    "RequestError", "build_request", "submit_run",
    "submit_from_http", "submit_from_cli", "submit_from_agent", "replay_run",
]
