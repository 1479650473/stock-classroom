# P17：公司群聊与多 Main-Agent 编排

- 日期：2026-11-07
- 状态：M1/M2 完成；M3（subagent 归属）/M4（结构化审计）/并发派发 已完成基础实现（真机验收通过）
- 前置：[`P16_NATIVE_HARNESS.md`](P16_NATIVE_HARNESS.md)、[`DEEPSEEK_API_CONTRACT.md`](DEEPSEEK_API_CONTRACT.md)
- 本文是群聊开发的工程契约；上下文压缩后先读本文，再动代码。

---

## 0. 不可混淆的术语（硬约束）

| 概念 | 定义 | 归属 | 是否出现在公司群聊 |
|---|---|---|---|
| **main-agent** | 独立 Agent：独立身份、独立系统提示、独立会话/上下文、独立模型配置；彼此是平级关系 | 公司组织（主管 + 员工） | 是 |
| **subagent** | 某个 main-agent 为分担工作临时派生的子 Agent；上下文/任务从属该 main-agent | 某个 main-agent | **否**（不在群成员列表，不产生员工会话） |

**强制规则**：
1. 公司员工（数据部/研究部/模型部/策略部/因子部/风控部/交易运营部/工程部）都是 **main-agent**，不是主管的 subagent。
2. 现有 `TaskRunner` 的 `task-*` 会话是 **subagent 任务**，只能用于某个 main-agent 自己的代码/分析工作；不得把它们当成公司员工，也不得在群成员中出现。
3. 后续如员工需要 subagent，必须由该员工自己的 main-agent 派生，归属该员工；主管不得把员工当 subagent 调度。
4. 群聊 UI 只展示 main-agent 与用户；subagent 活动如要展示，以该 main-agent 名下的“子任务”卡片呈现，不新增群成员。

---

## 1. 目标交互

1. 公司对话界面从「用户 ↔ 主管单聊」升级为「公司群聊」：
   - 群成员：用户 + 公司主管 + 8 位员工 main-agent（全部可见）；
   - 默认用户发消息只有主管接收；员工不接收、不主动回复。
2. 用户 `@某员工` 时：
   - 只唤醒被 @ 的员工 main-agent；
   - 员工直接回复群聊（@主管），该轮不要求主管再编排；主管可看到群消息。
3. 用户不 @ 时：
   - 主管接收并判断是否需要员工；
   - 主管以 `@员工` 方式派发任务（wake）；
   - 员工独立执行，完成后在群里回复主管；
   - 主管审计员工回复：
     - 合格 → 向用户输出最终汇报；
     - 不合格 → 继续下一轮派发/修订（有轮次上限）。
4. 所有员工回复、主管最终汇报都进入群消息时间线；派活/审计以任务卡/系统卡呈现，不伪装成用户消息。

---

## 2. 群成员与身份

| member id | kind | 名称 | 说明 |
|---|---|---|---|
| `user` | user | 老板 | 唯一人类 |
| `supervisor` | main-agent | 公司主管 | 唯一默认接收者 / 最终汇报者 |
| `data` | main-agent | 数据部 | 员工 |
| `research` | main-agent | 研究部 | 员工 |
| `model` | main-agent | 量化模型部 | 员工 |
| `strategy` | main-agent | 策略部 | 员工 |
| `factor` | main-agent | 因子挖掘部 | 员工 |
| `risk` | main-agent | 风控部 | 员工 |
| `trading-ops` | main-agent | 交易运营部 | 员工 |
| `engineering` | main-agent | 工程部 | 员工 |

- 员工 id 暂复用 `harness/src/departments.ts` 的 department id；显示名复用 department.name。
- **员工独立会话**：`sessions/employee-<id>`；主管群聊会话：`sessions/group-supervisor`。
- **subagent 会话**继续用 `task-*`，但任务记录/UI 必须明确 `owner_main_agent`，不能混入员工列表。

---

## 3. 数据模型

### 3.1 GroupMessage

```ts
interface GroupMessage {
  seq: number                  // 群内自增序号（持久化）
  id: string                   // group-<seq>
  at: string                   // ISO 时间
  turn: number                 // 用户消息触发的轮次
  sender: { kind: 'user'|'main-agent'; id: string; name: string }
  kind: 'user'|'agent'|'task'|'audit'|'system'|'final'
  text: string
  mentions: string[]           // 被 @ 的 member id
  reply_to?: string            // 回复的 group message id
  final?: boolean              // 主管最终汇报
  meta?: Record<string, unknown>
}
```

- 持久化：`data/harness/group/messages.jsonl`（append-only）。
- 员工私有会话另行持久化；群消息是**展示/审计事实**，不替代员工私有上下文。
- 用户消息 → 群消息；员工回复 → 群消息；主管最终汇报 → `kind=final` 群消息。
- 派活：`kind=task`, sender=supervisor, mentions=[employee]。
- 审计结论（合格/退回）可作为 `kind=audit` 系统卡；M1 先只记录轮次，M2 再可视化细节。

### 3.2 GroupState

```ts
interface GroupState {
  status: 'idle'|'running'
  turn: number
  active_member?: string       // supervisor / employee id
  members: GroupMember[]
  last_message_seq: number
}
```

---

## 4. 编排状态机（默认无 @）

```
IDLE
 └─ user message (no @employee)
     → append user group message
     → run supervisor main-agent (group tools)
        ├─ supervisor calls employee_task(employee, instruction, acceptance)
        │    → append task card (@employee)
        │    → run employee main-agent (independent session)
        │    → append employee group reply (@supervisor)
        │    → tool result returns to supervisor
        ├─ supervisor audits; if fail, calls employee_task again (<= MAX_ROUNDS)
        └─ supervisor produces final answer
     → append final group message (kind=final)
     → IDLE
```

- `MAX_EMPLOYEE_DISPATCH_PER_USER_TURN = 8`（防无限循环；模型审计不合格时可多轮）。
- `MAX_ROUNDS_PER_EMPLOYEE = 3`（同一员工同一用户轮次最多被退回 2 次）。
- 主管 system prompt 必须明确：只有审计通过才能给用户最终汇报；不合格要给出具体退回原因并再次派发。
- 员工 system prompt 必须明确：自己是独立员工 main-agent，只接收主管 @ 的任务；回复给主管/群里；不直接回复用户。
- 员工工具：M1 先使用只读公司工具，避免审批死锁；M2 接入写工具 + 群内审批卡（用户批准后继续）。

### 4.1 用户 @员工

```
IDLE
 └─ user message with mentions=[employee...]
     → append user group message
     → run each mentioned employee main-agent directly (no supervisor)
     → append employee replies
     → IDLE
```

