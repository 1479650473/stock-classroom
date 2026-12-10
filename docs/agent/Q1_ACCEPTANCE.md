# Q1 验收报告：角色化执行器 + 资本归属 + 公司设置块

- 日期：2026-11-03
- 范围：Q1（E1 角色化执行器 / E2 book 归属 / E3 company 设置块 / 7 角色 preset / 面板可用性）
- 代码：fork `dsh-quant-company`（`8210f08` E1、`707061f` 中间态、`09669bf` E3/E2）
- 运行：`quant-company` profile（web 模板 + link bundle），DSH 0.2.1-rc.5，Windows 11 / Node 24.21

---

## 1. 结论

**Q1 全部验收项通过**。同一运行时现在可以：
1. 按工单角色选择 Executor preset 与模型（E1）；
2. 工单带资金簿归属并按簿注入环境变量（E2）；
3. 公司配置（部门/书本/限额/节奏/规则→角色映射）作为一个设置块存在，且授权相关字段进 policyVersion（E3）；
4. 角色/簿由**章程规则映射**注入，不由模型自述（关键设计决定）。

---

## 2. 单元/构建验证

| 项 | 结果 |
|---|---|
| `pnpm typecheck` | 0 错误 |
| `pnpm build` | 成功（14 入口） |
| `npx vitest run company+roles+bundle-patch+policy` | **352 tests 全绿**（company.spec 14 个新测试） |
| 额外回归 policy/http/views/assessment/cards | 409 tests 全绿 |

Windows 既有基线失败（135 个 POSIX 夹具问题）与 Q1 无关，见 `Q0_SPIKE_REPORT.md §6`。

---

## 3. 端到端实测（`scripts/quant_company_q1_e2e.py --verify-latest`）

```
[PASS] setup 无问题
[PASS] 运行时 ready
[PASS] eval.mode=auto
[PASS] executor.rolePresets 写入
[PASS] company.ruleRoles 回读 — {"role": "researcher", "book": "alpha"}
[PASS] policy 规则+接受表写入
[PASS] 行情时钟时段配置 — close @ 05:37
[PASS] 产生工单 — 2026-11-03 收盘时段复核
[PASS] API 视图 scope 可读（文本投影） — market-session
[PASS] Mandate.scope 是结构化对象（DB 真相源） — {"text": "market-session", "role": "researcher", "book": "alpha"}
[PASS] scope.role 由章程注入 — researcher
[PASS] scope.book 由章程注入 — alpha
[PASS] scope.text 保留模型原文 — market-session
[PASS] DSH_QUANT_ROLE 注入 — researcher
[PASS] DSH_QUANT_BOOK 注入 — alpha
== 15/15 通过 ==
```

### 3.1 Worker 真的用了角色 preset（关键证据）

工单 `1eed0926…` 的 worker session 投影缓存
（`$DSH_HOME/storages/session_projcache/sessions/worker-1eed….json`）：

```json
"agentPreset": { "val": "quant-researcher" }
"modelSelection": { "lastUsed": { "provider": "deepseek-official", "model": "deepseek-flash", "reasoningEffort": "high" } }
"permissions": { "preset": "danger-full-access" }
```

即：**章程规则映射 → 结构化 Mandate scope → rolePresets 查表 → 真实 worker Session 使用
`quant-researcher` preset**，全链路闭环。

---

## 4. 实现要点（供 Q2 复用的约定）

### 4.1 角色/簿的权威来源

```
Policy rule 命中 → company.ruleRoles[ruleId] = { role, book? }
  → assessmentOutcome() 把 Mandate.scope 写成 { text, role, book? }
  → ticketRole()/ticketBook()（Mandate.scope 是对象时优先，否则回退 basis.scope）
  → workerPreset(settings, role) / executorModelFor(settings, role)
  → 环境变量 DSH_QUANT_ROLE / DSH_QUANT_BOOK
```

**设计原则**：模型只产出 scope 文本与理由；角色与资金簿由章程决定。未知 book **fail-closed**
（accept 降级为 ignore + `bookUnavailable`，不创建工单）。

### 4.2 policyVersion 纳入范围

纳入：`rules`、`eval.mode`、`policy.sources`、`company.books{id,state,limits}`、
`company.departments{id,roles}`、`company.ruleRoles`（排序）。
不纳入：`cadence`、name/capital/strategies、`rolePresets/roleModels`。
（`POLICY_REVISION` 已 bump 到 `mandate-v4`。）

### 4.3 7 个角色 preset（cordis.patch.yml）

`quant-researcher` / `quant-experimenter` / `quant-data-steward` / `quant-risk-officer` /
`quant-portfolio-manager` / `quant-auditor` / `quant-reporter`。

- 只读角色（researcher/risk-officer/auditor）：fs 只 read/readImage，无 shell；
- 可写角色（experimenter/data-steward/reporter/portfolio-manager）：fs 四项；shell 仅前者两个；
- 全部不含 ask_user/present/plan/plugin-manager/market/schedule/goal/workflow/web/fork。

---

## 5. 面板可用性（Q1 的 iframe 项）

从运行时日志取带 token 的 URL，`GET http://127.0.0.1:3082/?token=…`：
**HTTP 200 / 38 KB / `<title>DeepSeek Harness</title>` / 含 "superagent"** —— 原型管理面板
可直接在桌面壳的 WebView 中打开（Q5 再换原生 Vue 驾驶舱）。
安全注意：URL 含会话 token，不要写入日志文件（Q2 做脱敏）。

---

## 6. 已知限制（进入 Q2 时处理）

1. **OS 级沙箱仍是 `danger-full-access`**：7 个 preset 只限制工具面与 shell 可用性，
   `Sessions.ensure` 仍固定 `permissionPresets.set(..., 'danger-full-access')`。
   Q2 必须按角色设置 DSH permission preset（read-only/workspace-write），否则"只读角色"不是 OS 级隔离。
2. **`policyMessage()` 未渲染 book/role**：worker 收到的 policy-changed 文本只有一行，
   详情在 durable Input JSON（`dsh.ts` 约 6 行可补）。
3. **保存期不校验 ruleRoles→book 引用**：选择 accept 期 fail-closed（避免保存顺序限制），
   与 `Q1_DESIGN §3.3` 的"保存期 400"不一致，以此为准。
4. **`GET overview.company.states` 是六态计数**，不是逐书列表；驾驶舱要逐书明细时再扩展。
5. **market-clock 同日同 phase 只发一次**：E2E 重跑需换 phase（pre_open→close→weekly→monthly）。
6. **日志含 DSH UI token**：Q2 做日志脱敏/权限收紧。

---

## 7. 下一步（Q2）

1. 前 5 个量化 Source：`data-pipeline` / `research-backlog` / `workbench-runs` / `human-chat`
   （`market-clock` 已有）+ 每个的 threadContext/policy/environment；
2. 研究/实验/数据角色的工单闭环（researcher → experimenter → reporter）；
3. MCP 领域工具（工作台提交/回放/查数/只读账户）——沿用 `DSH_EMBED_PLAN.md §5`；
4. Policy v1（主动规则 + 接受表默认值）+ 6 个领域技能；
5. observe 模式下自主产出工单；
6. 按角色设置 OS 沙箱（修 §6.1）。
