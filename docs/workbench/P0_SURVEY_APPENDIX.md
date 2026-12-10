# 工作台 P0 · 取证明细附录

- 日期：2026-11-03 · 配套：`P0_ENTRY_MAP.md`（主文档）、`P0_PROTOCOL_v0.md`、`P0_MIGRATION_PLAN.md`
- 性质：**只读**。未改代码、未运行程序、未连库、未连客户端。行数以 Python 计数为准。
- 用途：保留四路调查的原始结论，便于复核；主文档只放结论，细节在此。

> ⚠️ 行数说明：任务书最初给的行数来自 PowerShell `Measure-Object -Line`，**系统性偏小**。
> 实测：`store.py` 181、`alpha.py` 229、`alpha_gpt.py` 1013、`live.py` 352、`trade.py` 219、
> `trader.py` 520、`trade_bridge.py` 273、`jobman.py` 198、`agent/jobs.py` 275、
> `research_loop.py` 675、`datahub.py` 724、`daily_engine.py` 474。引用位置时以本文件为准。

---

## A. 回测/执行引擎全清单（7 套本仓 + 2 套相邻 + 1 套外部）

| # | 名称 | 入口 | 核心函数:行 | 落盘 |
|---|---|---|---|---|
| E1 | 组合重平衡纸面盘 | `/api/research/backtest`、`/compare`、`/paper`；`/api/btreport/run`、`/submit`；`/api/optimize/backtest`、`/verdict`、`/all` | `forward_paper_run` `portfolio_rebalance.py:355-438` | ❌ 不落盘 |
| E2 | 逐日引擎+退出策略 | `/api/btreport/run`（带 `exit_policy`） | `run_daily` `daily_engine.py:219-474` | ❌ |
| E3 | 完整生命周期（含个股保护） | **无 HTTP**；`cycle_test.py:72` 包装 | `verify_full_lifecycle` `:32-197` | ❌ |
| E4 | 截面因子研究 | `/api/research/study` | `FactorResearchEngine.run` `factor_research.py:20-149` | ❌ |
| E5 | 向量化面板回测 | `/api/alpha/mine`、`/walkforward` | `reward.evaluate` `:98-287` | ✅ `data/alpha.db` |
| E6 | 单标的日线事件驱动 | agent 网关 `build_backtest_runner` | `run_backtest` `backtest.py:79-239` | ❌ |
| E7 | 单标的策略回放 | `GET /api/replay` | `replay_contract` `replay.py:126-379` | ❌ |
| E8 | LLM 交易员逐日回放 | `POST /api/trader/replay` | `run_replay_batch` `trader/replay.py:385-570` | ✅ `sim_trade.db` |
| E9 | SMB 月度横截面 | 仅 CLI | `alpha/smb.py:207-265` | ✅ `smb_result.json` |
| E10 | 外部执行环境 | `/api/replay/env/*` | `TradingEnv`（trading-agent） | ❌ |
| E11 | 执行层（非回测） | `/api/trade/*`、`day_guard` | `TradeEngine` `engine.py:11-600` | ✅ SQLite |

**结论**：同一份"收益"可以有 7 种算法来源，且**只有 3 处落盘**（E5/E8/E9），其余全在内存或只返回 JSON。

---

## B. 前视与幸存者偏差（比主文档列的更严重）

