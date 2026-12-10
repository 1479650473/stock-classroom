# 把 DeepSeek Harness 引擎植入 stock-classroom —— 改造与实施计划

> ⚠️ **已被 `QUANT_COMPANY_PLAN.md`（v2，2026-11-03）取代**：
> 目标从"内置 DSH agent"升级为"软件内运行一家自主量化公司"，
> agent 层改用团队最新的 `dsh-superagent` 原型（Source/Trigger/Ticket/Executor/Policy 公司骨架），
> 不再自建编排层。
> **本文件仍然有效的部分**：§1 源码尽调、§3 三层安全架构、§5 领域 MCP 工具设计、§8 运行时打包与交付。
> 无效的部分：§6 App 侧自研编排层（被原型的 Runtime/Engine/管理 API 取代）。

- 版本：v1（2026-11-03）
- 源码基线：`D:\小光工作区\github-projects\dsh\deepseek-harness-master`（快照版 v0.2.2-alpha.2，**非 git 仓**）
- 目标读者：PM / 架构评审 / 甲方（幻方量化）技术对接
- 结论先行：**不需要重写 agent 引擎，也不需要一开始就 fork**。
  DSH 的扩展模型是「Cordis 插件 + profile 有序 bundle/patch」，因此正确的植入形态是
  **「自定义 profile + 领域 MCP 工具 + Python 侧运行时编排」**，DSH 本体零改动即可跑通 MVP；
  只有到交付封装阶段才需要自建运行时（锁版本、免 Node、可签名）。

---

## 0. 一页摘要

| 项 | 决定 |
|---|---|
| 植入形态 | **本地 sidecar 进程**：Flask 后端管理一个 `dsh --profile stock-classroom` 子进程，走 **stdio NDJSON JSON-RPC**（官方 Python SDK 同协议） |
| 领域能力接入 | **MCP `streamable-http`**：stock-classroom 自己暴露 MCP server，DSH 用 `dsh-mcp-client` 挂载 → **领域工具用 Python 写，不写 TypeScript 插件** |
| 引擎复用 | 直接复用 DSH 的 agent loop、工具流水线、沙箱/审批、会话持久化、plan/goal/compact、subagent 与 Agent Teams |
| 需要改 DSH 吗 | MVP 阶段 **不改**（全部通过 profile patch + MCP + SDK）；交付阶段 **自建运行时二进制**（仅打包与 profile 固化） |
| 多 Agent | 复用实验性 `agent-team` 层（Lead + 具名 teammate + 共享任务板 + 收件箱），App 负责角色预设、作用域与成本闸门 |
| 最大风险 | DSH 自述「实验性、未做安全审计」→ 安全边界必须由我们补：工具白名单、工作区 jail、审批策略、模型流量代理审计 |
| 建议节奏 | A1 可行性 spike（3–5 人日）→ A2 只读研究助手（2–3 周）→ A3 写能力（2–3 周）→ A4 交付封装（2–3 周）→ A5 多 Agent（3–4 周）→ A6 甲方化 |

---

## 1. 源码尽调：哪些能力可以直接用（带证据）

### 1.1 架构模型（决定了"植入"的正确形态）

> 摘自 `docs/architecture.md`：「Cordis 是 dsh 之下的框架；插件向共享 context 贡献服务、类型化事件与可回滚副作用。
> **每个部分都是插件，包括模型适配器、工具注册表、会话日志和 agent loop 本身**，因此每一部分都可从配置替换。
> 没有需要打补丁的特权内核：你在别的插件旁边挂一个插件来扩展 dsh。」

- **profile** = Harness home 里的具名组合，列出叠加的 bundle、外部插件、用户 `cordis.patch.yml`。
- 已发布 profile：`web` / `headless` / `sdk` / `sdk-minimal` / `acp`。
- 层叠顺序：**profile 的有序 bundle → 该 profile 的 cordis.patch.yml → home patch → `--patch` 覆盖层**。
  patch 可以按 row id **整行替换**或**插入新行**。
- 查看真实启动树：`dsh --profile <name> --dump-config`，打印出的任何一行都能被我们 patch 掉。
- **`api-gateway`（`docs/api-gateway.md`）是 DSH 自己的 Host↔Client RPC**（给它的 Web 前端用，含 Typert 代码生成），
  **不是给第三方 App 的集成面**。我们不走这条路。

**结论**：改造的正确切口是「**配置文件级**（patch）+ 新增 bundle」，
而不是改 TS 源码；这让我们与上游版本保持可升级关系。

### 1.2 官方 Python SDK：就是我们需要的控制面

`python/sdk/README.md`：

- 通过 **newline-delimited JSON-RPC over stdio** 驱动 `dsh` 子进程，默认 `--profile sdk`。
- 必须显式给 `dsh_home`（**故意不做 `~/.dsh` 发现**）；`cwd` 是 agent 工作区。
- 初始化参数：`provider` / `model` / `reasoning_effort` / `max_tokens`；`base_url` / `api_key`
  可在子进程环境里覆盖 `DEEPSEEK_BASE_URL` / `DEEPSEEK_API_KEY`。