- 员工回复中可 @主管；主管不自动再执行审计（用户直接点名场景）。
- 如 @ 多个员工，顺序执行；M2 支持并行。
- @ 未知成员 → 系统卡提示，不运行 agent。

---

## 5. 引擎实现

### 5.1 新模块 `harness/src/group.ts`

- `GroupStore`：消息加载/append/list；成员表。
- `EmployeeMainAgent`：封装独立 `SessionStore` + `AgentLoop`；capture assistant 输出；暴露 `run/instruction`、`interrupt`、`pendingApprovals`。
- `GroupOrchestrator`：
  - `submitUser(text, mentions)`；
  - `employeeTask(employeeId, instruction, acceptance)`（供主管内置工具调用）；
  - `interrupt()`；
  - `state()`；
  - 事件：`group_message` / `group_status` / `group_turn` / `group_error`（通过既有 `emit` 输出）。
- 群主管工具集：克隆现有工具，**移除 `task_*`**（主管不得把员工当 subagent），注册 `employee_task`。
- 员工工具集：M1 使用只读工具（company read-only + engineering read-only），独立 config/system prompt。

### 5.2 命令

| cmd | 参数 | 返回 |
|---|---|---|
| `group_state` | — | `GroupState` |
| `group_messages` | after/limit | `{items,next_after}` |
| `group_prompt` | text, mentions[] | `{accepted,request_id}` |
| `group_interrupt` | — | `{interrupted}` |

- 继续沿用 `/api/harness/stream` SSE；group 事件与旧事件同流，UI 按 `type` 分发。
- 旧单聊命令 `prompt`/`messages` 保留给 `?mode=dsh` 回退，不再作为公司默认对话。

### 5.3 会话/子代理边界

- 员工 main-agent 会话：`sessions/employee-<id>`（独立，长期记忆）。
- 主管群聊会话：`sessions/group-supervisor`。
- subagent：任务会话 `task-*`，由主 Agent 的 `task_dispatch`（M2 仅下发给员工自己的 main-agent）创建；群成员列表永远不包含 `task-*`。

---

## 6. 后端 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/harness/group` | 群状态 + 成员 |
| GET | `/api/harness/group/messages?after=&limit=` | 群消息分页 |
| POST | `/api/harness/group/messages` | body `{text, mentions[]}`，提交用户消息 |
| POST | `/api/harness/group/interrupt` | 中断当前 agent |
| GET | `/api/harness/stream` | 同现有 SSE，增加 group 事件 |

- Manager 方法：`group_state/group_messages/group_prompt/group_interrupt`。
- 安全：沿用通道头、loopback 校验；mentions 只允许成员 id；text 长度沿用 8000。

---

## 7. 前端群聊（`GroupChat.vue`）

- 成员条/侧栏：主管 + 8 员工，含运行状态；subagent 不出现。
- 消息时间线：
  - 用户：右侧蓝色/深色气泡；
  - 主管：左侧金色/品牌色，final 标记「最终汇报」；
  - 员工：左侧中性色 + 部门 badge，`@主管`；
  - task/audit/system：居中任务卡（可折叠）。
- Composer：
  - 默认发送给主管；
  - 输入 `@` 弹出员工选择（主管也可 @）；
  - 选中员工 → 该条 mentions 直接唤醒员工；可多选；
  - 运行中显示停止。
- 会话：群聊为单会话（不再是多会话下拉）；保留 `?mode=dsh` 旧版单聊。
- 视觉：沿用 DSH 深色 token、Markdown、代码高亮、消息动作。

---

## 8. 实施里程碑

- **M1（本轮目标）**：GroupStore + EmployeeMainAgent + GroupOrchestrator + 命令 + 后端 API + fake tests。
- **M2**：GroupChat UI + @ 成员 + 群消息流 + 审计轮次可视化；真机验收「默认主管 / @员工直答 / 派活→员工回复→审计→最终汇报」。
- **M3**：员工写工具 + 群内审批卡；员工自己的 subagent（owner 归属）；并发派活/取消。
- **M4**：群聊会话归档/导出；成员状态页；工具/成本统计按 member 拆分。

---

## 9. 验收标准（M2 完成时）

1. 默认用户消息不触发任何员工；只有主管接收。
2. 用户 `@数据部` 时，数据部独立会话运行并回复群聊，主管不重复编排。
3. 主管派活：群内出现 `@员工` 任务卡；员工以独立会话回复主管；主管输出 final 汇报。
4. 员工回复不合格时，主管能再次 @ 同员工（或换员工），轮次有上限且不会死循环。
5. 群成员列表只含 9 个 main-agent（含主管）+ 用户；`task-*` 子代理不出现。
6. 刷新页面群消息完整；员工刷新后仍记得自己的独立上下文（按会话持久化）。
7. 旧 `?mode=dsh` 单聊仍可回退（至少一个迭代周期）。

---

## 10. 已知风险 / 暂缓

| 风险 | 处理 |
|---|---|
| 主管模型不按 prompt 审计就输出 final | M1 用 prompt + 轮次/派发上限；M2 可加结构化审计工具/校验 |
| 员工写工具审批在群聊中如何交互 | M3 群内审批卡；M1 员工只读工具 |
| 多员工并发 | M2 先顺序；M3 并发 + 取消 |
| token 成本成倍增长 | 每员工独立会话；统计按 member 拆分（M4） |
| 现有 TaskRunner 语义混淆 | 明确 `task-*`=subagent；群成员只来自 departments main-agent；M2 增加 owner_main_agent 字段 |
| 旧单聊历史无人维护 | `?mode=dsh` 保留回退，后续归档 |

---

## 11. 实施记录（2026-11-07）

### 已落地文件

| 层 | 文件 |
|---|---|
| 引擎群聊 | `harness/src/group.ts`：GroupStore + GroupOrchestrator + EmployeeMainAgent runtime |
| 引擎入口 | `harness/src/main.ts`：GroupStore/Orchestrator 初始化，`group_*` 命令 |
| 协议 | `harness/src/protocol.ts`：group 命令/mentions |
| 后端 | `backend/native_harness/manager.py`：group_state/messages/prompt/interrupt |
| API | `backend/api/blueprints/harness.py`：GET `/group`、GET/POST `/group/messages`、POST `/group/interrupt` |
| 测试 | `backend/api/tests/test_harness_api.py`：group 端点 + FakeManager |
| 前端 API | `web/src/api/harness.ts`：Group 类型/函数/事件 |
| 前端 UI | `web/src/views/GroupChat.vue`：成员栏、群消息、任务卡、@员工、审批卡、停止 |
| 集成 | `web/src/views/Company.vue`：默认群聊；`?mode=dsh` 回退单聊 |

