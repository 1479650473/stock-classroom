# 量化研究工作台 · 文档索引

> 目标：让已有能力遵守**同一套研究协议**、使用**同一套运行记录**、由**可靠的任务系统**连接。
> 第一版范围：**A 股日频组合研究**。分钟级/多资产/复杂公司行动/全自动实盘 → 明确拒绝。

| 文档 | 内容 | 状态 |
|---|---|---|
| [P0_ENTRY_MAP.md](P0_ENTRY_MAP.md) | 入口地图：12 个研究/回测入口、7 套引擎、15 条口径偏差、处置表 | ✅ 完成 |
| [P0_PROTOCOL_v0.md](P0_PROTOCOL_v0.md) | 最小执行协议 v0（13 节，冻结判据） | ✅ 冻结 |
| [P0_MIGRATION_PLAN.md](P0_MIGRATION_PLAN.md) | 迁移清单：20 组件处置、3 个安全前置、P1–P5 | ✅ 完成 |
| [DECISIONS.md](DECISIONS.md) | 口径决策 D1–D4（复权/股票池/基准/边界） | ✅ 生效 |
| [P2_ACCEPTANCE.md](P2_ACCEPTANCE.md) | 跨入口验收案例与逐笔手算 | ✅ 全绿 |
| [P0_SURVEY_APPENDIX.md](P0_SURVEY_APPENDIX.md) | 四路调查原始取证（引擎/数据/Agent/台账） | ✅ 完成 |

## 代码结构

```
backend/workbench/
├── protocol.py      冻结常量与口径函数（涨跌停 board×date、费用、滑点、一字板、整手）
├── models.py        数据结构（Bar/Fill/Reject/LedgerRow/RunResult/RunRequest）
├── engine.py        **统一账户执行引擎**（唯一产出"账户收益"的实现）
├── adapters.py      三种最小适配器 + 等权基准计划
├── panel.py         从主库读（kline_unadj）→ 冻结归档 → 离线重放
├── storage.py       运行记录（SQLite/WAL，run/input/artifact/metric/event/verdict）
├── runner.py        统一编排 + 三个平等入口（http/cli/agent）+ 重放
├── acceptance.py    P2 验收案例（手工核算期望值）
├── cli.py           命令行：run / replay / acceptance / list / show / recover
└── tests/           unittest（28 项）
```

页面入口：`backend/api/blueprints/workbench.py`（`/api/workbench/*`），与 CLI/Agent 共用 `runner.submit_run`。

## 验收句

> 同一冻结输入、同一执行协议、同一目标组合，无论来自因子、模型还是规则，
> 无论由页面、命令行还是 Agent 提交，都产生一致的规范化成交与账本；
> 重启后可追踪，从归档输入可复现。

**当前：通过。**（`python -m backend.workbench.cli acceptance`）

## 已完成 / 未完成（相对 P0 计划）

| 项 | 状态 |
|---|---|
| P0 入口地图 / 协议冻结 / 迁移清单 / 三个口径决策 | ✅ |
| P1 运行记录（run_id/manifest/产物/事件） | ✅ |
| P1 输入归档 + 离线重放 | ✅ |
| P2 统一账户引擎（协议 v0 全量） | ✅ |
| P2 三种适配器 + 跨入口验收案例 | ✅ |
| P2 报告只读产物（不再重建净值） | ✅（新链路；旧报告页仍是旧实现，见下） |
| P3 持久化任务/恢复/取消/租约/预算 | ⬜ 未开始 |
| P4 只读自动化迁移（实盘观察） | ⬜ 未开始（红线：不动下单路径） |
| 旧入口改造（`/api/research/*`、`/api/backtest/*` 切到工作台） | ⬜ 未开始（**有意保留，待新引擎在真实研究中验证后再切**） |

## 三条红线（本轮遵守）

1. **不动实盘执行**：`backend/trader/`、`/api/live/*` 未修改。
2. **不改前端为启动条件**：未改任何前端代码。
3. **不给旧结果补 manifest**：旧运行仍标"来源未知"，只有新链路产生可复现记录。
