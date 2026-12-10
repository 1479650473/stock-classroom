# 量化虚拟公司（dsh-quant-company）· 改造与实施计划 v2

- 版本：v2（2026-11-03）· **取代 v1 `DSH_EMBED_PLAN.md` 的 agent 层部分**（v1 的运行时打包/交付章节仍然适用）
- 原型基线：`D:\小光工作区\github-projects\dsh\super-agent-project\dsh-superagent-prototype-main`
  （`dsh-superagent` v0.1.0，MIT，研究原型；engines.dsh `^0.2.1-alpha.2`，Node `^22.19.0 || >=24.0.0`）
- 前置授权：**模型权限全开**（多 provider、前沿模型、研发期不设 token 上限；按角色路由与计量保留）
- 目标：在 stock-classroom 内运行一个**模型量化交易虚拟公司**——自主提出假设、设计实验、执行验证、
  管理风险与组合、在授权范围内行动，并把每一条行动变成可审计的证据链。

---

## 0. 一句话结论

原型已经给了我们**公司治理与自主工作流的全部骨架**，且其设计哲学正是虚拟公司需要的：
`Source → Trigger → Thread → Eval(gate+assessment) → Mandate → Ticket → Assignment → Executor → Channel`，
外挂 `Policy`（授权+蓝图）与 `Subscription`（议题订阅）。

我们要做的不是"再发明一个 agent 框架"，而是**在这个骨架上换三个器官**：

| 器官 | 原型 | 我们 |
|---|---|---|
| **Sources（感官）** | GitHub / Feishu | 行情时钟 / 数据管线 / 研究待办 / 工作台运行 / 模型监控 / 风控 / 账户 / 公告 / 人类消息 |
| **Policy（章程）** | 允许名单 + 准入表 + 主动规则 + accept mode | 同结构，但换成**部门授权矩阵 + 资本与风险限额 + 主动研究/风控规则** |
| **Executors（手脚）** | 一个 worker preset | **7 个部门角色 preset**（研究/实验/数据/风控/组合/审计/报告），按 Mandate scope 路由 |

其余（Engine 五部件、Effects、Outbox、Store、SourceRegistry、MasterAssessor、WorkerSlots、
Prompts 版本化、面板七原则、65 项测试与文档自检纪律）**全部保留**。

---

## 1. 原型尽调结论（可直接复用的与硬约束）

### 1.1 它是什么

> `README`：*一个面向单个 GitHub 仓库的**主动型** coding agent，打包成 DSH bundle。
> 它监听 GitHub（可选飞书），当被允许的人请求工作时，开一个**工单**，在**自己的 agent Session 与目录**里干活，
> 回到原对话回答（例如一个 PR）。一个 Web 面板展示"什么需要人"。*

其工作哲学（`docs/000-philosophy.md`）原文：

> **Take as little human attention as possible, and give as much value as possible.**
> 每条消息、通知、问题、设置、面板元素、文档段落都要花人的注意力，必须产出超过这个成本的价值，否则删掉。

**这条哲学对量化公司同样成立且更重要**：一个能替整个团队行动的 agent，也能浪费整个团队的注意力；
而交易场景下，人的注意力是稀缺的审批带宽。

### 1.2 核心机制（可复用清单）

| 机制 | 位置 | 对公司意味着 |
|---|---|---|
| **Source / Trigger / Thread / Correlation / Channel** | `001-domain` | 公司事件总线：行情、数据、风控、账户、人类请求都成为可审计的 Trigger |
| **Eval = Gate（确定性）+ Assessment（模型研判）** | `002`、`src/core/evals.ts`、`src/app/assessment.ts` | **投委会/值班台**：先由代码判断"谁有权发起"，再由模型判断"值不值得做、做到什么强度" |
| **Mandate（授权书）** ：policy version + scope + strength + matched rules | `001`、`src/policy.ts` | 公司授权：研究权/实验权/纸面交易权/实盘提案权，**分级且可追溯** |
| **Ticket / Assignment / Report / Attention** | `001`、`003` | 工单化公司：每个研究/实验/风控/交易动作都是一个工单，有明确的"等谁"阶段表 |
| **Executor：一 Ticket 一 Session 一目录** | `003`、`src/executor/dsh.ts` | 部门员工：每个工单独立工作区、独立会话、独立报告 |
| **Subscription 扇出 + 人类跟进归属** | `001`、`002` | 议题延续：一个事件后续的讨论自动进入对应工单，无需重新 @ |
| **Policy 版本化 + 变更通知 + Mandate 重校验** | `002`、`src/policy.ts` | 章程可演进：规则改了，运行中的授权会被重新校验，而不是静默失效 |
| **Effects 持久化队列 + Outbox 回执 + HealthBoard** | `007` | 可靠性：外部副作用先落库后执行、失败指数退避、按部件报健康 |
| **WorkerSlots + 并发上限 + 人类消息额外槽位** | `003`、`src/executor/dsh.ts` | 资源治理：不会因为新工单挤掉人的追问 |
| **Prompts 版本化（团队章节 + 内置部分覆盖 + 模板占位校验）** | `004`、`src/app/prompts.ts` | 公司制度可编辑、可回滚、升级不覆盖团队文本 |
| **面板七原则（三层问题、按阶段分组、诚实状态、安静默认）** | `005` | 公司驾驶舱：先答"是否需要我"，再答"系统健康吗"，最后查历史 |
| **管理 API + 同源校验** | `006` §Management API | 我们的 Vue 驾驶舱可以直接读它，不必用 DSH 自己的面板 |
| **SourceKind 扩展点（11 步 cookbook）** | `008` | **新感官全部按官方扩展点实现**，不碰核心 |
| **docs/tests 自检纪律** | `tests/docs.spec.ts`、`tests/model-surface.spec.ts` | 交付质量：每个模块/测试/提示词面都有索引与尺寸预算校验 |

