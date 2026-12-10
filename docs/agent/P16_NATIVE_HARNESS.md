# P16：原生 Harness 引擎（stock-classroom 内实现）

- 日期：2026-11-05
- 状态：设计基线（已确认 3 个决策，待实施）
- **模型 API 契约（改模型调用前必读）**：[`DEEPSEEK_API_CONTRACT.md`](DEEPSEEK_API_CONTRACT.md)（1M 上下文、thinking/reasoning 回传、视觉、Files、Search、余额、模型列表；2026-11-07 核对）
- **公司群聊 / 多 main-agent 契约**：[`P17_GROUP_CHAT.md`](P17_GROUP_CHAT.md)（主管 + 8 员工都是独立 main-agent；subagent 只属于对应 main-agent；默认主管接收、@员工唤醒、派活→员工回复→主管审计循环）
- 决策（用户确认）：
  1. 采用**路线 A**：把 DSH 源码（可复制部分）内嵌进 stock-classroom 源码树，本机 Node 子进程运行引擎；
  2. 工程 Agent **可以修改整个 stock-classroom**（后端/前端/harness/文档）；
  3. 所有部门 Agent **统一使用 `deepseek-flash`**（经 `deepseek-api` 的 API Key 路由）。
- 硬约束：
  - `D:\小光工作区\github-projects\dsh\dsh-quant-company` 及 DSH 源码仓库**只读参考**，不提交、不修改、不再作为运行依赖；
  - 一切开发都在 **stock-classroom 源码**内进行；
  - 引擎是**软件原生源码的一部分**，不是外部编译的插件/运行时；
  - 不嵌 DSH Web 前端、不使用账户登录；
  - 人机交互只有**一个主管对话**；其它 agent/员工不暴露为会话。

---

## 1. 目标

1. stock-classroom 内自带一套**原生 harness 引擎**，覆盖 DSH 引擎能力的 ~99%（视觉壳/账户登录除外）；
2. **代码驱动**的确定性工作流（数据、账务、风控、审计、调度）仍由 Python/公司库执行；
3. **模型驱动**的 Agent 负责维护公司运转、判断、编排、研发；
4. Agent 组织分工明确：**主管（唯一对外）+ 部门 Agent + 内部 worker**；
5. 研发类 Agent 能开发软件功能/结构、量化模型、策略、因子；工程 Agent 能在受控管线内**改造 stock-classroom 自身**；
6. 所有推理统一 `deepseek-flash`（保留 provider 抽象，未来可扩展）。

---

## 2. 总体架构

```
┌─────────────────────────────────────────────────────────────────┐
│ 人机交互层（Vue，原生）                                           │
│  主管对话 / 任务与活动流 / 审批 / 代码 diff / 研发结果 / 设置        │
└──────────────────────────▲──────────────────────────────────────┘
                           │ 本机 HTTP/SSE（Flask 鉴权 + 代理）
┌──────────────────────────┴──────────────────────────────────────┐
│ Flask 后端（stock-classroom/backend）                             │
│  - 公司业务 API / 审批 / 审计（既有）                              │
│  - native_harness：进程管理 / IPC 客户端 / 会话与任务编排           │
│  - 确定性工作流：调度、数据、账务、风控、评估（既有，保持）          │
└──────────────────────────▲──────────────────────────────────────┘
                           │ 本机 WebSocket/JSONL + token
┌──────────────────────────┴──────────────────────────────────────┐
│ 原生 Harness 引擎（stock-classroom/harness，TypeScript 源码）      │
│  - Agent loop / Session / 工具 / MCP / 模型路由 / 流式 / 压缩       │
│  - 子 Agent / PTC(run_code) / Creator / 工作区 / 审批              │
│  - 事件流（tool/approval/token/task）                             │
└─────────────────────────────────────────────────────────────────┘
```

- 引擎代码**在本仓库**（`harness/`），由本仓库构建，不再依赖外部 `dsh-quant-company` 或便携 DSH 运行时目录；
- DSH 源码只作为**参考实现**：允许复制/改写代码进 `harness/`（保留 MIT 归属），不允许改 DSH 源仓库；
- 引擎与 Flask 之间是本机 IPC，不暴露公网；token 仅进程内/临时文件。

---

## 3. 源码布局（stock-classroom 内）

```
stock-classroom/
  harness/                      # 原生 harness（TypeScript，从 DSH 参考移植）
    src/
      agent/                    # loop、上下文、压缩、事件
      session/                  # 会话存储、恢复、fork
      llm/                      # provider 适配、流式、用量
      tools/                    # 工具注册、执行、权限
      mcp/                      # MCP 客户端
      presets/                  # standard / ptc / creator / minimal
      ptc/                      # run_code 运行时与沙箱
      workspace/                # 工作区、文件、终端、diff
      approval/                 # 审批请求/授权
      ipc/                      # 对 Flask 的 WebSocket/JSON-RPC + SSE
    package.json / tsconfig.json
  backend/
    native_harness/             # Python 侧：管理器、IPC、任务编排、审批
    api/blueprints/harness.py   # 对前端暴露的 API
  web/src/views/harness/        # 原生对话/任务/审批/代码 UI
  docs/agent/P16_NATIVE_HARNESS.md
```

