# Q1 设计：角色化执行器（E1）+ 资本归属（E2）+ 公司设置块（E3）

- 日期：2026-11-03
- 前置：Q0 已跑通（fork `661fc4f` + Q0_SPIKE_REPORT.md）
- 本文是 Q1 的实现规格：**精确到类型/文件/字段**，实现时按此改，不再即兴发挥。

---

## 1. 目标与边界

Q1 完成后，同一套运行时可以：
1. 按工单的**角色**选择不同的 Executor preset（研究/实验/数据/风控/组合/审计/报告）；
2. 工单带**资金簿（book）**归属，风控与归因可按簿隔离；
3. 公司级配置（部门/角色/书本/限额/节奏）作为**一个设置块**存在，进 `policyVersion` 哈希，
   改动会让运行中的 Mandate 在恢复时被重新校验。

Q1 **不做**：真实数据/工作台工具（Q2）、风控告警 Source（Q3）、下单（Q4+）。

---

## 2. E1 角色化执行器

### 2.1 数据模型（`src/core/model.ts`）

```ts
/** 部门角色；Executor preset 与工具面由它决定。 */
export type ExecutorRole = 'researcher' | 'experimenter' | 'data-steward'
  | 'risk-officer' | 'portfolio-manager' | 'auditor' | 'reporter'

export interface ExecutorScope {
  book?: string          // E2：资金簿 id，空＝研究/公共
  role?: ExecutorRole    // E1：部门角色，空＝默认 worker preset
}
```

`Mandate.scope` 已有 `Record<string, unknown>` 结构；**不改 Mandate 类型**，只规定约定键：
`scope.role`（E1）、`scope.book`（E2）。理由：原型把 scope 作为 Eval 产物（`Outcome.scope`）透传，
新增类型字段会牵动 schema/prompt/面板；约定键 + 校验器最小侵入。

### 2.2 设置（`src/policy.ts`）

`ExecutorConfigSchema` 增加：

```ts
rolePresets: z.record(z.enum(ROLES), z.string().trim().min(1)).default({}),   // role -> preset id
roleModels: z.record(z.enum(ROLES), RoleModelSchema).default({}),            // role -> 模型路由
```

### 2.3 执行器（`src/executor/dsh.ts`）

- `roleOf(ticket) = ticket.mandate?.scope?.role`（字符串校验为合法角色，否则 undefined）。
- preset 选择：`settings.executor.rolePresets[role] ?? WORKER_PRESET`（`WORKER_PRESET` 兜底）。
- 模型选择：`role-models.ts` 的 executor 解析优先 `roleModels[role]`，否则 `executor.model`。
- 环境变量注入（`src/app/executor.ts` 或调用处）：
  `DSH_QUANT_ROLE=<role>`、`DSH_QUANT_BOOK=<book>`（空则 `''`），供 worker 提示词与工具使用。

### 2.4 7 个 preset（`cordis.patch.yml` 的 `@deepseek-ai/dsh-agent-preset` 行）

每个角色 = `dsh-base` 的 standard preset 子集 + 平台 shell + 平台 fs。共同点：
- 不含：`ask_user_question` / `present` / plan mode / plugin manager / market / schedule / goal / workflow / web / fork
- 含：`fs`（read/write 按角色）、`fs-search`、`job-*`、`skill`、`todo`、`compaction`
- shell：win32 用 pwsh-sandbox（5s 转后台），POSIX 用 bash-sandbox

| preset id | 角色 | 额外开关 | 沙箱 |
|---|---|---|---|
| `quant-researcher` | researcher | fs 只读；无 shell；subagent 允许 | read-only |
| `quant-experimenter` | experimenter | fs 读写；shell；job；subagent | workspace-write |
| `quant-data-steward` | data-steward | fs 读写；shell；job | workspace-write |
| `quant-risk-officer` | risk-officer | fs 只读；无 shell；subagent | read-only |
| `quant-portfolio-manager` | portfolio-manager | fs 读写；无 shell（只走 MCP 工具） | workspace-write |
| `quant-auditor` | auditor | fs 只读；无 shell | read-only |
| `quant-reporter` | reporter | fs 读写（限报告目录）；无 shell | workspace-write |