### 1.3 硬约束（必须遵守，否则不是"按内容规划"）

1. **它跑在 DSH 的 `web` profile 上**：peer 依赖 `dsh-host-webserver` 与 client UI 包；
   安装方式是 `dsh <profile> --from-default-profile web --dump-config` + `dsh plugin --profile <name> add link:<repo>`。
2. **需要专用 profile 与 `stateDir`**：文档明确要求"独立 profile、独立 stateDir、独立重启与升级"，
   因为插件会改进程级 `PATH` 与 git 配置。
3. **两个 agent preset 是必需的**：`dsh-superagent-router`（主 Session）与 `dsh-superagent-worker`（执行器），
   Session 创建/恢复都依赖它们；preset 行不能删。
4. **安全现状是"无隔离"**：文档原文——两个 preset 都以 `danger-full-access`、以操作者 OS 用户运行；
   账户包装器只选凭据、**不隔离进程**；worker 可按绝对路径执行任意程序、读操作者 home。
   文档建议：用**专用 OS 账户**做隔离。
5. **管理 API 需要特定头**：`x-orchestrator-request: 1`，Host 必须是 `127.0.0.1:<port>`/`localhost:<port>`，
   跨站 Origin 会被 403。
6. **数据库前向迁移、不可回滚**：升级前必须备份 `orchestrator.sqlite`；新版本库旧版本打不开。
7. **现有实现偏 POSIX**：`scripts/dsh-superagent` 用 tmux；`gh-agent`/`lark-bot` 是 sh 包装；
   `prepare` 用 sh。**Windows 上由我们的 RuntimeManager 取代 tmux 脚本**，并把包装器换成 `.cmd/.ps1`。
   （bundle 本身是跨平台的：`cordis.patch.yml` 用 `process.platform === 'win32'` 切换 pwsh 沙箱。）

---

## 2. 目标形态：一家会自己上班的量化公司

### 2.1 公司蓝图

```
                    ┌──────────────────────────────┐
                    │ 人类：CEO / 投委会 / 风控负责人 │  ← 只在这些点上花注意力
                    └──────────────┬───────────────┘
                      授权(Mandate) │ 审批 / 否决 / 加注
                    ┌──────────────▼───────────────┐
                    │ 主 Session（值班台 / 总经理）  │  Eval：gate + assessment
                    │  路由 · 派工 · 回报 · 章程执行 │
                    └──────────────┬───────────────┘
        ┌──────────┬───────────┬───┴───────┬───────────┬──────────┐
   研究部 Agent  实验部 Agent  数据部 Agent  风控部 Agent  投资部 Agent  审计部 Agent
   (假设/因子)   (回测/训练)   (快照/质量)   (限额/回撤)   (组合/纸面)   (复核/撤回)
        └──────────┴───────────┴───────────┴───────────┴──────────┘
                    ↓ 每个工单：独立 Session + 独立目录 + 独立报告
              工作台 Run · 证据库 · 纸面账户 · 报告库 · 公司面板
```

**部门与职责（映射到 Executor 角色）**

| 部门 | 角色 preset | 主要工单 | 工具面（关键） |
|---|---|---|---|
| 研究部 | `quant-researcher` | 提出/筛选假设、文献与因子研究、写研究计划 | 只读数据+工作台、web、skill；**不可提交实验** |
| 实验部 | `quant-experimenter` | 提交回测/训练、跑消融、整理指标 | `sc_wb_submit_run`/`replay`、bash（受限）、fs 写工作区 |
| 数据部 | `quant-data-steward` | 快照构建、质量修复、复权/口径核对 | 数据工具、fs、bash；**不可改研究结论** |
| 风控部 | `quant-risk-officer` | 限额检查、回撤分析、停牌建议、否决 | 只读组合/账户、`stop_ticket` 权限、写风控报告 |
| 投资部 | `quant-portfolio-manager` | 组合构建、纸面下单、实盘提案 | 纸面账户写入、**实盘仅生成 intent** |
| 审计部 | `quant-auditor` | 结论复核、证据链检查、撤回登记 | 只读全公司、写审计结论 |
| 报告部 | `quant-reporter` | 日报/周报/复盘、对外材料 | 只读、写报告目录 |

> 与原型一致：**主 Session 只路由、不做技术判断**（`prompts/shared.md` 明确"Outside an assessment,
> the orchestrator must not inspect code…"）。公司里，"总经理不亲自改代码"是制度而非建议。

### 2.2 概念映射（严格沿用原型术语）