- 构建：`npm/pnpm run build` 产出 `harness/dist`，由 Python 管理器启动为**本机 Node 子进程**；
- 引擎状态：`<app_state>/harness/`（SQLite + 事件日志），与公司库分离；
- 引擎进程仅绑定 127.0.0.1，随机端口 + 临时 token，退出即失效。

---

## 4. Agent 组织与单主管模型

### 4.1 角色

| 角色 | 对外 | 职责 |
|---|---|---|
| 主管 Agent（唯一） | ✅ 对话 | 理解需求、拆任务、分派部门、汇总结果、发起审批 |
| 数据部 | ❌ | 数据管道、质量、缺口、快照 |
| 研究部 | ❌ | 研究假设、实验、报告 |
| 量化模型部 | ❌ | 模型训练、评估、版本 |
| 策略部 | ❌ | 策略开发、回测、准入材料 |
| 因子挖掘部 | ❌ | 因子生成、评估、筛选 |
| 风控部 | ❌ | 风险监控、越限复核 |
| 交易运营部 | ❌ | 账户、对账、交易执行复核 |
| 工程部 | ❌ | 软件功能/结构、harness 自身、新工作模式；可改 stock-classroom |

### 4.2 单主管、内部任务

- 用户只看到**一个主管对话**与**任务/活动流**；
- 每次工作是一个 **Task**：`task_id / type / department / state / artifacts / approvals`；
- Task 内部才会创建 agent/worker 会话（用户不可见、不提供会话列表、完成即回收）；
- 主管不亲自执行，负责：判断 → 建 Task → 跟踪 → 汇总 → 对话回复；
- 所有部门模型统一：`deepseek-api / deepseek-flash`。

### 4.3 Task 类型（首版）

`company`（公司日常）、`ptc`（程序化执行）、`research`（研究）、`model`（模型训练）、`strategy`（策略）、`factor`（因子）、`engineering`（软件改造）、`plugin`（扩展开发）。

---

## 5. Harness 引擎模块（对齐 DSH，参考移植）

| 模块 | 首版必须 | 说明 |
|---|---|---|
| Agent loop | ✅ | 模型 → 工具 → 结果 → 结束/中断 |
| Session/事件 | ✅ | SQLite/JSONL 持久化、恢复、压缩、fork 可选 |
| LLM 路由 | ✅ | DeepSeek API（OpenAI/Anthropic/兼容协议预留），流式、用量 |
| 工具系统 | ✅ | 注册、schema、执行、超时、取消、审批 |
| MCP 客户端 | ✅ | 公司工具（`sc_*`）与外部 MCP |
| 工作区/文件/终端 | ✅ | 读/写/改、命令执行、后台 jobs、diff |
| 子 Agent | ✅ | 部门内 worker、并行、结果回收 |
| PTC / run_code | ✅ | 代码沙箱、工具调用、轨迹展示 |
| Creator | ✅ | 生成/修改代码与模块，进入审查管线 |
| 预设/prompt/skills | ✅ | standard/ptc/creator/minimal，部门角色 prompt/skill |
| 审批/权限 | ✅ | 工具级、写操作、应用变更 |
| 可观测 | ✅ | 事件、token、耗时、错误 |
| 账户登录 | ❌ 不做 | 与产品约束冲突 |
| DSH Web 视觉壳 | ❌ 不做 | 原生 UI 替代 |

> 只有"移植后确实需要"的 DSH 模块才复制；不整仓搬运。复制代码保留 MIT 许可证与来源说明。

---

## 6. 确定性工作流 vs Agent 的边界

- **代码驱动**：数据更新、账务、风控计算、审计、对账、调度、告警、执行前置校验；
- **Agent 驱动**：判断、分派、异常处置、报告、研发、实验设计、代码改造；
- Agent 调工作流只能通过**受控工具**（参数校验、幂等、审计），不能绕过；
- 任何资金/下单/正式账本动作仍走既有硬规则与人审流程，不让 LLM 直接执行。

---

## 7. PTC 与创造模式

### 7.1 PTC（程序化工具调用）
- 主管把适合批处理/编排的任务转 `ptc` Task；
- harness 以 `ptc` 预设运行：模型写 TypeScript `run_code`，代码调工具；
- 展示：代码、工具调用轨迹、输出、耗时；有副作用操作走审批；
- 沙箱：限定工作区/命令/网络；超时与资源上限。

### 7.2 创造模式（Creator）
- 面向 `engineering/plugin` Task：在**隔离 worktree** 中生成补丁/模块；
- 流程：计划 → 修改 → 测试/构建 → diff → 审批 → 应用 → 重启/热更新 → 回滚点；
- 可以修改整个 stock-classroom（用户已确认），但：
  - 默认**必须人工审批后才应用**；
  - 测试/构建不通过不允许应用；
  - 受保护对象（凭据、生产数据、签名密钥、外部 DSH 参考仓库）禁止修改；
  - 每次变更留 diff + 审计 + 回滚点。

---

## 8. 自改造（工程 Agent）闭环

