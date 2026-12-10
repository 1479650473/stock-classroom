// 量化公司驾驶舱（Q5）API：运行时 / 公司总览 / 账户 / 风控 / 证据 / 审计 / 人审 live 意向 /
// 投委会 / 影子实盘。
//
// 后端：
//   - `backend/api/blueprints/agent_runtime.py` → `/api/agent_runtime/*`
//   - `backend/api/blueprints/company.py`       → `/api/company/*`
//
// 约定
// 1. 信封统一 `{code:0,data}` / `{code,error:{code,message}}`。**读**请求走 `client.ts` 的
//    `api.get`（复用错误映射与 TTL 机制）；**写**请求走本文件的 `write()`（同一套错误语义，
//    并附人类通道头 —— 见下）。
// 2. **人类通道头**：批准 / 驳回 / 登记券商执行 / 证据写入 / 投委会写入必须带
//    `X-Company-Channel: desktop`；主管对话、模型接入、面板等桌面专属端点（含读）也强制该头。
//    后端 Q5 闸门缺头直接 400 `company_human_channel_required`。
//    运行时 start/stop 属于进程控制，不是"人类对交易的决定"，不带该头。
// 3. `confirmed: true` / `actor_kind: 'human'` 由本文件**固定在函数内部**，不接受表单透传 ——
//    这是"只有人类能批准实盘意向"的约定在前端的落点：调用方拿不到把 system 伪装成人类的入口。
// 4. 金额字段是**元**（后端 `to_dict()` 把整数分转成 float）；比例字段是 0~1 的小数
//    （如 `maxDrawdown: 0.2` = 20%）；`nav/cash` 未开户时是 `null` 而不是 0。
import { ApiError, api } from './client'

// ───────────────────────── 人类通道 ─────────────────────────

/** 人类通道头：后端据此区分"桌面客户端"与 MCP/agent 调用。 */
export const COMPANY_CHANNEL_HEADER = 'X-Company-Channel'
/** 人类通道值（目前只有 desktop 一个合法值）。 */
export const COMPANY_CHANNEL = 'desktop'

// ───────────────────────── 运行时（DSH 进程） ─────────────────────────

/** `GET /api/agent_runtime/status` */
export interface RuntimeStatus {
  running: boolean
  /** 管理 API 自报就绪（需配合 health.ready 一起看） */
  ready: boolean
  pid: number | null
  port: number | null
  /** DSH profile 名（如 quant-company） */
  profile: string
  started_at: string | null
  /** 运行时日志文件绝对路径 */
  log: string
  /** 未就绪/异常时的原因；正常为 null */
  detail: string | null
}

/** `GET /api/agent_runtime/health`（管理 API 的压缩摘要） */
export interface RuntimeHealth {
  ready: boolean
  /** setup 阻塞项：对象（含 code/detail）或字符串；无问题是 null */
  setup_problem: unknown
  runtime_state: string | null
  detail: string | null
  paused: boolean
  load: { running?: number; queued?: number; maxWorkers?: number }
}

/** `POST /api/agent_runtime/start` */
export interface RuntimeStartResult extends RuntimeStatus {
  /** 本次是否新建了 profile */
  profile_created: boolean
}

/** `POST /api/agent_runtime/stop` */
export interface RuntimeStopResult {
  stopped: boolean
  status: RuntimeStatus
}

/** `GET /api/agent_runtime/logs` */
export interface RuntimeLogs {
  lines: string[]
}

/** 看门狗单次判定（`GET /api/agent_runtime/watchdog` 的 `last_result`） */
export interface WatchdogResult {
  /** none=正常 / start=自动拉起 / restart=重启 / skip=未动作（含失败） */
  action: 'none' | 'start' | 'restart' | 'skip' | string
  reason: string
  running: boolean
  ready: boolean
  pid: number | null
  /** 当前连续健康失败次数 */
  failures: number
  failures_before_restart: number
  /** 滑动 1 小时窗口内已重启次数 */
  restarts_last_hour: number
  auto_start: boolean
  manual_stop: boolean
  detail?: string
  /** 本次判定时间（ISO 8601；后端 P1 附加字段） */
  at?: string
  /** 最近一次真正动作（start/restart/失败）的时间；从未动作时为 null */
  last_action_at?: string | null
}

/**
 * `GET /api/agent_runtime/watchdog` —— 看门狗只读快照。
 *
 * 未安装时只有 `installed: false`，其余字段缺省；已安装时字段齐全。
 */
export interface WatchdogStatus {
  installed: boolean
  running?: boolean
  auto_start?: boolean
  /** 轮询间隔（秒） */
  interval?: number
  failures_before_restart?: number
  max_restarts_per_hour?: number
  /** 启动/重启后的宽限期（秒） */
  startup_grace?: number
  /** 最近一次判定；后端刚装好、还没跑过一轮时为 null */
  last_result?: WatchdogResult | null
  recent_restarts_count?: number
  /** 存在 `<state_dir>/manual-stop`（用户手动停止优先） */
  manual_stop?: boolean
}

/**
 * `GET /api/agent_runtime/panel` —— DSH Web 面板的**一次性**人机入口（P6-2）。
 *
 * ⚠️ **P7 起 UI 不再使用**：公司 AI 已改为「AI 控制台」，不再以 iframe / webview 嵌入
 * DSH 前端页面；人机对话由原生的「与主管对话」承担。本类型与 `getAgentRuntimePanel()`
 * 只作为后端契约与排障入口保留，驾驶舱视图**不得**再调用它。
 *
 * 后端契约（`backend/api/blueprints/agent_runtime.py`，桌面通道 + 仅本机）：
 * - 请求必须带 `X-Company-Channel: desktop`，且 `remote_addr` 必须是本机回环
 *   （面板 token 等于运行时的人机入口，不能跨机泄漏）；
 * - `url` 形如 `http://127.0.0.1:3082/?token=<一次性 token>`：**每次请求都换新 token**，
 *   旧 token 被消费后失效 —— 所以调用方不能缓存、不能写日志明文，每次打开/刷新都要重新取；
 * - 运行时未启动 / 日志里还没有可用面板行 → 503 `agent_runtime_not_running`，不会返回本结构。
 */
export interface AgentRuntimePanel {
  /** 带一次性 token 的绝对 URL（直接塞 iframe / window.open） */
  url: string
  /** DSH Web 监听端口（通常 3082；与 `RuntimeStatus.port` 同源） */
  port: number
  /**
   * 面板地址可用（后端能给出 URL 时恒为 true）。
   *
   * 注意它**不代表**管理 API 已 ready：要判断"agent 能不能干活"仍看 `RuntimeHealth.ready`。
   */
  ready: boolean
}

// ───────────────────────── 运行时：主管对话（Supervisor） ─────────────────────────
//
// P8「AI 控制台」的主交互：用户直接和**主管 Agent**（supervisor / 公司 AI 的负责人）
// 对话，不再嵌入 DSH 前端页面，也不再经由外部面板。
//
// 后端契约（并行实现；桌面通道 + 本机）：
//   GET  /api/agent_runtime/supervisor/state
//   GET  /api/agent_runtime/supervisor/messages?after=&before=&limit=
//   GET  /api/agent_runtime/supervisor/timeline?after=&before=&limit=
//   POST /api/agent_runtime/supervisor/messages  body `{text, mode?: 'steer' | 'queue', attachments?}`
//   POST /api/agent_runtime/supervisor/attachments  body `{kind,name?,mediaType?,data(<base64>)}`
//   GET  /api/agent_runtime/supervisor/attachments/<attachmentId>?kind=image|file  → 字节流
//
// 分页口径（messages 与 timeline 一致）：
//   - 不带 after/before → **最新** limit 条（tail）；
//   - `before=<seq>`     → seq 更早的一页（历史向前翻，配合 `has_more`）；
//   - `after=<seq>`      → seq 更新的一页（断线补拉）；
//   - `next_after` 是本次窗口之后的下一个游标；`has_more` 表示同方向是否还有。
//
// `timeline` 比 `messages` 多出工具/回合/思考/中断等条目（见 `SupervisorTimelineItem`）：
// 主管对话的**完整历史**走 timeline，messages 仅作为后端未升级时的兼容降级（只有消息）。
//
// `state` 里的 `status` 是**主管回合状态**（不是运行时进程状态）：
//   running = 正在处理（UI 显示 typing 指示）；idle = 就绪；unknown = 还读不到。
//
// 错误码：
// - 503 `agent_runtime_unavailable`：运行时没启动 → UI 给「启动运行时」入口（复用 startRuntime）；
// - 502：上游（模型/会话）失败，可重试；
// - 400：参数不合法（text 空/超长、mode 不在白名单、after/before/limit 非整数）；
// - 400 `company_human_channel_required` / 403 `company_local_only`：通道头或来源不对；
// - 404：后端还没有这些端点（timeline 未部署时视图降级到 messages）。
//
// 安全：本区块**不涉及任何 key/token**；消息正文只保留在内存与后端会话里，不写日志。

/** 主管回合状态（`idle` 就绪 / `running` 处理中 / `unknown` 读不到） */
export type SupervisorStatus = 'idle' | 'running' | 'unknown'

/** `SupervisorState.runtime`（运行时进程的压缩摘要；字段按后端可选） */
export interface SupervisorRuntime {
  running?: boolean
  ready?: boolean
  detail?: string | null
}

/** `GET /api/agent_runtime/supervisor/state` */
export interface SupervisorState {
  session_id: string
  /** 会话标题（主管会话通常固定一个名字） */
  title: string
  status: SupervisorStatus
  message_count: number
  /** 会话最后一条消息的 seq（0 = 还没有消息） */
  last_seq: number
  updated_at: string | null
  /** 运行时进程摘要；后端可能不返回 */
  runtime?: SupervisorRuntime | null
}

// ── 主管对话附件（图片 / 文件） ─────────────────────────────────────────
//
// P11 起主管对话支持附件：**先上传拿 ref，再随消息发 ref**（消息 body 不带 base64）。
//
// 后端契约（并行实现；桌面通道 + 本机）：
//   POST /api/agent_runtime/supervisor/attachments
//        body `{kind:'image'|'file', name?, mediaType?, data:<canonical base64>}`
//        → `{attachment:{kind,attachmentId,mediaType?,bytes,width?,height?,name?}}`
//   GET  /api/agent_runtime/supervisor/attachments/<attachmentId>?kind=image|file
//        → 字节流（正确 Content-Type / Content-Disposition）
//   POST /api/agent_runtime/supervisor/messages body 增加 `attachments:[ref...]`
//   timeline / SSE message 增加 `attachments?: [{kind, attachment:{...ref}}]`
//
// 为什么图片不能直接 `<img src="http://127.0.0.1:3082/...">`：读附件要求
// `X-Company-Channel: desktop`，`<img>` 带不了自定义头（跨源还会被 CORS 挡）。
// 因此一律 `fetchSupervisorAttachmentBlob()` 取 Blob → `URL.createObjectURL()`；
// objectURL 的生命周期由**调用方**负责（换新/卸载时 revoke）。
//
// 错误码：400 参数/内容不合规（`details.reason` 可读）、413 过大、503 运行时未启动、
// 502 上游失败；读取附件失败时后端仍回 JSON 信封（400/404/503/502 同解析）。

/** 附件类型：image=图片（缩略图/大图预览），file=任意文件（文件名+大小+下载） */
export type SupervisorAttachmentKind = 'image' | 'file'

/**
 * 附件**引用**（发送 body / timeline / SSE 共用；**不含 base64**）。
 *
 * `attachmentId` 是上传接口返回的句柄；`mediaType/bytes/width/height/name` 是展示与
 * 校验用的元数据，后端可能缺省，视图需容忍。
 */
export interface SupervisorAttachmentRef {
  kind: SupervisorAttachmentKind
  attachmentId: string
  /** MIME（图片通常有；文件可能缺省） */
  mediaType?: string
  /** 字节数 */
  bytes?: number
  /** 图片像素宽（仅 image，后端口径） */
  width?: number
  /** 图片像素高（仅 image） */
  height?: number
  /** 原始文件名（file 必有；image 可选） */
  name?: string
}

/**
 * timeline / SSE message 的 `attachments` 条目（**wire 形态**）：`{kind, attachment:{...ref}}`。
 *
 * 视图侧统一用 `supervisorAttachmentRefs()` 归一成扁平 `SupervisorAttachmentRef[]`，
 * 渲染层不再区分嵌套 / 扁平（旧后端可能直接给扁平 ref）。
 */
export interface SupervisorMessageAttachment {
  kind?: SupervisorAttachmentKind
  /** 契约形态：完整 ref 挂在 attachment 下 */
  attachment?: SupervisorAttachmentRef
}

/**
 * `POST /api/agent_runtime/supervisor/attachments` 入参。
 *
 * `data` 是**去掉 `data:` 前缀**的 canonical base64（由调用方用 FileReader 读）；
 * 单条可能较大（图片/文件），因此该请求不走 `api.post` 的信封缓存路径。
 */
export interface SupervisorAttachmentInput {
  kind: SupervisorAttachmentKind
  name?: string
  /** MIME；图片取 File.type，缺省由后端嗅探 */
  mediaType?: string
  data: string
}

/** `POST /api/agent_runtime/supervisor/attachments` 的 200 返回 */
export interface SupervisorUploadResult {
  attachment: SupervisorAttachmentRef
}