| 原型概念 | 公司含义 | 例子 |
|---|---|---|
| Source | 公司感官/事件源 | 行情时钟、数据管线、工作台运行、风控监控、账户、公告、人类聊天 |
| Trigger | 一个不可变事件 | "2026-11-04 收盘"、"快照 v3 指纹变化"、"策略 S 20 日回撤 −12%"、"人要求研究 X" |
| Thread | 议题线 | `risk:book-A/drawdown`、`research:hypothesis-42`、`data:snapshot-20261104` |
| Correlation | 跨议题关联（只加背景，不路由） | 同一宏观事件下的多条线索 |
| Eval | 值班评估（gate + assessment） | 是否值得做、授权范围、强度 |
| Mandate | 授权书 | `scope=experiment, book=A, strength=inferred, policy=v7` |
| Ticket | 工单 | "复现策略 S 的衰减假设"、"修正快照缺失字段"、"提交 12 组参数消融" |
| Assignment | 派工 | 工单 → 某部门 Session |
| Executor | 部门 agent | 独立 Session + 独立目录 + 独立报告 |
| Channel | 回写渠道 | 公司面板、工作台 run、报告库、IM、纸面订单意向、证据库 |
| Subscription | 议题订阅 | 该议题后续人类消息直接进工单 |
| Policy | 公司章程 | 允许名单、准入表、主动规则、资本/风险限额、accept mode |
| Attention | 待人工决定 | "是否允许把实盘提案发给券商"、"是否接受风控的降仓建议" |

### 2.3 公司的一天（把 cadence 变成 Source 与规则）

| 时点 | 触发方式 | Eval 决定 | 可能产生的工单 |
|---|---|---|---|
| 08:30 盘前 | `market-clock` Trigger（session=pre_open） | 规则"盘前简报"自动接受（auto） | 报告部：生成盘前简报（持仓/风险/公告） |
| 09:30–15:00 | 风控告警（实时 Source） | gate 判授权，assessment 判紧急度 | 风控部：核查；必要时组合部：降仓提案 |
| 15:05 收盘 | `market-clock`（close） | 规则"收盘复盘"自动接受 | 实验部：当日信号回放；报告部：收盘复盘 |
| 每 20 交易日 | `workbench-runs` + `model-monitor` | 规则"模型衰减复核" | 研究部：假设单；实验部：重训/消融 |
| 每周五 | `market-clock`（weekly） | 规则"周度归因" | 审计部：证据链复核；报告部：周报 |
| 每月 | `market-clock`（monthly） | 规则"月度投委会" | 主 Session 汇总 + **人类批准** 章程/限额调整 |
| 任意时刻 | `human-chat`（人明确请求） | explicit 请求，直接接受 | 任意部门 |

---

## 3. 改造方案（严格按原型扩展点）

### 3.1 保留不动（红线）

- `src/core/*`（Engine 五部件、model、ports、stage、reasons、errors）—— **除 3.2 的 4 处最小扩展**
- `src/app/effects.ts`、`outbox.ts`、`store.ts`、`store-read.ts`、`migration.ts`
- `src/sources/registry.ts`、`host.ts`、`kind.ts`、`poll.ts`
- `src/executor/dsh.ts`（**除 role→preset 映射**）、`background.ts`
- `src/app/prompts.ts`、`versions.ts`、`sessions.ts`、`assessment.ts`
- `src/client/*`（面板实现，若我们用原生 Vue 则仅作参考）
- 文档纪律：`docs/000–008` 编号阅读顺序、模块/测试表、`docs.spec` 自检

### 3.2 必须新增的 4 个核心扩展（每个都最小化）

#### E1 · 角色化执行器（role-scoped Executor）

**为什么必须**：原型只有一个 `WORKER_PRESET`（`src/app/sessions.ts` 的 `WORKER_PRESET` 常量），
而公司有 7 个部门，各自工具面/模型/沙箱不同。**不能靠提示词区分权限**（原型自身原则：
"Facts enforced by tools and the host… Prompt text cannot change them"）。

**最小改动**
1. `Mandate.scope` 增加 `role`（枚举，随 accept 写入；`src/core/model.ts` 的 scope 类型扩展）。
2. `Settings.executor` 增加 `rolePresets: { [role]: presetId }` 与 `roleModels: { [role]: model }`（zod schema）。
3. `DshExecutor` 里把固定的 `WORKER_PRESET` 换成 `rolePresets[ticket.execution.role] ?? WORKER_PRESET`；
   `role-models.ts` 同步按角色解析模型。
4. `cordis.patch.yml` 增加 7 个 `@deepseek-ai/dsh-agent-preset` 行（每个角色的 plugins 子集）。

**验收**：同一 Trigger 以不同 scope 接受 → 生成不同 preset 的 Session；工具列表与预期一致。

#### E2 · 资本与策略归属（book scope）

**为什么必须**：虚拟公司要管"多个策略/多个资金簿"。没有 book，风控无法按簿设限，PnL 无法归属。

**最小改动**
1. `Mandate.scope` 增加 `book`（字符串，取自 company settings 的书本注册表；可为空＝研究用）。
2. `company` settings block（见 E3）维护书本：`{ id, name, capital, strategy_ids, limits, state }`。
3. 执行环境变量注入 `DSH_QUANT_BOOK`；`prepare` 与 Executor 用它定位工作区/账户。
4. **不新增核心聚合**：book 是授权属性 + 设置数据，不进入 Engine 的领域对象（遵守 000 的"Few concepts"）。

**验收**：同一策略在两个 book 下的工单互不可见对方的资本；风控限额按 book 生效。

#### E3 · 公司设置块（`company`）

