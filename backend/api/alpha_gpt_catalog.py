# -*- coding: utf-8 -*-
"""Alpha-GPT / Alpha-Factor 研究目录（静态说明数据）。

为什么单独放一个模块，而不是读 stock-ml 的 markdown：
  · 前端要展示的是**结构化结论卡片**（等级 / 触发条件 / 出处），不是整页 markdown；
  · 结论必须**经过人工筛选与分级**，不能被"最新文件"悄悄覆盖；
  · 需要标明证据等级（已冻结 / 已撤回 / 待修 bug / 探索性），这是本项目的纪律。

数据来源（人工摘自）：
  · `stock-ml/project/linglai/docs/HANDOFF_20261030.md`
  · `stock-ml/project/linglai/docs/FACTOR_GPT_STATUS.md`
  · `stock-ml/project/linglai/docs/FACTOR_GPT_H20_COMPARISON.md`
  · `stock-ml/project/linglai/docs/UNIFIED_BACKTEST_SPEC.md`
  · `stock-ml/project/linglai/docs/RETRACTED_RESULTS.md`

更新规则：结论只能**新增或升降级**，不得删除历史结论；每条必须带 source 字段。
"""
from __future__ import annotations

# 证据等级 → 前端配色语义
#   frozen      已冻结的研究基线（结论稳定，不再调参）
#   contaminated 数据已被研究决策污染，不能当独立测试集
#   retracted   数字已被审计撤回，只能"引用并标注已撤回"
#   bug         已知实现缺陷，修复前结论不可引用
#   open        未闭环线索
EVIDENCE_LEVELS = {
    "frozen": "已冻结",
    "contaminated": "已污染",
    "retracted": "已撤回",
    "bug": "已知缺陷",
    "open": "待验证",
}

RESEARCH = {
    "name": "Factor-GPT · 因子表达式搜索",
    "short": "Alpha-GPT",
    "owner": "stock-ml",
    "state": "frozen",
    "state_label": "研究基线 · 已冻结",
    "verdict": "未找到可交易 alpha；GPT 搜索不优于随机搜索",
    "verdict_level": "negative",
    "since": "2026-10-30",
    "data_version": "v2_20261025",
    "one_liner": (
        "系统完整、实验严谨，但两轮独立切分 × 三种子配对检验下，"
        "GPT 搜出的因子组合均落后于同预算随机搜索。"
    ),
    "next_step": (
        "按 HANDOFF_20261030：P0 修 H20 前视 bug 并按统一口径重跑 → "
        "P1 统一回测口径落地 → P2 前瞻验证。在此之前不再训练 GPT、不扩模型、不加种子。"
    ),
    # 页面顶部的"红线"提示（前端常显）
    "red_lines": [
        "引用任何回测数字必须带 manifest（数据指纹 / 代码 commit / 参数 / 口径快照）；无 manifest 视为不可引用。",
        "2024–2026 已参与多轮研究决策，只能作探索性证据，不得称为独立测试集。",
        "RETRACTED_RESULTS.md 是唯一权威撤回名单；引用被撤回数字必须显式标注「已撤回」。",
        "H20 前视 bug 已于 2026-10-31 修复并重跑：+7.12% 被证实是前视 artifact，修复后净超额 −13.61%，旧数字一律不可再引用。",
    ],
}