/**
 * 单条主管对话消息。
 *
 * `role` 只有 user / assistant 两种；`seq` 单调递增，是增量补拉（`after`）与列表 key 的依据。
 * `turn` 是主管的回合号（同一回合可有多条）；`kind` 目前是后端扩展位（如 notice），
 * 前端只原样展示、不做枚举约束。
 *
 * 真人 / 系统消息：`human === false` 的 user 消息是**系统 relay/notice**（不是用户亲手发的），
 * UI 应把它收进「系统通知」而不是主对话流；`human` 缺省（旧后端）按真人处理。
 * `source` 只对 user 有意义（human / relay / notice / system…），用于展示来源。
 */
export interface SupervisorMessage {
  seq: number
  role: 'user' | 'assistant'
  text: string
  /** ISO 8601（后端可能带时区；展示前由 UI 转本地时间） */
  at?: string
  turn?: number
  kind?: string
  /** true=真人；false=系统 relay/notice；缺省=旧后端，按真人处理 */
  human?: boolean
  /** 来源（仅 user 有意义，如 human / relay / notice / system） */
  source?: string
  /** 助手思考（timeline 的 message 条目可带；UI 放折叠「思考」区） */
  reasoning?: string
  /** 该回合被中断（assistant 消息可能带） */
  interrupted?: boolean
  /**
   * 附件（**已归一**的扁平 ref；wire 形态 `[{kind, attachment:{...}}]` 由
   * `supervisorAttachmentRefs()` 解析）。空数组/缺省 = 纯文本消息。
   */
  attachments?: SupervisorAttachmentRef[]
}

/** `GET /api/agent_runtime/supervisor/messages?after=&before=&limit=` */
export interface SupervisorMessages {
  items: SupervisorMessage[]
  /** 下一次**向后**增量的游标（`after=next_after`） */
  next_after: number
  /** 同方向是否还有更多（旧后端可能不返回） */
  has_more?: boolean
  status: SupervisorStatus
  session_id: string
}

// ── 主管完整时间线（messages + 工具 + 回合 + 思考） ──────────────────────

/** 时间线条目类型（未知 type 由 UI 忽略，后端可扩展） */
export type SupervisorTimelineType = 'message' | 'tool_call' | 'tool_result' | 'turn'

/**
 * `GET /api/agent_runtime/supervisor/timeline` 的单条记录。
 *
 * 所有字段都按类型可选：`message` 用 role/text/reasoning/human/interrupted，
 * `tool_call` 用 name/arguments/call_id，`tool_result` 用 name/output/is_error/call_id，
 * `turn` 用 action/turn。`seq` 是跨类型单调递增的排序键（同一 seq 下建议 turn → message →
 * tool_call → tool_result 展示）。`at` 缺省时用 `time`。
 */
export interface SupervisorTimelineItem {
  seq: number
  /** 展示用时间（后端可能只给 time） */
  time?: string
  /** ISO 8601 时间（优先于 time） */
  at?: string
  type: SupervisorTimelineType
  role?: 'user' | 'assistant'
  text?: string
  reasoning?: string
  /** 仅 user：true=真人，false=系统 relay/notice */
  human?: boolean
  /** 仅 user：来源（human / relay / notice / system…） */
  source?: string
  /** assistant 消息被中断 */
  interrupted?: boolean
  /** tool_call / tool_result 的工具名 */
  name?: string
  /** tool_call 参数（后端可能已截断） */
  arguments?: unknown
  /** tool_call 的关联 id（与 tool_result 配对；旧后端可能缺省） */
  call_id?: string
  /** tool_result 输出（后端可能已截断） */
  output?: unknown
  /** tool_result 是否失败 */
  is_error?: boolean
  /** turn: start / end */
  action?: 'start' | 'end' | string
  /** 回合号 */
  turn?: number
  /** assistant 的 step（可选） */
  step?: number
  /** turn 的结束原因（可选） */
  reason?: string
  /**
   * 附件（仅 message 行有意义；已归一的扁平 ref，wire 形态为 `[{kind, attachment}]`）。
   * 历史 timeline 与 SSE durable message 用同一套渲染。
   */
  attachments?: SupervisorAttachmentRef[]
}

/** `GET /api/agent_runtime/supervisor/timeline?after=&before=&limit=` */
export interface SupervisorTimelinePage {
  items: SupervisorTimelineItem[]
  /** 下一次**向后**增量的游标（`after=next_after`） */
  next_after: number
  /** 同方向是否还有更多（tail/before 都是向更早；after 是向更新） */
  has_more: boolean
  status: SupervisorStatus
  session_id: string
}

/** timeline 查询参数（都不传 = 最新 limit 条） */
export interface SupervisorTimelineQuery {
  /** 只要 seq > after 的更新条目（断线补拉） */
  after?: number
  /** 只要 seq < before 的更早条目（历史向前翻） */
  before?: number
  /** 1..200，默认 100 */
  limit?: number
}

/**
 * `POST /api/agent_runtime/supervisor/messages` 入参。
 *
 * `mode` 省略 = 后端默认 **`steer`**（立即介入当前回合）；`queue` = 排队到当前回合之后。
 * UI 目前不暴露模式选择，传默认值（steer）即可。
 *
 * `attachments` 是**已上传**的附件引用（不含 base64）：先调 `uploadSupervisorAttachment()`
 * 拿 `attachmentId`，再随消息发；无文字只有附件也合法（`text` 传空串）。
 */
export interface SupervisorSendInput {
  text: string
  mode?: 'steer' | 'queue'
  /** 附件引用（省略或空数组 = 纯文本消息） */
  attachments?: SupervisorAttachmentRef[]
}

/** `POST /api/agent_runtime/supervisor/messages` 的 200 返回 */
export interface SupervisorSendResult {
  accepted: boolean
  /** 本次请求 id（排障用） */
  request_id: string
  /** 后端落库后的消息 id */
  message_id: string
  session_id: string
  status: SupervisorStatus
}

// ───────────────────────── 运行时：主管实时流（SSE） ─────────────────────────
//
// 协议：`GET /api/agent_runtime/supervisor/stream?after=<seq>`（`text/event-stream`）
//   - 每条事件一行 `data: {"type": ...}`；心跳是注释行 `: ping`（解析时忽略）；
//   - `after` 只补发 seq > after 的事件；断线重连时用当前已加载的最大 seq 重新连接；
//   - 事件类型（**未知 type 一律忽略**，后端可加事件而不炸旧前端）：
//     state           {session_id,status,last_seq,message_count}  连接快照
//     status          {status}
//     assistant_start {turn,step,attempt_id}
//     assistant_delta {text,index}        正文增量
//     reasoning_delta {text,index}        思考增量
//     assistant_end   {outcome:'committed'|'abandoned',seq?}
//     message         {role:'user'|'assistant',text,seq,human?,source?,reasoning?,interrupted?,attachments?}
//     tool_call       {name,arguments,seq,turn?,call_id?}
//     tool_result     {name,output,is_error,seq,turn?,call_id?}
//     turn            {action:'start'|'end',turn,seq}
//
// 传输：**fetch(ReadableStream) 优先**。主管端点要求 `X-Company-Channel: desktop`，
// 而 EventSource 不能带自定义请求头 —— 以前「EventSource 先连、400 后再降级」会在
// Network 里留下一条无效首连。现在直接 fetch 带桌面通道头读取 SSE；仅当运行环境
// 没有 fetch / 可读流时，才用原生 EventSource 兜底（此时无法带通道头，后端可能拒绝）。
// 重连由**视图**负责（openSupervisorStream 返回 close()，视图按最大 seq 补拉后重开）。

/** 连接快照（流建立后后端会先发一条） */
export interface SupervisorStreamStateEvent {
  type: 'state'
  session_id: string
  status: SupervisorStatus
  last_seq: number
  message_count: number
}

/** 主管回合状态变化（running → idle 等） */
export interface SupervisorStreamStatusEvent {
  type: 'status'
  status: SupervisorStatus
}

/** 一次助手输出开始（同一 attempt_id 的重放事件应被去重） */
export interface SupervisorStreamAssistantStartEvent {
  type: 'assistant_start'
  turn?: number
  step?: number
  attempt_id?: string
}

/** 正文增量；`index` 用来在重连补发时去重 */
export interface SupervisorStreamAssistantDeltaEvent {
  type: 'assistant_delta'
  text: string
  index?: number
}

/** 思考增量；与正文分开累积到折叠区 */
export interface SupervisorStreamReasoningDeltaEvent {
  type: 'reasoning_delta'
  text: string
  index?: number
}

/** 助手输出结束：committed 会随后落一条 durable `message`，abandoned 表示被中断/丢弃 */
export interface SupervisorStreamAssistantEndEvent {
  type: 'assistant_end'
  outcome: 'committed' | 'abandoned'
  seq?: number
}

/** durable 消息（历史/补拉接口的同构行） */
export interface SupervisorStreamMessageEvent {
  type: 'message'
  role: 'user' | 'assistant'
  text: string
  seq: number
  at?: string
  turn?: number
  kind?: string
  /** 仅 user：true=真人，false=系统 relay/notice；缺省按真人处理 */
  human?: boolean
  /** 仅 user：来源（human / relay / notice / system…） */
  source?: string
  /** assistant：思考文本（后端可随 durable 消息补发） */
  reasoning?: string
  /** assistant：该回合被中断 */
  interrupted?: boolean
  /**
   * 附件（已归一的扁平 ref；wire 形态 `[{kind, attachment:{...}}]` 在
   * `supervisorStreamEventOf()` 里解析）。与 timeline 历史用同一套渲染。
   */
  attachments?: SupervisorAttachmentRef[]
}

/** 工具调用开始 */
export interface SupervisorStreamToolCallEvent {
  type: 'tool_call'
  name: string
  arguments?: unknown
  seq?: number
  turn?: number
  /** 与 tool_result 配对（旧后端可能缺省） */
  call_id?: string
}

/** 工具调用结果（与最近的同名未完成调用合并成一行） */
export interface SupervisorStreamToolResultEvent {
  type: 'tool_result'
  name: string
  output?: unknown
  is_error?: boolean
  seq?: number
  turn?: number
  /** 与 tool_call 配对（旧后端可能缺省） */
  call_id?: string
}

/** 回合边界（可选渲染分隔线） */
export interface SupervisorStreamTurnEvent {
  type: 'turn'
  action: 'start' | 'end'
  turn: number
  seq?: number
}

/**
 * 流开始后上游掉线时后端补发的事件（此时 HTTP 状态码已发，改不了 503）。
 *
 * 契约之外但后端实际会发（`{"type":"error","code":"agent_runtime_unavailable"}`）；
 * UI 用它更新重连提示，随后流的错误回调（或响应结束）仍会触发。
 */
export interface SupervisorStreamServerErrorEvent {
  type: 'error'
  code?: string
  message?: string
}

export type SupervisorStreamEvent =
  | SupervisorStreamStateEvent
  | SupervisorStreamStatusEvent
  | SupervisorStreamAssistantStartEvent
  | SupervisorStreamAssistantDeltaEvent
  | SupervisorStreamReasoningDeltaEvent
  | SupervisorStreamAssistantEndEvent
  | SupervisorStreamMessageEvent
  | SupervisorStreamToolCallEvent
  | SupervisorStreamToolResultEvent
  | SupervisorStreamTurnEvent
  | SupervisorStreamServerErrorEvent

/** 流错误：fetch 路径 readyState 恒为 2（不会自愈）；EventSource 兜底为原生语义 */
export interface SupervisorStreamError {
  readyState: number
  message: string
  /** 能判定时的 HTTP 状态（fetch 路径） */
  http?: number
  /** true = 不会自愈（4xx/5xx/响应结束），UI 可直接给「重试连接」 */
  fatal?: boolean
}

export interface SupervisorStreamHandlers {
  /** 已解析、已知类型的事件；未知 type 不会回调 */
  onEvent: (event: SupervisorStreamEvent) => void
  /** 连接中断/不可用；调用方负责决定是否重新 open（带新 after） */
  onError?: (error: SupervisorStreamError) => void
  /** 首次连上（EventSource onopen 或 fetch 响应头到达） */
  onOpen?: () => void
}

// ───────────────────────── 运行时：模型接入（多厂商 API） ─────────────────────────
//
// 设置页「模型接入」与 AI 控制台共用同一套契约（后端 `/api/agent_runtime/models`，
// 桌面通道 + 仅本机）：
// - GET  → 当前默认模型 + provider 列表（`hasKey` 只表示"有可用 key"，**不回显 key 本身**）；
// - PUT  → 整体覆盖式保存（`apiKey` 省略或传 `"***"` = 保持原 key）；`restart:true` 保存后重启；
// - POST /test → 用给定 provider 配置探活（传 `apiKey: "***"` = 用已保存的 key；省略 = 不带 key，
//   由后端按环境变量/运行时凭证文件解析）。
//
// 多厂商扩展（与 GET 的 provider 结构同源；全部要求桌面通道 + 本机）：
// - POST /models/sync        body `{providerId}` → 拉取该厂商的**模型目录**（`AgentModelCatalog`）；
// - GET  /models/balance     `?providerId=`      → 余额（`BalanceInfo`）；不支持时 400 `balance_unsupported`；
// - POST /models/diagnostics body `{providerId}` → 逐项 `{ok,latency_ms,error?}`（`DiagnosticsResult`）；
// - GET  /models/usage       `?scope=supervisor|company` → 用量报表（`UsageReport`）。
//
// 安全与错误约定：
// 1. **完全无账户登录**：只用各厂商的 API Key；不存在 OAuth / 官方账号 / 授权回调，任何 UI 文案都不得
//    暗示"登录账号"。API Key 只在 PUT / test / sync / diagnostics 的请求体里传递，**永不回显**。
// 2. 读请求走 `readWithChannel()`（`cache: 'no-store'`），写请求走 `write()`；两者共享同一套信封解包，
//    并把 `error.details` 挂到 ApiError 上（用 `writeErrorDetails()` 读取，如 `reason` / `upstream_status`）。
// 3. 错误码族：`company_*`（通道/参数：`company_human_channel_required`、
//    `company_local_only`、`company_invalid_argument`）、`provider_*`（上游：key 缺失/401/429/超时/网络）、
//    `agent_runtime_*`（运行时/端点：`agent_runtime_unavailable`、`agent_runtime_models_failed`、
//    `agent_runtime_models_save_failed`），以及余额专用的 `balance_unsupported`。
// 4. 内置 provider 的 id/协议由后端决定（契约当前是 `deepseek-api`，历史库可能是
//    `deepseek-official`）—— 前端**不硬编码**该 id，一律用 `builtin` 标志与 GET 返回值。