**为什么必须**：部门、角色、书本、限额、cadence 需要可编辑且进 Policy version（否则改限额不会触发 Mandate 重校验）。

**最小改动**
1. `src/policy.ts` 增加 `companySettings` schema（zod）：`departments[]`、`roles[]`、`books[]`、`limits`、`cadence`。
2. `settingsPolicy()` 把 `company` 纳入 `policyVersion` 哈希（与 rules/accept mode/Source parts 同级）。
3. `policyEffects()` 增加"某 book 限额收窄/角色被移除"两类影响 → 通知受影响 Ticket。
4. 面板新增 Settings 分组（若用原生 Vue，则新页面）。

**验收**：修改 book 限额 → Policy version 变化 → 受影响工单收到 policy-changed Input，且 Mandate 在 resume 时被重校验。

#### E4 · 委员会评估（可选，Q4 再做）

**为什么**：投委会需要"多个独立判断 + 分歧留痕"，单次 assessment 不足以表达。

**最小改动**：`MasterAssessor.request` 支持 `committee: { models: [...] }`，把 k 份评估并列写入
Decision 的 `reasons`（保留每份的 model/结论），`assessmentOutcome` 使用多数票或"任一反对即人工复核"策略。
**默认关闭**；开启后**每个 Eval 的成本 ×k**，只在投委会工单上用。

---

### 3.3 新增 Sources（公司感官）——按 `008` 的 11 步实现

> 每个 Source 都遵循：稳定 id（`key(kind, …)`）、Thread 映射、scope、Channel、threadContext（可选）、
> Policy part（allowed + admission rows）、environment 变量、plugin entry + 轮询循环、KV 游标、健康项、测试。

| # | kind | Trigger 是什么 | Thread | Channel | scope / 授权 | 环境变量 |
|---|---|---|---|---|---|---|
| S1 | `market-clock` | 时段切换：`pre_open` / `open` / `close` / `weekly` / `monthly` | `market:<date>:<phase>` | 面板（不主动发消息） | scope 固定 `session`；policy part 只有 `allowed`（系统账户） | `DSH_QUANT_SESSION_PHASE`、`..._DATE` |
| S2 | `data-pipeline` | 快照构建完成 / 指纹变化 / 质量门失败 / freshness 超阈 | `data:<snapshot_id>` | 面板 + 数据部报告 | scope 按 dataset；proactive 规则可 auto | `DSH_QUANT_SNAPSHOT`、`..._DATASET` |
| S3 | `research-backlog` | 研究待办新增/状态变化（假设池 JSON/DB） | `research:<hypothesis_id>` | 面板 + 证据库 | 只允许研究部系统账户 + 人类 | `DSH_QUANT_HYPOTHESIS` |
| S4 | `workbench-runs` | 工作台 run 完成/失败/回放不一致（读 `workbench.db` 或 API） | `run:<run_id>` | 面板 + 报告库 | 系统账户；失败 run 可 auto 建"诊断工单" | `DSH_QUANT_RUN_ID` |
| S5 | `model-monitor` | IC 衰减 / 漂移 / 实盘-回测偏离超阈 | `model:<strategy>:<metric>` | 面板 + 风控 | 系统账户；阈值来自 company settings | `DSH_QUANT_STRATEGY` |
| S6 | `risk-monitor` | 回撤/暴露/集中度/流动性/相关性越限 | `risk:<book>:<kind>` | 面板 + IM（高优） | 系统账户；**含人类批准链** | `DSH_QUANT_BOOK`、`..._BREACH` |
| S7 | `account-paper` | 纸面成交/拒单/日终 PnL | `account:<book>:<date>` | 面板 + 账本 | 系统账户 | `DSH_QUANT_ACCOUNT` |
| S8 | `human-chat` | App 内聊天/IM 的人类消息（@agent 或 DM） | `chat:<conversation>:<msg>` | App 对话回写 | 允许名单 + 准入表 | — |
| S9 | `notice-news` | 公告/财报/宏观事件（读 `notices.db`/`macro.db`） | `event:<source_id>:<id>` | 面板 + 报告 | 只读；proactive 规则可 auto | `DSH_QUANT_EVENT_ID` |
| S10 | `compliance-audit` | 协议违规/撤回登记/证据缺失 | `audit:<finding_id>` | 面板 + 审计报告 | 审计部系统账户 | `DSH_QUANT_FINDING` |

**关键实现约束（沿用原型）**
- **游标推进必须在 Trigger 落库之后**（`008` §9），否则会丢事件。
- **稳定 id**：同一事件重复读入必须 `duplicate`，绝不重复开工单。
- **scope 只依赖 `meta` 与配置**，以便 Mandate 重校验可复算。
- **Channel 幂等**：用 `message.id` 作幂等键（对应 GitHub 的隐藏标记 / Feishu 的 idempotency key）。
- **`gone` 只在永久不可达时返回**（如对话被删），其余抛错交给 Outbox 退避重试。
- **健康项**：连续 3 次失败才报 error（`health('error','pollFailures',…)`），单次网络抖动不惊动人。
- **Windows**：S1/S6 等轮询 Source 直接用 Node `setTimeout`，不依赖 tmux；CLI 走 `.cmd/.ps1` 包装。

### 3.4 Channels（公司回写）