```
需求 → 工程 Task
  → 读代码/定位（只读）
  → 隔离 worktree 写补丁
  → 跑目标测试 + 构建
  → 生成 diff/影响说明
  → 人工审批（默认）
  → 应用 + 重启服务
  → 验证 + 审计 + 可回滚
```

- 工作区根：stock-classroom 仓库（全量）；
- 禁止：修改 DSH 参考仓库、读取/写入用户凭据、直接改生产数据库；
- 支持低风险自动应用可作为后续策略（默认关闭）。

---

## 9. 迁移路线

### P0：引擎内核 + 主管对话
- 建 `harness/` 源码骨架（agent loop、LLM、工具、session、IPC、事件流）；
- Flask `native_harness` 管理器 + `/api/harness/*`；
- 原生主管对话切到新引擎（与现有页面兼容）；
- 验收：流式对话、工具调用、中断、历史、模型用量。

### P1：组织与任务
- 部门 Agent、Task 模型、单主管调度、任务/活动流；
- 代码驱动工作流接入为受控工具；
- 验收：一个对话 + 任务卡；无多会话暴露。

### P2：PTC + 创造 + 自改造
- ptc 预设/run_code/沙箱；
- 工程 Task：worktree/diff/测试/审批/应用/回滚；
- 验收：真实改一个功能并走完审批链路。

### P3：99% 能力 + 打包
- 文件/终端/jobs/技能/MCP/审批/设置/用量；
- 移除对外部 DSH 运行时/插件的依赖；
- 打包与安全审计。

---

## 10. 验收标准（硬指标）

1. stock-classroom 内**不依赖**外部 DSH 运行时/`dsh-quant-company` 插件即可运行；
2. 用户只面对**一个主管对话**；部门/worker 不出现在会话列表；
3. 所有部门推理模型 = `deepseek-flash`（可配置，但默认统一）；
4. 确定性工作流仍由代码执行，Agent 只通过受控工具调用；
5. 工程 Agent 能修改整个 stock-classroom，且经过测试/审批/可回滚；
6. PTC 任务可运行 `run_code` 并展示代码/轨迹；
7. 99% 功能矩阵：除 DSH Web 视觉壳、账户登录外，引擎能力在本软件原生可用；
8. 不修改 DSH 参考仓库；复制源码保留许可证与来源说明。

---

## 11. 风险与对策

| 风险 | 对策 |
|---|---|
| TS 移植工作量大/与 DSH 上游漂移 | 只移植所需模块；保留来源与版本记录；按需 diff 更新 |
| Python↔Node IPC 稳定性 | 本机 WebSocket + 心跳/重连；引擎崩溃可重启、任务可恢复 |
| 自改造破坏软件 | worktree、测试门禁、审批、回滚、受保护路径 |
| PTC 代码执行安全 | 沙箱、白名单、资源/网络限制、审批 |
| 99% 目标膨胀 | 以功能矩阵逐项验收，区分"引擎能力/产品交互" |
| 打包与体积 | 引擎与源码随应用构建；按需裁剪模块 |
| 许可证/归属 | MIT 声明、来源文件、NOTICE |

---

## 12. P0.1 实施记录（2026-11-05）

已落地“原生 harness 内核 + Python 管理 + HTTP API”第一条链路：

- `harness/`（本仓库 TypeScript 源码，Node 24 类型剥离直接运行，无构建步骤）：
  - `src/main.ts`：stdio JSONL 协议（state/messages/prompt/interrupt/shutdown）；
  - `src/agent.ts`：原生 agent loop（模型流式 → 工具 → 结果回灌 → 结束/中断）；
  - `src/llm.ts`：OpenAI 兼容 /chat/completions 流式解析、工具调用组装、usage；
  - `src/session.ts`：append-only JSONL 事件日志 + 消息投影；
  - `src/tools.ts`：工具注册 + echo/now/remember_note/harness_info（公司 MCP 工具下一阶段接入）；
  - `src/protocol.ts` / `src/config.ts`：事件词表与配置。
- `backend/native_harness/`：
  - `manager.py`：Node 子进程启停、stdio IPC、事件订阅、错误映射、API Key 只读解析（项目运行时凭据，不碰桌面 `~/.dsh`）、atexit 回收；
  - `tests/fake_engine.py` + `test_manager.py`（8 个测试）。
- `backend/api/blueprints/harness.py`：
  - `GET /api/harness/state`、`GET /messages`、`POST /messages`、`GET /stream`（SSE）、`POST /interrupt`、`POST /start|/stop`；
  - 桌面通道 + 本机回环；no-store；
  - `test_harness_api.py`（8 个测试）。
- 真机验证（开发版）：
  - Flask → 原生引擎 → DeepSeek `deepseek-flash`：SSE 收到 `state/status/turn/message/assistant_start/assistant_delta/message/assistant_end`；
  - 实测回复「2+2 等于 4」「3+3 = 6」；消息写入 `data/harness/sessions/native-supervisor.events.jsonl`；
  - 引擎与 Flask 进程独立；不依赖外部 DSH 运行时/fork。

### P0.2（同日）：公司只读工具 + 原生对话页

- 引擎工具（`harness/src/tools.ts`）：
  - `company_overview` / `company_pending` / `company_health`：通过本机回环调用 Flask `/api/company/*`（只读）；
  - 多轮工具链路已验证：模型一次调用两个工具 → 结果回灌 → 汇总回答。