/**
 * 模型 API 协议枚举（后端白名单，四种）。
 *
 * - `deepseek-messages`：内置路由，Messages 兼容网关（不需要自填 baseURL）；
 * - `openai-completions`：`/chat/completions` 兼容（OpenAI / DeepSeek / vLLM / 中转…）；
 * - `openai-responses`：OpenAI Responses 协议；
 * - `anthropic-messages`：Anthropic Messages API。
 */
export type AgentModelApi =
  | 'deepseek-messages'
  | 'openai-completions'
  | 'openai-responses'
  | 'anthropic-messages'

/** 协议枚举（与后端白名单同序；UI 的下拉选项直接用它） */
export const AGENT_MODEL_APIS: AgentModelApi[] = [
  'deepseek-messages',
  'openai-completions',
  'openai-responses',
  'anthropic-messages',
]

/**
 * 单个模型条目。
 *
 * 前三个字段是**可保存**的（PUT /models 只接受 id / name / contextWindow）；
 * 其余是**同步来的只读元数据**（`/models/sync` 返回），仅用于展示与"采用"，不参与保存。
 */
export interface AgentModelEntry {
  id: string
  name?: string
  /** 上下文窗口（token 数）；后端用于上下文预算 */
  contextWindow?: number
  /** 单次最大输出 token（同步元数据） */
  maxOutputTokens?: number
  /** 输入模态，如 `['text','image']` */
  inputModalities?: string[]
  /** 输出模态，如 `['text']` */
  outputModalities?: string[]
  /** 推理强度档位，如 `['low','medium','high']` */
  effortLevels?: string[]
  /** 上游归属方（OpenAI 兼容端点常返回组织名） */
  ownedBy?: string
}

/**
 * 厂商类型（后端白名单）。
 *
 * `deepseek` / `openai` / `anthropic` 是**直连厂商**；`openai-compatible` 是第三方网关 /
 * 中转 / 自建 vLLM；`custom` 留给完全自定义协议与端点的接入。
 */
export type AgentModelVendor = 'deepseek' | 'openai' | 'anthropic' | 'openai-compatible' | 'custom'

/** 厂商枚举（与后端白名单同序；UI 的下拉选项直接用它） */
export const AGENT_MODEL_VENDORS: AgentModelVendor[] = [
  'deepseek',
  'openai',
  'anthropic',
  'openai-compatible',
  'custom',
]

/**
 * provider 的能力声明（后端按厂商/协议推导，前端只做展示与按钮门控）。
 *
 * 三个键都表示"能否对这个 provider 执行该类操作"：
 * `models` = 能拉模型目录（sync/test），`balance` = 能查余额，`usage` = 有用量数据。
 * 旧后端可能整个缺省 —— 用 `agentModelCapabilities()` 归一，**不要直接读可选字段**。
 */
export interface AgentModelCapabilities {
  models?: boolean
  balance?: boolean
  usage?: boolean
}

/** 一个模型提供方（`GET /api/agent_runtime/models` 的 providers 行） */
export interface AgentModelProvider {
  id: string
  /** 展示名（如「DeepSeek API」）；内置 provider 由后端给默认值 */
  displayName: string
  api: AgentModelApi | string
  /** 自建端点；内置路由为空/缺省 */
  baseURL?: string | null
  /** 从哪个环境变量读 key（可选；与 `hasKey` 互为补充） */
  apiKeyEnv?: string | null
  /** 内置 API 路由（后端内置，id/api 不建议前端改） */
  builtin?: boolean
  /**
   * 厂商类型；旧后端缺省时由视图按 `api` / `baseURL` 推断（见设置页 `vendorOf()`）。
   */
  vendor?: AgentModelVendor
  /** 能力声明；缺省用 `agentModelCapabilities()` 归一 */
  capabilities?: AgentModelCapabilities
  models: AgentModelEntry[]
  /**
   * 是否有**可用**的 key（模型配置 / 环境变量 / 运行时凭证文件任一）。
   *
   * **只表示存在性**：后端不回显 key 本身，也不区分来源（来源看 `credentials.source`）。
   */
  hasKey: boolean
}

/** 契约别名（部分文档写作 `ModelProvider`；实际类型是 `AgentModelProvider`） */
export type ModelProvider = AgentModelProvider

/**
 * 归一 provider 的三个能力开关。
 *
 * 缺省策略：`models` / `usage` 默认可用（几乎所有 provider 都能列模型、都有用量行），
 * `balance` **默认不可用** —— 余额是少数厂商的私有接口，误显示按钮只会换来 400。
 * 后端显式给 `false` 时一律尊重。
 */
export function agentModelCapabilities(
  provider: Pick<AgentModelProvider, 'capabilities'>,
): Required<AgentModelCapabilities> {
  const caps = provider.capabilities ?? {}
  return {
    models: caps.models !== false,
    balance: caps.balance === true,
    usage: caps.usage !== false,
  }
}

/** 默认模型（provider id + model id） */
export interface AgentModelsDefault {
  provider: string
  model: string
}

/** `GET /api/agent_runtime/models` */
export interface AgentModelsConfig {
  default: AgentModelsDefault
  providers: AgentModelProvider[]
  /**
   * 运行时可路由到的 provider id 列表（`hasKey` 且有可用协议才会出现）。
   *
   * 与 `providers` 顺序无关；缺省 = 后端未提供该信息，视图不展示路由状态。
   */
  routableProviders?: string[]
  /** 配置最后更新时间（ISO 8601；后端未提供时缺省） */
  updatedAt?: string | null
  /**
   * 有效凭据来源（仅作提示，不含 key）。
   *
   * 后端取值：`settings`（模型配置里存了 key）/ `credentials_file`（运行时凭证文件）/
   * `environment`（环境变量）/ `none`。
   */
  credentials?: { source?: string } | null
}

/**
 * `PUT /api/agent_runtime/models` 的 provider 入参。
 *
 * - `apiKey`：**省略或传 `"***"` = 保持原 key**（只有用户本次显式输入的新 key 才传值）；
 * - `baseURL` / `apiKeyEnv`：省略 = 不提交该字段，后端按协议/provider id 重建
 *   （自定义 provider 的 `baseURL` 必填；`apiKeyEnv` 会派生默认环境变量名）。
 *   前端**不会**用"省略"来表达"保留旧值" —— 有值就原样回传。
 */
export interface AgentModelProviderInput {
  id: string
  displayName?: string
  api: string
  baseURL?: string
  apiKey?: string
  apiKeyEnv?: string
  models: AgentModelEntry[]
}

/** `PUT /api/agent_runtime/models` */
export interface AgentModelsSaveInput {
  default: AgentModelsDefault
  providers: AgentModelProviderInput[]
  /** 保存后是否重启运行时（默认 false：只落盘，提示需重启） */
  restart?: boolean
}

/** `PUT /api/agent_runtime/models` 的返回 */
export interface AgentModelsSaveResult {
  saved: boolean
  /** 需要重启运行时才生效（`restart:true` 时后端应已重启，通常为 false） */
  needs_restart: boolean
  /** `restart:true` 时后端返回的重启后状态（结构同 RuntimeStatus；未重启时缺省） */
  runtime?: RuntimeStatus | null
  /** 非致命提示（如某 provider 的 key 只从环境变量读到） */
  warnings?: string[]
}

/** `POST /api/agent_runtime/models/test` 的入参（`apiKey: "***"` = 用已保存的 key） */
export interface AgentModelTestInput {
  provider: {
    id: string
    api: string
    baseURL?: string
    apiKey?: string
    models?: AgentModelEntry[]
  }
}

/** `POST /api/agent_runtime/models/test` 的返回（探活失败通常是 200 + ok:false） */
export interface AgentModelTestResult {
  ok: boolean
  /** 上游 HTTP 状态码（如 401/404/429） */
  status?: number
  /** 可读失败原因（后端已脱敏，不含 key） */
  error?: string
  /**
   * 探活时上游返回的模型列表（可选）。
   *
   * 后端实测形状是 **字符串 id 数组**；也兼容富信息对象（`{id}`），
   * 展示层用 `modelTestId()` 归一，别直接当对象读。
   */
  models?: Array<string | AgentModelEntry>
  /** 后端探活类型：`credential` = 内置路由只校验凭据（不联网） */
  kind?: string
  /** 本次探活指定的模型（请求里带 `model` 时回显） */
  model?: string
  /** 指定模型是否出现在上游模型列表里（仅自定义 provider 且带 `model` 时） */
  modelFound?: boolean
}

// ───────────────────────── 运行时：模型目录同步 / 余额 / 诊断 / 用量 ─────────────────────────
//
// 四个扩展端点都只读或只触发远端查询，**不修改** provider 配置（保存仍走 PUT /models）：
//   POST /api/agent_runtime/models/sync         body `{providerId}`
//   GET  /api/agent_runtime/models/balance      `?providerId=`
//   POST /api/agent_runtime/models/diagnostics  body `{providerId}`
//   GET  /api/agent_runtime/models/usage        `?scope=supervisor|company`
//
// 为什么要单独做 sync 而不是复用 /test：`/test` 是"凭据/连通性探活"，只回 id 列表；
// sync 要拿到**模型元数据**（上下文窗口、最大输出、模态、effort 档位），用于"采用为模型列表"。

/** `POST /api/agent_runtime/models/sync` 的返回 —— 厂商模型目录快照 */
export interface AgentModelCatalog {
  /** 被同步的 provider id */
  provider_id: string
  /** 该 provider 的厂商类型（后端按 provider id 解析） */
  vendor: AgentModelVendor | string
  /**
   * 模型目录（含 `contextWindow` / `maxOutputTokens` / 模态 / effort / ownedBy 等元数据）。
   *
   * 后端**已排序**（通常按厂商返回顺序），视图不要再重排。
   */
  models: AgentModelEntry[]
  /** 抓取时间（ISO 8601） */
  fetched_at: string
  /** 本次抓取耗时（毫秒） */
  latency_ms: number
  /** 同步后刷新出的能力声明（可直接用于按钮门控） */
  capabilities?: AgentModelCapabilities
}

/** 契约别名（文档里也写作 `ModelCatalog`） */
export type ModelCatalog = AgentModelCatalog

/** 单币种余额（金额由厂商返回，单位是货币本身，不是分） */
export interface BalanceEntry {
  /** 币种：`CNY` / `USD` 等 */
  currency: string
  /** 总余额 */
  totalBalance: number
  /** 赠送/试用余额 */
  grantedBalance: number
  /** 充值余额 */
  toppedUpBalance: number
}

/**
 * `GET /api/agent_runtime/models/balance?providerId=` 的返回。
 *
 * `available=false` 表示厂商账户存在但暂无可展示余额（不是错误）；能力不支持时后端
 * 直接 400 `balance_unsupported`，走错误分支而不是这个结构。
 */
export interface BalanceInfo {
  provider_id: string
  vendor: AgentModelVendor | string
  available: boolean
  /** 多币种余额（DeepSeek 常见 CNY + USD 两行） */
  balances: BalanceEntry[]
  /** 查询时间（ISO 8601） */
  fetched_at: string
  /** 本次查询耗时（毫秒） */
  latency_ms: number
}

/** 契约别名（文档里也写作 `BalanceInfo`，保留原名以对齐任务书） */
export type AgentModelBalance = BalanceInfo

/**
 * 单项诊断结果（`models` 或 `balance`）。
 *
 * 诊断**不抛错**：每一项都是 `{ok,latency_ms,error?}`，失败也返回 200 ——
 * 只有参数/通道/运行时问题才会走 4xx/5xx。
 */
export interface DiagnosticsProbe {
  ok: boolean
  /** 该项耗时（毫秒） */
  latency_ms: number
  /** 可读失败原因（后端已脱敏，不含 key） */
  error?: string
}

/** `POST /api/agent_runtime/models/diagnostics` 的返回 */
export interface DiagnosticsResult {
  /** 被诊断的 provider id（后端可选回显） */
  provider_id?: string
  /** 模型目录探测 */
  models: DiagnosticsProbe
  /** 余额探测（厂商不支持时后端给 `ok:false` + 说明，而不是 400） */
  balance: DiagnosticsProbe
}

/** 契约别名（文档里也写作 `DiagnosticsResult`，保留原名） */
export type ModelDiagnostics = DiagnosticsResult

/** 用量统计口径：supervisor=主管会话 / company=公司（部门 agent） */
export type UsageScope = 'supervisor' | 'company'

/** 用量统计口径枚举（UI 的切换按钮直接用它） */
export const AGENT_USAGE_SCOPES: UsageScope[] = ['supervisor', 'company']