| Channel | 写什么 | 幂等 | 备注 |
|---|---|---|---|
| `app-panel` | 工单状态、报告卡片、Attention 提问 | ticket+seq | 通过管理的 HTTP API 或直接写 app DB（只读镜像） |
| `workbench` | 提交一次 run（study/backtest）、回放 | `run_id` + idempotency_key | 落到我们已有的 workbench 引擎（P0/P1/P2 已交付） |
| `report` | 报告文件（markdown/CSV）到 project/reports | 内容哈希 | 报告层只读产物，不重算指标 |
| `im` | 飞书/企微/Slack 摘要（高优风控/审批） | message key | 只发"需要人"的消息 |
| `paper-order-intent` | 纸面订单意向（不是成交） | intent id | 纸面账户 Source 回填成交 |
| `live-order-intent` | **实盘订单意向（仅 intent）** | intent id | **必须人审**后才进入 stock-classroom 既有 live bridge |
| `evidence` | 结论/证据/撤回写进证据库 | 内容哈希 | 每条结论必须带 run manifest 与指标版本 |

### 3.5 Executor 角色与 preset

每个 preset 都是 `cordis.patch.yml` 里的 `@deepseek-ai/dsh-agent-preset` 行（沿用原型的写法），
差异只在 `plugins` 子集、沙箱与模型：

| preset | 保留工具 | 关闭 | 沙箱 | 模型（研发期） |
|---|---|---|---|---|
| `quant-researcher` | 只读 fs、glob/grep、skill、web、MCP 只读、todo | bash 写、提交实验、下单 | read-only | 前沿模型 |
| `quant-experimenter` | 同上 + `sc_wb_submit_run`/`replay`、bash（工作区内）、fs 写 | 下单、实盘 | workspace-write | 前沿模型（实验设计）/快速模型（批量跑） |
| `quant-data-steward` | 数据工具、bash、fs 写工作区 | 下单、结论 | workspace-write | 快速模型 |
| `quant-risk-officer` | 只读全公司 + `stop_ticket` + 写风控报告 | 下单、改章程 | read-only | 前沿模型（判断质量优先） |
| `quant-portfolio-manager` | 组合工具、纸面 intent、报告 | **live intent**（由主 Session+人审产生） | workspace-write | 前沿模型 |
| `quant-auditor` | 只读全部 + 写审计 | 一切写动作 | read-only | 前沿模型 |
| `quant-reporter` | 只读 + 写报告目录 | 下单、改数据 | workspace-write | 快速模型 |

**继承原型的两条机制**（必须保留）：
- 前台命令 5 秒转后台（`timeoutMs: 5000`），让 worker 能在下一步接收新消息；
- worker 结束时后台 subagent 被终止，shell job 有 30 分钟上限（`003` §Background work）。

### 3.6 Policy / 公司章程

沿用原型的四层结构，只换内容：

1. **允许名单（每 Source）**：人类账户（App 用户 id）/ 系统账户（Source 自身）。
2. **准入表（admission table）**：按"接收范围 × 是否在名单 × 是否 @agent"决定 explicit / inferred / ignore。
   - 公司默认：**人类 @agent → explicit**；系统 Source（行情/风控）→ **inferred**；
   - 实盘相关 Source 的 inferred 单元一律 `ignore`（必须人显式发起）。
3. **主动规则（rules）**：每条 rule = 一类主动工作 + 指令 + 允许的 role/scope。示例：
   - `daily-brief`（盘前/收盘简报）
   - `data-quality-heal`（数据异常 → 数据部诊断工单）
   - `model-decay-review`（衰减 → 研究部复核）
   - `risk-breach-review`（越限 → 风控部 + 人审）
   - `experiment-followup`（run 完成且结论为负 → 归档/新假设）
   - `paper-rebalance`（纸面调仓，仅 book 限额内）
4. **accept mode 与自主度分级**：

| 级别 | accept mode | 允许的主动工作 | 人类注意力 |
|---|---|---|---|
| L1 执行人批任务 | `off` | 无（只 explicit） | 每次请求 |
| L2 observe（默认起步） | `observe` | 全部评估，但只记录 "would accept" | 抽查记录 |
| L3 研究自动化 | `auto` + 仅研究/数据/实验规则 | 研究、数据、实验、报告 | 只审结论 |
| L4 纸面交易自动化 | `auto` + `paper-rebalance` | 纸面调仓（book 限额内） | 只审风险与业绩 |
| L5 实盘 | **永不 auto** | 仅生成 live-order-intent | **每单必审**（代码闸门） |

> 原型原文（`002`）："A change that bears on a live Ticket… is delivered to its Assignment; it does not revoke Mandates."
> 我们用 `policyEffects` 的扩展（E3）把"限额收窄/角色移除"纳入影响面。

### 3.7 Prompts 与 Skills

**团队章节（`004` 的三个可编辑段）改为**
| 段 | 公司内容 |
|---|---|
| Communication | 只对"需要人"的事发消息；消息一句话；金额/比例必须带口径与版本；审批请求必须带证据链接 |
| Ticket scope | 研究工单到什么程度算完成（计划+证据）、实验工单（run manifest+指标）、风控工单（结论+建议）、交易工单（intent+风险预算） |
| Delivery requirements | 每条结论必须带：run_id、协议版本、指标定义版本、限制声明；负结论必须写"证伪了什么"；撤回必须登记 |

**内置部分覆盖（`runtime/shared|orchestrator|worker|admission` 等）**：把"路由不做技术判断"保留；
新增 `runtime/policy` 模板字段以呈现公司限额与部门表。