| # | 位置 | 行为 | 类型 |
|---|---|---|---|
| B1 | `alpha/reward.py:129-141` + `alpha/panel.py:406-421` | `can_buy` 用**次日开盘 gap≥9.8%** 判定，却先 `score=np.where(ok_all,…)` 再取 Top-K → **排名前已用 T+1 信息** | **前视（极高）** |
| B2 | `portfolio_rebalance.py:258-262` | 目标价取调仓日 close；**缺价时回退 `df["close"].iloc[-1]`（序列最后一根 = 未来价）** | **前视（极高）** |
| B3 | `factor_selector.py:255-265` + `catalog.select(status="active")` | 用**当前**在册股票回溯 2018/2020 池 | 幸存者偏差（高） |
| B4 | `alpha/panel.py:146-169` | `stock_list status='active'` 选池（退市股已缺失） | 幸存者偏差（高） |
| B5 | `daily_engine.py:76-97` | `sanitize_frames` 用**全样本** max/min>8× 剔除证券 | 用未来数据选券（中） |
| B6 | `verify_full_lifecycle.py:218-231` | 基准只用**起点有价**的股票 | 基准/幸存者（中） |
| B7 | `reward.py:290-298` | 基准 `bench_series` 用 `can_buy` 过滤（剔除次日涨停股） | 基准口径（低） |
| B8 | `factor_research.py:48-50` | `entry=open.shift(-1)`、`exit=open.shift(-(hp+1))` 是**未来收益标签**，`netLongShortReturn` 直接给 UI（`paper_worker.py:525`） | 展示层误读为可交易净值（中） |

## C. 执行与指标口径（同一"收益"多个定义）