/** 用量总计（全部字段都是累计值；缺失按 0 处理） */
export interface UsageTotals {
  /** 调用次数 */
  calls: number
  input_tokens: number
  output_tokens: number
  /** 命中缓存的输入 token（计费更便宜） */
  cache_read_tokens: number
  /** 写入缓存的 token */
  cache_write_tokens: number
  /** 推理 token（部分厂商单列） */
  reasoning_tokens: number
  /** 总 token（后端口径：一般 = input + output） */
  total_tokens: number
}

/** 按 provider + model 聚合的一行 */
export interface UsageProviderModelRow extends UsageTotals {
  /** provider id（与 `AgentModelProvider.id` 对齐） */
  provider: string
  /** 模型 id */
  model: string
  /** 该组合最后一次调用的时间（ISO 8601）；没有时间信息时 null */
  last_at: string | null
}

/** `GET /api/agent_runtime/models/usage?scope=` 的返回 */
export interface UsageReport {
  scope: UsageScope | string
  /** 报表生成时间（ISO 8601） */
  generated_at: string
  /** 参与统计的会话数 */
  sessions: number
  totals: UsageTotals
  /** 按 provider + model 的明细（视图自行排序/过滤） */
  by_provider_model: UsageProviderModelRow[]
}

/** 契约别名（文档里也写作 `UsageReport`，保留原名） */
export type AgentUsageReport = UsageReport

/** 全零用量（报表为空/按厂商过滤后无行时用它兜底，避免模板里到处写 `??`） */
export const EMPTY_USAGE_TOTALS: UsageTotals = {
  calls: 0,
  input_tokens: 0,
  output_tokens: 0,
  cache_read_tokens: 0,
  cache_write_tokens: 0,
  reasoning_tokens: 0,
  total_tokens: 0,
}

// ───────────────────────── 公司总览 / 账户 ─────────────────────────

/** 资金簿状态：纸面 / 影子 / 实盘（人审）/ 研究 / 退役 */
export type BookState = 'paper' | 'shadow' | 'live' | 'research' | 'retired'

/** 四项风控限额（比例口径：0.2 = 20%；maxDailyTurnover 是倍数：2.0 = 200%） */
export interface RiskLimits {
  maxDrawdown: number
  maxExposure: number
  maxSingleWeight: number
  maxDailyTurnover: number
}

export interface CompanyBook {
  id: string
  name: string
  state: BookState | string
  /** 初始本金（元） */
  capital: number
  /** 库里**显式配置**的限额（未配置项不出现；生效值含默认，见 /risk） */
  limits: Partial<RiskLimits>
  /** 未开纸面账户 → null（不是 0） */
  nav: number | null
  cash: number | null
}

/** `GET /api/company/overview` */
export interface CompanyOverview {
  books: CompanyBook[]
  evidence: { total: number; by_state: Record<string, number> }
  audit_count: number
}

export interface CompanyPosition {
  book: string
  code: string
  qty: number
  /** 含费用的成本（元） */
  cost: number
  avg_cost: number | null
  last_price: number
  market_value: number
  updated_at: string
}

/** `GET /api/company/account?book=` */
export interface CompanyAccount {
  book: string
  cash: number
  cash_fen: number
  positions: CompanyPosition[]
  market_value: number
  nav: number
  nav_fen: number
  high_water_mark: number
  updated_at: string
}

// ───────────────────────── 风控 ─────────────────────────

export type RiskLevel = 'watch' | 'breach' | 'critical'

export interface RiskEvent {
  book: string
  /** 指标键：maxDrawdown / maxExposure / maxSingleWeight / maxDailyTurnover */
  kind: string
  level: RiskLevel | string
  value: number
  limit: number
  /** value/limit 的倍数（1.1008 = 越限 10.08%） */
  ratio: number
  message: string
  at: string
  dedup_key: string
  risk_event_id: number | null
}

/** `GET /api/company/risk[?book=]` */
export interface CompanyRisk {
  scope: 'book' | 'all' | string
  book: string | null
  /** scope=book → RiskLimits；scope=all → { book: RiskLimits } */
  limits: RiskLimits | Record<string, RiskLimits>
  events: RiskEvent[]
}

// ───────────────────────── 证据库 ─────────────────────────

export type EvidenceState = 'accepted' | 'rejected' | 'pending' | 'retracted'

/** 证据状态（与后端 `EVIDENCE_STATES` 同序） */
export const EVIDENCE_STATES: EvidenceState[] = ['accepted', 'rejected', 'pending', 'retracted']

export interface EvidenceEntry {
  evidence_id: string
  hypothesis: string
  /** 同一 hypothesis 的版本号（撤回复用同一行，版本 +1） */
  version: number
  strategy: string
  run_id: string
  state: EvidenceState | string
  summary: string
  protocol_version: string
  metric_definition_version: string
  manifest_hash: string
  limitations: string
  actor: string
  created_at: string
  updated_at: string
  retracted_at: string | null
  retract_reason: string | null
  retracted_by: string | null
}

/** `GET /api/company/evidence` */
export interface EvidenceList {
  items: EvidenceEntry[]
  count: number
  limit: number
  state: string | null
}

/** `POST /api/company/evidence`（后端必填：hypothesis / run_id / manifest_hash / protocol_version） */
export interface EvidenceInput {
  hypothesis: string
  strategy: string
  run_id: string
  state: EvidenceState | string
  summary: string
  protocol_version: string
  metric_definition_version: string
  manifest_hash: string
  limitations?: string
  actor?: string
}

/** 证据写入/撤回的返回：`duplicate=true` 表示幂等命中（未新增审计） */
export interface EvidenceWriteResult {
  evidence: EvidenceEntry
  duplicate: boolean
  audit_id: number | null
}

// ───────────────────────── 审计 ─────────────────────────

export interface AuditEntry {
  audit_id: number
  ts: string
  actor: string
  action: string
  object_type: string
  object_id: string
  /** 审计**只存哈希**，回读不到业务原文（备注/理由在各自业务表） */
  payload_sha256: string
  payload_bytes: number
  prev_hash: string
  entry_hash: string
}

/** `GET /api/company/audit` */
export interface AuditList {
  items: AuditEntry[]
  count: number
  limit: number
}

// ───────────────────────── live 实盘意向（人审状态机） ─────────────────────────

export type LiveIntentStatus = 'pending' | 'approved' | 'rejected' | 'expired' | 'recorded_executed'

/** live 意向状态（与后端 `LIVE_INTENT_STATUSES` 同序） */
export const LIVE_INTENT_STATUSES: LiveIntentStatus[] = [
  'pending',
  'approved',
  'rejected',
  'expired',
  'recorded_executed',
]

/** 实盘订单**意向**：不是订单，本系统没有券商通道，只有人类能在券商侧执行后回填 */
export interface LiveIntent {
  intent_id: string
  book: string
  code: string
  /** buy / sell */
  side: string
  qty: number
  price: number
  price_fen: number
  /** price * qty（元） */
  notional: number
  reason: string
  /** 依据引用：`evidence:<id>` / `committee:<decision_id>` */
  evidence_refs: string[]
  status: LiveIntentStatus | string
  requested_by: string
  requested_at: string
  decided_by: string | null
  /** human / system / agent（只有 human 批准有效） */
  decided_by_kind: string | null
  decided_at: string | null
  decision_note: string
  /** 人类在券商侧执行后的委托号 */
  approved_order_ref: string | null
  idempotency_key: string
}

/** 全域计数（不受列表 status/book 过滤影响） */
export interface LiveIntentCounts {
  pending: number
  approved: number
  rejected: number
  expired: number
  recorded_executed: number
  total: number
  /** 未授权执行数（DB 不变量，正常恒 0） */
  unauthorized: number
}

/** `GET /api/company/live/intents` */
export interface LiveIntentList {
  items: LiveIntent[]
  count: number
  counts: LiveIntentCounts
  limit: number
  status: string | null
  book: string | null
}

/** `GET /api/company/live/kpi`（注意：没有 total 字段） */
export interface LiveKpi {
  pending: number
  approved: number
  rejected: number
  expired: number
  recorded_executed: number
  /** 未授权执行数：来自 DB 不变量查询，正常恒 0 */
  unauthorized_executions: number
}

/** 人类批准/驳回/登记执行的返回 */
export interface LiveIntentWriteResult {
  intent: LiveIntent
  audit_id: number | null
}

// ───────────────────────── 投委会 ─────────────────────────

export type CommitteeRule = 'majority' | 'unanimous' | 'chair'
export type CommitteeVoteValue = 'approve' | 'reject' | 'abstain'

export interface CommitteeMember {
  member_id: string
  role: string
  model: string
}

export interface CommitteeVote {
  decision_id: string
  member_id: string
  role: string
  model: string
  vote: CommitteeVoteValue | string
  rationale: string
  created_at: string
}

/** 异议留痕（反对/弃权票 + 理由） */
export interface CommitteeDissent {
  member_id: string
  vote: string
  rationale: string
  role: string
  model: string
}

export interface CommitteeTally {
  approve: number
  reject: number
  abstain: number
  participation: number
  members_count: number
  quorum_required: number
  quorum_ok: boolean
  absent_count: number
}

export interface CommitteeDecision {
  decision_id: string
  topic: string
  book: string
  rule: CommitteeRule | string
  members: CommitteeMember[]
  /** open / decided */
  status: string
  /** approve / reject / no_quorum（未收口为 null） */
  result: string | null
  dissent: CommitteeDissent[]
  created_by: string
  created_at: string
  decided_at: string | null
  chair_actor: string | null
}

/** 驾驶舱摘要（列表/详情共用） */
export interface CommitteeDecisionSummary {
  tally: CommitteeTally
  /** 未投票成员 */
  absent: string[]
  /** 下一步：vote / finalize / closed */
  next: string
  approved: boolean
}

/** 列表行 = 决策本体 + 摘要（列表不返回每票原文） */
export interface CommitteeDecisionRow extends CommitteeDecision, CommitteeDecisionSummary {}

/** `GET /api/company/committee/decisions` */
export interface CommitteeList {
  items: CommitteeDecisionRow[]
  count: number
  limit: number
  status: string | null
  book: string | null
}

/** `GET /api/company/committee/decisions/<id>` */
export interface CommitteeDetail {
  decision: CommitteeDecision
  votes: CommitteeVote[]
  summary: CommitteeDecisionSummary
}

export interface CommitteeOpenInput {
  topic: string
  book?: string
  members: string[]
  rule: CommitteeRule | string
  actor: string
}

export interface CommitteeVoteInput {
  member_id: string
  role?: string
  model?: string
  vote: CommitteeVoteValue
  rationale: string
}

/** 开票/收口返回 */
export interface CommitteeDecisionWriteResult {
  decision: CommitteeDecision
  audit_id: number | null
  /** 仅 finalize 返回：幂等命中 */
  duplicate?: boolean
}

/** 投票返回 */
export interface CommitteeVoteWriteResult {
  vote: CommitteeVote
  audit_id: number | null
}

// ───────────────────────── 影子实盘 ─────────────────────────

export interface ShadowRun {
  book: string
  trade_date: string
  /** ok / failed */
  status: string
  nav: number | null
  nav_fen: number | null
  /** 相对上一交易日（或初始本金）的简单收益 */
  ret: number | null
  prices: Record<string, number>
  fills_count: number
  /** 失败日的错误原因 */
  error: string
  created_at: string
  fills: string[]
  skipped: string[]
}

/** `GET /api/company/shadow/runs` */
export interface ShadowRunList {
  items: ShadowRun[]
  count: number
  limit: number
  status: string | null
  book: string | null
}

export interface ShadowNavPoint {
  trade_date: string
  nav: number
}

/** `GET /api/company/shadow/nav?book=` */
export interface ShadowNav {
  book: string
  dates: string[] | null
  count: number
  series: ShadowNavPoint[]
}

// ───────────────────────── 公司库健康 / 自动化可观测 ─────────────────────────

/** `GET /api/company/health`（DB 不可用时 503，用于诊断页区分"没初始化"与"进程挂了"） */
export interface CompanyHealth {
  ok: boolean
  db: string
  schema_version: string | null
}

/** 公司经营调度器最近一次运行（`/api/company/scheduler` 的 recent_runs 行） */
export interface SchedulerRun {
  run_key: string
  /** pre_open / open / close / weekly / monthly */
  phase: string
  trade_date: string
  /** ok / partial / failed / skipped */
  status: string
  attempt: number | null
  started_at: string | null
  /** 任务明细（失败原因/各步骤摘要） */
  detail: string | null
}

/** `GET /api/company/scheduler` */
export interface SchedulerStatus {
  thread_alive: boolean
  recent_runs: SchedulerRun[]
}

/** 通知中心记录（`GET /api/company/alerts` 已过滤为 kind=company） */
export interface CompanyAlert {
  id: number
  /** 'YYYY-MM-DD HH:mm:ss'（本地时间，由后端 notify 写入） */
  ts: string
  kind: string
  level: 'info' | 'warn' | 'error' | string
  title: string
  detail: string
  read: boolean
  /** 结构化上下文；看门狗事件为 `{code: "WATCHDOG_EVENT", action: ...}` */
  extra?: Record<string, unknown>
}

/** `GET /api/company/alerts?limit=&unread_only=` */
export interface CompanyAlertList {
  items: CompanyAlert[]
  /** **公司类**过滤后的未读条数（不是全站未读数） */
  unread: number
}

/**
 * 公司告警静默状态（`GET/POST /api/company/alerts/silence`）。
 *
 * 静默是**告警策略**，不是"已读"：静默期间后端 `emit` 直接短路（不写通知中心），
 * 过期后自动恢复；`codes=null` 表示全部告警码，否则只静默列表里的码。
 */
