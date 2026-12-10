# P8：主管理解 —— 原生「与主管对话」（不嵌 DSH 前端，改造适配我们的软件）

- 日期：2026-11-04
- 用户修正（对 P7）：**不是去掉交互页面**。新 agent 体系里有**主管 Agent**（supervisor / main Session），
  用户应当能**直接与主管交互、交流**；只是**不直接用原生 DSH 前端页面**，而是要改造适配成我们软件自己的交互。
- 结论：已在软件内部实现**原生主管对话**（聊天界面 + 历史 + 发送 + 轮询回复），
  通过我们改造的 DSH fork API 与主管 Session 通信；仍使用 API Key 多模型接入，不依赖 DSH 官方账号登录。

---

## 1. 架构（原生交互，不嵌 DSH 页面）

```
Vue 原生 AI 控制台「与主管对话」
   │  GET/POST /api/agent_runtime/supervisor/messages（桌面通道 + 本机回环）
   ▼
Flask 主管对话代理（不向浏览器暴露 DSH token，不透传浏览器 Cookie）
   │  http://127.0.0.1:3082/orchestrator/api/supervisor/*  + x-orchestrator-request: 1
   ▼
dsh-superagent fork（我们改造的引擎）
   ├─ GET  supervisor/state     主管理 Session 状态（idle/running、消息数、last_seq）
   ├─ GET  supervisor/messages  从主管 Session 持久事件日志投影 user/assistant 文本
   ├─ POST supervisor/messages  把用户文本投递进主管理 Session（sessions.prompt）
   └─ POST supervisor/interrupt 中断当前 turn（可选）
   ▼
DSH main Session（主管 Agent，router preset；持有公司 orchestrator 工具）
   └─ 模型调用走 API provider（如 deepseek-openai / 任意已配置网关）
```

- 主管 = DSH main Session（masterId，标题 `dsh-superagent orchestrator`），负责调度公司 agent 体系；
  UI 只是和它的**对话入口**，不是"AI 助手"，也不是 DSH 的 Web 前端。
- 前端消息：纯文本气泡、user/assistant 区分、时间、自动轮询增量（after/next_after）、
  乐观发送、typing 状态、失败回滚、启动运行时提示；**无 iframe、无 webview、无 DSH 页面**。

## 2. 交付

### fork（`dsh-quant-company`）
- `src/app/supervisor-chat.ts`（新 273 行）：事件→消息投影（`user/message`、`assistant/message`，
  仅 text blocks；seq 用事件持久 seq；after/limit 分页）、state、发送、interrupt；
- `src/app/http.ts`：注册 4 条管理 API 路由；`src/app/api.ts`：路由契约类型；
- 鉴权沿用管理 API：Host 必须本机回环 + `x-orchestrator-request: 1`；
- 读取：优先内存 Agent snapshot，未加载时 `sessionController.inspect(masterId)`；
- 发送：`sessions.prompt(masterId, requestId, text, mode)`（requestId = `supervisor-<uuid>`）；
- 测试：`tests/supervisor-chat.spec.ts` 12 个；typecheck/build 通过。

### stock-classroom 后端
- `backend/api/blueprints/agent_runtime.py`：新增
  `GET /api/agent_runtime/supervisor/state`、`GET .../messages`、`POST .../messages`、`POST .../interrupt`；
  桌面通道 + 本机回环；参数校验（text 1..4000、mode steer|queue、after/limit）；上游不可达 503、
  上游错误 502（不回显上游正文）、interrupt 不支持 501；一律 `no-store`；对话内容不写日志/审计、不缓存；
- `backend/api/tests/test_supervisor_api.py`（新 30 tests）；
- **不改前端 token/Cookie**：DSH 请求头只在服务端添加。

### stock-classroom 前端
- `AiTab.vue`：顶部主交互「**与主管对话**」（聊天记录/输入/发送/轮询/状态/失败处理/启动运行时），
  下面保留运行状态、模型接入、决策与工单监督、自动化控制；`?tab=ai&sub=chat|models|decisions|automation|tools` 锚点；
- `company.ts`：`getSupervisorState/getSupervisorMessages/sendSupervisorMessage` 类型与函数；
- `company.css`：`.cq-supervisor-*` 聊天气泡/输入区/typing 指示；
- 构建 `npm run build` 通过。

## 3. 真机验收（开发版）

1. 重启运行时（加载新 fork lib）后：
   `GET /api/agent_runtime/supervisor/state` → `{session_id: orchestrator-9fe490f1…, title: dsh-superagent orchestrator,
   status: idle, message_count: 246, last_seq: 1456}`；
2. 发送真实消息（中文）：
   `POST /api/agent_runtime/supervisor/messages {"text":"你好，主管。请用一句话概括公司当前在做什么，以及现在最需要我（老板）决定的事情是什么？"}`
   → 200 `{accepted:true, request_id: supervisor-d3fd46e0…, message_id: dsh-superagent:…, status: running}`；
3. 轮询 15s 内收到主管回复：
   > **assistant**：公司目前在做纸面账户日终／成交对账与风控越限复核（alpha 与多只 p6/p7 e2e 簿，账面均已对平）；
   > 最需要你决定的是 alpha 簿 000001 权重 99.17%（集中度 3.31×、总暴露 1.10× 超限）是否按提议在 2026-11-05
   > 开盘起分两档减到 ≤10%（该问题自 02:06 起一直待答）。
   → 证明：原生 UI → 我们的代理 → fork 主管 API → DSH 主管 Session → **API 模型路由**（deepseek-openai/deepseek-chat）完整闭环；
4. 无头 Chrome 渲染 `#/company?tab=ai`：DOM 含「与主管对话」、用户消息与主管回复、发送按钮、模型接入/决策/自动化区块，
   无 iframe/旧助手文案。

## 4. 边界与已知问题

1. **轮询而非流式**：每 2s 增量（after→next_after），主管长回复会等整条 durable 消息落盘才出现；
2. **内部消息混入**：fork 的 relay/notice 也以 user 消息形式进入主管 Session，日志投影无法区分；
   后续可加 source 标记或专用 human 标记，让 UI 只显示真实人消息；
3. **单主管 Session**：所有对话进入同一主管理 Session；不做多会话/分支；
4. **interrupt 可选**：Agent.cancel 返回后 status 可能短暂仍 running；被中断回复不单独标记；
5. 不折叠 surface replacement/compaction；每次读全量日志做投影（事件多时 O(n)，后续可加游标缓存）；
6. 无附件/图片/语音；无消息编辑/重试/删除；无未读标记；
7. 生产（Tauri）未打包验证（本轮只做开发版）。

## 5. 下一步

1. 流式（SSE/分块）或事件增量投影，降低回复延迟；
2. 区别人消息 vs relay/notice（source 标记），UI 只显示人的对话；
3. 主管对话上下文与公司工单/决策联动（在消息里引用 ticket/decision 深链）；
4. 会话管理（重命名/清空/多会话）与未读；
5. 生产壳层（Tauri）联调与打包。