- 能力面：
  - `run()` / `Session.run()`：返回 `RunResult(session_id, final_response, finish_reason, events, notifications)`
  - `resume_session()`：恢复持久化历史（保存原始 session id）
  - `on_notification`：按线序接收**根会话与已知后代**的事件（子代理血统在运行时生命周期内保留）
  - `on_user_question`：应答 `ask_user_question`
  - `approval_requests=True` + `next_request()/respond()`：客户端审批协议（适合接我们 UI 的确认框）
  - `patches=(...)`：**调用级 patch 覆盖层**（正好用来加 MCP 行、禁工具行）
  - `profile=` 可换 profile，`dsh_bin=` 可换可执行文件
- 原生命令：`/plan`（计划模式 + 审批回环）、`/goal`（跨轮次目标）、`/compact`、`/permission <preset>`。
- 会话存储：`sdk` profile 用凭据/设置/会话存储；`sdk-minimal` 用 JSONL + 图片缓存。

**结论**：控制面、会话恢复、审批、用户提问、目标/计划都已具备，App 侧不用重造。

### 1.3 运行时打包：Windows 可交付、无需系统 Node

`python/sdk-runtime/README.md`：

- runtime wheel 把**正常 `dsh` CLI 与封闭 Node 依赖树打成原生可执行文件**，因此 SDK 使用不需要系统 Node。
- 平台表（`python/sdk-runtime/platforms.json`）：linux-x64/arm64、macos-arm64/x64、**win-x64**
  （Windows 附带 `-rg.exe`、ConPTY 原生插件；**没有 win-arm64**）。
- 构建：`pnpm exec tsx scripts/build-exe-for-python-sdk.ts`（校验 closure → 构建 → 部署 → 打包）；
  发布 wheel 用 `scripts/build-python-release.py`。
- 外部插件管理 `dsh plugin --profile <name> ...`；**普通 SDK/profile 运行不需要 pnpm**，
  只有安装/管理外部包才需要 Node/pnpm 载荷（`download_primary_runtime()`）。
- 资源下载（CPython/pandas/Office）**永不隐式发生**，必须显式调用。

**结论**：交付形态可以做成「App 安装包里带一个已签名的 runtime exe + 锁定版本 wheel」，
客户机不需要 Node/pnpm；这也满足"独立于外部 harness"的要求。

### 1.4 领域工具怎么接：MCP，而不是写 TS 插件

`packages/mcp/mcp-client/README.md`：

- 一个 MCP server 一行配置；工具在模型侧呈现为 `mcp__<serverName>__<tool>`。
- `transport`: `stdio` 或 `streamable-http`；stdio 会先起一个探针进程再起服务进程。
- 可配：`toolCallTimeoutMs`（默认 60s）、`failOnStartupError`、`reconnect.*`（指数退避，默认 10 次）、
  `maxInstructionBytes`。
- 装载的 profile 已自带 `mcp-resources`（资源读取）。

**结论**：我们的领域工具（工作台提交/回放/查数/只读实盘观察）全部用 **Python MCP server** 实现，
DSH 侧只加一行 `mcp-client` 配置。**不写 TypeScript**，领域逻辑只有一份（在 Python 后端）。

### 1.5 默认工具面（决定"研究场景该开哪些"）

`packages/bundle/base/cordis.patch.yml` + `docs/tool-catalog.md`：

| 类别 | 工具 | 研究产品是否保留 |
|---|---|---|
| 执行 | `bash`、`pwsh`、`job_*`、`terminal_*`（opt-in） | **保留**（研究需要跑脚本/测试），但限制在 workspace + 审批 |
| 文件 | `read/write/edit/apply_patch`、`glob/grep` | **保留**（读写限定项目目录） |
| 组织 | `todo`、`create_goal/update_goal`、`exit_plan_mode`、`skill` | **保留**（研究流程核心） |
| 委派 | `subagent`、`subagent_fork`、`send_message/interrupt_agent/list_agents` | **保留**；多 Agent 阶段切换为 Team 工具 |
| 背景 | `job_list/job_output/job_kill`、`workflow` | 保留（长任务） |
| 信息 | `web`、`present`、`ask_user_question` | `ask_user` 保留；`web` 按需（研究查资料） |
| 扩展 | `plugin_manager`、`plugin_market`、`cordis_inspect_*` | **禁用**（面向最终用户时） |
| 外部 | `mcp__*`（我们的领域工具） | **新增** |

### 1.6 沙箱与权限（我们安全模型的一半）

`docs/config-catalog.md`：

- 权限预设：默认 `workspace-write`（= workspace-write 沙箱 + `ask` 审批）、`danger-full-access`（全开）。
- 沙箱：`read-only` 是 fail-safe 默认；`workspace-write` 可追加允许写入的绝对目录；另有 `extraDirs`。
- 审批策略是独立旋钮（`approval/policy`），与文件沙箱模式解耦。

### 1.7 用量与预算：可以从事件里拿到

会话事件 `assistant/message` 携带
`usage: { inputTokens, outputTokens, totalTokens, cacheReadTokens, cacheWriteTokens, reasoningTokens }`
（`packages/session/session-format-v0-to-v1/src/payload-validation.ts` 等）。
`RunResult.events` 含根会话事件、`on_notification` 含后代 → **App 可自行累计 token 并做预算**。
但注意：这是**事后**计量；要事前阻断，需要配合取消/转向（steer）或模型流量代理。

### 1.8 技能与多 Agent