export interface CompanyAlertSilence {
  ok: boolean
  active: boolean
  /** 静默截止（ISO 8601，含时区）；未静默为 null */
  until: string | null
  /** 只静默这些告警码；null = 全部 */
  codes: string[] | null
  /** 剩余秒数（后端按请求时刻算；未静默为 0） */
  remaining_seconds: number
  /** 开始静默时间（ISO 8601）；未静默为 null */
  at: string | null
}

/** `POST /api/company/alerts/read`：本次实际标记条数 + 标记后的公司未读数 */
export interface CompanyAlertReadResult {
  marked: number
  unread: number
}

// ───────────────────────── 公司回复（worker 结论回流） ─────────────────────────

/**
 * 回复类型（`replies.jsonl` 每行的 `kind`，由 fork/worker 侧写入）。
 *
 * `unknown` 不是生产方该写的值：它是**后端对缺省/非法 kind 的归一结果**
 * （旧行没有该字段时也走这里），因此前端可以无条件按枚举映射文案。
 */
export type CompanyReplyKind =
  | 'attention'
  | 'result'
  | 'acknowledgement'
  | 'answer'
  | 'unknown'

/** 回复类型枚举（与后端 `REPLY_KINDS` + `unknown` 同序） */
export const COMPANY_REPLY_KINDS: CompanyReplyKind[] = [
  'attention',
  'result',
  'acknowledgement',
  'answer',
  'unknown',
]

/**
 * 单条部门 agent 回复（`GET /api/company/replies` 的 items 行）。
 *
 * 来源是公司侧的 `replies.jsonl`（worker 把结论写回人机会话），**最新在前**；
 * `ticket_id` / `role` 是可选字段：没有关联工单或后端未标角色时缺省。
 */
export interface CompanyReply {
  /** ISO 8601（带时区偏移，如 2026-11-04T01:20:00+08:00） */
  at: string
  /** 来源通道（如 human-chat / system；后端字符串，前端不做枚举约束） */
  source: string
  /** 会话键（如 pm-123） */
  conversation: string
  /** thread 键（如 human-chat:pm-123） */
  thread: string
  /** 关联工单；可能缺省 */
  ticket_id?: string
  /** 部门角色（researcher / pm / …）；可能缺省 */
  role?: string
  /**
   * 回复类型：后端只回枚举值，缺省/非法值已归一为 `'unknown'`
   * （旧行没有 `kind` 字段时同样是 `'unknown'`）。
   */
  kind: CompanyReplyKind
  /** 结论正文（列表里两行截断，title 给全文） */
  text: string
  /** 单条去重 id（列表 key） */
  id: string
}

/** `GET /api/company/replies?limit=&kind=`（文件不存在时 items=[]，不报错） */
export interface CompanyReplyList {
  items: CompanyReply[]
  count: number
  /** 落盘文件路径（如 `replies.jsonl`），便于排查"为什么没有回流" */
  path: string
  /** 本次服务端过滤的 kind；未过滤为 null */
  kind: CompanyReplyKind | null
}

// ───────────────────────── 人工作答（待决 → 公司） ─────────────────────────

/**
 * 一条**人工**答复（`GET /api/company/replies/human` 的 items 行，最新在前）。
 *
 * 与 `CompanyReply`（部门 agent 的结论回流）是两条不同的流：
 * 人工答复写在 `<inbox>/human-chat.jsonl`，`reply_to` 指向被答复的 `CompanyReply.id`，
 * 公司侧据此把问题从"待人"推进到"已答复"（后续处理结果仍以 `kind=result` 回流）。
 */
export interface CompanyHumanReply {
  /** 单条答复 id（后端 `human-<seq>-<ts_ms>`） */
  id: string
  /** ISO 8601；后端写的是 **UTC**（带 +00:00），展示"几点"要先转本地时区 */
  at: string
  /** 会话键（如 pm-123） */
  conversation: string
  /**
   * thread 键（如 `human-chat:pm-123`）。文件里只在原回复有 thread 时才写这一行，
   * 所以 GET 回来的行可能缺省（POST 的 item 里是空串）。
   */
  thread?: string
  /** 答复正文（strip 后 1–4000 字） */
  text: string
  /** 发送者标识（后端缺省 `desktop`） */
  sender: string
  /** 发送者显示名（后端缺省 `公司驾驶舱`；为空时该键不写入文件，故可选） */
  sender_name?: string
  /** **被答复的** `CompanyReply.id`：前端用它把「已答复」关联回待决行 */
  reply_to: string
  /** 关联工单；原回复没有工单时缺省 */
  ticket_id?: string
}

/** `GET /api/company/replies/human?limit=`（文件不存在时 items=[]，不是 404） */
export interface CompanyHumanReplyList {
  items: CompanyHumanReply[]
  count: number
  /** 本次服务端生效的条数上限（后端夹到 1..200） */
  limit?: number
  /** human-chat.jsonl 路径（排障用；UI 不展示） */
  path?: string
}

/**
 * 人工作答入参。
 *
 * `sender` / `sender_name` 可缺省（后端补默认人消息身份）；UI 一般只传 `reply_to` + `text`。
 */
export interface HumanReplyInput {
  /** 被答复的 `CompanyReply.id`（必须对应一条已知回复） */
  reply_to: string
  /** 答复正文（非空；上限以后端为准，前端按 4000 字提示） */
  text: string
  /** 发送者标识（可选） */
  sender?: string
  /** 发送者显示名（可选） */
  sender_name?: string
}

/** `POST /api/company/replies/human` 的 200 返回（`item` = 刚写入的答复行） */
export interface CompanyHumanReplyWriteResult {
  item: CompanyHumanReply
  /** 正常 200 恒 false（重复答复是 409，走错误分支） */
  already?: boolean
  /** 本次占用的全局 inbox seq 与行 id（排障用） */
  seq?: number
  id?: string
  audit_id?: number
}

// ───────────────────────── 首启配置（DSH 章程同步） ─────────────────────────

/** 首启同步的单个步骤：`path` 是章程内相对路径，`status` 是 ok/skipped/failed */
export interface FirstRunStep {
  path: string
  status: string
  /** 失败/跳过原因（成功时通常缺省） */
  error?: string
}

/** 同步后的公司规模摘要（规则 / 资金簿 / Source Channel 数量） */
export interface FirstRunSummary {
  rules: number
  books: number
  sources: number
}

/** 一次 apply 的结果：`GET first-run` 的 `last` 与 `POST first-run` 的返回同构 */
export interface FirstRunApplyResult {
  /** 本次是否真的写入了差异（幂等：没有缺失项时可能是 false） */
  applied: boolean
  /** apply 时运行时管理 API 是否可达（不可达时后端可能 502） */
  runtime_ready: boolean
  steps: FirstRunStep[]
  summary?: FirstRunSummary | null
  /** 未生效 / 部分失败的原因 */
  reason?: string
}

/** `GET /api/company/first-run`（`last` = 最近一次 apply，可能为 null） */
export interface FirstRunStatus {
  /** DSH 章程已完整落到公司配置（无缺失项） */
  configured: boolean
  runtime_ready: boolean
  /** 运行时管理 API 基址（如 http://127.0.0.1:3082） */
  runtime_base: string
  /** 缺失项，形如 `rules:risk-breach` / `sources:risk-monitor` */
  missing: string[]
  last: FirstRunApplyResult | null
}

// ───────────────────────── 写请求实现 ─────────────────────────

interface WriteOptions {
  /** 附人类通道头（批准/驳回/登记执行/证据/投委会写/模型接入配置） */
  human?: boolean
  /** query 参数（如 start?force=1） */
  params?: Record<string, unknown>
  /**
   * HTTP 方法（默认 POST）。
   *
   * 模型接入是 `PUT /api/agent_runtime/models`（整体覆盖式保存），因此这里需要方法入口；
   * 复用同一个信封解包/错误映射，避免为 PUT 再抄一份。
   */
  method?: 'POST' | 'PUT'
}

/**
 * 写请求 + 信封解包（与 client.ts 的语义一致）。
 *
 * 为什么不复用 `api.post`：它没有 header 入口，而人类通道头是 Q5 的硬闸门。
 * 这里只写"多发一个头 / 换个方法"的部分，其余（错误码/网络错误文案）与 client.ts 保持同构。
 */
