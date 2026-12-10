# P9：主管对话流式化 —— 复用 DSH 原生事件流（SSE 到原生 UI）

- 日期：2026-11-04
- 用户反馈（P8 之后）：**要一套完整的 agent 交互系统（流式输出等）；DSH 引擎本来就有这些能力**，
  不该在代理层退化成 2 秒轮询。
- 结论：已改为**复用 DSH 引擎原生流式事件**：`agent/assistant-stream`（start/chunk/end）、
  `session/event`（消息/工具/回合）、`agent/status`，经 fork SSE 接口 → Flask SSE 代理 → 原生 UI 实时渲染；
  **聊天不再轮询**（仅保留历史加载/断线补拉）。

---

## 1. 架构（全链路流式）

```
Vue「与主管对话」（原生页面）
   │  fetch/EventSource：GET /api/agent_runtime/supervisor/stream?after=<seq>   (text/event-stream)
Flask SSE 代理（逐块转发，read1 避免 BufferedReader 凑批；桌面通道 + 本机回环）
   │  GET /orchestrator/api/supervisor/stream?after=  （x-orchestrator-request: 1）
DSH fork（我们改造的引擎）—— 直接用引擎事件，不模拟：
   ├─ ctx.on('agent/assistant-stream', {agent, frame}) → assistant_start / assistant_delta / reasoning_delta / assistant_end
   ├─ ctx.on('session/event', (session, event))       → message / tool_call / tool_result / turn
   └─ ctx.on('agent/status', ...)                     → status(idle/running)
主管 Agent（main Session）
```

## 2. SSE 事件契约

`GET /orchestrator/api/supervisor/stream?after=<seq>`（fork）；Flask 同路径前缀 `/api/agent_runtime/supervisor/stream`。

| 事件 | 字段 | 说明 |
|---|---|---|
| `state`（首帧） | session_id, status, last_seq, message_count | 连接快照 |
| `status` | status: idle/running | 主管状态 |
| `assistant_start` | turn, step, attempt_id | 一次模型尝试开始 |
| `assistant_delta` | text, index | **正文增量**（StreamChunk text-delta） |
| `reasoning_delta` | text, index | 思考增量（前端折叠展示） |
| `assistant_end` | outcome: committed/abandoned, seq? | 尝试结束 |
| `message` | role: user/assistant, text, seq | durable 消息（与 messages 端点同投影） |
| `tool_call` | name, arguments(≤2000), seq | 工具调用 |
| `tool_result` | name, output(≤4000, 仅文本), is_error, seq | 工具结果 |
| `turn` | action: start/end, turn, seq | 回合边界 |
| `error` | code, message? | 流内错误后结束 |

- 过滤：只转发主管（masterId）的 agent/session 事件；其它 session 丢弃；
- `after`：先发 state，再按 seq 补发 durable message，然后进入实时；
- 心跳：15s `: ping\n\n`；断开清理监听器/心跳；
- 不发送图片/二进制；工具参数/输出截断；对话内容不写日志。

## 3. 前端交互（原生 UI）

- 流式助手气泡：`assistant_delta` 即时追加文本（打字光标），`assistant_end` 收尾；
- 思考区：`reasoning_delta` 累积到可折叠「思考」块（默认折叠）；
- 工具活动：`tool_call`/`tool_result` 在消息流中插入可折叠工具行（名称、参数摘要、结果摘要、错误标红）；
- 回合分隔：`turn` start/end 轻量标记；
- 状态：`status` 驱动「主管正在处理…」/就绪/未启动；未启动可一键启动运行时；
- 发送：乐观 user 气泡 + POST；`interrupt` 可中断当前回合；
- 断线重连：EventSource 断线提示 → 浏览器重连 + 用当前最大 seq 补拉 durable 消息校准；
  若 EventSource 因无法带 `X-Company-Channel` 头被拒，自动降级为 **fetch ReadableStream**（带桌面通道头）解析同一套 SSE；
- 历史：首次加载现有消息（分页循环取齐），连接后按 seq 去重合并；**不再有 2 秒聊天轮询**。

## 4. 真机验收（开发版）

| 路径 | 首 token | 增量数 | 最终消息 | 说明 |
|---|---|---|---|---|
| 直连 Flask 5000 | **1.79s** | 46 个 `assistant_delta` | 78 字（"我是这套量化虚拟公司里的自动主管代理…"） | 后端 SSE 代理 |
| 经 Vite 5173 代理 | **1.92s** | 70 个 `assistant_delta` | 106 字（"我最常检查的是各来源触发…"） | dev 浏览器同路径，未缓冲 |

- 事件序列：`state → status(running) → assistant_start → assistant_delta × N → message(assistant, seq) → assistant_end(committed, seq)`；
- 流式期间 UI 可持续收到增量（非一次性整段），证明走的是 DSH `agent/assistant-stream`；
- fork 侧额外用真实 `node:http` + fetch 做过 abort/监听器清理 smoke。

## 5. 测试

| 套件 | 结果 |
|---|---|
| fork `tests/supervisor-chat.spec.ts` | **25 tests OK**（含 13 条流式映射/SSE 序列化/路由守卫） |
| fork typecheck / build | 通过 |
| backend `test_supervisor_stream.py` | **22 tests OK**（逐块转发、read1、断开、headers、不缓冲、脱敏） |
| backend `test_supervisor_api.py` + `test_agent_runtime_blueprint.py` | 30 + 34 OK |
| web `npm run build` | 0 错误 |

## 6. 边界与已知问题

1. **EventSource 无法带桌面通道头**：首连会收到 400 后降级 fetch 流（有一次无效连接；后续可让流端点接受同源浏览器 GET 的替代鉴权，或前端改用 fetch 优先）；
2. **工具/思考仅实时**：断线重连只补 durable 消息，`tool_call/tool_result/turn` 历史不补发；
3. **relay/notice 混入**：主管 Session 的系统通知也以 user 消息出现（与 messages 端点一致，未区分 source）；
4. **单主管 Session**：无多会话/清空/未读；无附件/图片/语音；
5. 前端对 `assistant_delta` 与 durable `assistant/message` 按 `seq`/attempt 去重（服务端不聚合，不做最终全文覆盖）；
6. 生产（Tauri）未打包验证；本轮只做开发版；
7. Werkzeug dev server 会额外加 `Connection: close`（EventSource/fetch 均不受影响）；反代需关闭缓冲（已带 `X-Accel-Buffering: no`）。

## 7. 下一步

1. 流端点同源鉴权（去掉无效 EventSource 首连，或 fetch 优先）；
2. 断线后补发工具/回合历史（或 UI 以 durable 消息重建活动）；
3. 会话管理（多会话/清空/未读）与附件（图片/文件）；
4. 主管工具活动可读化（工具名→业务语义、参数/结果摘要模板）；
5. 生产壳层联调与打包（后续轮次）。