- **技能**（`packages/skill/skill-filesystem/README.md`）：目录 bundle `SKILL.md`（YAML frontmatter）或扁平
  `<name>.md`，从 **project / custom / user** 三个根发现并 watch；同名后者覆盖。
  → 我们的「A股研究协议、数据口径、报告规范」可以直接作为技能投递，**不改运行时**。
- **Agent Teams**（`packages/experimental/agent-team/README.md` + `agent-team-profile/cordis.patch.yml`）：
  Lead + 具名 teammate + 直接收件箱消息 + **持久共享任务板**；要求持久会话存储；单一共享工作区；
  上限可配（样例 `maxMembers: 8`、`maxTasks: 256`）。启用方式是把 `tool-subagent*` 禁用、
  插入 `agent-team` + `tool-agent-team`（+ DSH 自己的 Web UI 行，我们不需要）。

### 1.9 安全现状（必须如实写进合同与文档）

`SAFETY.md` 原文要点：

> DSH 是**实验性开发者预览软件，未经过安全审计**，不应被视为安全或生产就绪。
> 它能执行模型生成的代码与命令、加载第三方插件、访问网络/进程/凭据/文件。
> 沙箱与审批**不能保证隔离**；不要把它当作不受信任负载的唯一安全控制。
> MIT 许可，无担保。

**这决定了我们的责任划分**：DSH 提供"能力与策略旋钮"，**安全边界由 stock-classroom 承担**
（工具白名单、工作区 jail、审批默认拒绝、模型流量代理与审计、数据分级）。

### 1.10 本机开发环境

| 项 | 结果 |
|---|---|
| Node | **v24.21.0**（满足 dev carrier 的 24.9+） |
| pnpm | 11.28.5 |
| Python | 3.14.3 |
| 仓库构建产物 | `node_modules`、`packages/*/lib`、`runtime/node`、预构建 wheel **均不存在**（源码快照未构建） |

→ A1 的第一件事就是 build spike。

---

## 2. 方案选型：四种植入方式对比

| 方案 | 做法 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| **A. 本地 sidecar + Python SDK（推荐）** | Flask 管 `dsh --profile stock-classroom` 子进程，JSON-RPC over stdio | 复用全部引擎能力；控制面成熟；可离线；不绑 DSH Web UI | 需管理子进程生命周期；Node 运行时需随包分发 | ✅ **主线** |
| B. 内嵌 DSH Web 界面 | 直接跑 `dsh web`，iframe 进软件 | 功能最全、最快看到效果 | 产品割裂、双套 UI、版本耦合、无法按领域裁剪 | 仅作内部 dogfood 备选 |
| C. 移植 agent loop 到 Python | 自己实现 loop/tools/session | 无 Node 依赖 | 工作量巨大，且失去 DSH 的持续演进与工程质量 | ❌ 否决 |
| D. 走 DSH 的 api-gateway RPC | 对接 `packages/api` 的 Remote 方法 | "官方 API" | 那是 Host↔Client 内部协议（Typert 代码生成、Peer 鉴权），**非第三方集成面**，版本极不稳定 | ❌ 否决 |

---

## 2.1 改造边界：什么时候必须动 DSH 源码

绝大多数需求都能"零改源码"完成。只有下面 5 类必须改 TS 源码或参与构建，各自代价与触发条件如下：

| # | 需求 | 是否必须改源码 | 说明 | 触发阶段 |
|---|---|---|---|---|
| C1 | 领域工具（提交回测/查数/只读实盘…） | **不需要** | 用 Python MCP server + `mcp-client` 行 | A2 |
| C2 | 领域知识（研究协议/数据口径/报告规范） | **不需要** | 文件系统技能 `SKILL.md`，随产品分发 | A2 |
| C3 | 权限/沙箱/工具裁剪 | **不需要** | profile patch 整行替换/插入/禁用 | A2 |
| C4 | 幻方内网模型网关 | **可能**：若网关不是 OpenAI 兼容 → 需新增 `llm` 适配器（TS） | 若 OpenAI 兼容，仅改 `base_url` + 自定义 header；否则按 `docs/cookbook/adding-an-llm-adapter.md` 加适配器包 | A3/A6 |
| C5 | 交付形态（原生 exe、profile 内置、离线） | **需要参与构建**（不一定改代码） | 把我们的 bundle/profile 纳入 runtime closure，构建 win-x64 exe + wheel | A4 |
| C6 | 专属 UI 卡片（工具结果的可视化卡片） | 可选改源码 | DSH Web 的 Client 插件机制；若我们自研前端，则不改 DSH，只在前端渲染 SSE | A3+ |
| C7 | 桌面壳集成（Electron/Tauri 调 Flask） | **不需要** | 我们已有桌面壳，agent 是 Flask 的子进程 | A2 |

**原则**：把"改 DSH"限制在 **(a) 模型适配器** 与 **(b) 打包** 两件事上；
其余一律通过 profile patch / MCP / 技能 / 我们的编排层解决。
这样每次升级上游，只需重放 patch 与跑 A1 的冒烟清单。

### 2.2 一个务实的"是否 fork"判断

| 情形 | 决策 |
|---|---|
| 内部试用、跟着上游更新 | **不 fork**：PyPI wheel + patch 文件 |
| 交付甲方、需锁定与离线 | **vendored 构建**：锁 commit，自建 exe/wheel，但尽量不改源码 |
| 甲方模型网关非 OpenAI 兼容 | **最小 fork**：只加一个 llm 适配器包（独立 package，便于上游合并或长期维护） |
| 需要 DSH 自家 Web UI 的某个卡片 | 优先自研前端渲染；确实不行再做 Client 插件 |

