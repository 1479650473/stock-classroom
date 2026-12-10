# P6 交互计划：项目盘点和下一阶段（交互环节）

- 日期：2026-11-04
- 目的：整理当前项目形态，盘清"人能看到/能操作"的交互面，规划下一阶段（P6 = 交互与体验闭环）。
- 现状快照：5.4.0 已封装（NSIS + 便携目录），公司驾驶舱 6 Tab，DSH 公司运行时 8 Source ready。

---

## 1. 项目盘点

### 1.1 两个仓库

| 仓库 | 角色 | 关键路径 |
|---|---|---|
| `stock-classroom`（产品仓） | 桌面产品 + 公司层 + 驾驶舱 + 打包 | `backend/company`、`backend/api`、`backend/agent_runtime`、`backend/mcp_server`、`web/src/views/company`、`web/src-tauri` |
| `dsh-quant-company`（引擎 fork） | DSH 公司引擎（Source/Trigger/Thread/Eval/Ticket/Executor/Channel + 角色路由） | `src/sources`、`src/core`、`docs/000–008` |

### 1.2 已完成阶段（都经真机验收）

| 阶段 | 内容 | 关键产物 |
|---|---|---|
| Q0–Q5 | 引擎可行性 → 设计 → 4 个量化 Source/角色沙箱 → 监控 Source → 人类通道闸门 → 原生公司驾驶舱 + 便携运行时 | `docs/agent/Q*_ACCEPTANCE.md`、`Q5_DELIVERY.md` |
| P0 | 经营调度器（盘前/收盘/周/月）+ 交易日历 + 运行时自启/看门狗 | `P0_AUTOMATION.md` |
| P1 | 告警中心 + outbox 重试 + 看门狗可观测 + 驾驶舱展示 | `P1_OBSERVABILITY.md` |
| P2 | Channel 结论回流驾驶舱（replies.jsonl）+ 首启自动写 DSH 章程 | `P2_CHANNEL_FIRST_RUN.md` |
| P3 | 回复 kind（结论/待决/答复）+ 模型监控生产者 + outbox 终态重放 | `P3_REPLIES_MODEL_OUTBOX.md` |
| P4 | 交易所日历 + 工作台指标同步 + 告警已读/静默 | `P4_CALENDAR_MODELSYNC_ALERTS.md` |
| P5 | 5.4.0 可分发封装（NSIS 144.2MB / 便携 1.0GB），开发版不变 | `P5_PACKAGING.md` |

### 1.3 当前可运行形态

```
开发版：python run_web.py --port 5000 + cd web && npm run dev（Vite 5173，热更新）
        + cargo tauri dev（桌面壳；spawn_backend 是 no-op，不抢端口）
封装版：release/股票教室-5.4.0/StockClassroom.exe（原生后端 + 内嵌前端 + 便携 DSH 运行时）
数据：  开发版 <repo>/data/；封装版 <解压目录>/data/（桌面偏好可改 data_dir）
测试：  company 336、api 121、agent_runtime 148、mcp 49；fork 181；前端 vue-tsc/build 通过
```

### 1.4 接口面（驾驶舱可直接用的）

- 公司库：`/api/company/{health,overview,account,risk,evidence,audit,init,first-run,replies,alerts,scheduler,committee,shadow,live,settings,...}`
- 运行时：`/api/agent_runtime/{status,start,stop,watchdog,health,logs}`
- 运行中 DSH：`http://127.0.0.1:3082/orchestrator/api/{state,settings,sources,tickets,decisions,threads}`（同源头 `x-orchestrator-request: 1`）
- MCP：21 个 `sc_*` 工具（只读 + 研究/证据/纸面/委员会等）

---

## 2. 交互环节盘点（现状 vs 缺口）

### 2.1 已有交互（已实现且可用）

| 场景 | 入口 | 动作 |
|---|---|---|
| 公司总览 | 公司 → 总览 | 看资金簿/证据水位/待决回复；一键初始化公司库 |
| 研究 | 研究流水线 | 证据登记（表单）、撤回；证据状态计数 |
| 交易台 | 交易 | live intent 提交/通过/驳回/登记执行；纸面账户概览 |
| 风控 | 风控 | 风险限额、越限事件、shadow 运行 |
| 审计 | 审计 | 哈希链记录、按 action 筛选 |
| 设置 | 设置 | 运行时启停、首启章程一键同步、调度器运行、告警已读/静默、回复/告警展示 |
| 通知 | 顶栏铃铛 | 通知中心（含公司告警） |
| 打包版 | 桌面 | 首启自动建库/章程/调度/看门狗；窗口/托盘/单实例 |