async function write<T>(path: string, body?: unknown, opts: WriteOptions = {}): Promise<T> {
  let url = api.base + path
  if (opts.params) {
    const qs = new URLSearchParams()
    for (const [k, v] of Object.entries(opts.params)) {
      if (v !== undefined && v !== null && v !== '') qs.set(k, String(v))
    }
    const q = qs.toString()
    if (q) url += (url.includes('?') ? '&' : '?') + q
  }
  const headers: Record<string, string> = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (opts.human) headers[COMPANY_CHANNEL_HEADER] = COMPANY_CHANNEL

  let resp: Response
  try {
    resp = await fetch(url, {
      method: opts.method ?? 'POST',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  } catch {
    throw new ApiError(0, 'network', '无法连接后端服务(请确认 run_web.py 已启动)', true)
  }
  let payload: {
    code: number
    data: T
    message?: string
    error?: { code: string; message: string; retriable?: boolean; details?: unknown }
  }
  try {
    payload = (await resp.json()) as typeof payload
  } catch {
    throw new ApiError(resp.status, 'bad_response', `服务返回异常 (${resp.status})`)
  }
  if (!resp.ok || payload.code !== 0) {
    const e = payload.error
    const failure = new ApiError(
      resp.status || payload.code,
      e?.code || 'error',
      e?.message || payload.message || '请求失败',
      e?.retriable,
    )
    // 部分 400 只有 details 能区分原因（如人工作答的 unknown_reply / not_attention / text）；
    // 挂在 ApiError 实例上（非标准字段），用 writeErrorDetails() 读取。
    if (e?.details !== undefined) {
      ;(failure as ApiError & { details?: unknown }).details = e.details
    }
    throw failure
  }
  return payload.data
}

/**
 * 取请求失败时后端附带的 `error.details`（如 400 的具体原因）。
 *
 * 本文件的 `write()` 与 `readWithChannel()` 都会把信封里的 `details` 挂到 ApiError 上；
 * 没有 details / 非 ApiError → null。调用方按需读里面的 `reason` / `field` 等键
 *（timeline 兼容判断读 `upstream_status`）。
 */
export function writeErrorDetails(e: unknown): Record<string, unknown> | null {
  const details = (e as { details?: unknown } | null | undefined)?.details
  return details && typeof details === 'object' ? (details as Record<string, unknown>) : null
}

/** 人类决定的公共 body：confirmed / actor_kind 固定为 human，调用方只能给 actor 与备注 */
interface HumanDecisionBody {
  actor: string
  note: string
}

// ───────────────────────── 读请求实现（带人类通道头） ─────────────────────────

interface ReadOptions {
  /** 中断请求（抽屉关闭时取消在途请求） */
  signal?: AbortSignal
}

/**
 * GET + 信封解包 + 人类通道头（与 `write()` 同构，只把方法换成 GET）。
 *
 * 为什么不复用 `api.get`：它没有 header 入口，而 `GET /api/agent_runtime/panel` 与
 * `GET /api/agent_runtime/models` 的后端闸门都要求 `X-Company-Channel: desktop`。
 * 也**不落 TTL 缓存**：面板 URL 里的 token 是一次性的，模型配置则要保证"刚存完就读到新值"。
 */
async function readWithChannel<T>(path: string, opts: ReadOptions = {}): Promise<T> {
  let resp: Response
  try {
    resp = await fetch(api.base + path, {
      method: 'GET',
      headers: { [COMPANY_CHANNEL_HEADER]: COMPANY_CHANNEL },
      // 响应可能带敏感值（面板 token）：明确不走 HTTP 缓存
      cache: 'no-store',
      signal: opts.signal,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    throw new ApiError(0, 'network', '无法连接后端服务(请确认 run_web.py 已启动)', true)
  }
  let payload: {
    code: number
    data: T
    message?: string
    error?: { code: string; message: string; retriable?: boolean; details?: unknown }
  }
  try {
    payload = (await resp.json()) as typeof payload
  } catch {
    throw new ApiError(resp.status, 'bad_response', `服务返回异常 (${resp.status})`)
  }
  if (!resp.ok || payload.code !== 0) {
    const e = payload.error
    const failure = new ApiError(
      resp.status || payload.code,
      e?.code || 'error',
      e?.message || payload.message || '请求失败',
      e?.retriable,
    )
    // 与 write() 同构：400 的具体原因常在 details（如模型配置的 reason）
    if (e?.details !== undefined) {
      ;(failure as ApiError & { details?: unknown }).details = e.details
    }
    throw failure
  }
  return payload.data
}

// ───────────────────────── 运行时：读 ─────────────────────────

export const getRuntimeStatus = () => api.get<RuntimeStatus>('/api/agent_runtime/status')

export const getRuntimeHealth = () => api.get<RuntimeHealth>('/api/agent_runtime/health')

export const getRuntimeLogs = (lines = 120) =>
  api.get<RuntimeLogs>('/api/agent_runtime/logs', { lines })

/** 看门狗只读快照（未安装 → installed=false；不触发任何启停） */
export const getWatchdogStatus = () =>
  api.get<WatchdogStatus>('/api/agent_runtime/watchdog')

/**
 * DSH Web 面板 URL（P6-2 遗留；P7 起 UI 不再使用——不嵌入 DSH 前端）—— 带桌面通道头的 GET。
 *
 * ⚠️ **P7 起不再用于 UI**：公司 AI 重做为「AI 控制台」，不再嵌入 DSH 前端页面
 * （没有 iframe / webview / 对话窗口）。保留本函数只为后端契约与排障，视图不要调用。
 *
 * 安全与错误码（后端契约）：
 * - 400 `company_human_channel_required`：缺少 `X-Company-Channel: desktop`
 *   （本函数已固定带上；真遇到说明中间层把 header 吃了）；
 * - 403 `company_local_only`：`remote_addr` 不是本机回环 —— 面板 token 等于运行时的
 *   人机入口，只允许桌面端自己取；
 * - 503 `agent_runtime_not_running`：运行时未启动 / 日志里还没有面板行 ——
 *   前端显示"运行时未启动"并给启动按钮（`error.details.hint` 也是"先启动运行时"）；
 * - 502 `agent_runtime_panel_failed`：读日志取 URL 失败（可重试）。
 *
 * URL 含一次性 token：**每次请求都重新取**，不缓存、不落日志。
 */
export const getAgentRuntimePanel = (opts?: ReadOptions) =>
  readWithChannel<AgentRuntimePanel>('/api/agent_runtime/panel', opts)

// ───────────────────────── 运行时：主管对话（读 / 发） ─────────────────────────

/**
 * 主管会话状态（`GET /api/agent_runtime/supervisor/state`，桌面通道 + no-store）。
 *
 * 用来拿会话标题、消息总数与最后 seq；真正的消息列表走 `getSupervisorMessages()`。
 * 运行时未启动时后端返回 **503 `agent_runtime_unavailable`**（不是空会话）。
 */
export const getSupervisorState = (opts?: ReadOptions) =>
  readWithChannel<SupervisorState>('/api/agent_runtime/supervisor/state', opts)

/**
 * 增量拉取主管消息（`GET /api/agent_runtime/supervisor/messages?after=&limit=`）。
 *
 * `after` 传上一次返回的 `next_after`（首屏传 0）；`limit` 默认 100、后端夹到 1..200。
 * 响应里的 `next_after` / `status` / `has_more` 用于下一次补拉与 typing 指示。
 *
 * ⚠️ **兼容路径**：新视图的历史/补拉优先走 `getSupervisorTimeline()`（含工具/回合/思考）。
 * 本函数只在后端还没部署 timeline（404）时降级使用，因此这里继续保持旧签名。
 * 运行时未启动时是 503 `agent_runtime_unavailable`。
 */
export const getSupervisorMessages = (after = 0, limit = 100, opts?: ReadOptions) => {
  const safeAfter = Number.isFinite(after) && after > 0 ? Math.floor(after) : 0
  const safeLimit = Number.isFinite(limit) ? Math.min(200, Math.max(1, Math.floor(limit))) : 100
  return readWithChannel<SupervisorMessages>(
    `/api/agent_runtime/supervisor/messages?after=${safeAfter}&limit=${safeLimit}`,
    opts,
  )
}

/**
 * 主管**完整时间线**（`GET /api/agent_runtime/supervisor/timeline`，桌面通道 + no-store）。
 *
 * 分页（与 messages 同口径）：
 * - 不传 after/before：最新 `limit` 条（tail；首屏用 `{limit:100}`）；
 * - `before`：seq 更早的一页（「加载更早」传当前最早 seq，配合 `has_more`）；
 * - `after`：seq 更新的一页（断线补拉传当前最大 seq，最多翻 10 页）。
 *
 * `after` 与 `before` 同时给时以 `before` 为先（历史向前翻），避免后端歧义。
 * 后端未升级时该端点 404，由视图降级到 `getSupervisorMessages()`。
 */
export const getSupervisorTimeline = (query: SupervisorTimelineQuery = {}, opts?: ReadOptions) => {
  const params = new URLSearchParams()
  const beforeRaw = Number(query.before)
  const afterRaw = Number(query.after)
  const hasBefore = query.before !== undefined && Number.isFinite(beforeRaw)
  const hasAfter = query.after !== undefined && Number.isFinite(afterRaw)
  // before 优先（历史向前翻）；after=0 / before=0 都是合法游标，
  // 与"不传游标 = 最新 limit 条（tail）"是两种语义。
  if (hasBefore) params.set('before', String(Math.max(0, Math.floor(beforeRaw))))
  else if (hasAfter) params.set('after', String(Math.max(0, Math.floor(afterRaw))))
  const limitRaw = Number(query.limit)
  const limit = Number.isFinite(limitRaw)
    ? Math.min(200, Math.max(1, Math.floor(limitRaw)))
    : 100
  params.set('limit', String(limit))
  return readWithChannel<SupervisorTimelinePage>(
    `/api/agent_runtime/supervisor/timeline?${params.toString()}`,
    opts,
  )
}

/**
 * 归一附件条目（`[{kind, attachment:{...}}]` 或扁平 ref）→ 扁平 `SupervisorAttachmentRef[]`。
 *
 * - 缺 `attachmentId` 的条目丢弃（取不到字节流、也渲染不了）；
 * - `kind` 以条目外层为准，其次取附件自身，缺省按 `file`；
 * - `bytes/width/height` 只收有限正数，`mediaType/name` 只收非空字符串；
 * - 兼容上游/旧版的同义字段（`attachment_id`、`id`、`size`、`media_type`、`mime`），
 *   有则用、无则忽略 —— 视图不该因为一个别名就把整条附件丢掉。
 *
 * 导出给视图的 timeline/消息归一化复用，保证"历史"与"流式"渲染同一份数据形状。
 */
export function supervisorAttachmentRefs(value: unknown): SupervisorAttachmentRef[] {
  if (!Array.isArray(value)) return []
  const out: SupervisorAttachmentRef[] = []
  const seen = new Set<string>()
  for (const raw of value) {
    if (!raw || typeof raw !== 'object') continue
    const row = raw as Record<string, unknown>
    const nested =
      row.attachment && typeof row.attachment === 'object'
        ? (row.attachment as Record<string, unknown>)
        : row
    const attachmentId =
      firstNonEmptyString(nested.attachmentId, nested.attachment_id, nested.id) || ''
    if (!attachmentId) continue
    const kindRaw = row.kind ?? nested.kind
    const kind: SupervisorAttachmentKind = kindRaw === 'image' ? 'image' : 'file'
    const key = `${kind}:${attachmentId}`
    if (seen.has(key)) continue
    seen.add(key)
    const ref: SupervisorAttachmentRef = { kind, attachmentId }
    const mediaType = firstNonEmptyString(
      nested.mediaType,
      nested.media_type,
      nested.mime,
      nested.contentType,
    )
    if (mediaType) ref.mediaType = mediaType
    const bytes = Number(nested.bytes ?? nested.size)
    if (Number.isFinite(bytes) && bytes > 0) ref.bytes = Math.floor(bytes)
    const width = Number(nested.width)
    if (Number.isFinite(width) && width > 0) ref.width = Math.floor(width)
    const height = Number(nested.height)
    if (Number.isFinite(height) && height > 0) ref.height = Math.floor(height)
    const name = firstNonEmptyString(nested.name, nested.fileName, nested.filename)
    if (name) ref.name = name
    out.push(ref)
  }
  return out
}

/** 取第一个非空字符串（附件字段的别名兜底；其它类型一律跳过） */
function firstNonEmptyString(...values: unknown[]): string {
  for (const value of values) {
    if (typeof value === 'string' && value) return value
  }
  return ''
}

/**
 * 上传一个附件（`POST /api/agent_runtime/supervisor/attachments`，桌面通道写）。
 *
 * `data` 必须是**去掉 `data:` 前缀**的 canonical base64（视图用 FileReader.readAsDataURL 取）。
 * 返回的 `attachmentId` 才是发消息时随 `attachments` 传的东西 —— 消息 body **不含 base64**。
 *
 * 错误码：400 内容不合规（`error.details.reason` 可读，用 `writeErrorDetails()` 取）、
 * 413 过大、503 运行时未启动、502 上游失败；网络失败是 `code: 'network'`。
 */
export const uploadSupervisorAttachment = (input: SupervisorAttachmentInput) => {
  const body: SupervisorAttachmentInput = { kind: input.kind, data: input.data }
  if (input.name) body.name = input.name
  if (input.mediaType) body.mediaType = input.mediaType
  return write<SupervisorUploadResult>('/api/agent_runtime/supervisor/attachments', body, {
    human: true,
  })
}

/**
 * 取附件字节流（`GET /api/agent_runtime/supervisor/attachments/<id>?kind=...`，桌面通道读）。
 *
 * ⚠️ 不要用 `<img src>` / `<a href>` 直连该 URL：端点要求 `X-Company-Channel: desktop`，
 * 标签直连带不了头（跨源还会被 CORS 挡）。正确用法：本函数拿 Blob →
 * `URL.createObjectURL(blob)` 给 `<img>`/下载用，用完 revoke。
 *
 * 失败时后端仍可能回 JSON 信封（400/404/503/502），这里尽量解析出 `error.code/message/
 * details` 再抛 `ApiError`，让调用方复用统一的错误文案。
 */
export async function fetchSupervisorAttachmentBlob(
  attachmentId: string,
  kind: SupervisorAttachmentKind,
): Promise<Blob> {
  const id = encodeURIComponent(attachmentId)
  const query = kind === 'image' ? 'image' : 'file'
  let resp: Response
  try {
    resp = await fetch(
      `${api.base}/api/agent_runtime/supervisor/attachments/${id}?kind=${query}`,
      {
        method: 'GET',
        headers: { [COMPANY_CHANNEL_HEADER]: COMPANY_CHANNEL },
        cache: 'no-store',
      },
    )
  } catch {
    throw new ApiError(0, 'network', '无法连接后端服务(请确认 run_web.py 已启动)', true)
  }
  if (!resp.ok) {
    let code = 'attachment_unavailable'
    let message = `附件读取失败 (${resp.status})`
    let retriable: boolean | undefined
    let details: unknown
    try {
      const payload = (await resp.json()) as {
        message?: string
        error?: { code?: string; message?: string; retriable?: boolean; details?: unknown }
      }
      if (payload?.error?.code) code = payload.error.code
      if (payload?.error?.message) message = payload.error.message
      else if (payload?.message) message = payload.message
      retriable = payload?.error?.retriable
      details = payload?.error?.details
    } catch {
      // 不是 JSON（例如代理直接回 HTML 错误页）：保留状态码文案
    }
    const failure = new ApiError(resp.status, code, message, retriable)
    if (details !== undefined) {
      ;(failure as ApiError & { details?: unknown }).details = details
    }
    throw failure
  }
  return await resp.blob()
}

/**
 * 给主管发一条消息（`POST /api/agent_runtime/supervisor/messages`，桌面通道写）。
 *
 * `mode` 省略 = 后端默认 `steer`（立即介入当前回合）；传 `queue` = 排队到当前回合之后。
 * 返回 `accepted` 只表示**已被会话接收**；主管的回复由 `openSupervisorStream()` 的
 * SSE 事件带回（本函数不做任何乐观状态，由视图自行管理）。
 *
 * `attachments` 只传**已上传**的引用（`attachmentId` 等元数据），按契约裁剪字段：
 * image 带 mediaType/bytes/width/height/name，file 带 name/bytes；**不传 base64**。
 *
 * 错误码同 `getSupervisorState()`：503 未启动 / 502 上游失败 / 400 参数不合法。
 */
export const sendSupervisorMessage = (input: SupervisorSendInput) => {
  const body: SupervisorSendInput = { text: input.text }
  if (input.mode) body.mode = input.mode
  const attachments = (input.attachments ?? [])
    .filter((a) => a && typeof a.attachmentId === 'string' && a.attachmentId)
    .map((a) => {
      const kind: SupervisorAttachmentKind = a.kind === 'image' ? 'image' : 'file'
      const ref: SupervisorAttachmentRef = { kind, attachmentId: a.attachmentId }
      if (typeof a.bytes === 'number' && Number.isFinite(a.bytes) && a.bytes > 0) {
        ref.bytes = Math.floor(a.bytes)
      }
      if (a.name) ref.name = a.name
      if (kind === 'image') {
        if (a.mediaType) ref.mediaType = a.mediaType
        if (typeof a.width === 'number' && Number.isFinite(a.width) && a.width > 0) {
          ref.width = Math.floor(a.width)
        }
        if (typeof a.height === 'number' && Number.isFinite(a.height) && a.height > 0) {
          ref.height = Math.floor(a.height)
        }
      }
      return ref
    })
  if (attachments.length) body.attachments = attachments
  return write<SupervisorSendResult>('/api/agent_runtime/supervisor/messages', body, { human: true })
}

// ── 主管实时流（SSE）实现 ─────────────────────────────────────────────

/** SSE 响应 Content-Type（fetch 请求的 Accept；不强制校验响应头） */
const SUPERVISOR_SSE_TYPE = 'text/event-stream'

function supervisorStreamNumber(value: unknown): number | undefined {
  const n = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(n) ? n : undefined
}

function supervisorStreamText(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function supervisorStreamStatus(value: unknown): SupervisorStatus {
  return value === 'idle' || value === 'running' ? value : 'unknown'
}

/**
 * 原始 JSON 对象 → 已知事件；未知 type / 结构不合法返回 null（调用方直接忽略）。
 *
 * 所有字段都做类型收敛：后端扩展字段不会让视图拿到 `any`，也不会因缺字段崩。
 */
function supervisorStreamEventOf(raw: unknown): SupervisorStreamEvent | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Record<string, unknown>
  const type = row.type
  switch (type) {
    case 'state':
      return {
        type,
        session_id: supervisorStreamText(row.session_id),
        status: supervisorStreamStatus(row.status),
        last_seq: supervisorStreamNumber(row.last_seq) ?? 0,
        message_count: supervisorStreamNumber(row.message_count) ?? 0,
      }
    case 'status':
      return { type, status: supervisorStreamStatus(row.status) }
    case 'assistant_start':
      return {
        type,
        turn: supervisorStreamNumber(row.turn),
        step: supervisorStreamNumber(row.step),
        attempt_id: supervisorStreamText(row.attempt_id),
      }
    case 'assistant_delta':
    case 'reasoning_delta':
      return {
        type,
        text: supervisorStreamText(row.text),
        index: supervisorStreamNumber(row.index),
      }
    case 'assistant_end':
      return {
        type,
        outcome: row.outcome === 'abandoned' ? 'abandoned' : 'committed',
        seq: supervisorStreamNumber(row.seq),
      }
    case 'message': {
      const role = row.role === 'user' || row.role === 'assistant' ? row.role : null
      if (!role) return null
      const human =
        row.human === true || row.human === false
          ? row.human
          : row.human === 1
            ? true
            : row.human === 0
              ? false
              : undefined
      const attachments = supervisorAttachmentRefs(row.attachments)
      return {
        type,
        role,
        text: supervisorStreamText(row.text),
        seq: supervisorStreamNumber(row.seq) ?? 0,
        at: typeof row.at === 'string' ? row.at : undefined,
        turn: supervisorStreamNumber(row.turn),
        kind: typeof row.kind === 'string' ? row.kind : undefined,
        human,
        source: typeof row.source === 'string' ? row.source : undefined,
        reasoning:
          typeof row.reasoning === 'string' ? row.reasoning : undefined,
        interrupted:
          row.interrupted === true ||
          row.interrupted === 1 ||
          row.interrupted === 'true' ||
          row.interrupted === '1',
        // 空数组不落字段：渲染层用 `attachments?.length` 判断，保持旧消息对象形状不变
        ...(attachments.length ? { attachments } : {}),
      }
    }
    case 'tool_call':
      return {
        type,
        name: supervisorStreamText(row.name) || 'tool',
        arguments: row.arguments,
        seq: supervisorStreamNumber(row.seq),
        turn: supervisorStreamNumber(row.turn),
        call_id:
          typeof row.call_id === 'string' ? row.call_id : undefined,
      }
    case 'tool_result':
      return {
        type,
        name: supervisorStreamText(row.name) || 'tool',
        output: row.output,
        is_error:
          row.is_error === true ||
          row.is_error === 1 ||
          row.is_error === 'true' ||
          row.is_error === '1',
        seq: supervisorStreamNumber(row.seq),
        turn: supervisorStreamNumber(row.turn),
        call_id:
          typeof row.call_id === 'string' ? row.call_id : undefined,
      }
    case 'turn': {
      const rawAction = row.action ?? row.phase
      const action = rawAction === 'start' || rawAction === 'end' ? rawAction : null
      if (!action) return null
      return {
        type,
        action,
        turn: supervisorStreamNumber(row.turn) ?? 0,
        seq: supervisorStreamNumber(row.seq),
      }
    }
    case 'error':
      return {
        type,
        code: supervisorStreamText(row.code) || undefined,
        message: supervisorStreamText(row.message) || undefined,
      }
    default:
      return null
  }
}

/** SSE 事件块 → data 文本（多行 data 按规范用 \n 连接；注释/字段行忽略） */
function supervisorSseData(block: string): string | null {
  const data: string[] = []
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) continue
    if (!line.startsWith('data:')) continue
    let value = line.slice(5)
    if (value.startsWith(' ')) value = value.slice(1)
    data.push(value)
  }
  return data.length ? data.join('\n') : null
}

/**
 * 打开主管实时流，返回 `close()`。
 *
 * **fetch(ReadableStream) 优先**：浏览器 `fetch` 可以带 `X-Company-Channel: desktop`，
 * 直接穿过主管端点的通道闸门，不会再有「EventSource 先 400、再降级」的无效首连。
 * 仅当运行环境没有 fetch / TextDecoder 时，才退回原生 `EventSource`（它不能带自定义头，
 * 后端可能直接拒绝；此时错误会通过 `onError` 交给视图）。
 *
 * fetch 路径不会自动重连：`onError` 后由视图按当前最大 seq 补拉 timeline 再重新 open。
 * SSE 解析兼容多行 data、CRLF、注释心跳与末尾没有空行的收尾事件。
 */
export function openSupervisorStream(
  options: { after?: number } & SupervisorStreamHandlers,
): () => void {
  const rawAfter = Number(options.after)
  const after = Number.isFinite(rawAfter) && rawAfter > 0 ? Math.floor(rawAfter) : 0
  const url = `${api.base}/api/agent_runtime/supervisor/stream?after=${after}`
  let closed = false
  let opened = false
  let source: EventSource | null = null
  let controller: AbortController | null = null

  const emit = (data: string) => {
    if (closed || !data) return
    let parsed: unknown
    try {
      parsed = JSON.parse(data)
    } catch {
      return
    }
    const event = supervisorStreamEventOf(parsed)
    if (event) options.onEvent(event)
  }

  const fail = (error: SupervisorStreamError) => {
    if (!closed) options.onError?.(error)
  }

  const markOpen = () => {
    if (closed || opened) return
    opened = true
    options.onOpen?.()
  }

  /** 从缓冲区切出完整 SSE 事件块（\n\n 分隔），返回剩余半块 */
  const drainBlocks = (buffer: string): { blocks: string[]; rest: string } => {
    const normalized = buffer.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
    const blocks: string[] = []
    let rest = normalized
    let cut = rest.indexOf('\n\n')
    while (cut >= 0) {
      blocks.push(rest.slice(0, cut))
      rest = rest.slice(cut + 2)
      cut = rest.indexOf('\n\n')
    }
    return { blocks, rest }
  }

  const startFetch = async () => {
    controller = new AbortController()
    let resp: Response
    try {
      resp = await fetch(url, {
        method: 'GET',
        headers: {
          Accept: SUPERVISOR_SSE_TYPE,
          [COMPANY_CHANNEL_HEADER]: COMPANY_CHANNEL,
        },
        cache: 'no-store',
        signal: controller.signal,
      })
    } catch (e) {
      if (closed) return
      if ((e as Error).name === 'AbortError') return
      fail({
        readyState: 2,
        message: e instanceof Error ? e.message : '实时流连接失败',
        fatal: true,
      })
      return
    }
    if (closed) return
    if (!resp.ok) {
      // 非 2xx 是 JSON 信封（通道头/运行时不可用等）：读出可读 message 便于提示，
      // 不把正文写日志；解析失败则只显示状态码。
      let detail = ''
      try {
        const text = await resp.text()
        const payload = JSON.parse(text) as {
          error?: { message?: string }
          message?: string
        }
        detail = payload?.error?.message || payload?.message || ''
      } catch {
        detail = ''
      }
      fail({
        readyState: 2,
        message: `实时流不可用（HTTP ${resp.status}）${detail ? `：${detail}` : ''}`,
        http: resp.status,
        fatal: true,
      })
      return
    }
    if (!resp.body) {
      fail({ readyState: 2, message: '浏览器不支持流式响应（response.body 为空）', fatal: true })
      return
    }
    markOpen()
    const reader = resp.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (closed) {
          try {
            await reader.cancel()
          } catch {
            /* ignore */
          }
          return
        }
        if (done) break
        if (!value) continue
        buffer += decoder.decode(value, { stream: true })
        const { blocks, rest } = drainBlocks(buffer)
        buffer = rest
        for (const block of blocks) {
          const data = supervisorSseData(block)
          if (data !== null) emit(data)
        }
      }
      // 冲掉 TextDecoder 里可能残留的半个多字节字符；再处理末尾没有空行的最后一块。
      buffer += decoder.decode()
      if (buffer) {
        const finals = drainBlocks(buffer)
        for (const block of finals.blocks) {
          const data = supervisorSseData(block)
          if (data !== null) emit(data)
        }
        const data = supervisorSseData(finals.rest)
        if (data !== null) emit(data)
      }
      fail({ readyState: 2, message: '实时流已结束（服务端关闭连接）', fatal: true })
    } catch (e) {
      if (closed) return
      if ((e as Error).name === 'AbortError') return
      fail({
        readyState: 2,
        message: e instanceof Error ? e.message : '实时流读取失败',
        fatal: true,
      })
    }
  }

  /** 兜底：只有没有 fetch 的旧环境才用 EventSource（带不了桌面通道头）。 */
  const startNative = () => {
    if (typeof EventSource === 'undefined') {
      fail({ readyState: 2, message: '浏览器不支持实时流（fetch/EventSource 均不可用）', fatal: true })
      return
    }
    try {
      source = new EventSource(url)
    } catch {
      source = null
      fail({ readyState: 2, message: 'EventSource 无法建立连接', fatal: true })
      return
    }
    const native = source
    let nativeFailed = false
    native.onopen = markOpen
    native.onmessage = (event) => emit(event.data)
    native.onerror = () => {
      if (closed || nativeFailed) return
      nativeFailed = true
      const state = native.readyState
      fail({
        readyState: state,
        message: state === 2 ? '实时流已断开' : '实时流连接中断',
        fatal: state === 2,
      })
      if (state === 2) {
        try {
          native.close()
        } catch {
          /* ignore */
        }
        if (source === native) source = null
      }
    }
  }

  if (typeof fetch === 'function' && typeof TextDecoder !== 'undefined') {
    void startFetch()
  } else {
    startNative()
  }

  return () => {
    closed = true
    if (source) {
      try {
        source.close()
      } catch {
        /* ignore */
      }
      source = null
    }
    controller?.abort()
  }
}

