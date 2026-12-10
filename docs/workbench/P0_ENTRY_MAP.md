# 工作台 P0 · 入口地图与口径分歧清单

- 日期：2026-11-03 · 性质：**只读盘点**（未修改任何代码、未运行研究程序、未连库、未操作交易客户端）
- 对应 `P0_PROTOCOL_v0.md`（判据）与 `P0_MIGRATION_PLAN.md`（处置）
- 方法：逐文件读码 + 行号定位。**本文件所有结论都可复核到具体文件:行号**

---

## 0. 结论摘要（六条）

1. **"能算出收益"的实现至少有 4 套，口径互不相同**：`forward_paper_run`（UI 默认）、
   `daily_engine.run_daily`（带退出策略时）、`alpha` 向量化评估、以及 stock-ml 侧的研究账本。
   同一个"回测"入口会按参数**切换引擎**。
2. **主引擎（UI 默认路径）完全没有涨跌停/停牌判定** —— 可以买在涨停板、可以在停牌日"成交"。
   这直接对应你担心的"偏好涨停的模型会占便宜"。
3. **三套成本实现并存**：扁平 0.1%（主引擎）／真实费率（daily_engine）／报告层重算（backtest_report）。
   `SelectionContract.slippage` 字段**声明了但从未被使用**；`cost_total` 里甚至有一行 `+= 0.0`。
4. **报告层确实重建净值并重算费用**，且指标（含最大回撤）算在**调仓日采样序列**上而不是逐日序列 → 低估回撤。
5. **没有数据版本/快照**：帧缓存的 key 是"今天日期"，研究页只加载 **约 287 只** 的均衡池
   （docstring 说"权威口径另跑 verify_*.py"，但仓库里**已无 verify_*.py**）。
6. **已有能力没接线**：`backend/tradable.py` 有停牌判定、`data_registry.py` 有来源注册表、
   `documents/` 有口径文档，但引擎与报告都没用它们。R08 验收自身也有 2 项失败（`future_ok=False`）。

---

## 1. 研究/回测入口全景

| # | 入口（HTTP） | 蓝图:行 | 引擎 | 池 | 初始资金 | 涨跌停 | 滑点 | 逐日账本 |
|---|---|---|---|---|---|---|---|---|
| 1 | `POST /api/research/backtest` | `research_v2.py:47` | `forward_paper_run` | **287** | **1,000,000** | ❌ | ❌ | ❌（调仓日采样） |
| 2 | `POST /api/research/study` | `research_v2.py:80` | `FactorResearchEngine`（IC 研究） | 287 | — | — | — | — |
| 3 | `POST /api/research/paper` | `research_v2.py:107` | 纸面盘 | 287 | 账户 | ❌ | ❌ | 部分 |
| 4 | `POST /api/research/compare` | `research_v2.py:127` | 多次回测对比 | 287 | — | ❌ | ❌ | ❌ |
| 5 | `POST /api/backtest/run` | `backtest_report.py:97` | **有 `exit_policy` → `run_daily`；否则 → `forward_paper_run`** | 287 | 契约值 | 仅 run_daily（静态 pct） | ❌ | run_daily 有 |
| 6 | `POST /api/backtest/submit` | `backtest_report.py:346` | 同上（异步） | 287 | — | 同上 | ❌ | 同上 |
| 7 | `GET /api/backtest/stock/<code>` | `backtest_report.py:376` | 单标的 `run_backtest` | 1 | 契约值 | `backtest.py:49` 有 | 见下 | 有 |
| 8 | `GET /api/replay*` | `replay.py:64,72` | 回放 | — | — | — | — | — |
| 9 | `/api/replay_env/*` | `replay_env.py:34` | `trading-agent/agent_env`（env-v2） | 按 env | env | ✅（env 内） | ✅ notional | ✅ |
| 10 | `/api/alpha/*` | `alpha.py:51..223` | 向量化 IC/分层/组合 | 面板 | — | — | — | 信号层，无账户 |
| 11 | `/api/sim/*` | `sim.py:79..130` | 模拟账户 | 账户 | 账户 | — | — | 账户侧 |
| 12 | stock-ml 脚本 | 仓库外 | `backtest_core.run_ledger` / 各实验脚本 | 各自 | 各自 | 部分 | 部分 | 部分 |