> 工具面最终由 MCP 工具补足（Q2）：researcher 只见只读 MCP 工具；experimenter 才有 `sc_wb_submit_run`。
> preset 只控制 DSH 原生工具；MCP 工具按会话 scope 在服务端鉴权（v1 方案 §5.2 的硬约束）。

### 2.5 Session 创建路径（`src/app/sessions.ts`）

`Sessions.ensure(role, model, ...)`：worker 分支用 `agentPreset: this.host?.rolePresets...`。
`WORKER_PRESET` 仍导出给测试与默认路径。

### 2.6 验收（Q1-A）

1. `pnpm typecheck/test/build` 全绿，新增 `tests/roles.spec.ts`：
   - `roleOf` 合法/非法/缺省
   - `rolePresets` 选择：配置了 researcher→quant-researcher 时，researcher 工单创建出该 preset 的 Session
   - 未配置角色回退 `WORKER_PRESET`
   - `roleModels` 覆盖 `executor.model`
2. 运行时实测：管理 API `PUT settings/executor` 写 `rolePresets`，重启后 `GET settings` 回读一致。

---

## 3. E2 资本归属（book）

### 3.1 不新增核心聚合

`book` 只是 `scope.book`（字符串 id）+ 设置里的书本注册表（E3）。引用一致性由设置校验保证：
保存 `company` 设置时校验所有 `rolePresets`/`books.id` 引用；Eval 的 scope 写 book 时，
若书本不存在，`assessmentOutcome` 拒绝 accept（fail closed）。

### 3.2 执行环境（`executor/dsh.ts`）

- 工单目录：`settings.executor.directory` 为根；book 只影响环境变量与 MCP 工具参数，不改变目录结构（Q1 简化）。
- 环境变量：`DSH_QUANT_BOOK=<book>`。
- `prepare` 命令可读这些变量（Q3 用于按 book 建目录/拉数据快照）。

### 3.3 验收（Q1-B）

1. 同一 Trigger 分别以 `scope={book:'A'}` 与 `scope={book:'B'}` accept → 两个工单的 `DSH_QUANT_BOOK` 不同（用测试的 fake executor 断言）。
2. 保存 `company` 设置时引用不存在的 book → `settings` 400 且错误信息指明字段。

---

## 4. E3 公司设置块（`company`）

### 4.1 schema（`src/policy.ts`，新增）

```ts
const CompanySchema = z.object({
  departments: z.array(z.object({
    id: z.string().regex(/^[a-z][a-z0-9-]{1,31}$/),
    name: z.string().trim().min(1).max(60),
    roles: z.array(z.enum(ROLES)).min(1).max(7),
  }).strict()).default([]),
  books: z.array(z.object({
    id: z.string().regex(/^[a-z][a-z0-9-]{1,31}$/),
    name: z.string().trim().min(1).max(60),
    strategies: z.array(z.string()).default([]),
    capital: z.number().nonnegative().default(0),          // 名义资金（元）
    limits: z.object({
      maxDrawdown: z.number().min(0).max(1).default(0.2),  // 相对权益
      maxExposure: z.number().min(0).max(1).default(0.95), // 仓位上限
      maxSingleWeight: z.number().min(0).max(1).default(0.1),
      maxDailyTurnover: z.number().min(0).max(10).default(1),
    }).strict().default({}),
    state: z.enum(['research', 'paper', 'shadow', 'live', 'paused', 'retired']).default('research'),
  }).strict()).default([]),
  cadence: z.array(z.object({
    id: z.string().regex(/^[a-z][a-z0-9-]{1,31}$/),
    phase: z.enum(['pre_open', 'open', 'close', 'weekly', 'monthly']),
    at: z.string().regex(/^([01]\d|2[0-3]):[0-5]\d$/),
    rule: z.string().min(1),      // 关联 policy rule id
    enabled: z.boolean().default(true),
  }).strict()).default([]),
}).strict()
```