/**
 * 中断主管当前回合（`POST /api/agent_runtime/supervisor/interrupt`，桌面通道写）。
 *
 * 成功返回结构由运行时决定（`interrupted` / `status` 常见，UI 只做弱依赖）；
 * 后端 501 `supervisor_not_supported` = 运行时还没实现中断；503 = 运行时没启动。
 */
export interface SupervisorInterruptResult {
  interrupted?: boolean
  status?: SupervisorStatus
  [key: string]: unknown
}

export const interruptSupervisor = () =>
  write<SupervisorInterruptResult>('/api/agent_runtime/supervisor/interrupt', {}, { human: true })

// ───────────────────────── 运行时：模型接入（读 / 保存 / 探活） ─────────────────────────

/**
 * 模型接入配置（`GET /api/agent_runtime/models`，桌面通道；P7「AI 控制台」）。
 *
 * 后端错误：400 `company_human_channel_required`（缺通道头）/ 403 `company_local_only`
 * （非本机）；端点未部署时是 404，调用方按"后端未升级"提示。
 */
export const getAgentModels = (opts?: ReadOptions) =>
  readWithChannel<AgentModelsConfig>('/api/agent_runtime/models', opts)

/**
 * 保存模型接入配置（`PUT /api/agent_runtime/models`，桌面通道写）。
 *
 * - 整体覆盖：`providers` 必须带上全部保留的 provider（前端从 GET 结果编辑后回传）；
 * - `apiKey` 省略 = 保持原 key（前端只在用户本次输入新 key 时才传）；
 * - `restart:true` = 保存后重启运行时（否则返回 `needs_restart` 由 UI 提示）；
 * - 400 `company_invalid_argument` 的具体原因在 `writeErrorDetails(e).reason`
 *   （invalid_provider / invalid_baseurl / invalid_api / invalid_models / invalid_default…）。
 */
export const saveAgentModels = (input: AgentModelsSaveInput) =>
  write<AgentModelsSaveResult>('/api/agent_runtime/models', input, {
    method: 'PUT',
    human: true,
  })

/**
 * 探活一个 provider（`POST /api/agent_runtime/models/test`，桌面通道）。
 *
 * `apiKey` 省略 = 后端用已保存的 key（编辑已存 provider 时不用再把 key 打到前端）。
 * 探活失败通常是 **200 + `ok:false`**（上游 401/超时都算"业务结果"）；
 * 参数非法/通道不对才会走 4xx 错误分支（由调用方 catch）。
 */
export const testAgentModel = (input: AgentModelTestInput) =>
  write<AgentModelTestResult>('/api/agent_runtime/models/test', input, { human: true })

/**
 * 契约别名：任务书里叫 `testAgentModelProvider`，实现与 `testAgentModel` 完全一致。
 *
 * 保留两个名字是因为 AI 控制台（`company/AiTab.vue`）在用短名，设置页文档用长名；
 * 不给同一个端点写两套请求逻辑。
 */
export const testAgentModelProvider = testAgentModel

/**
 * 同步厂商模型目录（`POST /api/agent_runtime/models/sync`，桌面通道写）。
 *
 * 语义：**用已保存的 provider 配置**（含 key）去上游拉一次模型列表，返回模型元数据快照。
 * 因此它只对"已保存的 provider"有效；新建中的表单要先保存再同步。
 *
 * 不修改任何配置（不改 models 列表）—— 采不采用由用户在界面上决定（`saveAgentModels` 才落盘）。
 *
 * 错误码：400 `company_invalid_argument`（providerId 缺失/未知，`details.reason` 可读）、
 * 400 `company_human_channel_required` / 403 `company_local_only`（通道与来源）、
 * `provider_missing_key` / `provider_auth_failed` / `provider_rate_limited` / `provider_timeout`
 * / `provider_network`（上游，`details.upstream_status` 可带 HTTP 码）、
 * 503 `agent_runtime_unavailable`（运行时未启动）、404（后端未部署该端点）。
 */
export const syncAgentModels = (providerId: string) =>
  write<AgentModelCatalog>('/api/agent_runtime/models/sync', { providerId }, { human: true })

