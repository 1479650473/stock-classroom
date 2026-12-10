# 工作台 P0 · 迁移清单与实施边界

- 日期：2026-11-03 · 配套：`P0_ENTRY_MAP.md`（现状）、`P0_PROTOCOL_v0.md`（判据）
- 原则：**不推倒重写**；每个现有组件只给一个处置：**保留 / 适配 / 隔离 / 废弃**
- 第一版范围：**A 股日频组合研究**。分钟级、多资产、复杂公司行动、全自动实盘 → 明确拒绝

---

## 1. 处置总表

| 组件 | 处置 | 原因 | 目标角色 |
|---|---|---|---|
| `strategy/daily_engine.run_daily` | **适配** → 执行核心 | 最接近协议（T+1 open、真实费率、逐日 nav、退出规则）；缺一字板/滑点/拒绝原因/date-limit | `engine/core` |
| `strategy/portfolio_rebalance.RebalancePlanner` / `SelectionContract` | **保留**（仅选股与目标组合） | 选股逻辑可复用；**撮合与账本不得再用** | `adapters/rule_selector` |
| `strategy/portfolio_rebalance.forward_paper_run` | **隔离** | 撮合无涨跌停、费用扁平 0.1%、slippage 未用、调仓日采样 | 仅作历史对照，禁止进报表 |
| `backtest_report.py` 重建逻辑（`:162-198`）、重算费用（`:231-232`） | **废弃** | 与引擎两套账；协议要求报告只读产物 | 删除，改为读 `runs/<run_id>/` |
| `backtest_report` 路由 | **适配** | 入口保留，内部改为"提交统一运行 + 读产物" | `api/reports` |
| `strategy/metrics.compute_full_metrics` | **适配** | 年化近似、MDD 用采样序列 | `engine/metrics`（逐日 nav） |
| `alpha/*` 向量化评估 | **保留为信号层** | 快速初筛有价值，但不是账户收益 | `signal/lab`（结果标 `signal_only`） |
| `alpha/store.py` | **适配** → 通用实验总账雏形 | 已有公式/参数/状态/汇总 | `ledger/store` |
| `replay_env`（`trading-agent/agent_env`） | **保留为独立适配器** | env-v2 已有 T+1/涨跌停/停牌/真实费用/账本；但依赖外部目录 | `adapters/env_v2` |
| `backend/tradable.py` | **接线** | 停牌判定已有，无人 import | `engine/tradable` |
| `data_registry.py` | **扩展** | 已有 role/许可/状态/routes | `data/snapshot`（加快照/版本/准入） |
| `paper_worker._load_frames` | **适配** | 缓存 key=日期、池仅 287、无指纹 | `data/snapshot.load(snapshot_id)` |
| `jobman` | **适配** | 内存态，重启即丢 | `runs/queue`（DB 持久化） |
| `agent/jobs` | **保留**（补字段与恢复） | 有 DB 行、有幂等表 | `runs/queue` 的 Agent 通道 |
| `scheduler_bp` | **适配（先修缺陷）** | marker 覆盖写、`run_manual` 恒真 | `runs/scheduler`（带交易日历的唯一性） |
| `trader/daily.py` 恢复逻辑 | **适配（先修）** | "不是 done 就重跑" → 重复下单 | `runs/recover` + 不可重入分级 |
| `agent/toolkit` UI 直调 | **适配** | 无校验/审计；与 gateway 分叉 | 统一走 `tools/policy` |
| `agent/llm_client` | **适配** | 丢 usage、无 model 名、静默回退 | `llm/client`（记录 + `fallback_from`） |
| `backend/trader/`（6273 行） | **隔离** | 实盘执行域，第一版不碰 | 独立授权，只做只读观察 |

---

## 2. 必须先修的安全缺陷（不得与功能开发同时进行）

这三个缺陷会造成**真实资金/真实重复副作用**，必须先于任何"统一"工作修掉：

| # | 缺陷 | 修法 | 验收 |
|---|---|---|---|
| 1 | `trader/daily.py:70-73` 无断点重跑 → 重复下单 | 引入 step checkpoint + 不可重入标记；重跑前先查委托/成交 | 故障注入：跑到一半 kill，重启后**不重复下单** |
| 2 | `scheduler_bp.py:143` marker 整体覆盖 + `run_manual` 恒真 | marker 改为**只 append 不覆盖**；去重键 = `(job, trade_date, slot)` | 同日重复触发 10 次 → 只有 1 次执行 |
| 3 | `trader.py:248` `force=True` 默认 + 无租约 | 默认 `force=False`；加 lease（owner+expire） | 并发 2 个请求 → 1 个执行、1 个被拒 |

> 另修 `agent/jobs.py:144` 把 SQL 函数当参数值写入 `started_at` 的 bug（否则耗时不可统计）。

---