`SettingsSchema` 增加 `company: CompanySchema.default(() => CompanySchema.parse({}))`。

### 4.2 进 policyVersion（`policy.ts` 的 `settingsPolicy`）

现有哈希已含 `rules`/`mode`/`sources`；增加 `company`（books/limits 影响授权）：
```ts
key(POLICY_REVISION, JSON.stringify({ rules, mode, sources, company: { books, departments } }))
```
**只把授权相关部分入哈希**（books 的 limits/state、departments.roles）；`cadence` 不影响既有 Mandate，不入哈希（避免无关变更触发全量重校验），但改 cadence 要通知主 Session。

### 4.3 policyEffects（`policy.ts`）

新增三类影响：
1. `book-removed`：某 book 被删 → 该 book 的开放工单 `bookRevoked`（不再续跑，转 Attention）。
2. `book-paused`：state→paused → 该 book 的工单收到 policy-changed Input。
3. `role-removed`：`rolePresets` 删除某角色 → 使用该角色的开放工单标记 `roleUnavailable`。

### 4.4 面板/API

- `PUT settings/company` 走通用设置路径（`BLOCKS` 增加 `company: {schema, merge}`）。
- `GET settings` 返回 company 块（value + revision）。
- `src/app/http.ts` 的视图：`overview` 增加 `company: {books, departments, cadence}` 摘要（供 Vue 驾驶舱）。

### 4.5 验收（Q1-C）

1. `PUT settings/company` 保存 books/departments/cadence → `GET settings` 回读一致；
2. 修改 book limits → `policyVersion` 改变；仅修改 cadence → `policyVersion` 不变；
3. 删除被开放工单引用的 book → 工单收到 policy-changed（测试用 fake tickets）；
4. 非法 schema（重复 book id、未知角色）→ 400 且错误定位字段。

---

## 5. 实施顺序与文件清单

| 步骤 | 文件 | 预计 |
|---|---|---|
| 1. E1 类型 + settings + 角色选择 | `core/model.ts`(仅导出类型)、`policy.ts`、`executor/dsh.ts`、`app/role-models.ts`、`app/sessions.ts` | 0.5d |
| 2. 7 个 preset 行 + 平台 shell | `cordis.patch.yml` | 0.5d |
| 3. E3 schema + 哈希 + effects | `policy.ts`、`app/settings.ts`、`app/http.ts`、`app/views/` | 1d |
| 4. E2 book scope 校验 + 环境变量 | `policy.ts`、`executor/dsh.ts` | 0.5d |
| 5. 测试三套 | `tests/roles.spec.ts`、`tests/company.spec.ts`、`tests/book.spec.ts` | 1d |
| 6. 运行时实测 + 报告 | `docs/agent/Q1_ACCEPTANCE.md` | 0.5d |

## 6. 风险

- **preset 配置漂移**：7 个 preset 的手写 tool 列表可能漏项；Q1 加一个 `tests/presets.spec.ts` 用 `--dump-config` 快照断言每个 preset 的关键行。
- **scope 是约定键**：模型可能写错 `scope.role`；`assessmentOutcome` 必须**校验并回退**（未知角色 → 默认 preset，不崩溃），并在 Decision 的 audit 里记录修正。
- **company 哈希范围**：漏项会让限额改动不触发重校验；纳入了不该纳入的（cadence）会制造噪声。测试须覆盖两者。

---

## 7. 与 Q2 的接口

Q2 的 5 个 Source 通过 `environment.values` 注入：
`DSH_QUANT_SESSION_PHASE`、`DSH_QUANT_TRADING_DATE`（market-clock）；
`DSH_QUANT_SNAPSHOT`、`DSH_QUANT_DATASET`（data-pipeline）；
`DSH_QUANT_HYPOTHESIS`（research-backlog）；
`DSH_QUANT_RUN_ID`（workbench-runs）。
Eval 的 accept 必须写 `scope.role`（由规则/评估决定）与 `scope.book`（若规则指定），
否则 Q1 的多角色路由在 Q2 不会被实际使用。