### 2.2 关键缺口（按用户价值排序）

| # | 缺口 | 现状 | 影响 |
|---|---|---|---|
| G1 | **"待决"只能看，不能答** | 回复行显示"待决"黄条；DSH 工单在 person/answer 阶段等人；但驾驶舱没有答复入口，`human-chat` Source 的 `human-chat.jsonl` 也没有写入 API | 公司 AI 问人的问题永远悬着；风控/模型复核只能靠人开 DSH web 手动回 |
| G2 | **没有对话面板/入口** | DSH web 在 3082 有 token，但应用内没有入口；只能从日志找 token 用浏览器开 | "和 AI 员工对话/追问"不可达，产品不完整 |
| G3 | 投委会 UI 缺失 | 后端/ MCP 已有 `committee`（开票/投票/finalize）；前端无 | 投委会流程只能走 CLI/MCP |
| G4 | 账户/持仓明细缺失 | `/api/company/account?book=` 已实现；总览只有资金簿卡片 | 看不到每簿持仓、成交、净值曲线 |
| G5 | 研究流水线不完整 | 有证据表单；无 workbench runs/报告库/研究待办/模型指标趋势 | 研究过程不可视，只能看结论 |
| G6 | 通知/告警不能"跳转" | 通知中心列表；公司告警在设置页 | 看到告警无法一键到对应页面/工单 |
| G7 | 实时性弱 | 驾驶舱 20s 轮询；回复/告警/运行时状态非实时 | 待决出现有延迟；用户不确定"最新" |
| G8 | 首启无引导层 | 首启在后台跑 20–40s（profile 供给/插件安装），期间驾驶舱可能提示未配置 | 首次体验像"坏了"，实际在初始化 |
| G9 | 打包版分发体验 | 未签名（SmartScreen）、安装版不含运行时、无更新检查 | 发给别人装会劝退 |
| G10 | 信息架构 | 公司是 10 个导航之一；首屏仍是旧"工作台" | 公司产品的主次不突出 |

---

## 3. P6 计划（交互与体验闭环）

> 原则：沿用 DSH 面板文档 `005-panel` 的"三问 + 七原则"：**先答是否需要我 → 再答系统健康吗 → 最后查历史**；
> 每加一个元素必须回答其中一问，否则不做。

### P6-1 人工决策闭环（最高优先）✅ 已完成（2026-11-04，验收见 `P6-1_ACCEPTANCE.md`）

**目标**：驾驶舱里直接回答"待决"问题，问题进入 DSH 工单并得到处理。

- 后端：`POST /api/company/replies/human`（桌面通道）→ 追加一行到 `<inbox>/human-chat.jsonl`
  （字段对齐 fork `human-chat.ts`：`{at,conversation,sender,sender_name,text,addressed,reply_to?,id}`）；
  校验：text 非空、长度上限、`reply_to` 必须对应已知回复 id、写审计 `human_reply`；
- 幂等/安全：同一 reply_to 只允许一次答复；rate limit；不提供任何"批准 live intent"能力（审批仍走交易台）；
- 前端：待决回复卡片加「答复」按钮 → 内联输入框（支持快捷选项）→ 提交后改为"已答复"状态；
  显示"等待 AI 处理"→ 收到后续 result 回复后标记闭环；错误提示明确（通道/长度/已答复）；
- fork：确认 human-chat Source 对 `reply_to`/`addressed=true` 的处理（触发 Ticket answer）；如需，补测试；
- 验收：真实造一个 risk-monitor 待决 → 驾驶舱答复 → DSH ticket 从 person 阶段恢复 → 结论以 result 回流；
- 风险：答复内容进入 prompt，可能被模型误读；答复只作为人消息，不直接触发下单。

### P6-2 对话面板（与 AI 员工对话）⚠ 已废弃（P7 改为原生 AI 控制台，不嵌入 DSH 前端；见 `P7_NATIVE_CONTROL.md`）

**目标**：应用内能打开 DSH 面板，看到会话/工单并追问。

- 方案 A（推荐）：Tauri 第二窗口（`WebviewWindow`）加载 `http://127.0.0.1:3082/?token=<runtime token>`，
  token 从 `runtime.json`/后端状态取（后端新增 `GET /api/agent_runtime/panel_url` 返回已脱敏 token URL，仅桌面通道）；
  支持按 ticket/thread 定位（DSH URL 参数或面板内搜索）；