**技能（`skills/*/SKILL.md`，随 bundle 分发）**
| 技能 | 内容 |
|---|---|
| `a-share-research-protocol` | 时间切分、禁止前视/幸存者偏差、成本口径、manifest 要求（把我们已有的 `UNIFIED_BACKTEST_SPEC` 变成 agent 可执行规则） |
| `workbench-usage` | 如何提交 run/回放/读产物；信号层 vs 账户层的区别 |
| `data-quality-rules` | 指数污染、复权口径、停牌/涨跌停、`listed_date` 缺失等已知坑 |
| `risk-handbook` | 限额定义、越限处理流程、停牌/降仓建议的写法 |
| `evidence-and-retraction` | 证据链格式、撤回规则、结论分级（接受/否定/待验证/撤回） |
| `report-templates` | 日报/周报/复盘/投委会材料模板 |

### 3.8 公司面板

两种形态，建议**先 iframe 后原生**：

| 形态 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A（Q0–Q1）** | 复用原型 panel：跑 `web` profile，浏览器里用 DSH 的 **Superagent** 侧边栏；我们的 app 用 WebView 打开 | 零面板开发，立即能看到全流程 | UI 与产品割裂、需要 DSH Web 运行 |
| **B（Q2+）** | 原生 Vue 驾驶舱，消费管理 API（`x-orchestrator-request: 1`） | 产品级体验、可深度定制 | 需实现 6 个页面 |

**原生驾驶舱的页面（沿用 `005` 的"三问"原则）**
1. **公司总览**：今天需要人决定什么（Attention）、系统健康、资金/风险/运行 KPI
2. **研究流水线**：假设池 → 工单 → run → 结论（带证据链）
3. **交易台**：book 状态、持仓、限额使用、纸面/实盘提案队列
4. **风控**：越限事件、处置记录、当前敞口热力
5. **审计**：结论复核、撤回登记、证据缺失
6. **设置**：章程（Policy/books/roles/cadence）、Prompts、Sources、Deployment

---

## 4. 与 stock-classroom 的集成

### 4.1 进程与端口管理（取代 tmux 脚本）

```
stock-classroom 启动
  └─ RuntimeManager（Python）
       ├─ 选择空闲端口（默认 127.0.0.1:3082，冲突则递增），写入 profile patch 的 webserver.port
       ├─ DSH_HOME = <appdata>/dsh_home        # 专用 home，绝不与用户自己的 DSH 混用
       ├─ 专用 profile: quant-company（从 web 模板创建：dsh quant-company --from-default-profile web）
       ├─ stateDir = <appdata>/quant-company/state   # 数据库/锁/worker-bin/worker-gitconfig/work
       ├─ 启动: dsh --profile quant-company（Windows: 直接拉起 exe，不用 tmux）
       ├─ 健康: GET /orchestrator/api/state + scripts 的等价逻辑（exit 0/1/2/3 语义）
       ├─ 崩溃恢复: 指数退避重启；连续失败降级为"公司离线"并在面板提示
       └─ 退出: 优雅关闭（等待 Executor turn 结束，最多 5 分钟，与文档一致）
```

**Windows 偏差清单（必须在 Q0 验证）**
- `scripts/dsh-superagent`（tmux）→ 由 RuntimeManager 实现 start/status/stop/restart 语义。
- `gh-agent`/`lark-bot` sh 包装 → `.cmd`/`.ps1` 包装。
- `prepare` 命令 sh → PowerShell（或直接用 `git worktree` 的 pwsh 语法）。
- `blockedCommands` shim → `worker-bin/*.cmd`。
- 沙箱：`cordis.patch.yml` 已按平台切 pwsh（`dsh-pwsh-sandbox`），确认 Windows 下 `danger-full-access` 行为并记录。

### 4.2 领域工具桥（复用已交付的 workbench 引擎）

Executors 通过 **MCP** 调用 stock-classroom 的能力（沿用 v1 §5 的 MCP 设计）：

| MCP 工具 | 用途 | 权限 |
|---|---|---|
| `sc_protocol_info` | 协议/口径常量 | 全员只读 |
| `sc_snapshot_describe` / `sc_data_quality_report` | 数据快照与质量 | 全员只读 |
| `sc_wb_submit_run` | 提交回测（唯一入口） | 实验部；需审批+幂等 |
| `sc_wb_get_run` / `sc_wb_list_runs` / `sc_wb_replay` | 读运行/回放 | 全员只读 |
| `sc_book_state` / `sc_risk_report` | 书本/风险状态 | 风控/投资/审计 |
| `sc_paper_order_intent` | 纸面订单意向 | 投资部 |
| `sc_live_order_intent` | **实盘订单意向（仅 intent）** | 投资部 + **必须人审** |
| `sc_live_readonly` | 真实账户只读快照 | 风控/审计 |

**关键设计**：agent 永远不能直接下单——它只能产出 **intent**；intent 进入 app 的审批队列，
由人批准后才交给既有的 live bridge（`backend/api/live.py` 那套 `confirm+submit` 闸门）。
这符合原型自身原则：权限由 host 与工具强制，提示词无法改变。

### 4.3 审计与账本