- 原生对话页（`web/src/views/HarnessChat.vue`，路由 `/harness`）：
  - 启动/停止引擎、流式输出、工具活动折叠、消息历史、中断；
  - 通过 `web/src/api/harness.ts` 用 fetch ReadableStream 解析 SSE（EventSource 不能带桌面通道头）。
- 真机验证（Flask → 原生引擎 → DeepSeek → 公司 API）：
  - 提问「先调用工具查看公司总览和待你决定的事项」：
    - 实际调用 `company_overview`、`company_pending`；
    - 回答：「公司共 11 本账簿…另有 6 项待您决定…」；
  - 空文本 assistant 不再生成空气泡（流式/历史均过滤）。
- 测试：harness 16 + backend/api 316 全绿；前端 build 0 错误。

### P0.3（同日）：真正的 MCP 客户端 + 工具审批

- `harness/src/mcp.ts`：MCP stdio 客户端（NDJSON JSON-RPC；initialize → tools/list → tools/call；
  读取 `annotations.readOnlyHint` 判定是否需要审批；工具超时/进程退出清理）。
- 引擎启动时自动连接 `backend.mcp_server`（当前 21 个公司工具 + 4 个内置工具 = 25 个），
  替代 P0.2 的 HTTP 只读桥；MCP 不可用时引擎降级为内置工具并记录 stderr。
- 工具审批：
  - 副作用工具（`readOnlyHint !== true`）执行前 emit `approval_request`，等待宿主审批；
  - 宿主命令 `approval` → 引擎放行/拒绝；拒绝时把错误作为工具结果回灌模型；
  - 后端：`GET/POST /api/harness/approvals`（桌面通道 + 本机回环）；
  - 前端 `/harness`：审批卡（批准/拒绝）+ 事件同步；审批超时 10 分钟自动拒绝。
- 真机验证（受控探针 `approval_probe`，仅 `HARNESS_ENABLE_PROBE=1` 出现）：
  - 拒绝：approval_request → resolved(false) → tool_result is_error=true「用户拒绝执行该工具」；
    模型汇报“调用被拒绝”；
  - 批准：resolved(true) → tool_result `{"executed":true,"note":"test-approve"}`；模型汇报成功；
  - MCP 读工具实测：`sc_book_state`、`sc_paper_account_state`、`sc_wb_list_runs` 等正常返回。
- 测试：harness 17 + backend/api 317 全绿；前端 build 0 错误。

### P0.4（同日）：MCP 自愈 + 审批可查询

- `mcp.ts`：`start()` 复用一个启动中的 Promise；MCP 子进程退出后 `initialized=false`，
  下一次 `callTool` 自动重启并重新握手（工具 handler 不需要重建）；
- 审批查询走引擎：新增 `approvals` 命令，引擎返回当前 pending（含 call_id/name/arguments/reason）；
  宿主 `manager.approvals()` 优先向引擎查询，宿主重启后仍能恢复待审批列表（查询失败回退本地缓存）；
- 引擎启动记录包含 `mcp:{ready,toolCount}`；MCP 不可用时降级为内置工具；
- 验证：Node 语法自检显示 25 个工具（4 内置 + 21 MCP）；
  harness 17 + backend/api 317 全绿；前端 build 0 错误。

### P1（首切片，同日）：单主管 + 部门 Agent + 内部任务

- `harness/src/departments.ts`：8 个部门定义（数据/研究/模型/策略/因子/风控/交易运营/工程），
  每个部门有职责 prompt；
- `harness/src/tasks.ts`：任务板（`data/harness/tasks.json`）+ TaskRunner：
  - 主管通过 `task_dispatch` 派任务；部门在**内部 worker 会话**只读执行；
  - worker 只拿只读 MCP 工具（P1 不允许部门直接写公司账本）；
  - 任务状态 queued/running/done/failed，结果回到主管；用户会话里只有主管，不出现部门会话；
  - 引擎工具 `task_list` / `task_status`；引擎命令 `tasks` 返回任务板+部门；
- 后端 `GET /api/harness/tasks`；前端 `/harness` 顶部显示内部任务状态条；
- 真机验收（数据部为例）：
  - 主管调用 `task_dispatch` → 任务 queued→running→done；
  - 数据部 worker 用 `sc_snapshot_describe` / `sc_data_quality_report` 等只读核查；
  - 主管汇总成一句话汇报：主库可用/新鲜，但存在指数裸码污染、listed_date 缺失、交易日历落后等问题；
  - `GET /api/harness/tasks` 返回任务板与 8 个部门。
- 测试：harness 18 + backend/api 318 全绿；前端 build 0 错误。

### P1.2（同日）：任务详情 / 部门工作轨迹

- 引擎 `task_detail` 命令：返回任务记录 + 部门 worker 持久事件
  （message / tool_call / tool_result），部门中间过程可审计；
- 后端 `GET /api/harness/tasks/<task_id>`；
- 前端任务条可点击 → 右侧抽屉显示任务结果、派单说明、工具调用与结果；
- 真机验证：真实数据部任务详情返回：
  `message(派单) → message(计划) → tool_call(sc_snapshot_describe) → tool_result → tool_call(sc_data_quality_report) → …`；