> **危险点**：入口 1 与入口 5 是**同一件事的两个入口**，但默认引擎、默认本金、成本口径都不同。
> 入口 5 还会因为"有没有传 `exit_policy`"而换引擎。

---

## 2. 真实调用链（含落盘）

### 2.1 `POST /api/research/backtest`（研究页）
```
research_v2.backtest (:47)
 → jobman.submit(...)                      # 内存线程池，见 §7
 → _ctx()                                  # (:19) 加载帧
     → paper_worker._load_frames() (:43)   # 进程内缓存，key = 今天日期 (:46-48)
         → build_wide_pool()               # ≈287 只跨板块均衡池
         → load_universe_frames(..., limit=2600, end=今天)
 → _contract_from()                        # (:26) 默认 initial_balance=1,000,000 (:42)
 → forward_paper_run(frames, c, start, end)   # portfolio_rebalance.py:355
 → 返回 nav_n / rebalance_log / daily_holdings（**调仓日采样**）
```
**落盘**：任务结果进 JobManager 内存 + 可能写 `PAPER_RUNS_PATH`；**无 manifest、无数据指纹**。

### 2.2 `POST /api/backtest/run`（报告页）
```
backtest_report.run (:97)
 → _ctx()              # 同一个 287 池
 → if exit_policy: daily_engine.run_daily (:138,144)
   else:           forward_paper_run (:146)
 → 【报告层重建】
     · daily_nav 重建   :162-198   ← 用 rebalance_log 现金重放（注释自述）
     · 基准           :202-211   ← _build_buyhold（起点等权买持，非每期再平衡）
     · 交易明细        :213-244   ← **重新计算费用** (:231-232)
     · 回撤/alpha/beta :247-250   ← 基于调仓日 nav，不是 daily_nav
     · 指标            :252-257   ← compute_full_metrics(nav, bench, freq_bars=20)
```
**落盘**：只返回 JSON，不落不可变产物。

### 2.3 `POST /api/research/backtest` vs `POST /api/backtest/run` 的差异矩阵

| 项 | 研究页 | 报告页 |
|---|---|---|
| 默认本金 | **1,000,000** | 契约 `initial_balance`（默认 100,000） |
| 引擎 | `forward_paper_run` | 有退出策略时换成 `run_daily` |
| 成本 | 扁平 `fee=0.0005` 单边 | 引擎成本 + 报告层**再算一次**真实费率 |
| 净值 | 调仓日采样 | 调仓日采样（指标）+ 重建日频（图） |
| 基准 | 无 | `_build_buyhold`（起点买持） |

---

## 3. 引擎口径对比（核心证据）

### 3.1 `portfolio_rebalance.forward_paper_run`（UI 默认）
| 项 | 实现 | 行号 |
|---|---|---|
| 费用 | `SelectionContract.fee = 0.0005`，买 `p*(1+fee)`、卖 `p*(1-fee)` → **往返 0.1% 扁平** | `:38`, `:401`, `:411`, `:422` |
| 滑点 | `slippage = 0.0005` 字段**声明但从未使用** | `:39`（仅此一处） |
| 涨跌停 | **完全没有**（全文件无 limit/涨停/跌停/停牌 关键字） | — |
| 停牌 | **完全没有**（`backend/tradable.py` 存在但无人 import） | — |
| 整手 | `min_lot=100` | `:40`, `:124` |
| 净值 | **只在调仓日** mark-to-market（用调仓日 close） | `:424` |
| 换手成本 | `cost_total += turn * len(cur) * 0.0` ← **加的是 0** | `:431` |

### 3.2 `daily_engine.run_daily`（带退出策略时）
| 项 | 实现 | 行号 |
|---|---|---|
| 费用 | **真实费率**：佣金 万1.6 最低5 + 过户 0.001% + 卖出印花 0.05% | `:57-62` |
| 滑点 | **无**（`fee_of` 注释明说"不含滑点"） | `:58` |
| 涨跌停 | 有，但 **静态 pct 且 ST 分支未使用**：`LIMIT_PCT["st"]` 定义了却没进 `board_limit()` | `:43-54` |
| 涨跌停判定 | 只用 `open vs 前收`，**没有一字板规则** | `:297`, `:309` |
| 停牌 | 只判"无 open/close"→ 不动（区分不了停牌与抓取失败） | `:286` |
| 数据守卫 | `sanitize_frames`：**用整段历史 max/min > 8×** 剔除整只证券 → **用未来信息改过去股票池** | `:76-97` |
| 净值 | 逐日 `nav = cash + Σqty×close` | `:311-319`, `:427` |
| 拒绝原因 | **无**（`_can_buy` 假 → 静默跳过） | `:285-309` |

