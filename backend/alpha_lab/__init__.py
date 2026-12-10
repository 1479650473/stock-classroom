# -*- coding: utf-8 -*-
"""Alpha Lab —— 把因子研究实验室搬进软件内部。

模块：
    spec       预注册规格（可证伪假设 + 参数范围 + 判定门，freeze 后不可改）
    manifest   冻结清单（窗口数据哈希 / 代码指纹 / 口径），防"数据或代码悄悄变了"
    registry   研究注册表（SQLite data/alpha_lab.db：study/run/audit/note）
    runner     执行器（GA 搜索 + 同预算随机对照 + 样本外 + 成本 + 因果 canary）
    audit      审计门（A1~A9 硬检查 → pass/weak/fail）
    service    串联层（人 / agent / director 共用同一条路径）
    director   研究主管（LLM 自主循环：写规格 → 冻结 → 跑 → 审计 → 写日志）
    tools      agent 工具集（注册进 backend/agent/toolkit）

一句话：**让 AI 能做研究，但不能自己说"成功"。**
结论只有过审计门（pass）才能进入下一轮，且永远标注"不代表可交易 alpha"。
"""
from __future__ import annotations

from . import audit, director, manifest, registry, runner, service, spec, tools  # noqa: F401

__all__ = ["spec", "manifest", "registry", "runner", "audit", "service", "director", "tools"]