- 测试：harness 19 + backend/api 319 全绿；前端 build 0 错误。

### P2.1（同日）：工程部代码只读 + 变更提案/审批/应用/回滚

- 引擎 `harness/src/engineering.ts`：
  - `repo_read` / `repo_search`：仓库内只读访问（拒绝 .git/data/node_modules/缓存/凭据）；
  - `change_propose`：提交 unified diff 提案，写入 `<state>/changes/<id>.json`，
    **不直接改仓库**；主管与部门 worker 均可调用；
- 后端 `backend/native_harness/changes.py`：
  - diff 路径安全校验（拒绝受保护路径）；
  - `apply`：`git apply --check` → `git apply` → 运行测试命令（默认 `python -m compileall -q backend`）；
    测试失败自动 `git apply -R` 回滚并标记 failed；
  - `reject` / `rollback`；
  - API：`GET /api/harness/changes`、`GET /changes/<id>`、`POST /changes/<id>/{apply,reject,rollback}`；
- 前端 `/harness`：「变更」抽屉展示提案/状态/diff，批准并应用、拒绝、回滚；
- 真机验收：安全测试提案（仅新增 docs 文件）→ `apply` 文件出现 → `rollback` 文件删除；
  引擎工具总数 31（25 工具 + 3 任务 + 3 工程）；
- 测试：变更服务 5 + harness/API 19 全绿；前端 build 0 错误。

### P2.3（同日）：PTC / run_code 程序化工具调用

- `harness/src/ptc.ts`：`node:vm` 沙箱执行 async JavaScript：
  - 仅注入 `tools.*`（只读工具）与基础全局，无 process/require/fs/network；
  - 15s 超时、code ≤20k、输出 ≤20k；返回 JSON 可序列化结果；
- `run_code` 工具：审批后执行（与工具审批链路一致），暴露 32 个工具（含 PTC）；
- 主管 prompt 增加：批量/计算/编排优先用 `run_code`；
- 真机验收：
  - 提示「必须用 run_code 通过 tools.sc_book_state() 取账簿」→ 模型生成代码 → 审批 → 执行；
  - 返回 `{available:true, books_count:4, books_ids:[alpha, alpha-paper, alpha-shadow, alpha-live]}`；
  - 主管汇报"PTC 已执行：公司已注册 4 本资金簿"。
- 测试：前端 build 0 错误；后端/引擎既有 24 测试保持全绿。

### P2.4（同日）：Creator 技能生成闭环

- `harness/src/skills.ts`：
  - 启动时加载 `harness/skills/*.md`，把技能目录注入主管 prompt；
  - `skill_list`：列出已加载技能；
  - `creator_propose_skill`：生成技能 Markdown 并作为变更提案提交（不直接写仓库），
    复用工程变更的“审批 → 应用/回滚”管线；
- ready/state 增加 `skills` 列表（主管与宿主可见）；
- 真机验收（完整闭环）：
  1. 主管调用 `creator_propose_skill` 生成 `quality-gate` 技能提案；
  2. ChangeStore 应用 → `harness/skills/quality-gate.md` 出现；
  3. 重启引擎 → `skills: ['quality-gate']`，`state.skills` 同步；
  4. 回滚 → 文件删除；
- 测试：变更 5 + harness/API 19 全绿；引擎工具 13（无 MCP 自检环境）/32（正常）。

### P2.5（同日）：工程变更 worktree 隔离

- `changes.py` 应用流程改为：
  1. `git worktree add --detach <tmp> HEAD` 创建隔离 worktree；
  2. 在 worktree 内 `git apply --check` → `git apply` → 运行测试命令；
  3. 测试通过才在主工作区 `git apply --check` + `git apply`；
  4. 测试失败：主工作区完全未被触碰；临时 worktree 强制清理；
- 保留 `SC_HARNESS_CHANGE_WORKTREE=0` 用于调试退回就地模式；
- 真机验收：安全测试提案在 worktree 中验证 → 主仓应用文件出现 → 回滚文件消失；
- 测试：变更服务 5 全绿（apply/rollback/reject/失败不污染主仓/受保护路径）。

### P2.6（同日）：长会话上下文压缩

- `config.ts`：`HARNESS_COMPACT_AFTER`（默认 48，0 关闭）、`HARNESS_COMPACT_KEEP`（默认 12）；
- `llm.ts`：新增非流式 `completeChat`（内部总结用）；
- `agent.ts`：每轮开始前检查历史长度，超过阈值时：
  - 从最近消息回溯到安全 `user` 边界，避免切断 assistant tool_calls 与 tool 结果配对；
  - 用模型把较早消息总结为中文要点（目标/决定/数据结论/未完成事项/工具失败）；
  - 用一条 `[历史对话摘要]` 替换旧消息；总结失败则降级为“已省略”提示；
  - emit `compaction` 事件（removed/kept/summary）；
- 真机验收（阈值 6/keep 4）：连续 4 轮短对话，第 4 轮触发压缩，
  `removed=3`，后续回答正常；