- 方案 B：iframe 嵌入主窗口（同源限制/DSH 禁 iframe 时需要代理）；
- 交互：从"待决回复"点「查看对话」→ 打开面板并定位到对应 thread；面板关闭不影响运行时；
- 验收：应用内打开面板、登录态/token 不落日志明文、ticket 可见、从回复跳转准确；
- 风险：DSH 面板是独立 Web UI，升级可能改变 URL/鉴权；需做版本探测与降级（打不开时给"用浏览器打开"兜底）。

### P6-3 驾驶舱信息架构重排（三问 + 七原则）

- 首屏（总览）重排为三段：
  1. **需要你**：待决回复列表（答复/查看对话/忽略）+ 待处理 live intent + 失败告警（各带跳转）；
  2. **系统健康**：运行时/看门狗/调度器/数据新鲜度/模型指标（异常才占位，健康折叠）；
  3. **历史**：资金簿、证据/审计水位、最近结论（现状内容）。
- 通知/告警全部可跳转（`?tab=&focus=` 参数）；
- 统一空态/加载/错误/按压态；所有数字与列表口径一致（"诚实状态"）；
- 验收：断网/停运行时/无数据三种状态下首屏仍能回答三问；点击路径 ≤2 步到操作。

### P6-4 业务交互补全

- 投委会：开票/投票/finalize/查看决议（TradingTab 或独立小节）；
- 账户：每簿持仓、成交、净值曲线（`/account`、`/shadow/nav`）；
- 研究：workbench runs 列表/详情、报告库、研究待办（`research-backlog`）、模型指标趋势（P3 feed）；
- 验收：每个业务对象都能从驾驶舱查看+操作（只读也标注来源与时间）。

### P6-5 实时化

- 后端：SSE `/api/company/events`（replies/alerts/runtime 状态变化）或轻量长轮询；
- 前端：待决数/未读/运行时状态实时更新；断线重连提示；
- 验收：新回复 2s 内出现；断线后自动恢复；CPU/连接数可控。

### P6-6 打包版体验与分发

- 首启引导层：初始化进度（建库/章程/运行时/插件）、失败可重试、完成后自动消失；
- 离线/无模型 key 提示与配置入口；
- 安装版可选内置 runtime（体积 vs 开箱，需拍板）；更新检查/版本说明页；
- 签名与 SmartScreen（代码签名证书流程）；分发 zip/7z；
- 验收：干净机器（无 Python/Node）解压即用 + 首启 60s 内可用。

---

## 4. 建议排期（三轮）

| 轮次 | 内容 | 理由 |
|---|---|---|
| **第 1 轮** | P6-1 决策闭环 + P6-3 总览重排 | 直接解决"待决没人答"和"首屏该看什么"；用户可立即体验 |
| 第 2 轮 | P6-2 对话面板 + P6-5 实时化 | 让产品"能对话、不延迟"；依赖 P6-1 的跳转约定 |
| 第 3 轮 | P6-4 业务补全 + P6-6 打包体验/签名 | 收尾产品化；签名需证书决策 |

每轮结束照例：真机验收 + 文档 + 双仓提交；交互每轮至少一次"实际点击"验收（截图/录屏由你确认）。

---

## 5. 需要拍板的选择

1. **对话面板形态**：A) 应用内第二窗口（推荐，快且稳）；B) 主窗口 iframe（更融合，但受 DSH 页面限制）；C) 只做决策答复，不做自由对话。
2. **安装版是否内置 agent-runtime**：内置 → 安装器 ~900MB 但开箱即用；不内置（现状）→ 144MB，公司 AI 用便携版。
3. **签名**：现在做证书/签名流程，还是先内部分发（SmartScreen 警告）？
4. **第 1 轮优先级**：先"决策闭环"（推荐）还是先"总览重排/视觉打磨"？

---

## 6. 验收清单（下轮开工前用户可先体验）

- [ ] 打开桌面封装版 → 公司 → 总览：确认首屏是否"一眼知道要不要我"
- [ ] 点开一条"待决"回复：现在只能看，不能答（P6-1 会补）
- [ ] 设置 → 运行时：启停/日志/首启配置是否顺手
- [ ] 交易台：live intent 审批流程是否清晰（按钮/风险提示/二次确认）
- [ ] 从通知铃铛/告警，能否找到对应页面（P6-3 会补跳转）
- [ ] 首启时是否误以为"没配好"（P6-6 会补引导）