- **真相源**：`<stateDir>/orchestrator.sqlite`（Trigger/Disposition/Ticket/Decision/Assignment/Outbox）。
- **镜像**：Flask 定期（或事件驱动）把 `trigger/ticket/decision/assignment` 摘要写入 app DB，
  供驾驶舱快速渲染与离线审计（只读镜像，不反向写）。
- **证据链**：每条工单结论必须带 `run_id`（workbench）+ `manifest.sha256`；
  证据库按 `(strategy, hypothesis, run_id)` 索引，撤回留痕。
- **模型用量**：从 Session 事件 `assistant/message.usage` 累计，按 `book/role/ticket` 聚合，写日账。
  （原型的 `models` 健康项只管重试；我们额外做计量，不改核心。）

### 4.4 交付与版本（沿用 v1 §8）

- 锁 DSH 版本（`engines.dsh ^0.2.1-alpha.2` 对应上游快照），构建 **win-x64 自建运行时**；
- 把 `dsh-quant-company` bundle 装进运行时 closure（或随安装包分发并 `dsh plugin add link:`）；
- 首次启动初始化 profile + patch，`--dump-config` 断言关键行（webserver / bundle / presets / Sources）；
- 备份策略：升级前自动备份 `stateDir/orchestrator.sqlite`（文档要求）；
- 签名 + `THIRD_PARTY_NOTICES`（原型 MIT、DSH MIT）；
- 离线：Sources 中除模型调用外全部本地；模型经代理/网关。

---

## 5. 分阶段路线图

| 期 | 目标 | 关键交付 | 验收门槛 | 估时 |
|---|---|---|---|---|
| **Q0 跑通原型** | 证明它在 Windows 上能跑、能被我们管理 | 专用 profile + patch；RuntimeManager（start/status/stop）；Superagent 面板打开；用一个假 Source（`market-clock` 的 stub）造 Trigger → 生成工单 → 部门 Session 执行 → 报告回写 | 面板可见工单全流程；管理 API 三端点通；崩溃后能恢复 | 3–5 人日 |
| **Q1 公司骨架** | 多部门、多角色、书本 | E1/E2/E3 核心扩展；7 个 preset；`company` 设置块；App 内 iframe 面板 | 同一 Trigger 可按 scope 路由到不同角色；book 限额改动能触发 policy-changed | 2–3 周 |
| **Q2 感官与章程 v1** | 公司开始"自己上班"（只读+研究） | S1/S2/S3/S4/S8 + 研究部/实验部/数据部 preset + MCP 只读/提交工具 + Policy v1 + 技能 6 件 | 一个交易日：盘前/收盘/研究三班全自动在 observe 模式下产出工单与报告，人只审结论 | 2–3 周 |
| **Q3 风险与纸面交易** | 公司学会管钱（纸面） | S5/S6/S7 + 风控/投资 preset + book 注册表与限额 + 纸面账户 + 证据库 + 审计 | 越限 → 风控工单 → 建议 → 人审；纸面 PnL 可按 book/策略归因 | 2–3 周 |
| **Q4 自主交易闭环** | 从纸面到影子实盘 | live-order-intent + 人审队列 + 投委会（E4 可选）+ 日报/周报自动化 + 自改进提案 | 4 周纸面 + 影子实盘运行，审计链完整，**未授权实盘订单数 = 0** | 3–4 周 |
| **Q5 产品化交付** | 可交给幻方 | 原生 Vue 驾驶舱、自建运行时打包、升级/回滚、离线、权限/密钥托管、安全评审材料 | 干净 Windows VM 安装后 30 分钟跑通 Q2 验收 | 3–4 周 |
| **Q6 组织进化（研究）** | 多 Lead/多部门自治 | 部门内 agent-team（DSH 实验层）用于并行子任务；资本分配与部门竞争实验 | 与 Q4 相比，同等任务成本增幅可解释，结论质量有可复核提升 | 单独立项 |

**硬门槛**：
- Q2 之前不得开启任何写工具；Q3 之前不得接入任何真实账户；Q4 之前不得出现 live intent；
- **L5 实盘永不设 `auto`**：无论 autonomy 调到多高，实盘都需要人逐单确认（除非未来你明确改宪章，而这必须写进 Policy 版本并在面板留痕）。

---

## 6. 公司运营验收指标（KPI）

| 指标 | 定义 | 目标（Q4） |
|---|---|---|
| 自主完成率 | 无人工干预即到 `ready` 的工单 / 总工单 | ≥ 70%（研究/数据/报告类） |
| 人类注意力成本 | 每人每日花在公司上的分钟数（审批+阅读） | ≤ 30 分钟 |
| 证据完整率 | 带 run_id + manifest + 指标版本的结论 / 总结论 | 100% |
| 撤回及时率 | 发现错误到撤回登记的时间 | ≤ 1 天 |
| 纸面业绩 | 相对基准的超额（协议 v0、notional 成本） | 有统计显著的正超额才谈实盘 |
| 审计覆盖 | 可追溯到 Trigger→Ticket→Assignment→Session 的动作占比 | 100% |
| **未授权实盘订单** | 未经人审进入 live bridge 的订单数 | **0** |
| 系统健康 | 部件 error 时长 / 总时长 | < 1% |

---

## 7. 风险与最小闸门（创新优先，但不让不可逆动作裸奔）