---

## 3. 目标架构

```mermaid
flowchart TB
    subgraph APP["stock-classroom（Electron/Tauri 壳 + Flask 后端 + Vue 前端）"]
        UI["研究助手页面<br/>会话 · 工具时间线 · 审批 · 计划/目标 · 用量 · 团队面板"]
        ORCH["Agent 编排层 backend/agent_runtime<br/>RuntimeManager · SessionStore · EventBridge<br/>ApprovalBridge · BudgetGuard · AuditLog"]
        MCP["领域能力服务 backend/mcp_server<br/>（streamable-http，仅本机 + token）"]
        ENGINE["既有引擎<br/>workbench 账户引擎 · 数据层 · 实盘只读桥"]
        DB[("App DB<br/>会话/事件/用量/审批/审计/run 关联")]
    end

    subgraph DSH["DSH sidecar：dsh --profile stock-classroom（原生 exe，自带 Node）"]
        LOOP["agent loop / 工具流水线 / 会话日志"]
        SANDBOX["sandbox + approval policy（read-only / workspace-write）"]
        TEAM["subagent / Agent Teams（可选层）"]
        MCPC["dsh-mcp-client → mcp__sc__*"]
        LLM["llm-deepseek 适配器"]
    end

    PROXY["（推荐）模型流量代理<br/>计量 · 预算 · 审计 · 多后端路由"]
    UPSTREAM["模型端点<br/>DeepSeek 官方 / 幻方内网网关"]

    UI --> ORCH
    ORCH -- "stdio JSON-RPC" --> LOOP
    ORCH --> DB
    LOOP --> SANDBOX
    LOOP --> TEAM
    LOOP --> MCPC
    MCPC -- "HTTP + Bearer" --> MCP
    MCP --> ENGINE
    MCP --> DB
    LLM -- "base_url 指向代理" --> PROXY
    PROXY --> UPSTREAM
    ORCH -. "审批/提问回调" .-> UI
```

### 3.1 三层职责（这是整个方案的核心）

| 层 | 属于谁 | 负责 | 不负责 |
|---|---|---|---|
| **Agent 运行时** | DSH sidecar | 思考、调工具、plan/goal、子代理/团队、会话日志、沙箱执行 | 业务口径、数据权限、报告口径 |
| **领域能力** | stock-classroom 的 MCP server | 只暴露"业务允许的动作"：提交/回放/查数/只读观察；服务端鉴权、审计、幂等 | 不暴露任意 SQL、不暴露下单 |
| **编排与产品** | stock-classroom 的 `agent_runtime` | 进程生命周期、会话映射、事件流、审批 UI、预算、审计、与 workbench 账本联动 | 不重新实现 agent loop |

**安全不变量**：模型即使"想"越权，也只有两条路——shell/fs（被 DSH 沙箱与审批限制）与 MCP 工具
（被我们服务端鉴权限制）。**两条路都设闸**，这是 DSH 那一半 + 我们这一半。

---

## 4. Profile 设计（`stock-classroom`）

### 4.1 组成

```text
dsh-base（模型适配器/工具/持久化/沙箱/审批/设置/凭据）
  + dsh-sdk-app（SDK JSON-RPC server）            ← sdk profile 已有
  + stock-classroom.patch.yml（我们的层）          ← 新增
```

### 4.2 Patch 内容（示意，最终以 row id 实测为准）

```yaml
# $DSH_HOME/profiles/stock-classroom/cordis.patch.yml

# ① 面向最终用户关闭扩展管理面
- { id: tool-plugin-manager, disabled: true }
- { id: tool-plugin-market,  disabled: true }

# ② 关闭与本产品无关的能力（首版）
- { id: tool-web,            disabled: true }   # 视研究需要再开
- { id: tool-terminal,       disabled: true }   # 首版不做持久终端

# ③ 挂载领域 MCP（回连本机 Flask）
- insert:
    - id: mcp-stock-classroom
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: sc
        transport: streamable-http
        url: !!js `http://127.0.0.1:${process.env.SC_APP_PORT}/mcp`
        headers:
          Authorization: !!js '`Bearer ${process.env.SC_MCP_TOKEN}`'
        failOnStartupError: true
        toolCallTimeoutMs: 180000
        reconnect: { enabled: true, maxAttempts: 20 }

# ④ 沙箱与审批（产品默认值；不允许暴露 danger-full-access 给用户）
- insert:
    - id: sc-sandbox-policy
      name: '@deepseek-ai/dsh-sandbox-policy'
      config:
        mode: workspace-write
        workspaceWriteRoots: [ !!js process.env.SC_PROJECT_DIR ]
        approvalPolicy: ask