# 结论卡（顺序即展示顺序；level 见 EVIDENCE_LEVELS）
CONCLUSIONS = [
    {
        "id": "no-validated-alpha",
        "level": "frozen",
        "title": "没有已验证的可交易 alpha",
        "detail": (
            "四道闸门（机制 / 归因 / 容量 / 失效监控）下没有任何一条策略全部通过；"
            "现役实盘近 13 个交易日 −10.60%、超额 −0.23pp；"
            "策略擂台 26 个交易日里只有 D2 h20 一条正超额，样本不足以判断有效性。"
        ),
        "source": "HANDOFF_20261030.md §3.1 · STRATEGY_ADMISSION_REVIEW_20261027.md",
        "metric": {"label": "通过四道闸门的策略", "value": "0", "tone": "negative"},
    },
    {
        "id": "gpt-vs-random",
        "level": "frozen",
        "title": "GPT 搜索不优于随机搜索",
        "detail": (
            "两轮独立切分、三种子配对检验：5 日 GPT Top20 超额 −10.5~−13.3%（随机 −3.2~−5.6%）；"
            "20 日旧候选池 GPT −8.6~−16.3%（随机 +10.3~+19.9%），三个种子 CI 全部低于 0；"
            "20 日重训后 GPT 改善 2.3–7.0pp，但仍全部落后随机。Factor-GPT 已冻结。"
        ),
        "source": "HANDOFF_20261030.md §3.4 · FACTOR_GPT_H20_COMPARISON.md",
        "metric": {"label": "显著跑赢随机的种子", "value": "0 / 3", "tone": "negative"},
    },
    {
        "id": "winrate-not-alpha",
        "level": "frozen",
        "title": "「日胜率 67%」不是 alpha，甚至不是赚钱概率",
        "detail": (
            "因子库里的「日胜率」= Top10% 组合当天跑赢同池等权基准的天数占比（基准线≈50%），"
            "是在搜索段（2010–2020）的样本内统计，单位是「天」不是「笔」；"
            "「超额z」也是除以当日横截面离散度后的标准化值，0.09 是 0.09 个标准差，不是 +9%。"
            "同一口径下随机因子 Top20 的验证段日胜率是 66.7%，与 GPT 的 67.6% 几乎相同；"
            "而测试段 GPT 组合超额 −12.17%、跑赢基准占比 0%，随机基线 +2.64%、55%。"
            "→ 高胜率主要反映这段市场的「头部相对基准的常态」+ 样本内拟合，不是可交易的 alpha。"
        ),
        "source": "reward.py:long/long_win · eval/summary.json · 因子库校准条",
        "metric": {"label": "随机因子验证段日胜率", "value": "66.7%", "tone": "warn"},
    },
    {
        "id": "h20-lookahead",
        "level": "frozen",
        "title": "H20 前视 bug 已修复：+7.12% 是前视造出来的假超额",
        "detail": (
            "2026-10-31 上游修复并重跑（`ic_lag=20`、`lookahead_fixed=True`）："
            "调仓日 t 现在只能用 t−20 之前就已实现的 IC 来算因子权重。"
            "同一套代码、同一段数据，净超额从 **+7.03% 变成 −13.61%** —— "
            "前视 bug 贡献了约 20.6pp 的虚假超额。"
            "换成 test-scope 口径后是 −17.05%，加涨跌停/停牌过滤后 −13.96%。"
            "结论：H20 基础因子组合在修复后**没有正超额**，与「未找到可交易 alpha」一致。"
        ),
        "source": "eval_p1/h20_strategy_detail.json · h20_strategy_detail_reproduce_bug.json · HANDOFF §3.5",
        "metric": {"label": "修复前 → 修复后 净超额", "value": "+7.03% → −13.61%", "tone": "negative"},
    },
    {
        "id": "contaminated-period",
        "level": "contaminated",
        "title": "2024–2026 不能当独立测试集",
        "detail": (
            "这段数据已参与多轮研究决策（模型选择、奖励调参、组合配置、持有期选择），"
            "可用于探索性分析，但任何「测试集表现」都必须标注「已污染，非独立」。"
        ),
        "source": "HANDOFF_20261030.md §3.2",
        "metric": {"label": "独立测试集区间", "value": "无", "tone": "warn"},
    },
    {
        "id": "retracted-numbers",
        "level": "retracted",
        "title": "大量旧数字已被审计撤回",
        "detail": (
            "EXP1–292 逐项复核后，多条年化/收益被撤回或降级（当日资金流用同日 close 成交、"
            "重叠期连乘、每年 50 期年化、ST 用当前名称回填等）。"
            "RETRACTED_RESULTS.md 是唯一权威黑名单。"
        ),
        "source": "HANDOFF_20261030.md §3.3 · RETRACTED_RESULTS.md",
        "metric": {"label": "审计台账规模", "value": "EXP1–292", "tone": "neutral"},
    },
    {
        "id": "h20-tradability",
        "level": "open",
        "title": "H20 可交易性（修复后重跑）：过滤后更差一点",
        "detail": (
            "修复前视后重跑：原始口径净超额 −13.61% → 加入涨跌停/停牌过滤后 −13.96%"
            "（Sharpe 0.18），换手 75%，组合容量中位 2.76 亿、最小 1.05 亿。"
            "可交易性过滤没有改变方向，只是让本来就负的超额再降一点。"
        ),
        "source": "eval_p1/h20_tradability.json（2026-10-31 重跑）",
        "metric": {"label": "可交易口径净超额", "value": "−13.96%", "tone": "negative"},
    },
    {
        "id": "h20-signal-weak",
        "level": "open",
        "title": "20 日持有期的正超额是「线索」，不是「结论」",
        "detail": (
            "不重叠调仓口径（每 20 日调仓、31 期、双边 0.6% 成本）下净超额 +7.12%，"
            "但时间区块 bootstrap 的 95% CI 为 [−0.61%, +0.81%] 单期口径、跨不过 0；"
            "分年看 2024 +6.07% / 2025 +0.23% / 2026 +14.59%，2026 只有 8 期。"
            "另一个「每日错开建仓」实现给出反向结果（该实现年化口径有 bug，数值不可引用，"
            "但方向本身是脆弱的旁证）。结论：值得按统一口径重跑验证，但现在不能当收益预期。"
        ),
        "source": "eval_p1/horizon_experiment.json · horizon_robustness.json",
        "metric": {"label": "20 日净超额（bootstrap CI 跨 0）", "value": "+7.12%", "tone": "warn"},
    },
    {
        "id": "ml-baseline",
        "level": "frozen",
        "title": "常规 ML 组合同样跑输基准",
        "detail": (
            "在 71 个基础因子上做 Ridge 回归超额 −7.48%、HistGradientBoosting 超额 −8.45%"
            "（同一切分、同一基准）。说明问题不在「搜索算法」而在**因子池与组合方式本身**。"
        ),
        "source": "eval_p1/ml_baseline.json",
        "metric": {"label": "Ridge / HistGB 超额", "value": "−7.5% / −8.5%", "tone": "negative"},
    },
]