### 真机验收（2026-11-07）

1. 默认消息（无 @）：群消息 `老板 user` → `公司主管 final`；主管未唤醒员工。
2. `@数据部`：`老板 user mentions=[data]` → `数据部 agent @主管`；主管未重复编排。
3. 主管派活：「让数据部检查数据质量」→ 群任务卡（主管 mentions=[data]）→ 数据部独立回复 → 主管 `final`「审计合格」。
4. 独立会话落盘：`sessions/employee-data.events.jsonl`、`sessions/group-supervisor.events.jsonl` 均存在；`group/messages.jsonl` 8 条。
5. `backend.api.tests` 30 tests 全绿；前端 build 通过。

### 2026-11-07 追加：流式 + 写工具/审批

- **群消息流式化**：引擎在主管/员工 `assistant_delta` 时发 `group_delta`，完成时发 `group_message` + `group_stream_end`；
  UI 显示“输入中…”草稿气泡，收到完整消息后替换；真机验证主管 3 段 delta、数据部 7 段 delta。
- **员工写工具**：员工工具集从只读集改为 `departmentTools`（写工具仍走审批）；
- **群内审批路由**：`GroupOrchestrator.resolveApproval` 遍历主管与所有员工 Agent，`main.ts` 审批命令优先路由群聊 agent；
  GroupChat 已有审批卡，批准后继续执行。
- 待补：员工写工具的审批全链路真机用例（避免改动真实账本）。

### 2026-11-07 追加 2：subagent 归属 / 结构化审计 / 并发

- **subagent 归属**：
  - `TaskRecord.owner_main_agent` 记录 owner；`TaskRunner.dispatch(..., owner)`；
  - 员工工具新增 `subagent_dispatch/subagent_list/subagent_status/subagent_cancel`，自动固定 owner=该员工；
  - subagent 会话 `task-*` 不进群成员、不产生群消息；真机验证数据部派生 `task-mw5czww9-xnhj`，`owner_main_agent=data`。
- **结构化审计门禁**：
  - 新工具 `audit_employee`（pass/fail + reason）→ 群内 audit 卡；
  - 新工具 `final_answer`：所有已派发员工必须 audit pass，否则工具报错拒绝提交；
  - 主管普通文本不再自动视为 final；有派发但未 final_answer 时只写系统卡“未提交最终汇报”；
  - 重新 `employee_task` 同一员工会清空旧审计，必须重新审计；
  - 真机：数据部任务 → audit pass → final 的 `meta.audited=['data']`。
- **并发派发**：
  - 新工具 `employee_task_many`（2–4 个互不依赖员工并行；禁止重复员工）；
  - `GroupOrchestrator.activeAgents` 跟踪所有运行中 main-agent；`group_interrupt` 中断全部；
  - 真机：数据部+研究部并行，8 秒内完成两任务、两次 audit pass、final。
- **Super-agent 对照**（`D:\小光工作区\github-projects\dsh\super-agent-project`）：
  - main Session 只路由/审计 ↔ 公司主管；
  - Executor Session = 独立员工 main-agent（各自会话）；
  - 每个 Ticket/Report 的 ready 门禁 ↔ audit_employee(pass) + final_answer；
  - worker subagents 归属 Executor ↔ 员工自己的 `subagent_*`；
  - 并发 slot/额外人员通道 ↔ `employee_task_many` + activeAgents。

### 2026-11-07 追加 3：审批全链路 / 取消超时 / 子代理卡 / 按 agent 统计

- **群审批全链路**：`/api/harness/approvals` 现在包含 `group.pendingApprovals()`（此前只聚合 legacy supervisor + taskRunner）；
  批准事件通过 `main.ts` → `group.resolveApproval` 路由到对应主管/员工 Agent；
  真机：数据部调用 `approval_probe`（`HARNESS_ENABLE_PROBE=1` 测试环境）→ 群内产生审批（member_id=data）→ 批准 → 员工完成并回复；
- **取消一致性**：`cancelRequested` 标记 + 全量 `activeAgents.interrupt()`；员工/主管中断后不再追加回复；
  用户停止后写群系统卡「本轮已由老板停止；未完成的员工任务已中断」；真机验证 idle + 系统卡；
- **超时**：员工 5 分钟、主管 10 分钟；超时 abort 对应 agent 并按错误/系统消息收尾；
- **子代理任务卡**：员工 `subagent_dispatch` 完成后写 `kind=subagent` 群消息（员工名下，meta.task_id/status/owner，不新增群成员）；
  真机：数据部子代理卡 `只回复 OK（完成）` + owner=data；
- **按 main-agent 统计**：`GroupState.member_stats` 输出每位 main-agent 的消息数/工具调用/失败/token；
  GroupChat 成员栏显示 `tok`；真机：supervisor 0、data 12299 tokens（直接 @员工场景）。

### 2026-11-07 追加 4：群聊归档导出

- 新增 `GET /api/harness/group/export`：返回 `format=stock-classroom-group-chat/v1` + state + 最多 500 条群消息；
- GroupChat 顶栏「导出」下载 `company-group-chat-<date>.json`；
- 流式恢复：SSE 断线提示 + 6s 轮询补偿 + 重载历史（已有）；
- 真机/API 测试覆盖导出格式、state、messages 数量。

### 2026-11-07 追加 5：审批拒绝 / 并发中断 / 卡片细节

- 审批拒绝路径真机通过：数据部 `approval_probe` → 拒绝（`approved:false,resolved:true`）→ 员工收到拒绝原因并回复「未实际执行」；
- `group.pendingApprovals` 补齐 `employee_id`，审批卡显示归属员工；
- 并发中断真机通过：主管并行任务运行中 `group_interrupt` → `interrupted:true` → `idle` + 系统卡「本轮已由老板停止…」；
- 员工异常 append 后补 `emitGroupMessage`（此前失败系统消息可能不实时显示）；
- 群聊卡片细化：audit 独立审计卡（通过/退回 + 绿色/红色边框）、subagent 卡、task 卡；
- 成员栏 hover 显示消息/工具/token 明细，行内显示累计 tok。

### 2026-11-07 追加 6：真实写账本审批（隔离库）+ 审计轮次/成本面板

- **真实写工具审批已在隔离环境验证**（生产 `company.db` 未动）：
  - 测试 Flask :5001 + `SC_COMPANY_DB=%TEMP%/group-write-test/company-test.db` + 独立 harness home；
  - 数据部调用 `sc_evidence_record`（hypothesis/run_id/manifest_hash/protocol_version/state=pending）→ 审批 → 写入成功；
  - 再调用 `sc_evidence_retract` → 审批 → 撤回成功；
  - 测试库最终：`state=retracted, version=1`；两次审批均 `resolved=true`，员工收到工具结果；