| # | 位置 | 问题 |
|---|---|---|
| C1 | `portfolio_rebalance.py:355-438` | 无停牌/涨跌停/可买掩码/**无滑点**；费用扁平 `fee=0.0005` 单边；`cost_total += turn*len(cur)*0.0` |
| C2 | `portfolio_rebalance.py:370` vs `daily_engine.py:402` | 调仓日定义不同（`loc.index[::reb]` vs `i%reb==0`）→ 同参数不可比 |
| C3 | `verify_full_lifecycle.py:174-181` | 信号与成交**同为当日 close**（同 bar 成交） |
| C4 | `trader/replay.py:443-445,454` | 决策上下文取 as_of 收盘、成交也用同一收盘价；文档自认 LLM 记忆前视 |
| C5 | `backtest_report.py:231-232` | 报告层**重算费用**（第三套费率） |
| C6 | `backtest_report.py:162-200` | 用 rebalance_log **现金重放重建日频净值**，与 `nav_n` 平行两套 |
| C7 | `backtest_report.py:247-250` vs `:311-316` | 指标用**调仓日采样**，曲线用逐日 → `series.dates` 与 drawdown 长度不一致，**最大回撤低估** |
| C8 | `backtest_report.py:284` + `:76-77` | `alpha_annual=(mean_daily−β·mean_b)×252` 作用在 20 日采样 → **α 年化高估约 12.6×** |
| C9 | `backtest_report.py:208-209` | benchmark 长度不足时**直接截断**，不按日期对齐 |
| C10 | `backtest_report.py:192-196` | 持仓当日无 close 就**丢掉该股市值** → 逐日曲线假跳水 |
| C11 | `backtest_report.py:276-277` | 总收益 `final/base-1`，`base=nav[0]` 而非 `initial_balance` → 首期成本被吞 |
| C12 | `strategy/report.py:184`+`:39` | `build_report` 再算一遍指标（`TRADING_DAYS=244`），并用 `xs[0]>0.5 and min>0.1` **猜测**输入是净值还是收益 |
| C13 | `research_v2.py:42` vs `daily_engine.py:233` | 默认本金 1,000,000 vs 100,000 |
| C14 | `optimize.py:236`、`optimize_loop.py:221` | 裁决=样本内收益更高且回撤不差，**可反复跑** → 选择偏差/多重比较 |
| C15 | `sweep_full.py:33-44` | 10 组网格取"最好"（`paired_test_exit` 已改配对 bootstrap，其余未） |

---

## D. 数据层（版本化数据服务的现状与缺口）

### D.1 资产
| 文件（大小） | 关键表 | 维护 |
|---|---|---|
| `kline.db` 7.28 GB | `kline_YYYY` + `kline_daily` 视图、`stock_list`、`kline_unadj`、`adj_event(_tdx/_best)`、`limit_event`、`st_history`、`suspend_history`、`trade_day`、`market_daily` | `update_daily.py` |
| `minute.db` 8.85 GB | `kline_min5`（8694 万行/1211 只，不复权） | baostock |
| `notices.db` 1.82 GB | `notices` 528 万+ | `notice_sync.py` |
| `fundamental.db` 0.76 GB | `fundamental(code,date,pe_ttm,pb)`，覆盖 67% | update_daily |
| `fund_arb.db`/`macro.db` | LOF/净值/费率；宏观 regime | 各自 |
| 业务库 | `ai_trader.db`、`sim_trade.db`、`agent.db`、`alpha.db`、`stock_cache.db` | 各自 store |
| `data/trade_calendar.json` | 交易日数组（含未来到 2026-12-31），**无版本无 hash** | akshare 缓存 |
| `data/update_marker.json` | 最近一次 run 步骤结果 | **单份覆盖** |
| `output/data_cache/inventory.json` | 各表 rows/earliest/latest/freshness | 原地覆盖，**现停在 11-01** |

### D.2 注册表（`data_registry.py`）
`SOURCES`(:27-141)、`CATEGORIES`(:145)、`DATA_TYPES`(:158-492)、`PIPELINE`(:497-549)、`SCHEDULES`(:552-569)

| 能力 | 状态 |
|---|---|
| 来源角色 primary/fallback/verify/derive/planned/legacy | ✅ |
| 版本号 | ❌ 无 |
| 实际更新时间 | ❌ 只有 cadence/sla |
| 内容指纹 hash | ❌ 全仓无数据指纹 |
| 覆盖区间 | △ 由 datahub 现算 MIN/MAX，大表只算 MAX |
| 数据级准入（可入研究/仅展示/隔离） | ❌ 无（只有 source.status） |
| 覆盖实体数 | ❌ `/sources` 取 `t["codes"]`，但 inventory 从不写该字段 → 恒为 null |

### D.3 快照可行性
**现在做不到"某日某时的数据版本"**，只能给"某日某时的资产清单+新鲜度"。
缺：① 内容指纹（只有 mtime）② `snapshot_id` + 不可变目录 ③ 输入切片归档 ④ `table_versions`/`calendar_version`/`builder_commit` ⑤ 行级 as-of（qfq 随最新分红**全历史重算**）⑥ 注册表版本字段。

### D.4 公司行动与复权（与协议冲突，需决策）
- `kline_unadj` 10,359,899 行/5,576 只；`adj_event` 57,706 行（**含未来除权日**）；`adj_event_tdx` 56,525；`adj_event_best` 57,687（hithink 胜 5,477 / tdx 胜 29）
- **无持久化复权因子表**，F(t)=∏r_E 每次现算
- `dividend` 表 **0 行**；真实分红只在外部湖 `trading-agent/data-lake/raw.db` 的 `dividends`（56,491 行）
- 回测口径 = **前复权**（三源写死 `adjust="qfq"`），`KLINE_DATA_GOVERNANCE.md:41-43` 明令两条禁令，**21 个"必须迁移"文件仍未改**
- 已量化后果：000001 两年持有差 **23.5pp**；605117 上市初期 qfq 出现 **0.37 假价**

### D.5 股票池历史有效性
- `stock_list` 有 `code/name/board/status/listed_date`，**无 delist_date、无有效区间**
- **`listed_date` 每日被清成 NULL**：`data_manager.py:276-279` 用 `INSERT OR REPLACE` 只写 7 列
- 退市清理 `remove_delisted_stocks` 会删该股全部 kline 行（`data_manager.py:245-258`），仅手动 `clean_all()` 触发 → 库内 5,595 code vs 名录 5,211
- 可用替代：`st_history`、`suspend_history`、`trade_day.is_good`；外部湖 `universe.delisted_date` 是唯一现成退市日

### D.6 质量防线
| 防线 | 位置 | 缺口 |
|---|---|---|
| 写入前市场前缀校验 | **无** | 指数污染可能复发 |
| `sanitize_frames` | `daily_engine.py:72-97` | 全历史 max/min 属前视；只护一条链路 |
| 读数据告警 | `strategy/data.py:54-66` | 只 warning 不阻断 |
| 缺失/幽灵日期 | `catchup.py:206-236` | 依赖人看日志 |
| 周检九段 | `weekly_health.py` | 每周一次，无内容哈希 |
| 复权审计 | `qfq_audit_master.py` | 一次性；仍留 46 只 0.2~2% 差 |
| 指数污染修复 | `fix_index_collision.py` | 抓取侧未加校验，已观察到复发 |

---

## E. 实验台账（`alpha_run`）

- DB `data/alpha.db`；建表 `store.py:19-45`；`ensure_schema()` 只 `CREATE IF NOT EXISTS`，**无 schema_version/无迁移**
- 字段：`id/kind/status/params/meta/summary/history/error/created_at/finished_at` + `alpha_formula`（run_id/fold/rank/tokens/formula/train_metrics/oos_metrics/kept）
- 写入三路径：API jobman、CLI 导入 `import_reports.py`、`run_mine.py`

| 缺什么 | 说明 |
|---|---|
| 字符串 `run_id` | 只有自增整数 `id` |
| 对照/基线 | summary 无 random/null/control |
| 协议/口径 | 无 protocol id、无成本假设、无基准定义 |
| 数据版本 | 无 kline 指纹/行数/覆盖 |
| 代码版本 | 无 git commit、无依赖版本（`search:"GA(numpy)"` 是手写串） |
| 种子 | `GASearch(seed=7)` 硬编码，`mine` 从不传；wf 用 `20260912+fi`，**既不可改也不入库** |
| 验收状态 | 无 verdict；结论在 `alpha_gpt_catalog.py:26-32` 人工维护，**与 run 表无外键** |
| 产物/哈希 | 无 artifact 路径/sha256；JSON 散落 `data/*.json` |
| 股票池名单 | 只存 `codes=300`，**不存是哪 300 只** |
| 幂等/关联 | 无 UNIQUE、无幂等键、**不存 job_id**（job 6h 回收 → 无法对齐日志） |
| 心跳 | running 永不超时，进程被杀后**永远 running** |

**可复用**：`kind/status/params/meta/summary/history/error/时间戳` 是类型无关骨架（约 8/10）。
**需新增**：`run_uid/owner/protocol_id/code_version/data_version/seed/job_id/idempotency_key/heartbeat_at/parent_run_id/verdict`，
以及 `run_input/run_item/run_metric/run_artifact/run_link/run_event/run_verdict` 七张表。

---

## F. 实盘桥接

| 操作 | 类型 | 入口 | 权限闸门 |
|---|---|---|---|
| 状态汇总 / 成交回传 / 幂等锁 / 快照列表 / 快照读 | 只读文件 | `GET /api/live/{status,fills,idempotency,snapshots}` | 无（快照防目录穿越 `trade_bridge.py:158-159`） |
| 账户总览 | 只读计算 | `GET /api/live/account` | **刻意不解析 OCR `positions_text`**（`live.py:104-108`） |
| 读面板 positions/deals/cancel/funds | 读客户端（OCR，有副作用） | `GET /api/live/query/<panel>` | 白名单 `PANELS` + `live.py:153` |
| 实时行情 | 读客户端 | `GET /api/live/quote` | 6 位码/≤50 只 |
| 启动+登录客户端 | 有副作用 | `POST /api/live/startup` | **无 confirm** |
| 收盘快照 | 有副作用 | `POST /api/live/snapshot` | 无 confirm |
| 解锁交易界面 | 敏感 | `POST /api/live/unlock` | 凭据只读文件、最多 1 次、失败自锁 |
| **下单/撤单/预演** | **写** | `POST /api/live/orderflow` | `confirm===true` + `submit===true` 才带 `--submit`；参数正则 |
| 成交对账 | 只读计算 | `GET /api/live/reconcile` | 无 |

### 关键事实（与预期不符）
1. **桥接层其实没有写通道**：docstring 称"提交委托必须走 `run_write()`"（`trade_bridge.py:15-16`），
   但该函数**不存在**——只有 `run_readonly`；下单/解锁/启动**全部走 run_readonly**。
   所以"只读/写"区分只发生在 **blueprint 的 HTTP 参数闸门**，桥接层零区分。
2. **`/api/live/*` 无鉴权**（仅 127.0.0.1 + CORS 白名单）。
3. 面向 agent 的另一面才有真分级：`/api/agent/v1/live/<tool>` 仅 `SCOPE_R`，13 工具全 L0 只读，
   `live_tools.py:16` 明写"真实下单永不暴露给 agent"。

### 只读观察 / 对账 / 新鲜度
- **没有定时采集**：全仓无计划任务做 snapshot/query（唯一相关是 16:30 SimDaily 第 3 步跑对账）
- **结果不落库**：快照/fills/last-result 全在**仓外** C# bin 目录；后端只读不存，无历史表
- 有零散时间戳/来源但**无统一 schema**；错误码不分类（exit 0/1/2/3/4/8 语义只在注释，代码只 `ok=rc==0`）
- 对账已有：`fills_reconcile` L1 账本自洽/L2 现金闭环(1 元容差)/L3 持仓闭环；缺数据给 **SKIP 而非 PASS**
- 陈旧检测：`pipeline_health`、纸面盘 `alert_stale_days`、`/health` age_hours、datahub fresh/stale
- **缺**：alpha_run 零校验；last-result 无 schema_version；对账不校验"快照日期==交易日"；无委托侧闭环；重复下单检测全压 C# 幂等

### 并发与证据风险
1. **`last-result.json` 是全局单槽**：每条命令覆盖它，而 status/unlock/每次 run_readonly 都读同一文件 → 并发时张冠李戴；Python 侧**无锁**
2. GUI 单前台：所有调用抢同一个 TdxW 窗口（`trade_bridge.py:17-18` 已记录 09:18 卡死）；Flask `threaded=True` + jobman 4 worker → 真并发
3. **alpha.db 无 WAL**（仅 timeout=30），对比 `trader/store.py:86` 有 WAL、`:62` 有 UNIQUE
4. 多处"最新结果文件"读改写无锁：`alpha_universe_cache.json`、`smb_result.json`、`factor_analysis_*.json`、`paper_portfolio.json`
5. **缓存陈旧漏洞**：`factor_analysis` 缓存键不含 `start`，只比 `meta.end` → 换起点复用旧结果

---

## G. 需要你拍板的三个口径决策（P1 之前必须定）

| # | 决策 | 选项 | 影响 |
|---|---|---|---|
| D1 | **复权口径** | A. 未复权撮合 + 公司行动现金账本（协议默认）<br>B. 全程前复权（现状回测口径，但 governance 明令禁止） | 选 A 需补分红数据（`dividend` 表 0 行），且要迁移 21 个文件；选 B 与自身治理文档冲突，且 qfq 会随时间全历史重算（不可复现） |
| D2 | **股票池** | A. 287 均衡池（UI 现状，快但不可代表全市场）<br>B. 全市场 point-in-time（需补 listed/delisted 历史区间） | 选 B 需先修 `listed_date` 被清 NULL 与退市行被删的问题 |
| D3 | **基准定义** | A. 每期全部可交易股票等权再平衡（协议）<br>B. 起点等权买入持有（现状 `_build_buyhold`） | 两者数值差异明显；切换会让所有历史超额不可比 |

**建议**：D1 选 A（否则不可复现）、D2 先 A 后 B（分阶段）、D3 选 A（但需重算历史基准并标注切换点）。

---

## H. 未取证项

1. 未查实际 DB：`agent.db` 是否有僵尸 running、`started_at` 字面量污染行数、`ai_trader.db` 决策条数
2. C# 侧行为（last-result 是否原子写、幂等锁实现、GUI 互斥）只能从 Python 注释推断
3. `backend/strategy/` 下 40+ `verify_*.py` 未逐个读（`verify_portfolio_framework.py` 疑似自建回放）
4. `backend/alpha/` 的 `factor_zoo/ml_rank/factor_analysis/composite_test/walk_forward/paper_portfolio` 内部未读
5. `catalog.select` 排序规则未读 → "每板块前 12 是否含未来信息"未确认
6. 前端是否有二次计算指标（未读 `web/`）
7. 计划任务是否真实启用（`schtasks` 属执行命令，只读纪律未查）
