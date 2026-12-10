# K 线数据治理方案（决策 3 执行版）

> 原则：**不覆盖原表、显式区分语义、逐个迁移、保留回滚。**
> 生成时间：2026-10-24 · 审计明细见 `trading-agent/docs/KLINE_DATA_GOVERNANCE_AUDIT.md`

---

## 1. 问题定性（为什么必须治理）

`data/kline.db` 的 `kline_daily` 是**前复权（qfq）**序列 —— `backend/akshare_source.py` 里
三个行情源（新浪 / 腾讯 / 东财）全部写死 `adjust="qfq"`。

实测证据（600519 贵州茅台，2024-06-19 除权，每股派 30.876 元）：

| 日期 | 库内值（qfq） | 真实未复权 | 比值 |
|---|---|---|---|
| 2024-06-18 | 1382.64 | **1521.50** | 0.9087 |
| 2024-06-19 | 1392.26 | **1501.00** | — |

库内序列在除权日**没有缺口**，真实价格有。→ 差了 9.1%。

三个后果：
1. **成交价不可交易**：整手金额、涨停价、最低佣金临界点全部失真。
2. **历史会随未来变化**：每来一次分红，整条历史再乘一个系数 → "同一 as-of 特征两次计算一致"这条不变量永远过不了。
3. **未来信息泄漏**：模型看到的是被未来分红修正过的价格。

**已量化的影响**：平安银行（000001）2024-01-02 买入持有至 2026-10-23，
公司行为入账前后收益差 **23.5 个百分点**（+21.6% → +45.1%）。这不是数值误差，是能改变策略结论的量级。

---

## 2. 语义分工（治理核心）

| 数据用途 | 应使用的数据 | 入口 | 约束 |
|---|---|---|---|
| 模拟真实买入/卖出 | **未复权 OHLC** | `backend/raw_price_source.get_raw_kline()` | 必须应用实际涨跌停、申报单位、T+1 |
| 账户持仓与最终结算 | 未复权成交价 + **公司行为账本** | `get_raw_kline()` + `get_corporate_actions()` | 分红送转必须正确入账，不可重复计算 |
| 历史形态特征（as-of） | 未复权原始价，或按时点构造的调整特征 | 同上 + 特征层 | 禁止把未来才知道的信息带入历史决策 |
| K 线视觉展示 | **可继续用 `kline_daily`（qfq）** | 现有接口不变 | 明确展示用途，**不得用于回测成交** |

**两条禁令**：
- 禁止用 `kline_daily`（qfq）计算任何成交价或结算金额。
- 禁止把未复权价直接接到展示层（展示层的前复权无跳空是刻意的视觉设计）。

---

## 3. 现有资产

已新增（本轮）：
- `backend/raw_price_source.py` —— **只读**外部未复权数据湖
  （`D:\小光工作区\projects\trading-agent\data-lake\raw.db`，`mode=ro`）。
  提供 `get_raw_kline()` / `get_corporate_actions()` / `universe()` / `coverage()`。
  响应带 `adjust="raw"` 语义标记，调用方必须显式处理 `available() == False`，**不得静默回退到 qfq**。
- `scripts/audit_kline_consumers.py` —— 静态扫描全部 `kline_daily` 调用方并归类。
- `scripts/verify_replay_env_consistency.py` —— CLI 与 API 逐笔一致性校验。

数据湖覆盖度（`raw_price_source.coverage()`）：

| 项 | 值 |
|---|---|
| 未复权日线 | **18,084,581 行 / 5,906 只** |
| 日期范围 | 1990-12-19 ~ 2026-10-23 |
| 含退市股 | **366 只**（腾讯直连 235 + akshare 30 + 新浪兜底 101） |
| 分红送转 | 56,491 行 / 5,437 只 |

---

## 4. 审计结果：36 个文件 / 113 处引用

| 类别 | 文件数 | 处理 |
|---|---|---|
| 交易员/模拟盘 | 7 | **必须迁移** |
| 回测验证（`verify_*`） | 5 | **必须迁移 + 结论重算** |
| 数据重建（`rebuild_*`） | 4 | 保留 qfq 写库 |
| 截面因子/组合 | 3 | **必须迁移** |
| 数据补全（`backfill_*`） | 3 | 保留 qfq 写库 |
| 回测/策略 | 3 | **必须迁移** |
| API/运维 | 2 | 待确认 |
| 因子引擎 | 2 | **必须迁移** |
| 数据写入/管道/体检/预取 | 4 | 保留 qfq 写库 |
| 指标统计 / 纸面盘 / 展示 | 3 | 纸面盘必须迁移；指标统计待确认；展示保留 |