### 3.3 报告层（第三种成本实现）
```python
# backtest_report.py:231-232
fee = (max(amt * 0.00016, 5.0) + amt * 0.00001
       + (amt * 0.0005 if side == "sell" else 0.0))
```
- 与引擎的 `est_fee` **互不相干**：引擎算的是 `amt × fee`，报告层按真实费率重算。
- **没有滑点**、**没有分项**、与 `daily_engine.fee_of` 是**第三份独立实现**。

### 3.4 指标
- `compute_full_metrics(nav, bench, freq_bars=rebalance_bars)`，年化按 `n_bars=(n−1)×freq_bars`。
- **最大回撤算在调仓日采样 `nav` 上**（`backtest_report.py:247`），不是逐日 → 会漏掉期内低谷，**系统性低估回撤**。
- 基准 `_build_buyhold` = **起点等权买入持有**，不是"每期全部可交易股票等权再平衡"。

---

## 4. 数据与版本现状

| 项 | 现状 | 证据 |
|---|---|---|
| 帧缓存 | 进程内，key = **当天日期字符串** | `paper_worker.py:46-48` |
| 研究池 | `build_wide_pool()` ≈ **287 只** | `paper_worker.py:50`，docstring `:8` 自述 |
| 数据指纹 | **无** | 全仓未见 snapshot/fingerprint 用于回测 |
| 来源注册表 | 有，且相当细（role: primary/verify/derive/fallback、许可、状态、routes） | `data_registry.py:27,145,158,170+` |
| 可交易性 | `tradable.py` 有停牌判定（suspend_history/trade_day），**无人 import** | `tradable.py:38,46,53`；全仓搜索仅自引用 |
| 复权/公司行动 | 有 `adjustment-factors`（hithink 1991 起 5.7 万条）+ tdx xdxr 双源仲裁 | `data_registry.py:199-201` |
| 指数污染 | 已修 4197 行；`sanitize_frames` 作为兜底 | AGENTS 风险条目；`daily_engine.py:66-97` |
| "权威口径"脚本 | docstring 说另跑 `backend verify_*.py` → **仓库内已不存在** | `paper_worker.py:8` vs 文件系统 |
| 冻结输入能力 | stock-ml R08 有一套（snapshot digest + archive sha256），但**尚未接到 stock-classroom** | R08 `ACCEPTANCE_R08.json` |

### R08 验收的实际状态（关键）
- `summary`: 15 项检查 / 13 通过 / 3 项 BLOCKED
- **2 项 FAIL**：
  - 「标签 pending 不改变候选键与 X」→ `X_equal=False`
  - **「T 后冲突不改变历史 T」→ `future_ok=False`** ← **未来变更会影响历史结果**
- 含义：R08 的冻结机制自身仍存在前视敏感性 → **不能把 Afet 数据/模型默认为可信基线**（与你的判断一致）。

---

## 5. 口径偏差风险清单（四路调查后修订，按严重度）

> 完整取证见 `P0_SURVEY_APPENDIX.md` §B/§C。行号以该附录为准（PowerShell 数行偏小）。

### 5.1 前视/未来信息（最严重，必须先修）