- 注意：压缩目前是进程内历史；会话落盘消息不删除（UI 仍可看到完整历史）。

### P2.7（同日）：引擎 presets

- `HARNESS_PRESET` / `--preset=`：`standard`（默认）/ `ptc` / `minimal`；
- `minimal`：只加载内置工具（echo/now/remember_note/harness_info），
  不启动 MCP、不注册工程/Creator/任务/run_code；
- `standard` / `ptc`：完整工具集（34 工具：4 内置 + 21 MCP + 3 工程 + 2 Creator + 3 任务 + run_code）；
- ready 记录包含 `preset`，manager 的 ready 摘要同步；
- 验证：standard=34 工具、minimal=4 工具、ptc=34 工具；24 测试全绿。

### P3.1（同日）：正式主管页切换（公司对话默认原生）

- `Company.vue` 对话 tab 默认渲染 `HarnessChat`（原生引擎），不再走旧 `AiTab`；
- 迁移期回退：`#/company?legacy=1`（或 `?native=0`）仍渲染旧 DSH 对话，便于对比/排障；
- `HarnessChat` 支持 `embedded` 模式：隐藏独立标题，填充公司对话容器，保留
  启动/停止/刷新/变更、任务条、审批卡、工具轨迹；
- 截图验收：`#/company` 显示公司 tab + 原生主管对话 + 内部任务条 + 原生控制按钮；
- 旧 DSH 运行时仍保留在 :3082（公司账本状态等 MCP 工具依赖其 orchestrator API），
  但已不再是主管对话入口；彻底下线需先迁移 `sc_book_state` 等运行时依赖。

### P3.2（同日）：旧 DSH 运行时下线（主管链路）

- `sc_book_state` 增加本地兜底：运行时 API 不可达时直读 `company.db` 的 `book` 注册表，
  返回 `available:true, source:'company_db', runtime_available:false`，
  并附带 `runtime_error` 供排查；
- 重启 Flask 时设置 `SC_AGENT_RUNTIME_AUTO_START=0`、`SC_AGENT_RUNTIME_WATCHDOG=0`，
  停止 :3082 进程（runtime 配置默认 auto_start=False，普通启动不再拉起）；
- 真机验收（:3082 DOWN）：
  - 原生引擎 34 工具正常，`sc_book_state` 走 company.db 兜底，`count=11`；
  - 主管回答"公司现有 11 本资金簿…当前运行时管理 API 无法连接，数据取自 company.db 直读"；
  - Flask :5000、原生引擎、Vite 正常，:3082 保持 DOWN。
- 注意：旧 DSH 前端页面/部分公司运行时功能会显示 unavailable；主管对话链路已不依赖它。

### P3.3（同日）：部门任务异步化 + 取消

- `task_dispatch` 新增 `wait` 参数：
  - `wait:true`（默认）同步等待结果；
  - `wait:false` 立即返回 task_id，任务后台运行，主管可用 `task_status` 查询；
- `TaskRunner`：活动 worker 表 + 取消标记；`task_cancel` 工具/引擎命令/API：
  - `POST /api/harness/tasks/<id>/cancel`；任务状态新增 `cancelled`；
  - 取消是协作式：当前 MCP 工具调用返回后中断（不等待剩余步骤）；
- 前端任务抽屉：运行中/排队任务显示「取消任务」；任务条支持“已取消”状态；
- 主管 prompt：长任务用 `task_dispatch {wait:false}`，取消用 `task_cancel`；
- 真机验收：
  - 主管以 `wait:false` 派数据部完整检查 → 立即返回 task_id；
  - 取消 API → 任务最终 `cancelled / 用户取消`（当前工具调用返回后生效）；
  - 25 tests 全绿；前端 build 0 错误。

### P3.4（同日）：技能真正参与部门工作

- `TaskRunner` 接收技能目录 prompt，部门 worker 的 system prompt 注入已加载技能清单；
- 新增 `skill_read` 工具：按 id 读取技能完整 Markdown（主管/部门均可）；
- 引擎工具 36 个（原 34 + task_cancel + skill_read）；
- 真机验收：
  - 临时创建 `_smoke-skill` 技能文件 → 启动后 `skills=['_smoke-skill']`；
  - 主管派 data 部门任务"不要调用工具，直接回答你加载了哪些技能"；
  - 部门 worker 回答"当前加载的技能只有 1 个：_smoke-skill — Smoke Skill"；
  - 删除临时技能，无残留。
- 测试：20 tests 全绿；前端 build 0 错误。

### P3.5（同日）：取消即时化（MCP 可中断）

- MCP `tools/call` 支持 AbortSignal：
  - 已 aborted 时立即返回 `mcp_aborted`；
  - 等待期间 abort 立即 reject 并清理 pending；
- 引擎 MCP 工具 handler 把 tool context signal 传入 `callTool`；
- AgentLoop 在每个工具调用前检查 abort，避免取消后继续执行同批并行工具；
- 真机验收：异步派数据部全量检查 → 立即取消 → **1 秒内**任务状态变为
  `cancelled`（此前需等待当前 MCP 调用超时）；
- 20 tests 全绿；前端 build 0 错误。

### P3.6（同日）：部门写权限走主管审批