### 必须迁移到未复权的 21 个文件

```
backend/alpha/panel.py                    backend/strategy/data.py
backend/alpha/paper_portfolio.py          backend/strategy/factor_selector.py
backend/alpha/smb.py                      backend/strategy/stock_deep.py
backend/trader/sys1.py                    backend/strategy/verify_factor_cycle_2018.py
backend/trader/discipline.py              backend/strategy/verify_hp5_mechanism.py
backend/trader/screen.py                  backend/strategy/verify_portfolio_framework.py
backend/trader/context.py                 backend/strategy/verify_portfolio_optimize.py
backend/trader/bars.py                    backend/strategy/verify_value_cycle_2018.py
backend/trader/replay.py                  backend/factor_engine/filters.py
backend/trader/structure.py               backend/factor_engine/scorer.py
backend/paper_worker.py
```

### 待人工确认 3 个

`backend/api/blueprints/pipeline.py`、`backend/api/blueprints/system.py`、`backend/metrics.py`
—— 取决于它们是否参与收益计算。**未确认前，它们产出的任何收益类数字不得进入比较报告。**

---

## 5. 实施顺序（四步，不可跳步）

### 第一步：盘点调用方 ✅ 已完成
`scripts/audit_kline_consumers.py` 产出分类清单（本文件 §4）。

### 第二步：增加显式数据接口（不改原表）
- 已新增 `backend/raw_price_source.py`：未复权价 + 公司行为，只读外部数据湖。
- **原有 `kline_daily` 表一个字节都没动**，前端图表继续用 qfq。
- 可选后续：在 `kline.db` 内新增 `kline_daily_raw` 表（与 qfq 并存），但**不是必需**，
  因为外部数据湖已能提供且避免了 5 GB 级重复存储与二次同步风险。

### 第三步：交易模拟与账户结算切到未复权（进行中）
- ✅ 新环境 `agent_env.TradingEnv` 已全程使用未复权价 + 公司行为账本
  （39 + 4 = **43 项单测**，含 T+1 / 涨跌停 / 停牌 / 申报单位 / 费用 / 公司行为 / 风险熔断）。
- ✅ 新 API `backend/api/blueprints/replay_env.py` 已接入该环境，作为**唯一权威执行器**。
- ✅ CLI 与 API 逐笔一致性校验通过（3/3，见 `trading-agent/docs/ENV_CONSISTENCY.json`）。
- ⬜ 21 个必须迁移的文件尚未逐个改（见 §6 优先级）。

### 第四步：旧回测结论的处理
- 生成「旧回测使用清单」，标记数据口径（qfq）。
- **只有重算完成的结果才能进入新的比较报告。**
- 旧结果**保留供审计，不得与新结果直接拼接**（报告侧按 `engine` / `price_basis` 分组）。

---

## 6. 迁移优先级（按影响面排序）

| 优先级 | 文件 | 理由 |
|---|---|---|
| **P0** | `backend/trader/bars.py`、`backend/trader/context.py`、`backend/trader/replay.py` | 是模拟盘/回放的统一取价入口，改这里收益面最大 |
| **P0** | `backend/paper_worker.py`、`backend/alpha/paper_portfolio.py` | 纸面盘结算，直接产出净值 |
| **P1** | `backend/strategy/*.py`（5 个 verify） | 产出回测结论，必须重算 |
| **P1** | `backend/factor_engine/{scorer,filters}.py` | 影响选股结果 |
| **P2** | `backend/trader/{screen,structure,discipline,sys1}.py` | 选股与纪律判断 |
| **P3** | `backend/alpha/{panel,smb}.py` | 截面研究 |

> 提醒：**改任何一个 P0 文件前，先跑 `scripts/verify_replay_env_consistency.py` 存档当前基准**，
> 确保改动没有悄悄改变账务口径。

---

## 7. 回滚与兼容

- 未复权数据源是**独立文件**（外部 data-lake），删掉/改环境变量即可回滚。
- `kline_daily` 表结构、数据、索引**未做任何修改**。
- 新 API 有功能开关 `SC_TRADING_ENV`（`new` | `legacy`），旧 trainer 保留为隔离模式。
- 旧 trainer 的成绩带 `engine: legacy-trainer` 标记，与 `env-v2` 成绩**禁止混算**。