## 3. 可重入 / 不可重入分级（决定"能不能重跑"）

| 类别 | 例子 | 重跑策略 |
|---|---|---|
| **可重入** | 回测、IC 评估、报告生成、数据快照构建 | 允许从冻结输入完整重跑；产物按 `run_id` 新建 |
| **半可重入** | LLM 决策（同一 prompt 重放） | **重放已保存的响应**才算同一运行；重新请求 LLM → 新 `run_id` |
| **不可重入** | 下单、撤单、写记忆、纪律规则变更 | 必须 step checkpoint + 结果复用；**禁止自动重试** |

**LLM 两种复现必须分开**：
- `replay_saved`：用保存的 `response/tool_results` 重放 → 账户结算确定性可复现；
- `regenerate`：重新请求模型 → 必须是**新运行**，不能覆盖原结论。

---

## 4. 分阶段交付（对齐你的 P1–P5）

### P1 · 可追溯工作台（先做能复现的最小闭环）

| 交付 | 内容 | 验收 |
|---|---|---|
| 运行记录 | `run_id` 统一；UI/CLI/Agent 提交同一结构 | 三个入口拿到**同类型 run_id** |
| 输入归档 | `inputs/<run_id>/` + `archive_sha256` | 断网、断库可重放 |
| 版本身份 | `snapshot_id` / `engine_commit` / `strategy_version` | 任一运行可定位到不可变产物 |
| 配置比较 | 两次运行 diff 全列出 | 差异不遗漏 |
| 受影响回溯 | 某 snapshot/engine 判无效 → 列出受影响 runs | 无需人工翻脚本 |

**P1 不依赖**新的执行引擎：先让现有引擎"能登记、能重放、能比较"，再换内核。

### P2 · 统一回测最小版本

| 交付 | 内容 |
|---|---|
| 执行核心 | 以 `daily_engine` 为基线，补齐 §12 的 10 项差距（date-limit、一字板、滑点、拒绝原因、恒等式断言…） |
| 三种适配器 | 固定分数因子 / 预存模型分数 / 规则策略 → **同一目标组合结构** |
| 标准产物 | `orders/fills/rejects/ledger/metrics/manifest`（见协议 §9） |
| 报告层 | 只读产物，不重算 |
| 验收案例 | 3 只证券 × ~10 交易日，含买不到/卖不掉/最低佣金/现金/整手，逐日账本**对照人工答案** |

**唯一验收句**（你原文）：
> 同一冻结输入、同一执行协议、同一目标组合，无论来自因子、模型还是规则，
> 无论由页面、命令行还是 Agent 提交，都产生一致的规范化成交与账本；重启后可追踪，从归档输入可复现。

### P3 · 可靠内置运行层

持久化 job/step/attempt 三层表；启动恢复器；真取消；租约去重；依赖检查；预算（token/费用/次数）；
统一工具政策（UI/CLI/定时器/LLM 同一条路径）；`fallback_from` 记录。

### P4 · 只读自动化迁移

观察任务内置化 → 校验对账 → 运行记录 → 影子运行 → 任务所有权迁移 → 真实执行另行准入。

### P5 · 有限自主研究团队（单独立项）

四职责（规划/数据方法审查/执行/结果审查）+ 四级自主度 + 三条硬约束（不能自改基准、
验证查询与候选选择必须进记录、自生成代码不自动获得结论地位）。

---

## 5. 首轮整包任务 → 具体交付物映射

| 你列的六项 | 本轮状态 | 交付物 |
|---|---|---|
| 1 入口地图 | ✅ **已完成** | `P0_ENTRY_MAP.md`（12 入口 / 7 套引擎 / 15 条偏差 / 文件:行号） |
| 2 冻结最小协议 | ✅ **已完成** | `P0_PROTOCOL_v0.md`（13 节，含"明确不支持"清单） |
| 3 通用运行记录 | ✅ **已完成（P1）** | `backend/workbench/storage.py`：run/input/artifact/metric/event/verdict 六表；UI/CLI/Agent 共用 `runner.submit_run` |
| 4 输入产物归档 | ✅ **已完成（P1）** | `inputs/` 8 件套 + `archive_sha256`；`runner.replay_run` 禁库/禁网重放，产物 sha256 逐项比对 |
| 5 三种最小适配器 | ✅ **已完成（P2）** | `backend/workbench/adapters.py`：因子/预存模型/规则 → 同一目标组合；三者 result_digest 相同 |
| 6 跨入口验收案例 | ✅ **已完成（P2）** | `acceptance.py`：3 证券 × 12 日、含买不到/卖不掉/最低佣金/整手/现金；手算 vs 引擎逐项相等；见 `P2_ACCEPTANCE.md` |

**建议节奏**：先做 3+4（可追溯），再做 5+6（统一执行）。因为 3+4 是 5+6 的前提——
没有 manifest 与归档，"同一输入"这句话就无法验证。