| # | 位置 | 行为 | 严重度 |
|---|---|---|---|
| B1 | `alpha/reward.py:129-141` + `alpha/panel.py:406-421` | `can_buy` 用**次日开盘 gap≥9.8%** 判定，却先置 `score` 再取 Top-K → **排名前已用 T+1 信息** | **极高** |
| B2 | `portfolio_rebalance.py:258-262` | 目标价取调仓日 close；**缺价时回退 `df["close"].iloc[-1]`（序列最后一根 = 未来价）** | **极高** |
| B3 | `factor_selector.py:255-265` + `catalog.select(status="active")` | 用**当前在册**股票回溯 2018/2020 池 | 高（幸存者） |
| B4 | `alpha/panel.py:146-169` | `stock_list status='active'` 选池 | 高（幸存者） |
| B5 | `daily_engine.py:76-97` | `sanitize_frames` 用**全样本** max/min>8× 剔除证券 | 中 |
| B6 | `verify_full_lifecycle.py:218-231` | 基准只用**起点有价**的股票 | 中 |
| B7 | `factor_research.py:48-50` → `paper_worker.py:525` | **未来收益标签** `netLongShortReturn` 经此直接给 UI | 中（展示误读） |
| B8 | `reward.py:290-298` | 基准用 `can_buy` 过滤（剔除次日涨停股） | 低 |

### 5.2 执行与指标口径