| # | 风险 | 闸门（代码强制，不靠提示词） |
|---|---|---|
| R1 | agent 误操作文件/账户 | 角色沙箱（read-only/workspace-write）；专用 Windows 用户运行 |
| R2 | 幻觉生成的交易 | 只有 intent 工具，且必须人审；无直接下单工具 |
| R3 | 数据投毒/前视污染 | Sources 只读；数据由 app 管线写入；研究协议技能 + 审计工单 |
| R4 | 无限循环/成本失控（模型权限全开） | 工单并发上限（maxWorkers）、Effects 退避、每 Ticket 步骤预算、用量计量面板；**不设硬 token 上限（按你的要求），但保留一键暂停** |
| R5 | 章程被模型改写 | Policy 只能由人经面板/API 改；`orchestrator_settings_save` 受 origin 限制（原型已有：只有 panel 能改执行环境与 setup 字段） |
| R6 | 数据库损坏/升级失败 | 升级前自动备份；前向迁移；旧版本拒绝打开新库（原型行为） |
| R7 | Windows 兼容性 | Q0 全链路验证；pwsh preset；无 tmux 依赖 |
| R8 | 掩耳盗铃的"自主" | 所有结论必须带证据；审计部独立复核；KPI 看"排除了什么错误"而非只看收益 |

---

## 8. 需要你拍板的决策

| # | 问题 | 选项 | 建议 |
|---|---|---|---|
| D1 | 代码归属：fork 原型 vs 作为外部 bundle 依赖 | ①fork 成 `dsh-quant-company`（我们维护） ②直接用原型 + 只加 Sources | **①**（要改 E1–E3，必须 fork） |
| D2 | 面板：先 iframe 原型 vs 直接原生 | ①Q0–Q1 iframe，Q2 起原生 ②一开始原生 | **①**（最快看到闭环） |
| D3 | 首个 book 数量与资金 | ①1 个纸面 book（虚拟资金） ②多 book | **①**（先跑通单簿） |
| D4 | 实盘闸门 | ①人逐单确认（建议） ②额度内自动 | **①** |
| D5 | OS 隔离 | ①专用 Windows 用户运行 agent ②同用户 | **①**（低成本高收益） |
| D6 | 模型路由 | ①角色化（前沿/快速混用） ②全前沿 | **①**（研发期可全前沿，但保留路由） |
| D7 | 多 Agent 团队（Q6）是否现在设计进去 | ①预留接口不实现 ②立即做部门内 Team | **①** |

---

## 9. 立即可执行的第一批任务（Q0 spike，3–5 天）

1. **建专用 profile**（按 `006` Install）：
   `dsh quant-company --from-default-profile web --dump-config`，再 `dsh plugin --profile quant-company add link:<我们的 fork>`。
2. **写 machine patch**（仿 `examples/profile.cordis.patch.yml`）：`webserver.host/port`、`dsh-superagent.stateDir`
   （先直接复用原型 bundle，`stateDir` 指到临时目录）。
3. **Windows 偏差验证**：不用 tmux，直接用 `dsh --profile quant-company` 后台启动；确认
   `GET /orchestrator/api/state` 带 `x-orchestrator-request: 1` 返回 `setup`/`health`/`load`。
4. **假 Source**：按 `008` 写一个 30 行的 `market-clock` kind（只产生一个 `close` Trigger），
   注册进 bundle，`--dump-config` 断言出现该 plugin 行。
5. **端到端**：造一个 Trigger → 面板出现 Thread/Ticket → router 评估 → accept → worker Session 启动 →
   worker 用 `orchestrator_report` 回报 → 面板显示 waiting。
6. **验收**：中文/英文面板能开；暂停/恢复可用；重启后工单恢复（原型 `003` 的 recovery 行为）；
   记录 Windows 上所有与文档不符之处。
7. **产出**：`docs/agent/Q0_SPIKE_REPORT.md` + 我们 fork 的第一个 commit（只加 `market-clock` + Windows 启动脚本）。

**Q0 通过标准（可判定）**
- [ ] `dsh --profile quant-company` 在 Windows 上稳定启动，`state` API 200 且字段齐全
- [ ] 假 Source 的 Trigger 生成 Ticket 并完成一次 Assignment
- [ ] 重启后 Ticket 恢复并带 recovery note
- [ ] 暂停处理后 Trigger 仍被记录、恢复后继续
- [ ] 无 tmux、无 sh 依赖即可运行
- [ ] 记录全部 Windows 偏差

---

## 10. 与 v1 计划的关系

| v1（`DSH_EMBED_PLAN.md`） | v2（本文） |
|---|---|
| 目标：把 DSH 引擎做成软件内置 agent | 目标升级：在软件内运行一家自主量化公司 |
| 架构：App ↔ DSH sidecar（Python SDK） | **改用原型路线**：App ↔ DSH sidecar（专用 web profile + 公司 bundle），
不再自己写编排层（原型已含 Runtime/Engine/面板/管理 API） |
| 领域工具：MCP server | **不变**（MCP 仍是部门 agent 调工作台的唯一入口） |
| 交付：自建 win-x64 运行时、离线、签名 | **不变**（v1 §8 全部沿用） |
| 多 Agent：DSH agent-team | **降级为 Q6 的部门内并行**；公司主干用原型的 Ticket/Executor（更贴合"公司"语义） |

> 结论：v1 的"运行时打包 + 交付"继续做；v1 的"自己写编排层"被原型的 Runtime 取代——
> 这是净减少工作量的替换，不是叠加。