- 生产库真实写账本仍**待用户授权后**再执行（当前流程已验证，数据隔离）；
- 审计轮次可视化：task/audit 群消息 `meta.round`，UI 显示「第 N 轮」；审计卡通过/退回配色；
- 成本面板：顶栏「统计」打开按 main-agent 表格（消息/工具/失败/输入/输出/总 token + 合计）；
- 子代理费用归入 owner；subagent 不单独作为成员。

### 2026-11-07 追加 7：审批超时可配置 + 群聊回放页

- **审批超时可配置**：`HARNESS_APPROVAL_TIMEOUT_MS`（默认 600000 = 10 分钟，最小 1000）；
  超时按拒绝处理，但拒绝原因与「人审拒绝」区分：
  - 事件 `approval_resolved.approval_reason = timeout | denied | aborted | approved`；
  - 工具返回 `{"error":"审批超时，工具未执行"}`（人审拒绝仍是「用户拒绝执行该工具」）；
  - 隔离环境 3 秒超时真机验证：员工收到「审批超时」，群回到 idle；
- **群聊回放页**：GroupChat 顶栏「回放」选择导出的 `company-group-chat-*.json`，
  只读回放群消息（成员/kind/时间/final 标记），不写库、不改当前群；
  - 校验 `format=stock-classroom-group-chat/v1` 与 `messages` 数组；
  - 与导出形成完整归档闭环。

### 2026-11-07 追加 8：审计失败闭环 / 成员审计状态 / 回放筛选

- **审计失败→退回→重做→通过** 真机验证（隔离环境）：
  - 第 1 轮 task round=1 → 数据部「错误答案」→ audit verdict=fail round=1；
  - 第 2 轮 task round=2 → 数据部「正确答案」→ audit verdict=pass round=2；
  - 主管 final；task/audit 的 `meta.round` 与 verdict 完整落群消息；
- 成员栏新增**审计状态**：待审计 / 审计通过 / 退回 · 第 N 轮（由群消息推导，刷新仍可恢复）；
- 顶栏审批等待态：有 pending approval 时显示「等待老板审批 N」；
- 回放页支持**搜索消息/成员 + 成员过滤 + 结果计数**；新归档自动清空筛选；
- 文档记录审计失败闭环与 UI 细节。

### 2026-11-07 追加 9：群聊归档 Retention / 手动清理

- `GroupStore.prune(beforeIso, keepLast)`：
  - 只删除 before 之前、且不在最近 keepLast 条内的消息；
  - 先写 `messages.backup-<ts>.jsonl`，再用 `.tmp + rename` 原子替换主文件；
  - `seq.txt` 持久化序列号，清理后 seq 不回退（避免重启后 seq 冲突）；
- 引擎命令 `group_prune`，API `POST /api/harness/group/prune`；
- 统计面板新增“归档清理”：天 + 保留条数 + 二次确认，返回 removed/remaining/backup；
- 单测/脚本验证：5 条旧消息 + 1 条新消息 → 保留最近 1 + 新消息，删除 5，备份生成，清理后新消息 seq=7 继续递增；
- 不做自动定时清理，避免误删；仅手动操作 + 备份。

### 2026-11-07 追加 10：审计历史面板 + 回放按回合定位

- 顶栏「审计」打开审计历史面板：
  - 按时间倒序列出每条 audit：员工、第 N 轮、通过/退回、理由、时间；
  - 点击一条审计记录会关闭面板并滚动定位到群内对应审计卡；
- 回放页新增「全部回合 / 第 N 回合」筛选；载入新归档自动清空；
- 与成员栏审计状态、群内 audit 卡形成三处一致视图（当前状态 / 历史 / 定位）；
- 前端 build 通过；30 tests 保持全绿。

### 2026-11-07 追加 11：群 agent 超时可配置 + 审计历史筛选

- **main-agent 超时可配置**：
  - `HARNESS_GROUP_EMPLOYEE_TIMEOUT_MS`（默认 300000）员工单任务；
  - `HARNESS_GROUP_SUPERVISOR_TIMEOUT_MS`（默认 600000）主管单轮；
  - 超时 abort 对应 agent，runEmployee 记录「员工执行失败：agent_timeout」；
  - 隔离环境 3 秒员工超时真机验证：审批等待中的员工被 abort → 群 idle、无残留审批；
- **审计历史筛选**：员工 / 通过退回 / 关键词搜索 + 结果计数；
- 超时与审批超时使用不同配置（`approvalTimeoutMs` vs `group*TimeoutMs`），互不覆盖。

### 2026-11-07 追加 12：生产库真实写审批（用户已授权）

- **授权**：用户明确「授权，请继续推进项目」后执行；
- **备份**：`data/backups/company-before-group-write-20261107-041347.db`
  （SQLite backup API，`PRAGMA integrity_check=ok`）；
- **测试标识**：`hypothesis=TEST::prod-group-write-1793996036`
  （evidence_id=`ev-a6848ff58f8d46fe`）；
- **写链路**：
  1. 数据部调用 `sc_evidence_record`（manifest_hash 64 hex / protocol_version / state=pending）；
  2. 群内审批 → 用户批准（`resolved=true`）→ 生产 `company.db` 写入，DB `state=pending`；
  3. 数据部调用 `sc_evidence_retract`（reason=test cleanup）；
  4. 审批 → 批准 → DB `state=retracted`；
- **结果**：`evidence` 表保留一条 `TEST::` 开头的 retracted 记录作为审计轨迹；无其他生产写入；
- **群消息清理**：导出后用 `group/prune` 清理测试群消息（备份
  `data/harness/group/messages.backup-2026-11-06T20-14-41-261Z.jsonl`，26 条），
  当前群 `idle`、0 条消息、10 位成员；
- 未做真实交易/下单/行情库写入；仅 evidence 测试写入+撤回。

### 2026-11-07 追加 13：归档备份浏览 / 恢复

- `GroupStore.listBackups()`：扫描 `messages.backup-*` / `messages.before-restore-*`，
  返回 name/bytes/modified_at/message_count/first_at/last_at；
- `GroupStore.restoreBackup(name)`：
  - 只允许安全文件名；
  - **先写当前消息到 `messages.before-restore-<ts>.jsonl`**；
  - `.tmp + rename` 原子恢复；
  - seq 取当前与恢复消息的最大值，不回退；
- 命令 `group_backups` / `group_restore`；API
  `GET /api/harness/group/backups`、`POST /api/harness/group/restore`；