- 部门 worker 使用 `departmentTools`（全部 MCP 工具，写工具 `requiresApproval`）；
- worker 的审批事件通过 TaskRunner 包装带回宿主（带 `task_id`）；
- 引擎审批命令先找主管、再找活跃部门 worker 的 approval；审批列表合并两者；
- UI 审批卡标注“部门任务”；
- 真机验收（受控 `approval_probe`）：
  - 主管派 data 部门调用需审批工具；
  - 宿主收到 1 个带 task_id 的 approval_request → 批准；
  - 部门 worker 实际执行，任务 done，结果含 `{"executed":true,"note":"dept-approval"}`；
- 25 tests 全绿；前端 build 0 错误。

### P3.7（同日）：多部门并行子任务

- 新工具 `task_dispatch_many`：一次最多派 6 个部门任务，全部**异步后台执行**，
  立即返回 `task_id` 列表；配合 `task_status`/任务板汇总；
- 主管 prompt：多部门同时推进时用 `task_dispatch_many`；
- 真机验收：主管一次调用 `task_dispatch_many` 派 data + risk 两个任务，
  两个 worker 同时 running，任务板显示两条进行中；
- 验证后已取消测试任务，避免占用。

### P3.8（同日）：原生主管附件

- 后端：
  - `POST /api/harness/attachments`（multipart，最大 10MB，图片/文件分类）；
  - `GET /api/harness/attachments/<id>` 返回附件字节；
  - `POST /messages` 接受 `attachments:[{id}]`，校验存在性，并把附件引用追加到引擎 prompt；
- 引擎：
  - `harness/src/attachments.ts`：`attachment_list` / `attachment_read`；
  - 文本类附件内联（≤20k），图片/二进制返回元数据；
- 前端 `/harness`：附件选择/上传、待发附件 chips、移除、发送；
- 真机验收：
  - 上传 `quality-note.txt`（117B）→ 发送带附件消息；
  - 引擎调用 `attachment_read` → 回答准确总结附件内容；
- 21 tests 全绿（含上传/读取/消息引用/附件不存在校验）；前端 build 0 错误。

### P3.9（同日）：引擎诊断

- 后端 `GET /api/harness/diagnostics`（桌面通道 + 本机回环）：
  - runtime.alive、engine（status/model/preset/tools/skills/mcp）；
  - approvals 数量、tasks 总数/运行数、changes 总数/待审数、附件数量与目录；
  - legacy_dsh_runtime 标注“harness 不依赖”；
- 前端 `/harness` 顶部「诊断」抽屉（JSON 视图 + 刷新）；
- 真机验收：`runtime alive=True, preset=standard, tools=39, tasks total=6 running=1,
  attachments=1, legacy_required=False`；
- 22 tests 全绿；前端 build 0 错误。

### P3.10（同日）：安全 / 可分发性验证与打包

- `scripts/verify_native_harness.py`（零依赖）检查：
  - Node >=22（TS type stripping）；
  - 引擎源文件齐全；
  - minimal preset 干净启动（无 API Key/MCP）→ 4 工具；
  - standard preset + MCP → 39 工具；
  - diff 受保护路径拒绝（`.git/`、`data/`）；
  - 附件 id 路径穿越拒绝；
  - harness 源码不依赖旧 DSH `:3082`；
- `scripts/package_native_harness.py`：
  - 打包 `harness/` + `backend/native_harness/` + manifest 到
    `dist/native-harness-0.1.0-<ts>.zip`；
  - 解包后以 minimal 启动自检；
- 真机结果：
  - verify：7 项全部 PASS（node 24.21.0、minimal 4 工具、standard 39 工具、路径防护、无 :3082 依赖）；
  - package：43,036 bytes zip，解包引擎 ready、4 工具；
- 22 tests 全绿；前端 build 0 错误。

### P3.11（同日）：最终验收脚本

`scripts/accept_native_harness.py` 一键回归：

| 检查 | 结果 |
|---|---|
| 引擎/变更/API 单测（8+5+14） | PASS |
| 安全/可分发性验证（7 项） | PASS |
| 服务端口（Flask/Vite） | PASS；旧 DSH :3082 **down 且不依赖** |
| 实时诊断 | alive=True、preset=standard、tools=39、legacy_required=False |

运行：`python scripts/accept_native_harness.py`（退出码 0 = 通过）。

### P3.12（同日）：交付与运维手册

- 新增 `docs/agent/P16_DELIVERY_RUNBOOK.md`：
  - 组成/启动/验收/日常操作/回滚/安全边界/已知差距；
  - 启动示例明确 `SC_AGENT_RUNTIME_AUTO_START=0`，旧 DSH 不再拉起；
  - 验收命令：`accept_native_harness.py`、`verify_native_harness.py`、`package_native_harness.py`；
  - 回滚路径：`?legacy=1`、运行时 env 回退、按提交回退、变更 rollback、会话重置；
  - 已知差距如实记录（无 Tauri 安装包、历史分页、完整技能生态、进程级 PTC 沙箱等）。

### P3.13（同日）：历史消息分页