| # | 位置 | 问题 | 严重度 |
|---|---|---|---|
| C1 | `portfolio_rebalance.py:355-438` | 无停牌/涨跌停/可买掩码/**无滑点**；费用扁平 0.0005 单边；`cost_total += turn*len(cur)*0.0` | **高** |
| C2 | `portfolio_rebalance.py:370` vs `daily_engine.py:402` | 调仓日定义不同 → 同参数不可比 | 中 |
| C3 | `verify_full_lifecycle.py:174-181` | 信号与成交**同为当日 close**（同 bar 成交） | 中 |
| C4 | `trader/replay.py:443-445,454` | as_of 收盘决策 + 同收盘成交 | 中 |
| C5 | `backtest_report.py:162-200` | 用 rebalance_log **现金重放重建日频净值**，与 `nav_n` 平行两套 | **高** |
| C6 | `backtest_report.py:231-232` | 报告层**重算费用**（第三套费率） | **高** |
| C7 | `backtest_report.py:247-250` vs `:311-316` | 指标用调仓日采样、曲线用逐日 → `series.dates` 与 drawdown 长度不一致，**最大回撤低估** | **高** |
| C8 | `backtest_report.py:284` + `:76-77` | `alpha_annual=(mean_daily−β·mean_b)×252` 作用于 20 日采样 → **α 年化高估约 12.6×** | **高** |
| C9 | `backtest_report.py:208-209` | benchmark 长度不足**直接截断**，不按日期对齐 | 中 |
| C10 | `backtest_report.py:192-196` | 持仓当日无 close 就**丢掉市值** → 逐日曲线假跳水 | 中 |
| C11 | `backtest_report.py:276-277` | 总收益 `final/base-1`，`base=nav[0]` 而非初始资金 → 首期成本被吞 | 中 |
| C12 | `strategy/report.py:184,39` | `build_report` 再算一遍指标（`TRADING_DAYS=244`），并**猜测**输入是净值还是收益 | 中 |
| C13 | `research_v2.py:42` vs `daily_engine.py:233` | 默认本金 1,000,000 vs 100,000 | 中 |
| C14 | `optimize.py:236`、`optimize_loop.py:221` | 裁决=样本内更优，**可反复跑** → 选择偏差/多重比较 | 中 |
| C15 | `sweep_full.py:33-44` | 10 组网格取"最好"（配对 bootstrap 未全覆盖） | 中 |

### 5.3 数据与版本

| # | 问题 | 严重度 |
|---|---|---|
| D1 | **无数据指纹/快照**：`_load_frames` 缓存 key=日期，注册表无 version/fingerprint，`inventory.json` 自身滞后 ≥1 天 | **高** |
| D2 | **回测用前复权（qfq）**，而 `KLINE_DATA_GOVERNANCE.md:41-43` 明令两条禁令，21 个迁移文件未改；qfq 随最新分红**全历史重算** → 不可复现 | **高** |
| D3 | `dividend` 表 **0 行**；真实分红只在外部湖（56,491 行）→ 公司行动账本目前**无法落地** | **高** |
| D4 | **`listed_date` 每日被清成 NULL**（`data_manager.py:276-279`）→ "历史有效区间"目前无数据 | **高** |
| D5 | 股票池用 `status='active'` 回溯 → 幸存者偏差（见 B3/B4） | 高 |
| D6 | 研究池仅 ~287 只（UI 路径），"权威口径 verify_*.py"**已不存在** | 中 |
| D7 | 写入侧无市场前缀校验 → 指数污染可能复发 | 中 |
| D8 | 业务库无锁、无 WAL（alpha.db）、`last-result.json` 全局单槽 | 中 |

---

## 6. 与"统一引擎"目标的关键差距

| 目标 | 现状 | 差距 |
|---|---|---|
| 统一执行核心 | 4 套实现 | 需选定 1 套 + 其余降级为适配器/隔离 |
| 冻结评估协议 | 只有文档（`UNIFIED_BACKTEST_SPEC`）在 stock-ml | 需落到代码常量 + 校验 |
| 不可变输入 | 无 | 需 snapshot + archive（可借鉴 R08 的 digest 机制） |
| 独立验收 | 仅 R08（且 2 项 FAIL），未接产品 | 需接入工作台并作为运行门槛 |
| 自动比较检查 | 无 | 需实现"配置差异全列出"与"受影响实验回溯" |

---

## 7. Agent 与任务系统（已取证）

> 行数以 Python 计数为准（PowerShell `Measure-Object -Line` 会偏少）：
> `jobman.py` 198 行、`agent/jobs.py` 275 行、`research_loop.py` 675 行、`agent_chat.py` 169 行。

### 7.1 三种 LLM 工作方式（记录密度差异极大）

| 方式 | 入口 | 模型 | 工具 | 运行记录 |
|---|---|---|---|---|
| 应用内工具聊天 | `POST /api/agent/chat`（SSE，`agent_chat.py:53-120`） | `LLMClient` 默认 deepseek-flash（`llm_client.py:156-164`） | `toolkit._TOOLS` 16+（`toolkit.py:404-486,531-550`） | **零落库**：消息只在前端请求体往返（`agent_chat.py:69-70`） |
| ResearchLoop | `research_loop.py:323`，**无 HTTP 路由**；`optimize.py:251`、`optimize_loop.py:237` 均硬传 `use_llm=False` | `LLMBackend:39`，无 key 静默降级 `StubBackend:141` | `InProcessGw:208` 直调 services | 契约→`agent_strategies`、回测→`agent_jobs`；**轮次只在内存** `LoopResult:297-303` |
| TraderAgent | `/api/trader/run`→jobman（`blueprints/trader.py:279`）；`update_daily.py:699-734` | `LLMClient(model=profile.model)`（`trader/daily.py:119-123`） | `trader/tools.py` 13 工具，**含 place_order 直接下单** | **最全**：`ai_trader.db trader_decision`（`trader/store.py:38-63`） |

**关键含义**：只有 TraderAgent 有接近生产级的记录密度；应用内聊天**完全无记录**，
ResearchLoop 的真 LLM 路径**没接到任何 Web 入口**。

### 7.2 两套任务系统

| 项 | jobman（Web 任务） | agent/jobs（Agent 任务） |
|---|---|---|
| 存储 | **纯内存**（`jobman.py:26-33`，docstring 自述） | SQLite `agent_jobs`（`agent/store.py:67-83`） |
| 生命周期 | 线程池 4，完成 6h TTL 惰性清理 | 永久保留 |
| 取消 | 只改状态位（`:146-153`），runner **收不到信号**，跑完结果被丢弃 | 同（`:218-228`） |
| 启动恢复 | **无**（全仓无 recover/resume） | **无** |
| 幂等 | 无唯一键 | 有 `agent_idempotency`，**但只挂 `/backtest/run`** |

### 7.3 三个会真实造成重复副作用的缺陷（P0 必先修）

| # | 位置 | 缺陷 | 后果 |
|---|---|---|---|
| 1 | `trader/daily.py:70-73` | 恢复逻辑是"不是 done 就重跑"，无断点 | 已成交委托/已写记忆/纪律规则不回滚 → **重复下单** |
| 2 | `scheduler_bp.py:143,183,194-195` | 收尾 `_write_marker(report)` **整体覆盖** marker，抹掉 `last_run/job_id/run_manual`；且 `run_manual=True` 恒写 | 20 分钟轮询 × 30 分钟窗口 → **二次触发**；首次手动跑后当日去重**永久失效** |
| 3 | `trader.py:248` | `/api/trader/run` 默认 `force=True`，无租约 | 并发双跑 → **同账户双下单** |

### 7.4 具体 bug

`agent/jobs.py:144`：
```python
_set_status(job_id, "running", started_at="datetime('now','localtime')")
```
把 SQL 函数**当作字符串参数值**传入 → `started_at` 列存的是字面量文本，**耗时统计不可用**。

### 7.5 预算 / 工具政策 / 模型记录

| 项 | 现状 |
|---|---|
| token/费用记账 | **无**（`llm_client.py:182-213` 丢弃 `resp.usage`） |
| 实验次数预算 | **无** |
| 工具政策 | **三套并存**：① UI 聊天 `toolkit.execute_tool` 直接 `fn(**args)`（`toolkit.py:518-525`）无校验/审计；② 网关 `/api/agent/v1` 有 R/W/B/T+审计+幂等+限流（`gateway.py:254-307`）；③ 定时器/研究闭环直调，**不产生 agent_audit**。下单约束也分叉：UI 默认单票 30%，操盘手走 `trader_engine()` 解除（`trader/account.py:67-71`） |
| 模型调用记录 | 有 `llm_call{phase,sec,ok,attempt}`；**无 model 名、prompt/response 原文、usage** |
| **静默回退 5 处** | 无 key→Stub（`research_loop.py:306-320`）、generate 失败→`_proven_contract`（`:381-383`）、review 失败→保持原状（`:404-405`）、optimizer 建失败→Stub（`optimize_loop.py:115-121`）、TraderAgent 未提交正式决策时把旁白当决策（`agent.py:422-429` + `daily.py:130-137`） |

### 7.6 现有"可恢复"能力只有两个领域级断点

- **replay**：`profile.meta.cursor` 逐交易日推进（`replay.py:555-560`，30 天一批可续）
- **catchup**：按**数据缺口**补跑（不是任务断点）

执行内核（job / LLM 工具循环 / 静默回退）**完全没有可恢复语义**。

## 8. Alpha / 实验台账（已取证）

- DB `data/alpha.db`；建表 `alpha/store.py:19-45`；`ensure_schema()` 只 `CREATE IF NOT EXISTS`，**无 schema_version/无迁移**
- 字段：`id/kind/status/params/meta/summary/history/error/created_at/finished_at` + `alpha_formula`
- 缺 10 项：字符串 `run_id`、对照/基线、协议/口径、数据版本、代码版本、**种子（`GASearch(seed=7)` 硬编码，从不传参也不入库）**、
  验收 verdict（结论在 `alpha_gpt_catalog.py` 人工维护、**与 run 表无外键**）、产物哈希、
  **股票池名单（只存 `codes=300`，不存是哪 300 只）**、幂等键/`job_id`/心跳（running 永不超时，进程被杀后**永远 running**）
- 可复用约 8/10（骨架字段类型无关）；需新增 11 列 + 7 张表（`run_input/run_item/run_metric/run_artifact/run_link/run_event/run_verdict`）
- 详细字段表与迁移建议见附录 §E

## 9. 实盘桥接（已取证）

| 项 | 事实 |
|---|---|
| 桥接层写通道 | **不存在**。docstring 称走 `run_write()`（`trade_bridge.py:15-16`），但该函数没有；下单/解锁/启动**全走 `run_readonly`** |
| 只读/写区分 | 只在 **blueprint 的 HTTP 参数闸门**（`confirm===true` + `submit===true`）；桥接层零区分 |
| `/api/live/*` 鉴权 | **无鉴权**（仅 127.0.0.1 + CORS 白名单） |
| 面向 agent | 另一面才真分级：`/api/agent/v1/live/<tool>` 仅 `SCOPE_R`，13 工具全 L0 只读，明写"真实下单永不暴露给 agent" |
| 只读观察 | **无定时采集**；快照/fills/last-result 全在**仓外** C# bin 目录，后端只读不存、无历史表 |
| 对账 | `fills_reconcile` 已有 L1/L2/L3 三层 + SKIP 语义；缺"快照日期==交易日"校验、无委托侧闭环 |
| 并发风险 | `last-result.json` 是**全局单槽**（每条命令覆盖），status/unlock/每次调用都读同一文件；Python 侧无锁；GUI 单前台 + Flask threaded + 4 worker |

## 10. 保留 / 适配 / 隔离（四路调查后修订）

| 组件 | 处置 | 理由 |
|---|---|---|
| `daily_engine.run_daily`（E2） | **适配为执行核心** | 唯一已具备 T+1 open + 真实费率 + 逐日 nav + 退出规则 + 数据守卫；缺一字板/滑点/拒绝原因/date-limit |
| `portfolio_rebalance.RebalancePlanner`/`SelectionContract` | **保留（仅选股层）** | 选股可复用；撮合**必须弃用**（B2 缺价回退未来价、C1 无涨跌停） |
| `portfolio_rebalance.forward_paper_run`（E1） | **隔离** | 不可进报表 |
| `verify_full_lifecycle`（E3） | **隔离** | 同 bar 成交、基准用起点有价股票 |
| `trader/replay`（E8） | **保留为参考** | 委托/成交/持仓/现金全落 SQLite、有 T+1 约束；但同日收盘成交 |
| `TradeEngine`（E11） | **保留** | 执行层账本完整（含 commission/stamp/frozen/last_buy_date） |
| `backtest_report` 重建/重算 | **废弃** | C5/C6/C7/C8/C9/C10/C11 |
| `strategy/report.build_report` | **废弃或收口** | C12（TRADING_DAYS=244、猜测输入类型） |
| `alpha/*` 向量化 | **保留为信号层** | 必须修 B1（可买掩码在排名前）后才可引用 |
| `alpha/store.py` | **适配为通用总账** | 见 §8 |
| `replay_env`（E10） | **保留为独立适配器** | env-v2 已合规，但依赖外部目录 |
| `tradable.py` / `data_registry.py` | **接线 / 扩展** | 停牌判定无人用；注册表缺快照字段 |
| `jobman` / `agent/jobs` / `scheduler_bp` / `trader/daily.py` | **先修缺陷再适配** | §7.3 三个重复副作用缺陷 |
| `backend/trader/`（6934 行） | **隔离** | 实盘域，P4 前不动 |


## 11. 不确定项（明确标注，不写结论）

1. 未查实际 DB：`agent.db` 是否有僵尸 running、`started_at` 字面量污染行数、`ai_trader.db` 决策条数（只读纪律，避免 WAL 副作用）。
2. C# 侧行为（`last-result` 是否原子写、幂等锁实现、GUI 互斥）只能从 Python 注释推断。
3. `backend/strategy/` 下 40+ `verify_*.py` 未逐个读（`verify_portfolio_framework.py` 疑似自建回放，未证实）。
4. `backend/alpha/` 的 `factor_zoo/ml_rank/factor_analysis/composite_test/walk_forward/paper_portfolio` 内部未读。
5. `catalog.select` 排序规则未读 → "每板块前 12 是否含未来信息"**未确认**。
6. 前端是否有页面二次计算指标（未读 `web/`）。
7. 计划任务是否真实启用（`schtasks` 属执行命令，本次只读未查）。
8. `backend/trader/`（6934 行）与 `trade_engine/`（867 行）的真实分工未逐文件确认。

> 已解决（原"待确认"项）：可买掩码细节（→ §5.1 B1）、`alpha_run` 字段（→ 附录 §E）、
> Agent 取消/恢复/去重/预算（→ §7）、桥接只读/写边界（→ §9）。

---

## 12. 需要你拍板的三个口径决策（P1 之前必须定）

| # | 决策 | 选项 | 影响 |
|---|---|---|---|
| **D1** | **复权口径** | A. 未复权撮合 + 公司行动现金账本（协议默认）<br>B. 全程前复权（现状口径，但 governance 明令禁止） | 选 A 需补分红数据（`dividend` 表 **0 行**），迁移 21 个文件；选 B 与自身治理文档冲突，且 **qfq 随时间全历史重算 → 不可复现** |
| **D2** | **股票池** | A. 287 均衡池（UI 现状，快但不可代表全市场）<br>B. 全市场 point-in-time | 选 B 需先修 `listed_date` 被清 NULL 与退市行被删（→ §5.3 D4） |
| **D3** | **基准定义** | A. 每期全部可交易股票等权再平衡（协议）<br>B. 起点等权买入持有（现状 `_build_buyhold`） | 切换会让所有历史超额不可比，需标注切换点 |

**建议**：D1 选 A（否则不可复现）；D2 先 A 后 B；D3 选 A 并重算历史基准、标注切换点。