- 统计面板新增「归档备份」列表 + 恢复按钮（二次确认；运行中禁止恢复）；
- 脚本验证：3 条旧消息 prune 生成备份 → 写入 current → 恢复备份：
  restored=3、safety_backup 生成、last_seq=4、消息回到 old-0/1/2；
- 生产群当前消息为空，备份列表可能包含此前测试归档；恢复前页面会二次确认并自动备份当前消息。

### 2026-11-07 追加 14：Retention 定时 / 备份来源与删除 / 断线恢复 / 审计分页

- **Retention 定时任务（默认关闭）**：
  - `HARNESS_GROUP_RETENTION_DAYS`（默认 0 关闭；>0 开启）；
  - `HARNESS_GROUP_RETENTION_KEEP_LAST`（默认 200）；
  - `HARNESS_GROUP_RETENTION_INTERVAL_MS`（默认 6 小时，最小 1 秒，便于测试）；
  - 只在群 `idle` 时运行；自动 prune 会先写备份；事件 `group_retention`；
  - GroupState 暴露 `retention` 配置，UI 后续可显示。
- **备份来源标记/清理**：
  - prune 备份 sidecar `source=manual-prune`；restore 安全备份 `source=before-restore`；
  - 备份列表展示 source；旧备份无 sidecar 显示 unknown；
  - `DELETE /api/harness/group/backups/<name>` + UI「删除」，删除备份及 sidecar；
  - 脚本验证：source=manual-prune、删除后剩余 0。
- **断线恢复**：
  - SSE 断线后按 2s→4s→…→30s 指数退避自动重连；
  - 重连成功后重新 poll；另有 6s 轮询兜底；
  - 顶栏显示「连接中断，自动重连…」；卸载时清理重连 timer。
- **审计历史分页/回合**：
  - 每页 20 条，上一页/下一页；
  - 新增「全部回合 / 第 N 回合」筛选；筛选变化自动回第 1 页；
  - 与员工/通过退回/关键词筛选组合。
- 30 tests 全绿；前端 build 通过；文档记录。

### 2026-11-07 追加 15：Retention 首跑 / 备份生命周期 / 断线演练

- **Retention 首次运行**：启动后 `HARNESS_GROUP_RETENTION_FIRST_RUN_MS`（默认 30s）主动检查一次；
  之后按 `INTERVAL_MS`；仅在 idle 执行；移除消息时发 `group_retention`，UI 显示顶部通知并刷新；
- **备份生命周期**：`HARNESS_GROUP_BACKUP_KEEP`（默认 20，0=不限）；
  每次 prune/restore 生成备份后自动删除最旧超出数量的备份及 sidecar；
  脚本验证：backupKeep=2 → 4 次 prune 后只剩 2 个；
- **断线恢复真实演练**：停掉 Flask 5–8 秒：
  - UI 出现「连接中断，自动重连…」/「群聊连接异常…」；
  - 重启 Flask 后 10 秒内恢复、提示消失；
  - 轮询兼做断线探测（SSE 未及时关闭时也能发现）；
- **5 分钟员工超时验证**：后台测试因共享 3082 端口实际命中生产引擎；结果已补记到本文档追加 17，测试消息已清理。

### 2026-11-07 追加 16：生产写审批业务场景清单（逐项授权）

所有写工具保持“每次调用一次审批”，任何 Agent 都不能自动批准；用户拒绝/超时/中断均不产生写副作用。

| 业务场景 | 工具 | 当前策略 |
|---|---|---|
| 证据登记 | `sc_evidence_record` | 每次审批；已完成生产测试（retracted） |
| 证据撤回 | `sc_evidence_retract` | 每次审批；已完成生产测试 |
| live 意向提交 | `sc_live_order_intent_submit` | 每次审批；只创建 pending，不真实下单 |
| 投委会开立/投票/定稿 | `sc_committee_decision_open/vote/finalize` | 每次审批；定稿仍需人类签署，不由 Agent 代签 |
| 任意带副作用的 MCP 工具 | `requiresApproval=true` | 每次审批，拒绝/超时均不执行 |
| 工程变更应用 | `change_apply`（宿主审批） | 仍走宿主审批，不在群内自动应用 |

- 生产环境已授权验证的仅 evidence 测试记录（已 retracted）；
- 其它业务写场景未在本次授权范围内，需逐项发起并在群内点批准；
- 群内审批卡展示工具名/参数/理由，审批记录可由 `/api/harness/approvals` 与群消息审计回溯。

### 2026-11-07 追加 17：5/10 分钟超时压力验证

- **员工 5 分钟实际验证（本次误用生产引擎，已清理）**：
  - 测试 Flask :5001 与生产共用 `SC_AGENT_RUNTIME_PORT=3082`，实际写入了生产群 4 条测试消息；
  - 数据部调用 `approval_probe`，审批故意不处理；`HARNESS_GROUP_EMPLOYEE_TIMEOUT_MS=300000`；
  - 结果：`t+300.8s` 群状态 `idle`，系统消息「员工执行失败：agent_timeout」；无审批残留、无业务写入；
  - 测试后已 `group/prune` 清理 4 条并关闭 Retention；生产群恢复 idle/0 消息；
- **主管超时路径快速缩放验证**（同样在生产引擎，已清理）：
  - `HARNESS_GROUP_SUPERVISOR_TIMEOUT_MS=3000`，主管直接调用写工具并等待审批；
  - 3 秒后主管 abort，群系统消息「群聊执行失败：agent_timeout」，审批清空；
  - 与 10 分钟配置使用同一 `runAgentWithTimeout` 代码路径；
- **测试隔离缺陷（重要）**：隔离测试必须使用独立 `SC_AGENT_RUNTIME_PORT`（非 3082），
  否则 Flask :5001 会连到生产引擎；后续测试按此修正；
- 默认值：员工 5 分钟、主管 10 分钟；未额外等待 10 分钟墙钟，但路径已缩放验证。

### 2026-11-07 追加 18：群操作审计 / 归档导入 / Retention 面板 / 多标签演练

- **群操作审计**：`group/audit.jsonl` 记录 prune / restore / backup_delete /
  backup_retention / import；API `GET /api/harness/group/audit`；统计面板显示近期 50 条；
- **归档导入**：`POST /api/harness/group/import`（1..500 条，校验 sender/kind/text/mentions），
  追加导入不覆盖；UI「导入」+ 二次确认 + 导入结果；导入写审计；
- **Retention 设置面板**：统计面板显示当前 days/keep_last/interval；
  未开启时提示环境变量；通知历史由操作审计（scheduled-retention prune）承载；