/**
 * 查询厂商余额（`GET /api/agent_runtime/models/balance?providerId=`，桌面通道读 + no-store）。
 *
 * 只有 `capabilities.balance === true` 的厂商才该显示入口；不支持时后端返回 **400
 * `balance_unsupported`**（不是空结果），调用方按可读文案提示，不要当成网络错误。
 *
 * 其它错误：`provider_missing_key` / `provider_auth_failed` / `provider_rate_limited` /
 * `provider_timeout` / `provider_network`；503 运行时未启动。
 */
export const getAgentBalance = (providerId: string, opts?: ReadOptions) =>
  readWithChannel<BalanceInfo>(
    `/api/agent_runtime/models/balance?providerId=${encodeURIComponent(providerId)}`,
    opts,
  )

/**
 * 运行连接诊断（`POST /api/agent_runtime/models/diagnostics`，桌面通道写）。
 *
 * 返回 **逐项结果**（models / balance 各一条 `{ok,latency_ms,error?}`），失败项也是 200；
 * 视图直接逐条渲染，不用 try/catch 兜业务失败，只处理通道/运行时/参数错误。
 */
export const runAgentDiagnostics = (providerId: string) =>
  write<DiagnosticsResult>('/api/agent_runtime/models/diagnostics', { providerId }, {
    human: true,
  })

/**
 * 用量报表（`GET /api/agent_runtime/models/usage?scope=supervisor|company`，桌面通道读 + no-store）。
 *
 * `scope` 缺省 `supervisor`（主管会话）；`company` 是部门 agent 的累计用量。
 * 报表按 provider + model 聚合，**不区分具体 provider 是否已删除**（历史行仍会返回），
 * 视图按 id 过滤即可。错误：400 `company_invalid_argument`（scope 不合法）/ 503 运行时未启动。
 */
export const getAgentUsage = (scope: UsageScope = 'supervisor', opts?: ReadOptions) =>
  readWithChannel<UsageReport>(
    `/api/agent_runtime/models/usage?scope=${encodeURIComponent(scope)}`,
    opts,
  )

// ───────────────────────── 运行时：写 ─────────────────────────

/** 启动运行时；force=true 允许重启已运行实例 */
export const startRuntime = (force = false) =>
  write<RuntimeStartResult>('/api/agent_runtime/start', undefined, {
    params: force ? { force: 1 } : undefined,
  })

export const stopRuntime = () => write<RuntimeStopResult>('/api/agent_runtime/stop')

// ───────────────────────── 公司：读 ─────────────────────────

export const getCompanyOverview = () => api.get<CompanyOverview>('/api/company/overview')

export const getCompanyAccount = (book: string) =>
  api.get<CompanyAccount>('/api/company/account', { book })

/** 不带 book → 所有簿的限额摘要；带 book → 该簿限额 + 风险事件 */
export const getCompanyRisk = (book?: string) =>
  api.get<CompanyRisk>('/api/company/risk', book ? { book } : undefined)

export const getCompanyHealth = () => api.get<CompanyHealth>('/api/company/health')

/** 公司经营调度器状态（线程存活 + 最近 schedule_run；只读） */
export const getSchedulerStatus = () =>
  api.get<SchedulerStatus>('/api/company/scheduler')

/**
 * 公司类告警（通知中心 kind=company，新→旧）。
 *
 * `unread` 是**公司类**过滤后的未读条数；其它 kind 不会出现在 items 里。
 */
export const getCompanyAlerts = (limit = 50, unreadOnly = false) =>
  api.get<CompanyAlertList>('/api/company/alerts', {
    limit,
    unread_only: unreadOnly ? 1 : undefined,
  })

/**
 * 标记公司告警已读（**只动 kind=company**，桌面通道写）。
 *
 * `ids` 缺省 = 全部公司未读（显式发 `all: true`，避免后端把"缺省"与"空数组"混为一谈）；
 * 传了 ids 就只标记这些 id —— 非 company / 不存在的 id 由后端忽略，不会误标其它通知。
 * 返回本次实际变更条数 + 标记后的公司未读数，调用方据此刷新页级 KPI。
 */
export const readCompanyAlerts = (ids?: number[]) =>
  write<CompanyAlertReadResult>(
    '/api/company/alerts/read',
    ids === undefined ? { all: true } : { ids },
    { human: true },
  )

/** 当前告警静默状态（只读；文件不存在 / 已过期都是 `active: false`，不是错误） */
export const getAlertSilence = () =>
  api.get<CompanyAlertSilence>('/api/company/alerts/silence')

/**
 * 设置 / 取消公司告警静默（桌面通道写）。
 *
 * `minutes <= 0` = 取消静默（后端删文件、幂等）；`codes` 缺省 = 全部告警码。
 * 返回设置后的状态（含 `active` / `until` / `remaining_seconds`），可直接用于 UI 刷新。
 */
export const silenceCompanyAlerts = (minutes: number, codes?: string[]) =>
  write<CompanyAlertSilence>(
    '/api/company/alerts/silence',
    codes && codes.length ? { minutes, codes } : { minutes },
    { human: true },
  )

/**
 * 部门 agent 结论回流（`replies.jsonl`，最新在前）。
 *
 * 文件不存在时后端返回 `items: []`（不是 404）：空列表是**正常的初始状态**，
 * 前端不要把它当错误，只提示"需 Source Channel 已启用"。
 *
 * `kind` 可选：传了就由**服务端**过滤（`unknown` 可查旧行/非法值）；
 * 不传则返回全部类型。驾驶舱用小数据量窗口做客户端筛选，正常不传该参数。
 */
export const getCompanyReplies = (limit = 50, kind?: CompanyReplyKind) =>
  api.get<CompanyReplyList>('/api/company/replies', { limit, kind })

/**
 * 已发出的人工作答（`GET /api/company/replies/human?limit=`；读路径，**不需要**桌面通道）。
 *
 * 驾驶舱用它恢复「已答复」状态：`CompanyHumanReply.reply_to` → `CompanyReply.id`。
 * 文件不存在时后端返回空列表（不是错误）；返回最新在前。
 */
export const listCompanyHumanReplies = (limit = 50) =>
  api.get<CompanyHumanReplyList>('/api/company/replies/human', { limit })

/**
 * 答复一条「待决」回复（`POST /api/company/replies/human`；桌面通道写）。
 *
 * 用途：把人的决定/依据写回人机会话，让公司继续处理 —— **不构成下单或审批**，
 * 实盘意向仍然只能在「交易」页由人审。同一 `reply_to` 只允许答复一次。
 *
 * 后端错误（调用方按 code 给可读提示）：
 * - 409 `company_already_answered`：该待决已被答复过（已有那一行在 `error.details.item`）；
 *   本函数只抛 ApiError，调用方可用 `writeErrorDetails(e)?.item` 立即展示，再重新
 *   `listCompanyHumanReplies()` 拿完整列表校准；
 * - 400 `company_invalid_argument`：`reply_to` 未知（unknown_reply）/ 不是待决
 *   （not_attention）/ 正文非法（text：空或超长）—— 具体原因优先看
 *   `writeErrorDetails(e)`，其次看 message；
 * - 400 `company_human_channel_required`：缺少 `X-Company-Channel: desktop`；
 * - 网络错误 / 端点未部署（404）同样以 ApiError 抛出。
 */
export const postCompanyHumanReply = (input: HumanReplyInput) => {
  const body: Record<string, string> = {
    reply_to: input.reply_to,
    text: input.text,
  }
  // 可选身份字段：空串不传（避免后端把 "" 当成显式值）
  const sender = input.sender?.trim()
  if (sender) body.sender = sender
  const senderName = input.sender_name?.trim()
  if (senderName) body.sender_name = senderName
  return write<CompanyHumanReplyWriteResult>('/api/company/replies/human', body, { human: true })
}

/** 首启配置状态（configured / missing / 最近一次 apply；只读） */
export const getFirstRunStatus = () => api.get<FirstRunStatus>('/api/company/first-run')

// ───────────────────────── 证据：读 / 写 ─────────────────────────

export const listEvidence = (state?: string, limit = 50) =>
  api.get<EvidenceList>('/api/company/evidence', { state, limit })

/** 登记证据（人类通道）。同 hypothesis 未撤回时只能登同一内容（幂等） */
export const recordEvidence = (input: EvidenceInput) =>
  write<EvidenceWriteResult>('/api/company/evidence', input, { human: true })

/** 撤回证据（保留原行；改结论必须先撤回再记录新版本） */
export const retractEvidence = (hypothesis: string, reason: string, actor: string) =>
  write<EvidenceWriteResult>(
    `/api/company/evidence/${encodeURIComponent(hypothesis)}/retract`,
    { reason, actor },
    { human: true },
  )

// ───────────────────────── 审计：读 ─────────────────────────

export const listAudit = (limit = 100) => api.get<AuditList>('/api/company/audit', { limit })

// ───────────────────────── live 意向：读 ─────────────────────────

export const listLiveIntents = (
  query: { status?: string; book?: string; limit?: number } = {},
) =>
  api.get<LiveIntentList>('/api/company/live/intents', {
    status: query.status,
    book: query.book,
    limit: query.limit ?? 100,
  })

export const getLiveKpi = () => api.get<LiveKpi>('/api/company/live/kpi')

// ───────────────────────── live 意向：人审写 ─────────────────────────

/**
 * 批准（人类通道）。
 *
 * 固定 `confirmed: true` + `actor_kind: 'human'`：后端对非 human 返回 400
 * `company_human_required`、对未确认返回 400 `company_confirmation_required`；
 * 前端不提供"以 system 身份批准"的入口。
 */
export const approveLiveIntent = (intentId: string, body: HumanDecisionBody) =>
  write<LiveIntentWriteResult>(
    `/api/company/live/intents/${encodeURIComponent(intentId)}/approve`,
    { actor: body.actor, note: body.note, confirmed: true, actor_kind: 'human' },
    { human: true },
  )

/** 驳回（人类通道），语义同 approve */
export const rejectLiveIntent = (intentId: string, body: HumanDecisionBody) =>
  write<LiveIntentWriteResult>(
    `/api/company/live/intents/${encodeURIComponent(intentId)}/reject`,
    { actor: body.actor, note: body.note, confirmed: true, actor_kind: 'human' },
    { human: true },
  )

/**
 * 登记"人类已在券商侧执行"（人类通道）。
 *
 * 只记录事实，不构成下单；只有 approved 可登记，换 order_ref 会被 409 拒绝。
 */
export const recordLiveExecution = (
  intentId: string,
  body: { actor: string; orderRef: string },
) =>
  write<LiveIntentWriteResult>(
    `/api/company/live/intents/${encodeURIComponent(intentId)}/record-execution`,
    {
      actor: body.actor,
      actor_kind: 'human',
      order_ref: body.orderRef,
      confirmed: true,
    },
    { human: true },
  )

// ───────────────────────── 投委会：读 ─────────────────────────

export const listCommitteeDecisions = (
  query: { status?: string; book?: string; limit?: number } = {},
) =>
  api.get<CommitteeList>('/api/company/committee/decisions', {
    status: query.status,
    book: query.book,
    limit: query.limit ?? 50,
  })

export const getCommitteeDecision = (decisionId: string) =>
  api.get<CommitteeDetail>(
    `/api/company/committee/decisions/${encodeURIComponent(decisionId)}`,
  )

// ───────────────────────── 投委会：写 ─────────────────────────

export const openCommitteeDecision = (input: CommitteeOpenInput) =>
  write<CommitteeDecisionWriteResult>('/api/company/committee/decisions', input, { human: true })

export const voteCommitteeDecision = (decisionId: string, input: CommitteeVoteInput) =>
  write<CommitteeVoteWriteResult>(
    `/api/company/committee/decisions/${encodeURIComponent(decisionId)}/votes`,
    input,
    { human: true },
  )

/** 收口；chair 规则必须由人类签署（actor_kind 固定 human） */
export const finalizeCommitteeDecision = (decisionId: string, actor: string) =>
  write<CommitteeDecisionWriteResult>(
    `/api/company/committee/decisions/${encodeURIComponent(decisionId)}/finalize`,
    { actor, actor_kind: 'human' },
    { human: true },
  )

// ───────────────────────── 影子实盘：读 ─────────────────────────

export const listShadowRuns = (
  query: { book?: string; status?: string; limit?: number } = {},
) =>
  api.get<ShadowRunList>('/api/company/shadow/runs', {
    book: query.book,
    status: query.status,
    limit: query.limit ?? 30,
  })

export const getShadowNav = (book: string, dates?: string) =>
  api.get<ShadowNav>('/api/company/shadow/nav', { book, dates })

// ───────────────────────── 首启初始化 / 章程同步（人点按钮；只允许桌面通道） ─────────────────────────

export interface CompanyInitResult {
  db: string
  created: string[]
  existing: string[]
  accounts: string[]
  books: string[]
  audit_count: number
}

/** 初始化公司库（三资金簿 + 纸面账户，幂等）；桌面通道专用 */
export const initCompany = (actor: string) =>
  write<CompanyInitResult>('/api/company/init', { actor }, { human: true })

/**
 * 一键同步公司宪章（`POST /api/company/first-run`，桌面通道写）。
 *
 * 幂等：只补缺失 / 合并同名项，不覆盖已有配置；运行时不可达时后端可能返回 502。
 * `inboxDir` 透传给后端 `inbox_dir`（不填则用后端默认收件箱）。
 */
export const applyFirstRun = (inboxDir?: string) =>
  write<FirstRunApplyResult>(
    '/api/company/first-run',
    inboxDir ? { inbox_dir: inboxDir } : {},
    { human: true },
  )