- 引擎 `messages` 命令支持 `before`：`SessionStore.messagesBefore(before, limit)` 返回升序旧消息；
- 管理器 `messages(before=...)`；API `GET /api/harness/messages?before=&limit=`；
- 前端：首屏加载最近 200 条，若还有更早消息显示「加载更早消息」，追加到列表顶部；
- 测试：22 tests 全绿（含 before 分页/非法 before）；前端 build 0 错误。

### P3.14（同日）：引擎重启孤儿任务恢复

- `TaskStore.reconcileOrphans()`：引擎启动时把上次进程遗留的 `queued/running` 任务标记为
  `failed`（原因"引擎重启，任务中断"），避免任务板永久卡在“进行中”；
- 引擎启动 stderr 记录修复条数；
- 真机验收：重启前 `task-mw2o9966-74j0=running` → 重启后 `failed`；
- 22 tests 全绿；前端 build 0 错误。

### P3.15（同日）：能力矩阵与验收状态

- 新增 `docs/agent/P16_CAPABILITY_MATRIX.md`：逐项列出已验证能力（附提交/证据）
  与明确未完成项（Tauri 安装包、插件/技能生态、真正并行 subagent、进程级 PTC 沙箱、
  模型路由、旧页面迁移）；
- 结论：本项目 P16 规划范围基本完成并通过验收；**不宣称达到 DSH 参考 99%**；
- 最终验收脚本复跑全部 PASS（8+5+14 单测、7 项安全验证、端口/实时诊断）。

### P3.16（同日）：部门任务模型路由

- 新增 `HARNESS_WORKER_MODEL`（部门 worker 默认模型，缺省跟随主管）；
- 新增 `HARNESS_DEPARTMENT_MODELS`（JSON：部门 id → 模型）；
- `TaskRecord.model` 记录实际使用模型；任务事件/详情可见；
- 主管仍用 `HARNESS_MODEL`；
- 验证：`--preset=minimal` + `HARNESS_WORKER_MODEL=worker-test` 时
  ready `model=deepseek-flash, workerModel=worker-test`。

### P3.17（2026-11-05）：最终状态

最终复跑全部通过：
- `accept_native_harness.py`：8+5+14 单测、7 项安全验证、端口正常、实时诊断
  `alive=True preset=standard tools=39 legacy_required=False`；
- `verify_native_harness.py`：7 项 PASS（node 24.21.0、minimal 4/standard 39 工具、路径防护、无 :3082 依赖）；
- `package_native_harness.py`：`dist/native-harness-0.1.0-*.zip`（44,129B）解包自检 PASS。

**未完成、保留为后续工作**：Tauri 安装包级打包、完整 DSH 插件/技能生态、
真正并行 subagent 池、进程级 PTC 沙箱、旧 DSH 页面功能迁移。
因此本目标**不标记完成**，不以提交数量替代 DSH 99% 的能力证据。

后续入口：`docs/agent/P16_CAPABILITY_MATRIX.md`、`docs/agent/P16_DELIVERY_RUNBOOK.md`。

### P4.1（实测补充）：创造模式可用性 + 技能正文注入

真机测试「创造模式」发现并修复：部门 worker 之前只收到技能**名称目录**，
必须再调 `skill_read` 才能看到正文。现在 `renderSkillsPrompt` 直接把已加载技能正文
（每技能 ≤4k、总计 ≤12k）注入主管/部门 system prompt。

复测（dq-gate2）：
1. Creator 生成技能提案 → 应用；
2. 重启引擎 `skills=['dq-gate2']`；
3. 部门 worker 在**不调用任何工具**的情况下准确复述三条规则
   （快照新鲜度、指数裸码污染、结论带证据）；
4. 回滚成功，无残留。

结论：当前创造模式适用于「生成技能/规则并让部门遵守」；
但它**不是** DSH 的 Cordis 创造模式（不能生成 Host/UI 插件、不能编辑 preset、
不能安装 bundle）；DSH 创造模式不能直接套用，后续需自建扩展系统或移植 Cordis。

### P4.2（实测）：前端自改造（设置页视觉）

真机实验：让内置 harness 修改 `web/src/views/Settings.vue` 的视觉效果。

1. 主管用 `repo_read` 读取 Settings.vue，用 `change_propose` 提交补丁；
2. 第一次 diff hunk 行数非法 → `git apply` 拒绝（提案 failed）；
3. 第二次单 hunk 补丁有效，但宿主应用失败：Windows 文本模式写补丁把 LF 转成 CRLF，
   带上下文的前端补丁在主仓 `git apply --check` 失败（新文件补丁不受影响）；
4. 修复：补丁文件以 `newline=""` 写入；`change_propose` 增加 `git apply --check`
   预校验，非法 diff 直接把 git 错误回给模型（可重试）；
5. 应用后 `npm run build` 通过，设置页出现「Harness 自改造实验」渐变横幅（已截图验收）。

**结论**：
- 内置 harness **能**完成“读前端代码 → 提补丁 → 审批 → 应用 → 构建生效”的代码级自改造；
- 但这是**构建期自改造**，不是 DSH 那种运行中插件组合；需要重新构建/刷新，UI 扩展仍无插槽体系；
- 模型生成的 diff 质量不稳定，必须保留 `git apply --check`/构建/回滚门禁，不能直接信任。