- **备份生命周期**：`HARNESS_GROUP_BACKUP_KEEP` 默认 20；backup_retention 审计；
- **多标签 + 长断网演练**：
  - 双 Chrome 标签同时打开群聊；
  - 停 Flask 15s：两个标签都显示自动重连；
  - 重启 Flask 12s 内：两个标签都恢复、连接提示消失；
- 30 tests 全绿；前端 build 通过。

### 2026-11-07 追加 19：备份保留数量 UI 可配置 + 持久化

- `GroupStore.setBackupKeep()`：写 `group/settings.json`，立即轮转并写 `settings` 审计；
- 启动时从 `settings.json` 读取 backup_keep 覆盖环境默认值；
- API `POST /api/harness/group/backup-keep`（0..500）；
- GroupState 增加 `backup_keep`；统计面板「归档备份」可编辑并保存；
- 脚本验证：设为 3 → 新实例重载仍为 3；审计记录 `action=settings`；
- 0 表示不限制，500 为 UI 上限。

### 2026-11-07 追加 20：Retention 运行时编辑 / 导入去重 / busy 语义

- **Retention 运行时编辑**：统计面板直接改 days / keep_last / interval 分钟；
  - `configure_retention` → 持久化 `group/settings.json` → 重排首次/周期定时器；
  - 重启后从 settings.json 恢复；隔离环境验证：设 30 天/100 条/60 分钟 → 重启仍生效；
  - 写 `settings` 审计；
- **归档导入去重**：
  - 默认按 `(sender.id, kind, text.trim())` 去重；
  - 返回 `{imported, skipped, duplicates}`；UI 显示去重数；
  - 显式 `dedupe=false` 可关闭（当前 API 默认 true）；
- **多标签并发 busy**：
  - 群 busy 返回 HTTP 409 + `error.code=group_busy` + `retriable=true`；
  - UI 对 busy 提示「另一个标签页/窗口正在处理上一条消息，请稍后再发送」；
  - 31 tests 覆盖 group_busy 409。

### 2026-11-07 追加 21：看板实测「因子挖掘部」任务

- 用户通过看板 UI 直接 @因子挖掘部，要求继续推进 Alpha 因子挖掘模型；
- 首轮只回了开场白：员工 main-agent `maxSteps=10` 在工具盘点后耗尽，未产出最终汇报；
  - 修复：员工 maxSteps 10 → 24，并在 employee prompt 增加
    “必须持续推进到可交付结论，不要只回复计划/开场白”；
- 第二轮实际执行 **163.7s**：
  - 子代理核验 `kline_daily` 为年度分片 UNION ALL 视图；
  - 主员工完成 4 项只读检查并产出报告：数据污染代码（000001/000016/000688）、
    alpha 引擎成本口径与冻结协议差异（10bp vs 35.2bp）、workbench 0 run、证据 2 条均 retracted；
  - 提出 E1 数据卫生 A/B 预注册草案，明确不碰 reserved holdout；
  - 停止在审批门前：修改 `audit.py`/`panel.py`、注册 alpha_lab 课题、跑 E1、修 repo_search
    均需逐项审批，未执行；
- 看板截图：`%TEMP%\dsh-factor-task-result.png`（本地验证用，不入库）；
- 生产群自此保留本次真实任务对话；无写库/改代码。

### 2026-11-07 追加 22：员工独立 main-agent 会话工作台

**确认：后端已有独立主 agent 内核**

- 每个员工 = 独立 `AgentLoop` + 独立 `SessionStore`（`employee-<id>`），不是主管的 subagent；
- 员工有自己的工具集（部门工具 + 只属于它自己的 subagent_dispatch/list/status/cancel）；
- 子 agent 任务由 `TaskStore.owner_main_agent` 归属，任务 worker 会话为 `task-*`，
  不进入群成员、不进入员工主会话；
- 实测文件：
  - `data/harness/sessions/employee-factor.events.jsonl`
  - `data/harness/sessions/employee-data.events.jsonl`
  - `data/harness/tasks.json` 中 `owner_main_agent=factor` 的子任务；
- 该实现是 P16 原生 harness（stock-classroom 内置内核），不是外部 DSH 运行时；
  主 agent/会话/子 agent 边界与 DSH 模式对齐。

**本次补齐：前端独立会话界面**

- 新增路由 `/employee/:id` → `EmployeeWorkbench.vue`；
- 群成员列表 employee 行 hover 出现 `↗`，点开员工独立工作台；
- 工作台包含：
  - 员工独立主会话时间线（user/message、assistant/message、tool call/result）；
  - 会话 id、token/tool 统计、工作中/idle 状态；
  - 右侧子 agent 任务列表（归属该员工）；点击任务打开子 agent 工作轨迹面板；
- 实测 `/employee/factor`：主会话 + 1 个 `owner_main_agent=factor` 子任务均可打开；
- 追加 23 已接入**交互式独立会话**（输入、独立运行、审批卡、轮询刷新）；群内 @ 仍是主管派活的入口。

### 2026-11-07 追加 23：员工独立会话可交互（直连 main-agent）

- 引擎命令 `employee_prompt`：老板从工作台直接给员工 main-agent 发消息；
  - 独立运行 `employee-<id>` 会话，不进入群聊、不触发主管；
  - 与群聊 busy 分离：`GroupState.direct_busy` 标识当前直连员工；
  - 群聊运行中、或已有直连会话时返回 busy；
  - 复用员工自己的 AgentLoop/工具/会话，写操作仍走审批；
- API `POST /api/harness/employees/<id>/prompt`（未知员工 404、text 1..8000）；
- 工作台 UI：
  - 底部输入框直接对话（Enter 发送，Shift+Enter 换行）；
  - 工作时显示「工作中…」，每 1.5s 刷新独立会话与审批；
  - 员工直连写工具的审批卡嵌入工作台，可批准/拒绝；
  - 子 agent 任务面板仍按 owner 展示；
- 实测：
  - 直接问「你现在能直接收到老板独立会话的消息吗」→
    员工回复「能——你这条消息是直接开在我的独立会话里……群聊那边我这次不发言」；
  - 工作台发送「确认：工作台直连员工独立会话已打通」→ 员工独立会话返回，群聊无新增消息；
- 当前刷新为 1.5s 轮询（不是 token 级流式）。

### 2026-11-07 追加 24：独立会话 SSE / 审批卡真实写 / 子 agent 实时轨迹

- **独立会话 SSE token 流**：
  - 员工直连时 emit `employee_delta`（与群聊 `group_delta` 分离）；
  - 工作台订阅 SSE，实时显示「正在输入…」草稿并自动滚动；
  - 实测约 0.5s 出现流式草稿，完成后落盘为 assistant/message；
