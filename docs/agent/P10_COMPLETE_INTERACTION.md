# P10：主管交互补全 —— 完整时间线 / 历史分页 / 真人 vs 系统消息 / fetch 优先流式

- 日期：2026-11-04
- 目标（承接 P8/P9）：把原生主管对话补成**完整 agent 交互系统**：
  历史里能看工具调用/回合/思考，能向前翻历史，能区分"真人发的"和"系统注入的"，
  流式连接不再先发一次无效 EventSource 请求。

---

## 1. 交付

### 1.1 fork：timeline + 分页 + 真人来源标记
- `GET /orchestrator/api/supervisor/messages?after=&before=&limit=`
  - 无游标 = 最新 `limit` 条（tail）；`after=N` = seq>N 最早；`before=N` = seq<N 最新；
  - 返回 `{items,next_after,has_more,status,session_id}`；after+before 同时给 → 400 `supervisor_invalid_page`。
- 新 `GET /orchestrator/api/supervisor/timeline?after=&before=&limit=`：
  - 统一时间线：`message`（user/assistant，含 `text`/`reasoning`/`human`/`interrupted`）、
    `tool_call`（name/arguments ≤2000）、`tool_result`（name/call_id/output ≤4000/is_error）、
    `turn`（action/turn/step/reason）；
  - 分页语义同上；seq=事件持久 seq；图片/二进制不发。
- **真人来源标记**：supervisor 聊天投递使用 `source={kind:'dsh-superagent', form:'supervisor-human'}`
  （`delivery.ts` 常量 `SUPERVISOR_HUMAN_FORM`；`sessions.prompt` 增加可选 `{source:'human'}`）；
  `human` 判定：`source.kind==='user'`（DSH Web UI）或 `form==='supervisor-human'`；relay/notice → false。
- SSE `message` 事件补 `human`/`source`（user）与 `reasoning`（assistant）。
- 测试：supervisor-chat 40、delivery 17、reply-outbox 15；typecheck/build 通过。

### 1.2 stock-classroom 后端
- `GET /api/agent_runtime/supervisor/messages?after=&before=&limit=`：tail/before 分页、has_more 透传、
  after+before 400；
- 新 `GET /api/agent_runtime/supervisor/timeline`：同上分页 + 透传完整时间线；
- SSE 仍逐块转发（read1 不缓冲），message 的 human/source 原样透传；
- 测试：supervisor_api 30、stream 23、timeline 22、blueprint 34 全绿。

### 1.3 stock-classroom 前端
- **fetch(ReadableStream) 优先** 的 SSE 客户端（带 `X-Company-Channel`），不再先发无效 EventSource；
- 历史改为 **timeline tail(100) + before 分页**（最多 2000 条）：
  历史里同样渲染工具活动行、回合分隔、「思考」折叠、`interrupted` 标记；
- **真人 vs 系统消息**：`human === false` 的 user 消息收进默认折叠「系统通知 N 条」，不进主对话流；
- 流式 assistant 气泡与 durable message 按 seq/文本前缀去重；断线重连后 `timeline?after=` 校准；
- 构建通过，无 iframe / 无 v-html / 无聊天轮询。

## 2. 真机验收（开发版）

1. timeline 尾部 30 条类型统计：`message 15、turn 11、tool_call 2、tool_result 2`（工具/回合已持久化可读）；
2. messages tail / before 分页实测：
   - `?limit=5` → 最新 5 条，`has_more=true`；
   - `?before=<最早seq>&limit=5` → 更早 5 条，`has_more=true`；
3. **真人标记**（新消息）：发送"简短回答：这条消息在时间线里应标记为真人吗？"后：
   - `timeline user: seq=1515 human=True` ← 我们 API 投递的真人消息；
   - `timeline user: seq=1516 human=False`（"Time sampled while preparing…"）← 系统注入消息；
   - 主管回复（assistant seq=1519）："应标为真人（就是你本人发的）；我这边发出的消息都不是真人，应标为自动化代理。"
   - turn start/end（1512/1521）也在时间线中；
4. 无头 Chrome 渲染 `#/company?tab=ai`：DOM 含「与主管对话 / 系统通知 / 真人 / 工具 / 发送」及历史消息；
5. 旧历史消息仍 `human:false`（投递来源为 relay；新消息起才有标记，已文档化）。

## 3. 测试

| 套件 | 结果 |
|---|---|
| fork supervisor-chat / delivery / reply-outbox | 40 + 17 + 15 = 72 tests OK |
| backend supervisor api / stream / timeline / blueprint | 30 + 23 + 22 + 34 = 109 tests OK |
| web `npm run build`（vue-tsc + vite） | 0 错误 |

## 4. 边界与已知问题

1. **旧历史 human=false**：P8/P9 期间投递的消息没有 human 来源标记，不回填；
2. timeline 的 message 行不带 turn/step（靠 turn 行分组）；前端已按此渲染；
3. reasoning 仅 assistant message 内的 reasoning blocks；流式 reasoning 与历史折叠分别处理；
4. 前端缓存上限 2000 条，更早历史停止加载；
5. 工具/回合/思考**只在 timeline 里持久可读**（session 事件日志本身），messages 端点仍是纯文本（降级路径会缺活动）；
6. 流式断线重连只补 durable 消息/工具/回合（timeline after），断线期间纯 token 增量无法补；
7. 生产（Tauri）未打包验证；本轮只做开发版。

## 5. 下一步

1. 会话管理（多会话/清空/重命名/未读）与附件（图片/文件）；
2. 工具活动可读化模板（工具名→业务语义、参数/结果摘要）；
3. 主管主动消息/提醒接入通知中心；
4. 生产壳层联调与打包。