# 源文档目录（前端「文档」区展示；不读内容，只给定位与状态）
DOCS = [
    {
        "key": "handoff",
        "title": "项目交接报告（新 session 入口）",
        "path": "project/linglai/docs/HANDOFF_20261030.md",
        "status": "当前有效",
        "summary": "项目全貌、五个必读结论、P0–P3 优先级、不要做清单。",
        "primary": True,
    },
    {
        "key": "factor-gpt-status",
        "title": "Factor-GPT 主报告",
        "path": "project/linglai/docs/FACTOR_GPT_STATUS.md",
        "status": "当前有效",
        "summary": "系统架构、P0–P2 全部历史、搜索/评估结论。",
        "primary": True,
    },
    {
        "key": "h20-comparison",
        "title": "20 日 GPT vs 随机（两阶段）",
        "path": "project/linglai/docs/FACTOR_GPT_H20_COMPARISON.md",
        "status": "当前有效",
        "summary": "两轮独立切分下的配对检验，GPT 两阶段均落后随机。",
        "primary": True,
    },
    {
        "key": "unified-spec",
        "title": "统一回测口径（10 条硬性规定）",
        "path": "project/linglai/docs/UNIFIED_BACKTEST_SPEC.md",
        "status": "当前有效",
        "summary": "唯一回测实现 backtest_core.py 的口径定义；新结果必须带 manifest。",
        "primary": True,
    },
    {
        "key": "retracted",
        "title": "撤回数字黑名单",
        "path": "project/linglai/docs/RETRACTED_RESULTS.md",
        "status": "当前有效",
        "summary": "被审计撤回/降级的数字清单，引用必须标注。",
        "primary": True,
    },
    {
        "key": "audit-ledger",
        "title": "实验审计台账 EXP1–292",
        "path": "project/linglai/docs/EXPERIMENT_AUDIT_LEDGER_20261027.md",
        "status": "当前",
        "summary": "逐项复核 292 项实验的口径与结论。",
        "primary": False,
    },
    {
        "key": "admission",
        "title": "策略准入评审（四道闸门）",
        "path": "project/linglai/docs/STRATEGY_ADMISSION_REVIEW_20261027.md",
        "status": "当前",
        "summary": "机制/归因/容量/失效监控四道闸门的评审结论。",
        "primary": False,
    },
    {
        "key": "synthesis",
        "title": "近 300 项研究综述",
        "path": "project/linglai/docs/EXPERIMENTS_SYNTHESIS_20261026.md",
        "status": "当前（含口径警告）",
        "summary": "阶段总结；注意其中的口径警告。",
        "primary": False,
    },
    {
        "key": "data-audit",
        "title": "数据审计计划与结论",
        "path": "project/linglai/docs/FACTOR_GPT_DATA_AUDIT_PLAN.md",
        "status": "当前",
        "summary": "面板数据质量审计、异常标记与处理口径。",
        "primary": False,
    },
    {
        "key": "h20-tradability",
        "title": "H20 可交易性报告",
        "path": "project/linglai/docs/H20_TRADABILITY.md",
        "status": "当前（前视 bug 待修）",
        "summary": "策略冻结、复现、持仓结构、交易可行性与容量。",
        "primary": False,
    },
    {
        "key": "advisor-brief",
        "title": "旧简报（已过时）",
        "path": "project/linglai/docs/FACTOR_GPT_ADVISOR_BRIEF.md",
        "status": "不要引用结论",
        "summary": "反转结论已撤回，仅作历史记录。",
        "primary": False,
    },
    {
        "key": "readme",
        "title": "factor_gpt 代码说明",
        "path": "project/linglai/factor_gpt/README.md",
        "status": "当前",
        "summary": "代码目录、常用命令、产物说明。",
        "primary": False,
    },
]