- **工作台审批卡真实写场景**：
  - 因子挖掘部拒绝占位式 `sc_evidence_record`（理由：run_id/manifest_hash 构造、不应污染 append-only 账本）：
    这是正确的治理行为，不是故障；
  - 改测数据部对已撤回测试证据做幂等 `sc_evidence_retract`：
    工作台审批卡出现 → 点「批准」→ 工具返回 `already_retracted=true, idempotent=true`；
    生产 evidence 仍为 `retracted`，未新增写入；
- **子 agent 实时轨迹**：
  - TaskRunner 发送 `subagent_event`（assistant_delta/tool_call/tool_result/message），
    owner 信息随事件带上，不进入群聊；
  - 工作台任务列表在直连执行期间每 1.5s 刷新；子任务详情 1.5s 轮询；
  - 实测直连派发只读子任务后 1s 可见 running 任务，任务详情轨迹可打开；
- 全量前端 build 仍被不相关 `EtfFlowBoard.broad_amount` 阻断；Vite 实测正常。

### 2026-11-07 追加 25：微信式三栏（群聊 + 员工私聊）

- 新增 `CompanyMessenger.vue`，替换 Company 对话 tab 的单一 GroupChat：
  - 左侧会话列表：群聊「公司群聊」+ 每名员工「私聊 · 员工进度」；
  - 私聊项显示员工岗位、token、运行中子 agent 数、在线状态；
  - 右侧主区：
    - 群聊：GroupChat（隐藏内嵌成员栏，只保留主管派活/审计/汇总）；
    - 私聊：EmployeeWorkbench（员工独立会话 + 子 agent 面板 + 直接输入/审批）；
  - URL 同步：`/company?chat=factor`，群聊无 chat 参数；
  - 群聊成员行 `↗` 现在直接切到左侧私聊，而不是跳独立页；
- `/employee/:id` 独立页继续保留（可深链）；
- 实测截图确认：
  - 左侧 1 个群聊 + 8 个员工私聊；
  - 群聊主区只显示群消息；
  - 因子挖掘部私聊主区显示独立会话、composer、右侧 3 个子 agent 任务；
- 无后端改动；32 tests 保持。

### 2026-11-07 追加 26：按 DSH Agent Teams 做的子智能体团队视图

参考 DSH 实验包 `@deepseek-ai/dsh-experimental-agent-team` / `dsh-experimental-client-ui-agent-team`：
Lead 的 roster + 共享任务板 + 子会话导航；我们的实现是**任务型子 agent 的只读投影**。

- 后端 `GET /api/harness/employees/<id>/team`：
  - `lead`：员工 main-agent（当前会话）；
  - `roster`：lead + 每个 owner=该员工的任务（teammate），状态映射
    running / provisioning / inactive / failed；
  - `tasks`：共享任务板，含 owner、ready、dependencies、write_scopes、description；
  - 当前任务无依赖/写入范围，字段返回空数组，不伪造；
- 前端员工私聊右侧改为「智能体团队」：
  - **成员**：lead 标记「当前会话」；teammate 显示模型/task_id/状态，点击打开 child 任务会话；
  - **任务板**：完成/进行中/就绪状态、owner、描述、依赖与写入范围；
  - 成员与任务板均只读（与 DSH 面板一致：Team agent 通过工具改任务）；
- 与 DSH 的边界（如实）：
  - 已有独立 child 会话 + owner 归属 + 持久任务记录；
  - **没有** DSH 的持久具名 teammate / inbox peer 消息 / CAS 任务修改 / spawn-interrupt-reassign 工具；
  - 当前 teammate 身份来自 TaskRunner 任务，不是可复用成员名；
- 实测因子挖掘部：3 个 teammate、3 个 done 任务，成员/任务板均可打开 child 轨迹；
- 33 tests 全绿；Vite 实测；全量 build 仍被无关 EtfFlowBoard 类型错误阻断。

### 2026-11-07 追加 27：持久具名 teammate（DSH Team 语义）

- 新增 `harness/src/team.ts`：每员工一份 `data/harness/teams/<employee>.json`
  - roster：唯一小写名字、角色、状态、持久 `session_id`（`team-<employee>-<name>`）；
  - inbox：lead→teammate 消息持久化；
  - 任务板：create/update CAS revision、依赖、写入范围；
- 员工 main-agent 新增工具：
  - `team_spawn` / `team_list` / `team_message`
  - `team_task_create` / `team_task_update`（CAS）
- `team_message` 复用 teammate 持久会话：通过 TaskRunner 以同一 session 执行，
  回复返回 lead；消息标记 delivered；teammate 状态 running/inactive/failed；
- `GET /api/harness/employees/<id>/team` 合并持久 roster + task 投影；
  具名 teammate 显示在「成员」，点击打开其 `team-...` 会话；
- 实测：
  - 因子挖掘部直接调用 `team_spawn(name=reviewer)` + `team_message`；
  - reviewer 持久 session `team-factor-reviewer`，任务 done，回复已返回；
  - 工作台成员显示「只读审查因子文档」，点击可打开 teammate 完整会话；
- 与 DSH 仍差：只有 lead 能发消息（无 sibling inbox）、无 interrupt/reassign UI、
  teammate 每次消息仍生成一条 TaskRunner 任务、任务板操作只有模型工具无面板控件。

### 2026-11-07 追加 28：teammate 控制 / 异步任务

- `team_message` 新增 `wait`：
  - `true` 等回复（默认）；`false` 立即返回 task_id，teammate 保持 running；
- 新增 lead 工具：
  - `team_check(name)`：查询 teammate 最近 task 并刷新状态；
  - `team_interrupt(name)`：取消最近任务，保留 teammate 与 inbox；
  - `team_remove(name)`：移除空闲 teammate；名字进入 retired，永不复用；
- 实测 factor：
  - `team_spawn(controlprobe)` → `team_remove(controlprobe)` 成功；
  - controlprobe 被永久占用，reviewer 保留；
- 仍未实现：teammate 间 sibling inbox、面板控件、独立持久 run；
- 33 tests 全绿；前端 build 被无关 ETF 类型错误阻断。

### 2026-11-07 追加 29：团队操作 API + 面板控件

- 后端 `POST /api/harness/employees/<id>/team/op`：
  - `spawn`：name + title；
  - `remove`：空闲 teammate；名字永久 retired；
  - `interrupt`：取消最近任务；
  - `task_update`：CAS revision + status/owner；