```

> 说明：③④ 的具体 row id / 字段以 `dsh --profile sdk --dump-config` 的实测输出为准，
> 这份计划列的是**意图**，A1 spike 会产出逐行确认后的定稿 patch。

### 4.3 技能（不改运行时，随产品分发）

在项目根放 `skills/`（或配置 `skill-filesystem` 的 custom root）：

| 技能 | 内容 |
|---|---|
| `a-share-research-protocol` | 时间切分、禁止前视/幸存者偏差、成本口径、manifest 要求（把 `UNIFIED_BACKTEST_SPEC` 变成 agent 可执行规则） |
| `workbench-usage` | 如何提交/回放/读报告，何时用信号层 vs 账户层 |
| `data-quality-rules` | 指数污染、复权口径、停牌/涨跌停、`listed_date` 缺失等已知坑 |
| `report-writing` | 结论必须带证据链、撤回数字表、限制声明 |

### 4.4 权限预设对用户暴露三档（内部映射）

| 用户看到 | sandbox | approval | 适用 |
|---|---|---|---|
| 只读研究 | read-only | ask | 默认；查数、写报告草稿到指定目录 |
| 可写工作区（推荐） | workspace-write(项目目录) | ask | 跑脚本、改代码、生成产物 |
| 完全（仅管理员/开发） | danger-full-access | ask | 排障；不随产品默认暴露 |

---

## 5. 领域能力（MCP）设计

### 5.1 工具清单（首版只读；写能力在 A3 开）

| 工具 | 作用 | 关键约束 |
|---|---|---|
| `sc_protocol_info` | 返回当前协议版本/口径常量/拒绝原因枚举 | 只读、无副作用 |
| `sc_snapshot_describe` | 数据快照身份（表、行数、日期范围、指纹、新鲜度） | 只读 |
| `sc_data_quality_report` | 残日、停牌、指数污染、复权口径提示 | 只读 |
| `sc_wb_list_runs` | 工作台运行列表（含状态/协议/策略版本） | 只读 |
| `sc_wb_get_run` | 某 run 的 manifest + metrics + 产物清单 | 只读；**不重算** |
| `sc_wb_replay` | 仅用归档重放并返回一致性报告 | 只读（写 `_replay/` 目录） |
| `sc_wb_get_artifact` | 读取指定产物（ledger/fills/rejects） | 分页上限、路径白名单 |
| `sc_live_account` | 账户/持仓/资金只读快照 | **只读；永不暴露下单** |
| `sc_live_reconcile` | 成交对账结果 | 只读 |

A3 增加的写工具（全部要求审批 + 幂等键 + 审计）：
`sc_wb_submit_run`、`sc_report_write`（限报告目录）、`sc_deliverable_present`。

### 5.2 服务端硬约束（模型无法绕过）

1. **Token 鉴权**：只接受编排层注入的短期 token（每次会话一换），绑定 `agent_session_id` 与 scope。
2. **工具白名单**：按会话 scope 决定可见/可调工具集（例如"只读会话"看不到写工具）。
3. **参数校验**：显式 schema；禁止任意 SQL、禁止路径穿越、禁止读 data-lake 原始库以外未授权路径。
4. **幂等**：写工具必须带 `idempotency_key`；重复调用返回既有结果。
5. **审计**：每次调用写 `agent_tool_audit`（谁、哪个会话、参数摘要、结果摘要、耗时、是否被拒）。
6. **限流与超时**：单会话 QPS、单次运行时长、并发 run 数上限。
7. **敏感数据脱敏**：账户金额可按配置模糊化；密钥永不回显。

---

## 6. App 侧改造清单

### 6.1 新增模块（`backend/agent_runtime/`）

| 文件 | 职责 |
|---|---|
| `runtime_manager.py` | 单例管理 dsh 子进程：启动/健康检查/崩溃重启（指数退避）/优雅关闭；版本断言（runtime 版本 == 锁定版本）；`DSH_HOME` 与 workspace 根 |
| `sdk_client.py` | JSON-RPC 客户端。**优先**封装官方 Python SDK；若受 Python 3.14/依赖限制，则按协议自实现（NDJSON + 请求/通知分发 + 超时/取消） |
| `session_store.py` | App DB 表：`agent_session` / `agent_event` / `agent_usage` / `agent_approval` / `agent_tool_audit` / `agent_run_link` |
| `event_bridge.py` | DSH notifications → App SSE 帧 + 落库；维护 turn/step/tool 的结构化时间线 |
| `approval_bridge.py` | `approval/request` → UI 确认；策略引擎（按工具/路径/模式自动放行或拒绝） |
| `question_bridge.py` | `ask_user_question` → UI 弹窗 |
| `budget.py` | 从 `assistant/message.usage` 累计 token/估算成本；超限时 steer/cancel |
| `workspace.py` | 每个项目一个工作区目录；写入 jail 校验 |
| `audit.py` | 统一审计（agent 事件 + 工具调用 + 模型请求元信息） |
| `bp.py` | Flask blueprint `/api/agent_runtime/*`（会话 CRUD、发送、停止、审批、SSE、用量） |

### 6.2 数据库表（建议放 `data/agent_runtime.db`，WAL）

```sql
agent_session(id TEXT PK, dsh_session_id TEXT, project_id TEXT, workspace TEXT,
              model TEXT, provider TEXT, permission_preset TEXT,
              status TEXT, created_at TEXT, last_active_at TEXT, title TEXT);
agent_event(session_id TEXT, seq INTEGER, ts TEXT, kind TEXT, payload_json TEXT,
            PRIMARY KEY(session_id, seq));
agent_usage(session_id TEXT, turn INTEGER, step INTEGER, model TEXT,
            input_tokens INTEGER, output_tokens INTEGER, cache_read INTEGER,
            cache_write INTEGER, reasoning INTEGER, ts TEXT);
agent_approval(id TEXT PK, session_id TEXT, tool TEXT, reason TEXT,
               decision TEXT, decided_by TEXT, decided_at TEXT, request_json TEXT);
agent_tool_audit(id INTEGER PK AUTOINCREMENT, session_id TEXT, tool TEXT,
                 args_digest TEXT, result_digest TEXT, ok INTEGER, ms INTEGER, ts TEXT);
agent_run_link(agent_session_id TEXT, run_id TEXT, rel TEXT);  -- 与工作台账本打通
```

### 6.3 SSE 事件协议（前端消费）

```jsonc
{"type":"session","session_id":"...","status":"running"}
{"type":"turn","turn":3,"phase":"start|end|stopping","reason":"completed|max-tokens|error"}
{"type":"step","step":2,"phase":"start|end"}
{"type":"assistant_delta","text":"..."}            // 流式增量（若拿到 chunk 事件）
{"type":"tool","name":"read","phase":"pre|post","ok":true,"ms":12}
{"type":"mcp_tool","name":"sc_wb_submit_run","ok":true,"run_id":"wb-..."}
{"type":"approval","id":"...","tool":"bash","reason":"...","risk":"high"}
{"type":"question","id":"...","questions":[...]}
{"type":"usage","input_tokens":1234,"output_tokens":56,"est_cost":0.01}
{"type":"plan","state":"review|approved","plan_md":"..."}
{"type":"goal","state":"active|completed|blocked","rounds":2}
{"type":"team","members":[...],"tasks":[...]}       // A5
{"type":"done","finish_reason":"completed","final":"..."}
```

### 6.4 与既有 Agent 的关系（收敛策略）

| 现有实现 | 处置 |
|---|---|
| `agent_chat`（应用内工具聊天，**零落库**） | **冻结**；新运行时上线后从 UI 入口下线 |
| `ResearchLoop`（真 LLM 未接 Web 入口） | **冻结**；其"研究闭环"职责由新运行时 + skills + workbench 工具承接 |
| `TraderAgent`（实盘决策，配置层已停用） | **保持隔离**；A3 后可作为独立 profile/审批链再评估，**不与研究助手混合** |
| `jobman`（内存线程池） | 不用于 agent 运行时；仅保留普通 Web 任务 |
| `agent/jobs`（SQLite 任务） | 可复用于"批量研究任务"调度；长期与 A1 的会话表合并 |

---

## 7. 多 Agent 设计（A5）

### 7.1 复用 DSH 原生 Team 层

在 `stock-classroom` profile 之上再加一层 `agent-team.patch.yml`：

```yaml
- { id: tool-subagent-control, disabled: true }
- { id: tool-subagent,         disabled: true }
- { id: tool-subagent-fork,    disabled: true }
- insert:
    - { id: agent-team,      name: '@deepseek-ai/dsh-experimental-agent-team',
        config: { maxMembers: 4, maxTasks: 128, maxMessageBytes: 65536 } }
    - { id: tool-agent-team, name: '@deepseek-ai/dsh-experimental-tool-agent-team',
        config: { freshProvider: spawn, forkProvider: fork } }
```

### 7.2 四种角色（与你此前对工作台的设想一致）

| 角色 | 工具作用域（服务端 scope） | 模型档位 | 交付物 |
|---|---|---|---|
| 研究规划者（Lead） | 全部只读 + 任务板 + 写报告 | 强模型 | 实验方案与停止条件 |
| 数据与方法审查者 | 只读：快照/质量/协议/run 清单 | 强模型（关键审查） | 准入意见与问题清单 |
| 执行者 | 写：`sc_wb_submit_run` 等（需审批） | 便宜模型 | 可复现 run 与产物 |
| 结果审查者 | 只读 + `sc_report_write` | 强模型 | 带来源的阶段结论 |

实现要点：
- **工具作用域用 profile/agent preset 的 `isolate` realm** 隔离，不只靠提示词；
- **服务端 scope 二次校验**（MCP 侧按 `agent_session_id` 判定），防止 prompt 注入越权；
- **成本闸门**：Team 级预算上限（成员数 × 模型档位 × token），超限停止并写审计；
- **团队账本**：Team 的每个 run 都写 `agent_run_link` → 工作台可追溯"哪个 agent、哪个角色、哪次运行"。

### 7.3 自主度分级（与产品节奏绑定）

| 级别 | 行为 | 上线条件 |
|---|---|---|
| L1 执行已批准任务包 | 人给目标，agent 执行并报告 | A2 即可 |
| L2 在固定假设/预算内选下一实验 | 候选实验由 agent 排序 | A3 后期 |
| L3 自主提出假设进队列 | 需人工审批入队 | A5 |
| L4 隔离工作区自生成研究代码 | 生成 → 验收 → 候选版本 | A6 以后 |

---

## 8. 交付与打包

### 8.1 版本策略（二选一，建议先 B 后 A）

| 策略 | 说明 | 适用 |
|---|---|---|
| A. 跟随上游滚动 | 依赖 PyPI wheel + 我们 patch 文件 | 内部试用 |
| **B. 自建运行时（建议）** | 锁 commit → 构建 win-x64 exe + wheel → 随安装包分发 | 甲方交付 |

**B 的具体动作**：
1. 固定上游 commit（记录 sha + 版本 v0.2.2-alpha.2），在内部镜像仓库建 `dsh-runtime-build` 流水线；
2. `pnpm install && pnpm run build`（仅需 runtime closure 的包；不构建 Electron 桌面）；
3. `pnpm exec tsx scripts/build-exe-for-python-sdk.ts`（win-x64）；
4. `scripts/build-python-release.py` 产出 `deepseek-harness-sdk` + `deepseek-harness-runtime-bin` wheel；
5. 安装包内：`resources/agent-runtime/{dsh.exe, runtime wheel, patches/, skills/}`；
6. 首次启动：`RuntimeManager` 在 `%LOCALAPPDATA%/StockClassroom/dsh_home` 初始化 profile，
   写入 patch，`--dump-config` 断言关键行存在，失败则降级为"研究助手不可用"并提示。

### 8.2 离线与网络

- SDK profile 启动**不需要下载任何资源**（Office 只是可选下载）→ 首版**禁用 office 技能/提供方**，保证离线可启动。
- 模型调用是唯一必要外联：默认指向 DeepSeek 官方；甲方可用 `base_url` 指向内网网关（经我们的代理）。
- 若甲方要求完全离线：需私有化模型 + OpenAI 兼容适配器；作为 A6 可选项。

### 8.3 签名、许可、合规

- Windows 安装包与 runtime exe 做 Authenticode 签名；
- 更新 `THIRD_PARTY_NOTICES.md`（DSH 为 MIT，需保留版权与许可声明）；
- 产品内"关于"页标注"内置 DeepSeek Harness（实验性）"及其风险提示，避免甲方误认为已审计。

---

## 9. 分期路线图与验收门槛

| 期 | 目标 | 关键交付 | 验收门槛 | 估时 |
|---|---|---|---|---|
| **A1 可行性 spike** | 证明这条链路真能跑 | 构建脚本；`sdk` 起来；MCP 工具可见可调；审批回调；会话 resume；子代理；Windows 沙箱三档实测 | 6 项全通，产出定稿 patch 与冒烟脚本 | 3–5 人日 |
| **A2 只读研究助手** | 可用 | `runtime_manager`/`session_store`/`event_bridge`/`approval_bridge`；只读 MCP 8 工具；SSE；研究助手页；审计 | 用户可在页面完成"查数→看 run→回放→写结论"，全程无写权限；崩溃后会话可恢复 | 2–3 周 |
| **A3 写能力与工作台联动** | 能真正干活 | `sc_wb_submit_run`（审批+幂等）、`sc_report_write`、plan/goal UI、预算、产物卡片、run↔session 关联 | 一次"提出假设→提交回测→读报告→写结论"闭环可复现，审计完整 | 2–3 周 |
| **A4 交付封装** | 可交付甲方 | 自建运行时流水线、首启初始化、离线验证、升级/回滚、签名、notices | 干净 Windows VM 安装后 30 分钟内跑通 A2 验收 | 2–3 周 |
| **A5 多 Agent 团队** | 提效 | Team 层、四角色作用域、团队面板、团队账本、成本闸门 | 与单 agent 相比：同等研究任务成本增幅 ≤ 2×，结论质量有可复核提升（A/B） | 3–4 周 |
| **A6 甲方化** | 落地 | 模型网关/密钥托管、审计导出、数据分级、安全评审材料、文档 | 幻方安全评审通过 | 1–2 周 |

**硬门槛**：A2 之前不得开启任何写工具；A4 之前不得对外交付；A5 之前不得允许 Team 自主选实验。

---

## 10. 风险登记册

| # | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **DSH 实验性、未安全审计** | 甲方安全评审风险；agent 可能破坏文件/泄密 | 双层闸门；默认只读；审批默认拒绝高风险；模型流量代理审计；合同/文档如实标注 |
| R2 | **版本耦合**：patch 依赖 row id，上游改名即断 | 升级即坏 | 锁 commit 自建运行时；升级前跑"patch 应用 + `--dump-config` 断言"CI；保留回滚 |
| R3 | **Windows 特定行为**（ConPTY、路径、沙箱） | 客户端不可用 | 在 Win10/Win11、非管理员、无 Node 的干净 VM 上做矩阵测试 |
| R4 | 子进程生命周期/僵尸 | 资源泄漏、端口占用 | `RuntimeManager` 看护 + 超时 + 孤儿清理；DSH_HOME 独占锁 |
| R5 | **成本失控**（尤其 Team） | 费用 | 事件级 usage 累计 + 预算硬闸 + 模型档位路由 + 代理侧限流 |
| R6 | 领域工具成为越权通道 | 数据/资金风险 | MCP 服务端 scope + 白名单 + 幂等 + 审计；永不暴露下单 |
| R7 | 与既有 agent 系统重复 | 维护混乱 | 明确冻结清单（§6.4），新运行时为唯一路径 |
| R8 | 技能/提示注入 | 越权/误导 | 技能随产品签名分发；服务端 scope 校验不信任模型；工具结果脱敏 |
| R9 | 会话/事件存储膨胀 | 磁盘、查询慢 | 事件分表 + 归档 + `--compact` 策略；保留策略可配 |
| R10 | 甲方要求离线/私有模型 | 无法直接使用官方 provider | 增加 OpenAI 兼容适配器（DSH 支持自定义 adapter）+ 内网网关 |

---

## 11. 需要你拍板的决策

| # | 问题 | 选项 | 我的建议 |
|---|---|---|---|
| D1 | 部署形态 | ①随桌面安装包（本地 sidecar） ②内网服务器集中式 | **①**（先桌面，后可选服务端） |
| D2 | 模型接入 | ①DeepSeek 官方 ②甲方内网网关 ③经我们代理 | **③**（代理可同时满足官方与内网，且能计量审计） |
| D3 | 默认权限 | ①只读 ②可写工作区 ③完全 | **①为默认，②需用户显式切换**（研究要写，但默认保守） |
| D4 | 是否接受 vendored 运行时 | ①是 ②否（滚动上游） | **①**（甲方交付必需可锁定、可离线、可签名） |
| D5 | 多 Agent 优先级 | ①A2 后立即做 ②A4 后做 | **②**（先把单 agent 与工作台打磨稳） |
| D6 | UI 形态 | ①自研研究助手页 ②内嵌 DSH Web | **①**（体验与领域化；②仅内部 dogfood） |
| D7 | 数据授权范围 | ①项目目录 ②整仓 ③含 data-lake | **①**（默认项目目录，敏感库按需只读挂载） |

---

## 12. 立即可执行的第一批任务（A1 spike 清单）

> 目标：用最小成本证明"这条链路成立且可控"，产出定稿 patch 与冒烟脚本。

1. **构建**：`pnpm install`（必要时 `--filter` 缩小范围）→ `pnpm run build`；
   若全量构建过重，优先 `pnpm run build:lib` + `scripts/build-exe-for-python-sdk.ts` 的 closure 校验。
2. **起运行时**：用仓库 dev carrier（`runtime/node/runtime-bootstrap.mjs`，Node 24.21 已具备）
   启动 `dsh --profile sdk`，用 Python 里最小脚本发 `initialize` + `session/query` 
   （等价于 `python/sdk/examples/minimal.py`），确认能拿到 `final_response`。
3. **MCP 回环**：在本机起一个 20 行的 Python MCP server（一个 `echo` + 一个 `sc_protocol_info`），
   用 `--patch` 插入 `mcp-client`（streamable-http 与 stdio 各试一次），确认模型 tool list 里出现
   `mcp__sc__*` 并可调用。
4. **审批回环**：`approval_requests=True`，让模型执行一次 `bash`（需审批），验证 `next_request()` 收到
   `approval/request`、`respond()` 后继续。
5. **会话恢复**：跑两轮后 `resume_session()`，确认历史与产物都在；再验证 `dsh_home` 换目录后不可见
   （隔离性）。
6. **子代理与 Team**：先验证 `subagent` 返回 child id 与通知血统；再叠 `agent-team` patch，
   验证 Lead 能建 teammate、发消息、任务板可读。
7. **沙箱三档**：在 read-only / workspace-write / danger-full-access 下各跑一次写文件与 bash，
   记录实际行为（尤其 Windows）。
8. **产出**：`docs/agent/A1_SPIKE_REPORT.md` + 定稿 `patches/stock-classroom.patch.yml`
   + `scripts/agent_smoke.py`（可重复验收）。

**A1 通过标准（可判定）**：
- [ ] `dsh --profile sdk --patch our.patch --dump-config` 输出含我们的 MCP 行且无错误
- [ ] 模型可调用 `mcp__sc__sc_protocol_info` 并拿到真实协议版本
- [ ] 审批请求能被客户端拒绝，且拒绝后 agent 继续而不崩溃
- [ ] 会话恢复后 `final_response` 与 usage 可读
- [ ] Team 模式可建 1 个 teammate 并收到其完成通知
- [ ] Windows 沙箱三档行为与预期一致（不静默放行）

---

## 13. 与"独立 agent"和"多 agent 系统"的直接回答

- **独立**：DSH 运行时以原生 exe 随产品分发，不需要客户机装 Node、不需要外部 harness；
  Flask 只在启动时拉起它，退出时优雅关闭。用户视角就是"软件自带的 AI 研究助手"。
- **多 agent**：DSH 原生提供 subagent 与实验性 Agent Teams（Lead/队友/任务板/收件箱）；
  我们只需要：profile 加一层、服务端按角色裁剪工具、UI 呈现团队、账本记录成本与结论。
  这条路不需要重新发明"多 agent 编排"。

---

## 14. 附：关键证据路径索引

| 结论 | 证据 |
|---|---|
| 一切皆插件 / profile 分层 / patch 可替换行 | `docs/architecture.md` |
| Python SDK 协议、审批、提问、patches | `python/sdk/README.md`、`python/sdk/src/deepseek_harness/{api,client}.py` |
| 运行时 wheel 与 win-x64 | `python/sdk-runtime/README.md`、`python/sdk-runtime/platforms.json` |
| MCP 客户端配置 | `packages/mcp/mcp-client/README.md` |
| 默认工具清单 | `docs/tool-catalog.md`、`packages/bundle/base/cordis.patch.yml` |
| 沙箱/权限预设 | `docs/config-catalog.md` |
| usage 字段位置 | `packages/session/session-format-v0-to-v1/src/payload-validation.ts` |
| 技能发现 | `packages/skill/skill-filesystem/README.md` |
| Agent Teams 配置样例 | `packages/experimental/agent-team-profile/cordis.patch.yml`、`packages/experimental/agent-team/README.md` |
| 安全现状 | `SAFETY.md` |
| SDK profile 树（对照） | `packages/bundle/sdk-minimal/cordis.patch.yml`、`packages/bundle/base/` |