---

## 6. 边界与红线

1. **不动实盘执行**：P4 之前，`backend/trader/` 与所有下单路径保持原状，只做观察。
2. **不改前端为启动条件**：复用现有页面；报告页先改数据来源，不做视觉重构。
3. **不把旧结果补 manifest 当证据**：旧实验登记为"历史资产"，允许 `配置缺失/来源未知/已撤回`。
4. **不给旧结论换新口径**：协议变更后旧结论按旧版本解释。
5. **Afet 不是可信基线**：R08 仍有 `future_ok=False`（未来变更影响历史）→ 在 P1 验收前，
   任何引用 Afet 的结论都必须标注"来源未通过冻结验收"。
6. **私有仓库**：本仓与 stock-ml 均为私有，不得开源；文档可单篇分享，数据与账户不外发。

---

## 7. 风险

| 风险 | 应对 |
|---|---|
| 存量 7 套引擎继续被调用 → 新结论仍混乱 | P1 先加"运行登记 + 产物只读"，不急于删旧引擎；用 `compliant` 标记区分 |
| 287 池 vs 全市场口径混淆 | manifest 强制记录 `pool_id`/`n_codes`；报告页显示"研究池 ≠ 全市场" |
| 迁移期间新旧两套并行 | 影子运行（P4 方法前移到 P2 验收）：同输入比对输出差异，差异必须解释 |
| 数据污染复发（指数代码混入） | 引擎层 `sanitize` 保留 + 抓取侧前缀校验；快照指纹纳入 `row_count` 与重复率 |
| 自主研究把测试集用尽 | 协议层记录"每次查询验证结果"，同一测试集重复评估要计数 |

---

## 8. 四路调查后新增的处置项

| 组件 | 处置 | 原因 |
|---|---|---|
| `verify_full_lifecycle`（E3） | **隔离** | 信号与成交同为当日 close（同 bar 成交）；基准只用起点有价股票 |
| `strategy/report.build_report` | **废弃/收口** | 再算一遍指标（`TRADING_DAYS=244`），并用 `xs[0]>0.5` **猜测**输入是净值还是收益 |
| `TradeEngine`（E11） | **保留** | 执行层账本完整（commission/stamp/frozen/last_buy_date）；但它不产出净值曲线 |
| `backend/strategy/verify_*.py`（40+） | **隔离** | 未逐个审计；`verify_portfolio_framework.py` 疑似自建回放 |
| `backend/trader/replay.py`（E8） | **保留为参考** | 委托/成交/持仓/现金全落 SQLite、有 T+1 约束；但同日收盘成交 |
| `alpha_gpt_catalog.py` 人工结论 | **迁移为 `run_verdict` 外键来源** | 目前结论与 run 表无关联 |
| `fills_reconcile` | **保留** | L1/L2/L3 三层对账、缺数据给 SKIP 而非 PASS，是目前最成熟的验收组件 |

---

## 9. 三个必须先拍板的口径决策（否则 P1/P2 无法开工）

> 详见 `P0_ENTRY_MAP.md` §12。**这三项不定，写代码就是返工。**

| # | 决策 | 推荐 | 理由 |
|---|---|---|---|
| **D1 复权** | A 未复权+公司行动账本 / B 全程 qfq（现状） | **A** | 现状 qfq 与自家 `KLINE_DATA_GOVERNANCE.md:41-43` 冲突，且 qfq 随最新分红**全历史重算** → 同一份代码不同日期跑出不同结果，**违背"可复现"这个根本目标**。选 A 的前置：补分红数据（`dividend` 表当前 0 行，外部湖有 56,491 行可导入） |
| **D2 股票池** | A 287 池 / B 全市场 point-in-time | **先 A 后 B** | B 需先修 `listed_date` 被每日清 NULL（`data_manager.py:276-279`）与退市行被删；A 阶段必须在 manifest 标注 `pool=wide287` |
| **D3 基准** | A 每期可交易等权再平衡 / B 起点买入持有 | **A** | B 与协议 §7 不符，且会让"超额"定义与历史不可比；切换需重算并标注切换日期 |

**决策记录方式**：写入 `docs/workbench/DECISIONS.md`（本文件暂代），
每条决策记录"选定值 / 理由 / 生效日期 / 受影响的历史结论"。

---

## 10. 下一步建议（等你确认）

1. **你先拍板 D1–D3**（半小时内可定，不定则后续全部返工）。
2. 我做 **P1 的 3+4 项**：统一 `run_id` + 输入/产物归档 + 重放脚本（不碰引擎）。
3. 然后做 **P2 的 5+6 项**：三种适配器 + 3 证券 10 日手算验收案例。
4. 期间**不动实盘执行**（P4 之前的红线），但可先修那三个重复副作用缺陷（独立 PR）。