- 引擎 `team_op` 命令，复用 TeamStore / TaskRunner；
- 员工私聊团队面板新增：
  - `＋` 展开新建 teammate 表单（名字/职责）；
  - 成员行「中断 / 移除」；
  - 任务板「完成 / 重开」（CAS revision）；
  - 操作结果提示；
- 实测：
  - UI 新建 `uiprobe` 成功显示在 roster；
  - API remove 后恢复为 lead + reviewer；
  - 34 tests 全绿，其中新增 team_op 测试；
- 仍未做：sibling inbox、独立持久 run、任务依赖执行约束。

### 2026-11-07 追加 30：teammate sibling inbox

- TaskRunner 支持 `extraTools`，teammate 执行时附加：
  - `team_send(to,text)`：给同 team 另一个 teammate 投递 inbox 消息；
  - `team_inbox`：读取发给自己的团队消息；
- TeamStore inbox 支持 `from` 任意成员，`takeInbox()` 标记 delivered；
- lead 发给 teammate 时把未读 sibling 消息拼入 prompt，标记已投递；
- 实测 factor team：
  - reviewer 调用 `team_send` → checker 收到 `[reviewer] sibling-inbox-ok`；
  - lead 唤醒 checker → `team_inbox` 读到 2 条（lead + reviewer），无未读遗留；
  - 全程只读，未写文件/库；
- 34 tests 全绿；前端 build 仍被无关 ETF 类型错误阻断。

### 2026-11-07 追加 31：直接 @ 员工后的主管审计闭环

**问题**：老板直接 @ 员工时，员工在群里汇报完成，但主管不审计/不回复。

**根因**：
- `submitUser()` 的 `employeeMentions` 分支只执行员工并落员工回复；
- 员工回复后没有调用 `runSupervisor()`；
- 即使调用，`audit_employee` 要求员工在本轮 `dispatchedEmployees` 中，
  直接 @ 路径没有登记，主管也无法审计。

**修复**：
- 直接 @ 员工回复后：
  - 将员工登记为本轮已派发（round=1）；
  - 追加调用 `runSupervisor()`，只带最近 3 条群上下文；
  - 明确要求：忽略历史中未完成的旧指令/旧工具调用，只执行
    `audit_employee` → `final_answer`，不调用写工具、不派新员工；
- 若主管未审计通过，仍保留“未完成审计”提示，不伪造 final。

**Supervisor 会话陈旧问题**：
- 之前长时间测试在 supervisor 会话留下未完成写工具指令，导致主管被带偏、卡在旧审批；
- 已把 `group-supervisor.events.jsonl` 备份到 `data/harness/sessions/backups/`，
  启动新的主管会话；群消息历史不受影响。

**实测**：
- 老板 `@数据部 请只回复：数据体检完成。`；
- 数据部回复完成并附工具依据；
- 主管生成 `audit` 消息：`verdict=pass`，round=1，理由完整；
- 主管生成 `final`：审计通过、未派新员工、未写库；群回到 idle。

### 2026-11-07 追加 32：前端“连不上后端”与错误残留修复

**现象**：页面停在旧状态，偶发 `Unexpected end of JSON input` / “无法连接后端服务”。

**根因**：
- 前端在 dev 下走相对 `/api` + Vite 代理；`localhost:5173` 到 Vite 的 IPv6→IPv4
  回退导致每个 API 约 2s，且 Hash 路由切换不重新加载模块，旧 bundle/旧错误一直保留；
- `CompanyMessenger` / GroupChat 的 error 只在失败时赋值，后续轮询成功不清除；
- harness `readJson` 直接 `response.json()`，拿到空响应时把浏览器原生
  “Unexpected end of JSON input” 原样显示。

**修复**：
- `client.ts` 的 `API_BASE` 在 dev/prod 都默认 `http://127.0.0.1:5000`
  （仍可用 `VITE_API_BASE` 覆盖），不再依赖 Vite 代理；
- harness `readJson` 对 JSON 解析失败给出“内置 Harness 返回异常”；
- CompanyMessenger / GroupChat / EmployeeWorkbench 在后续轮询成功后
  自动清空网络/解析类错误；
- **Hash 路由不会自动重载模块**：改完 API base 后用户需 `Ctrl+F5` 硬刷新一次。

**验证**：
- 用户 Edge `http://localhost:5173/#/company` 硬刷新后 API 全部直连 127.0.0.1:5000；
- `cm-error` 为空，群聊加载正常；
- `npm run build` 895 modules 通过。

### 2026-11-08 追加 33：公司自主运行

- 新增 `backend/native_harness/autonomy.py`：
  - 后台线程只在群 `idle` 时投递下一条议程；
  - 持久状态：`enabled / interval_seconds / max_runs_per_day / cursor / recent`；
  - 默认 5 条议程：数据健康、Alpha 因子、交易模型、工程问题、风险账本；
  - prompt 明确：派活 → 审计 → final，要工具证据，不要只回计划，写操作走审批；
  - 群忙/审批中自动跳过；默认每 300s、每日上限 24 轮；
- API：
  - `GET /api/harness/company/autonomy`
  - `POST /api/harness/company/autonomy`：`start/stop/run_now/update`
  - `SC_COMPANY_AUTONOMY=1` 或持久状态 enabled 时，Flask 启动自动恢复线程；
- UI：
  - 群聊顶栏「自主运行 / 暂停自主」；
  - 开启后状态条显示间隔、今日轮数、上轮议程、错误；
  - 支持「立即一轮」；
- 实测：启动后首轮自动投递，群进入 running（主管派活）；API
  `enabled=true, sent=1`；
- 39 tests 全绿；前端 build 通过。

### M1 当前限制（必须知悉）

- 真实写审批已在隔离测试库 + **生产库（用户授权，测试证据已撤回）** 验证；
- 审批拒绝与超时路径已验证（超时用可配置 3 秒在隔离环境验证，默认 10 分钟真实时长未跑满）；
- 员工 5 分钟超时已跑满真实时长；主管 10 分钟路径用 3 秒缩放验证（同代码路径）；
- 并发取消已验证直接 @员工和主管并行流程；极端 Promise 收尾仍建议压力测试；
- 群聊是单会话；旧 `?mode=dsh` 仍保留完整 DSH 单聊回退；
- 群消息导出 + 回放页已做；**导入写回**尚未做（只读回放）。

### 下一步（按序）

1. 生产业务写逐项授权（每次仍需用户点批准）；
2. 导入后的 turn 合并/重排策略（当前保留原 turn）；
3. 多标签同时发言的自动重试/排队（当前返回 409 由用户重试）；
4. Retention 历史筛选（当前操作审计内可见）；
5. 归档导入的批次标记/回退（当前仅追加）。