# 因子指标口径定义（前端「因子库」抽屉与表头提示直接用；防止把 z 值当收益、
# 把日相对胜率当赚钱概率 —— 这两个误读在本项目历史上真实发生过）
METRIC_DEFS = {
    "reward": {
        "label": "search reward",
        "formula": "0.55·ICIR归一 + 0.45·超额z归一 − 0.15·换手 − 0.02·复杂度 − 惩罚",
        "note": "搜索段（2010–2020）内的综合分，只用于筛选候选，不是收益。",
        "unit": "无量纲",
    },
    "ic": {
        "label": "IC（秩相关）",
        "formula": "每日 cs_rank(因子) 与 cs_rank(y) 的相关系数，再对日取均值",
        "note": "已按搜索段方向 orient 取正；只看排序能力，不含成本与容量。",
        "unit": "无量纲，|IC|>0.03 已算可用",
    },
    "icir": {
        "label": "ICIR",
        "formula": "IC 均值 / IC 标准差（按日）",
        "note": "稳定性指标；高 ICIR 低 IC 的因子可能是「偶尔极准」而非稳定。",
        "unit": "无量纲",
    },
    "long": {
        "label": "超额z（原字段 long）",
        "formula": "mean( (Top10%组合日收益 − 同池等权日收益) / 当日标签横截面标准差 )",
        "note": "不是收益率：除以了当日离散度，是无量纲的标准化超额。0.09 表示每天约领先 0.09 个标准差，不是 +9%。",
        "unit": "标准差倍数（z）",
    },
    "long_win": {
        "label": "日相对胜率（原字段 long_win）",
        "formula": "mean( 上式的标准化超额 > 0 )",
        "note": "不是赚钱概率：是「Top10% 当天跑赢等权池」的天数占比，基准线≈50%，且为搜索段样本内。随机因子的同口径数值也在 66% 左右。",
        "unit": "百分比（日）",
    },
    "turnover": {
        "label": "换手率",
        "formula": "Top 集合的日间变化比例",
        "note": "只算权重变化，不含成本；实际成本还要乘双边 0.6%。",
        "unit": "百分比/日",
    },
    "coverage": {
        "label": "覆盖率",
        "formula": "因子有值的股票数 / 当日可交易股票数（取日均）",
        "note": "低于 60% 会被奖励函数重罚（防退化）。",
        "unit": "百分比",
    },
    "seg_min": {
        "label": "分段最差",
        "formula": "把搜索段切成若干子段，各段 reward 的最小值",
        "note": "用来筛掉「某一段特别好、其他段崩」的因子。",
        "unit": "无量纲",
    },
    "max_sim": {
        "label": "最大相似度",
        "formula": "与该种子精英池内已有因子的最大相似度",
        "note": ">0.80 记 correlated 并降分；>0.97 记 near_dup 并重罚。",
        "unit": "0~1",
    },
}

# 「因子挖掘」原有能力（stock-classroom 自己的引擎）—— 迁到 Alpha 页作为独立分支保留
LOCAL_ENGINE = {
    "title": "本地因子挖掘（stock-classroom 引擎）",
    "note": (
        "这是 stock-classroom 自带的公式搜索/回测引擎（遗传搜索 + 回测奖励 + 滚动验证），"
        "与 stock-ml 已冻结的 Factor-GPT 研究基线是两套独立实现，结论不可混用。"
    ),
    "tabs": ["挖一次", "因子体检榜", "组合验证", "规模因子", "组合构建", "纸面盘"],
}
