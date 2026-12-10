/**
 * 「与主管对话」工具活动可读化：工具名 → 中文标签/图标/说明，参数/结果 → 人话摘要。
 *
 * 为什么要单独一层：主管的 timeline 里 `tool_call.arguments` 与 `tool_result.output` 都是
 * **JSON 字符串**（`orchestrator_eval` 的 trigger_id、`orchestrator_eval_decide` 的
 * decision + ticket…）；直接把原始 JSON 铺在工具行上，聊天区会变成日志查看器。
 * 这里只做**展示层**归一：不校验业务语义、不发请求、不改数据。
 *
 * 调用方：只有 `AiTab.vue`（历史 timeline 与实时 SSE 共用同一套工具行）。
 *
 * 摘要规则（≤120 字，单行）：
 * - `orchestrator_eval`        trigger_id → 「事件 3d1b32b1…」
 * - `orchestrator_eval_decide` decision + ticket.ticket_id → 「采纳 → 工单 6d136604…」
 * - `orchestrator_route`       decisions.length + 决定分布 → 「3 项决定：2 采纳 / 1 忽略」
 * - `orchestrator_read`        resource → 「ticket/6d136604…/result」（长 id 段缩短）
 * - `orchestrator_reply`       human_action / text 前 80 字（去换行）
 * - `orchestrator_ticket`      ticket_id + action → 「工单 6d136604… · 创建」
 * - 通用工具（read/write/exec/grep/glob…）→ path / command / pattern 等首个关键参数
 * - 未知工具 → 「原始 name · 首个键值」；参数不是 JSON → 「name · 原文截断」
 *
 * 结果规则（≤120 字）：status / decision / ok / results 数量 / items 数量 / ticket_id，
 * 都没有时退回 error/message/reason；`is_error` 只负责颜色（本层给「失败 · …」前缀）。
 *
 * 安全：只搬运工具参数/结果里的展示字段，不拼接任何请求头、token 或附件字节。
 */

/** 工具行展示元信息 */
export interface SupervisorToolMeta {
  /** 中文短标签（收起时工具行的主文案） */
  label: string
  /** 图标（emoji，与聊天区其它活动行一致） */
  icon: string
  /** 一句话说明（title/tooltip，解释这个工具在干什么） */
  desc: string
}

/**
 * 工具活动的最小结构（`AiTab.vue` 的 `ToolActivity` 结构兼容）。
 *
 * 字段全部可选：历史 timeline 先到的 `tool_result` 行可能只有 output，没有 name/args。
 */
export interface SupervisorToolItemLike {
  name?: string | null
  /** 视图归一后的参数文本（`ToolActivity.argsFull`；后端给的是 JSON 字符串） */
  argsFull?: string | null
  /** 原始 timeline/SSE 字段（`SupervisorTimelineItem.arguments`；字符串或对象） */
  arguments?: unknown
  /** 视图归一后的结果文本（`ToolActivity.outputFull`） */
  outputFull?: string | null
  /** 原始 timeline/SSE 字段（`SupervisorTimelineItem.output`；字符串或对象） */
  output?: unknown
  isError?: boolean
  /** false = 还没收到结果（显示「执行中…」）；缺省按完成处理 */
  done?: boolean
  /** 本行是不是实时 SSE 建的（用于判断耗时是否可信） */
  live?: boolean
  /** ISO 时间：实时工具调用到达时间 */
  startedAt?: string
  /** ISO 时间：实时工具结果到达时间 */
  finishedAt?: string
}

/** 摘要统一上限（字符） */
const SUMMARY_MAX = 120
/** 摘要里的人话上限（回覆正文 80 字；结果错误原因 80 字） */
const TEXT_MAX = 80
/** 长 id 缩短后的前缀长度（`3d1b32b1…`） */
const ID_KEEP = 8
/** 实时耗时只在 0–120s 内展示（跨重连/补拉的时间差没有排障价值） */
const DURATION_MAX_MS = 120_000

type JsonRecord = Record<string, unknown>

// ───────────────────────── 工具名 → 标签 / 图标 / 说明 ─────────────────────────

const TOOL_META: Record<string, SupervisorToolMeta> = {
  // 主管编排器（真实 timeline 采样里最常见的五个）
  orchestrator_eval: { label: '受理评估', icon: '🩺', desc: '判断来源事件是否建单' },
  orchestrator_eval_decide: { label: '评估决定', icon: '⚖️', desc: '采纳/忽略并给出理由' },
  orchestrator_route: { label: '分派路由', icon: '🧭', desc: '把决定落到工单/线程' },
  orchestrator_read: { label: '读取公司状态', icon: '📖', desc: '读工单/资源内容' },
  orchestrator_reply: { label: '向人回复', icon: '📨', desc: '把需要人决定的事送到驾驶舱' },
  orchestrator_ticket: { label: '工单操作', icon: '🎫', desc: '创建/更新公司工单' },
  // 通用工具（主 Session 可能出现的 read/write/exec 等）
  read: { label: '读取文件', icon: '📄', desc: '读取文件内容' },
  write: { label: '写入文件', icon: '📝', desc: '写入/覆盖文件' },
  edit: { label: '编辑文件', icon: '✏️', desc: '局部修改文件' },
  exec: { label: '执行命令', icon: '⌨️', desc: '运行 shell 命令' },
  bash: { label: '执行命令', icon: '⌨️', desc: '运行 shell 命令' },
  shell: { label: '执行命令', icon: '⌨️', desc: '运行 shell 命令' },
  grep: { label: '搜索内容', icon: '🔎', desc: '按正则搜索文件内容' },
  glob: { label: '查找文件', icon: '🗂️', desc: '按模式列出文件' },
  ls: { label: '列目录', icon: '📁', desc: '列出目录内容' },
  fetch: { label: '抓取网页', icon: '🌐', desc: '读取网页/接口内容' },
  web_search: { label: '联网搜索', icon: '🔍', desc: '搜索公开网页' },
  web_fetch: { label: '抓取网页', icon: '🌐', desc: '读取网页内容' },
  todo_write: { label: '更新任务清单', icon: '✅', desc: '记录/更新待办' },
  task: { label: '分派子任务', icon: '🧩', desc: '把任务交给子 Agent' },
}

/**
 * 工具名 → 展示元信息。
 *
 * 未收录的工具**原样显示 name**（不猜测语义），图标退回 🔧；空名按「工具」。
 */
export function supervisorToolMeta(name?: string | null): SupervisorToolMeta {
  const key = typeof name === 'string' ? name.trim() : ''
  if (!key) return { label: '工具', icon: '🔧', desc: '' }
  const hit = TOOL_META[key]
  if (hit) return hit
  return { label: key, icon: '🔧', desc: '' }
}

// ───────────────────────── 小工具 ─────────────────────────

/** 单行化 + 截断（摘要永远不换行） */
function clip(text: string, max = SUMMARY_MAX): string {
  const oneLine = String(text ?? '').replace(/\s+/g, ' ').trim()
  if (oneLine.length <= max) return oneLine
  return `${oneLine.slice(0, max)}…`
}

/** 字符串/数字/布尔 → 去空白的文本；对象/数组/空值 → '' */
function textOf(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return ''
}

/** 长 id 缩短：`3d1b32b1-9f0c-…` → `3d1b32b1…`（短 id 原样返回） */
function shortId(value: unknown, keep = ID_KEEP): string {
  const text = textOf(value)
  if (!text) return ''
  if (text.length <= keep + 2) return text
  return `${text.slice(0, keep)}…`
}

/** 只解析「看起来像 JSON」的字符串，避免把普通命令/路径也走一遍 JSON.parse */
function looksLikeJson(raw: string): boolean {
  const first = raw.charCodeAt(0)
  // { " [ - 0..9 t f n
  return (
    first === 0x7b ||
    first === 0x22 ||
    first === 0x5b ||
    first === 0x2d ||
    (first >= 0x30 && first <= 0x39) ||
    raw === 'true' ||
    raw === 'false' ||
    raw === 'null'
  )
}

/** JSON 解析（解析失败 → undefined；空串 → undefined） */
function parseJson(raw: string): unknown {
  const text = raw.trim()
  if (!text || !looksLikeJson(text)) return undefined
  try {
    return JSON.parse(text)
  } catch {
    return undefined
  }
}

/**
 * 参数 JSON → 对象。
 *
 * 兼容「字符串里再套一层 JSON」（有些工具把 arguments 二次序列化）；
 * 数组/标量/非法 JSON → null，由调用方退回原文截断。
 */
function parseArgs(text?: string | null): JsonRecord | null {
  let value = parseJson(typeof text === 'string' ? text : '')
  if (typeof value === 'string') value = parseJson(value)
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as JsonRecord
  return null
}

/** 结果 JSON → 值（对象/数组/标量都保留；非法 → undefined） */
function parseOutput(text?: string | null): unknown {
  return parseJson(typeof text === 'string' ? text : '')
}

/**
 * 从**可能被截断**的 JSON 文本里提取顶层字符串字段。
 *
 * 实测：后端 timeline 的 `arguments` 上限是 2000 字符、`output` 是 4000 字符，
 * `orchestrator_eval_decide` 的参数里 `direction` 很长，会把 `decision` 之后的
 * 内容截掉（JSON.parse 直接失败）。这里用正则取前置字段，避免工具行退化成原始 JSON。
 * 只处理字符串值；数字用 `partialNumberField`。
 */
function partialStringField(raw: string, key: string): string {
  const pattern = new RegExp(`"${key}"\\s*:\\s*"((?:[^"\\\\]|\\\\.)*)"`)
  const hit = pattern.exec(raw)
  if (!hit) return ''
  try {
    return JSON.parse(`"${hit[1]}"`) as string
  } catch {
    return hit[1]
  }
}

/** 从可能被截断的 JSON 文本里提取数字字段 */
function partialNumberField(raw: string, key: string): number | null {
  const hit = new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)`).exec(raw)
  if (!hit) return null
  const value = Number(hit[1])
  return Number.isFinite(value) ? value : null
}

/**
 * 从**被截断**的 JSON 文本里数某个数组的元素个数。
 *
 * 实测 `orchestrator_read` 的结果会被后端截到 4000 字（`{"items":[{…`），
 * JSON.parse 失败但仍能数出开了多少个元素，给出「10 条」而不是一整屏原始 JSON。
 * 只做字符级扫描：不还原对象、不猜测字段语义。
 */
function countArrayItems(raw: string, key: string): number {
  const keyAt = raw.indexOf(`"${key}"`)
  if (keyAt < 0) return 0
  const open = raw.indexOf('[', keyAt)
  if (open < 0) return 0
  let depth = 0
  let inString = false
  let escaped = false
  let count = 0
  let expecting = true
  for (let i = open + 1; i < raw.length; i += 1) {
    const ch = raw[i]
    if (inString) {
      if (escaped) escaped = false
      else if (ch === '\\') escaped = true
      else if (ch === '"') inString = false
      continue
    }
    if (ch === '"') {
      if (depth === 0 && expecting) {
        count += 1
        expecting = false
      }
      inString = true
      continue
    }
    if (ch === '{' || ch === '[') {
      if (depth === 0 && expecting) {
        count += 1
        expecting = false
      }
      depth += 1
      continue
    }
    if (ch === '}' || ch === ']') {
      if (ch === ']' && depth === 0) break
      if (depth > 0) depth -= 1
      continue
    }
    if (ch === ',' && depth === 0) {
      expecting = true
      continue
    }
    // 数字 / true / false / null 这类标量元素
    if (depth === 0 && expecting && !/\s/.test(ch)) {
      count += 1
      expecting = false
    }
  }
  return count
}

/** 任意值 → 展示用文本（对象先 JSON.stringify，失败回空串） */
function jsonText(value: unknown): string {
  if (typeof value === 'string') return value
  if (value === null || value === undefined) return ''
  try {
    const text = JSON.stringify(value, null, 2)
    return typeof text === 'string' ? text : ''
  } catch {
    return ''
  }
}

/** 参数原文：优先视图归一字段 `argsFull`，兼容原始 timeline 的 `arguments` */
function argsTextOf(item: SupervisorToolItemLike): string {
  if (typeof item.argsFull === 'string' && item.argsFull.trim()) return item.argsFull
  return jsonText(item.arguments)
}

/** 结果原文：优先视图归一字段 `outputFull`，兼容原始 timeline 的 `output` */
function outputTextOf(item: SupervisorToolItemLike): string {
  if (typeof item.outputFull === 'string' && item.outputFull.trim()) return item.outputFull
  return jsonText(item.output)
}

/** 参数对象里第一个标量键值（不知道工具语义时的兜底） */
function firstScalar(args: JsonRecord): { key: string; text: string } | null {
  for (const [key, value] of Object.entries(args)) {
    const text = textOf(value)
    if (text) return { key, text }
  }
  return null
}

/** 通用工具优先看的参数键（顺序即优先级） */
const GENERIC_ARG_KEYS = [
  'resource',
  'path',
  'file',
  'filename',
  'target',
  'command',
  'cmd',
  'pattern',
  'query',
  'url',
  'name',
  'key',
  'id',
]

/** 通用工具摘要：path / command / pattern … 第一个有值的键 */
function genericSummary(args: JsonRecord): string {
  for (const key of GENERIC_ARG_KEYS) {
    const text = textOf(args[key])
    if (text) return clip(text)
  }
  const first = firstScalar(args)
  return first ? clip(first.text) : ''
}

/**
 * 参数不是合法 JSON（多为后端按 2000 字符截断）时的摘要。
 *
 * 只提取出现在截断点之前的字段：`decision` / `trigger_id` / `acknowledgement` /
 * `human_action` / `resource` 等，够用就好；提取不到再退回原文截断。
 */
function partialSummary(name: string, raw: string): string {
  const parts: string[] = []
  const decision = decisionLabel(partialStringField(raw, 'decision'))
  if (decision) parts.push(decision)
  if (name === 'orchestrator_eval' || name === 'orchestrator_eval_decide') {
    const trigger = shortId(partialStringField(raw, 'trigger_id'))
    if (trigger) parts.push(`事件 ${trigger}`)
  }
  if (name === 'orchestrator_eval_decide') {
    const ticket = shortId(partialStringField(raw, 'ticket_id'))
    if (ticket) parts.push(`→ 工单 ${ticket}`)
  }
  const acknowledgement = partialStringField(raw, 'acknowledgement')
  if (acknowledgement) parts.push(clip(acknowledgement, 56))
  if (parts.length) return parts.join(' · ')

  if (name === 'orchestrator_reply') {
    const reply =
      partialStringField(raw, 'human_action') || partialStringField(raw, 'text')
    if (reply) return clip(reply, TEXT_MAX)
  }
  if (name === 'orchestrator_read') {
    const resource = partialStringField(raw, 'resource')
    if (resource) return clip(shortenResource(resource))
  }
  for (const key of GENERIC_ARG_KEYS) {
    const value = partialStringField(raw, key)
    if (value) return clip(value)
  }
  return ''
}

/**
 * 结果 JSON 被截断时的摘要：只提取前置的 status/decision/total_chars 等；
 * 提取不到返回空串（调用方退回原文截断）。
 */
function partialResultSummary(raw: string, isError: boolean): string {
  const parts: string[] = []
  const status = partialStringField(raw, 'status')
  if (status) parts.push(`状态 ${clip(status, 24)}`)
  const decision = decisionLabel(partialStringField(raw, 'decision'))
  if (decision) parts.push(`决定 ${decision}`)
  const totalChars = partialNumberField(raw, 'total_chars')
  if (totalChars !== null) parts.push(`${totalChars} 字`)
  const total = partialNumberField(raw, 'total')
  if (total !== null) parts.push(`${total} 条`)
  const items = countArrayItems(raw, 'items')
  if (items > 0) parts.push(`${items} 条`)
  const results = countArrayItems(raw, 'results')
  if (results > 0) parts.push(`${results} 项结果`)
  if (!parts.length) return ''
  const body = parts.join(' · ')
  return isError ? clip(`失败 · ${body}`) : clip(body)
}

// ───────────────────────── 决定 / 工单语汇 ─────────────────────────

/**
 * 决定值 → 中文（只做展示映射，未收录的值原样返回）。
 *
 * 编排器契约里 decision 是开放字符串：`adopt / ignore` 是主路径，其它常见别名
 * 一并收进来，避免把 `accepted` 这类值显示成英文机器码。
 */
const DECISION_LABEL: Record<string, string> = {
  adopt: '采纳',
  adopted: '采纳',
  accept: '采纳',
  accepted: '采纳',
  approve: '采纳',
  approved: '采纳',
  create: '采纳',
  create_ticket: '采纳',
  ticket: '采纳',
  ignore: '忽略',
  ignored: '忽略',
  reject: '忽略',
  rejected: '忽略',
  dismiss: '忽略',
  skip: '忽略',
  skipped: '忽略',
  drop: '忽略',
  defer: '待定',
  deferred: '待定',
  hold: '待定',
  pending: '待定',
  review: '待定',
  escalate: '升级',
  escalated: '升级',
}

function decisionLabel(value: unknown): string {
  const text = textOf(value)
  if (!text) return ''
  return DECISION_LABEL[text.toLowerCase()] || text
}

/** 工单动作 → 中文（未收录原样） */
const TICKET_ACTION_LABEL: Record<string, string> = {
  create: '创建',
  create_ticket: '创建',
  update: '更新',
  update_ticket: '更新',
  close: '关闭',
  reopen: '重开',
  assign: '指派',
  comment: '留言',
  reply: '回复',
}

function ticketActionLabel(value: unknown): string {
  const text = textOf(value)
  if (!text) return ''
  return TICKET_ACTION_LABEL[text.toLowerCase()] || text
}

/**
 * 工单 id：兼容 `ticket.ticket_id` / `ticket.id` / 顶层 `ticket_id`。
 *
 * 真实参数形如 `{"decision":"adopt","ticket":{"ticket_id":"6d136604-…"}}`。
 */
function ticketId(args: JsonRecord): string {
  const ticket = args.ticket
  if (ticket && typeof ticket === 'object' && !Array.isArray(ticket)) {
    const row = ticket as JsonRecord
    const id = shortId(row.ticket_id ?? row.ticketId ?? row.id ?? row.key)
    if (id) return id
  }
  return shortId(args.ticket_id ?? args.ticketId)
}

/** 资源路径缩短：`ticket/6d136604-…/result` → `ticket/6d136604…/result` */
function shortenResource(resource: string): string {
  const trimmed = resource.trim()
  if (!trimmed) return ''
  const isPath = trimmed.includes('/')
  if (!isPath) return shortId(trimmed, 12)
  return trimmed
    .split('/')
    .map((segment) => (segment.length > 12 ? shortId(segment, ID_KEEP) : segment))
    .join('/')
}

// ───────────────────────── 参数摘要 ─────────────────────────

/** `orchestrator_eval`：事件 trigger_id */
function summarizeEval(args: JsonRecord): string {
  const id = shortId(args.trigger_id ?? args.triggerId ?? args.event_id ?? args.eventId)
  if (id) return `事件 ${id}`
  const first = firstScalar(args)
  return first ? clip(first.text) : ''
}

/** `orchestrator_eval_decide`：决定 + 工单 */
function summarizeEvalDecide(args: JsonRecord): string {
  const decision = decisionLabel(args.decision ?? args.verdict ?? args.result)
  const id = ticketId(args)
  const parts: string[] = []
  if (decision) parts.push(decision)
  if (id) parts.push(decision ? `→ 工单 ${id}` : `工单 ${id}`)
  if (parts.length) return parts.join(' ')
  const reason = textOf(args.reason ?? args.note ?? args.message)
  return reason ? clip(reason, TEXT_MAX) : ''
}

/** `orchestrator_route`：决定条数 + 采纳/忽略分布 */
function summarizeRoute(args: JsonRecord): string {
  const list = Array.isArray(args.decisions)
    ? args.decisions
    : Array.isArray(args.items)
      ? args.items
      : null
  if (!list || !list.length) {
    const fallbackTicket = ticketId(args)
    if (fallbackTicket) return `工单 ${fallbackTicket}`
    const first = firstScalar(args)
    return first ? clip(first.text) : ''
  }
  const counts = new Map<string, number>()
  for (const entry of list) {
    let raw: unknown = entry
    if (entry && typeof entry === 'object' && !Array.isArray(entry)) {
      const row = entry as JsonRecord
      raw = row.decision ?? row.kind ?? row.action ?? row.result ?? row.type
    }
    const label = decisionLabel(raw) || '未标注'
    counts.set(label, (counts.get(label) || 0) + 1)
  }
  const detail = [...counts.entries()].map(([label, n]) => `${n} ${label}`).join(' / ')
  return `${list.length} 项决定：${detail}`
}

/** `orchestrator_read`：resource（字符串或 `{kind,id}` 对象） */
function summarizeRead(args: JsonRecord): string {
  const resource = args.resource ?? args.path ?? args.key ?? args.uri ?? args.target
  if (typeof resource === 'string') {
    const text = shortenResource(resource)
    if (text) return clip(text)
  }
  if (resource && typeof resource === 'object' && !Array.isArray(resource)) {
    const row = resource as JsonRecord
    const kind = textOf(row.kind ?? row.type)
    const id = shortId(row.ticket_id ?? row.id ?? row.key)
    if (kind && id) return clip(`${kind}/${id}`)
    if (id) return clip(id)
  }
  return genericSummary(args)
}

/** `orchestrator_reply`：human_action 优先，其次 text 前 80 字（去换行） */
function summarizeReply(args: JsonRecord): string {
  const action = textOf(args.human_action ?? args.humanAction)
  if (action) return clip(action, TEXT_MAX)
  const actionRow = args.human_action ?? args.humanAction
  if (actionRow && typeof actionRow === 'object' && !Array.isArray(actionRow)) {
    const row = actionRow as JsonRecord
    const label = textOf(row.label ?? row.title ?? row.kind ?? row.action)
    if (label) return clip(label, TEXT_MAX)
  }
  const body = textOf(args.text ?? args.message ?? args.content)
  if (body) return clip(body, TEXT_MAX)
  return genericSummary(args)
}

/** `orchestrator_ticket`：工单 + 动作 */
function summarizeTicket(args: JsonRecord): string {
  const id = ticketId(args)
  const action = ticketActionLabel(args.action ?? args.op ?? args.operation)
  const parts: string[] = []
  if (id) parts.push(`工单 ${id}`)
  if (action) parts.push(action)
  if (parts.length) return parts.join(' · ')
  return genericSummary(args)
}

/**
 * 工具调用 → 人话摘要（≤120 字，单行）。
 *
 * 历史 timeline 与实时 SSE 共用：`AiTab` 的 `ToolActivity` 直接传进来即可。
 */
export function supervisorToolSummary(item: SupervisorToolItemLike): string {
  const name = (typeof item.name === 'string' ? item.name : '').trim()
  const meta = supervisorToolMeta(name)
  // 未收录的工具 label 就是原始 name（supervisorToolMeta 的契约），据此判断是否「已知」
  const known = meta.label !== name
  const raw = argsTextOf(item)
  const args = parseArgs(raw)

  if (!args) {
    // 已知工具优先做"截断 JSON 的部分提取"（eval_decide 的 direction 字段常把参数截到 2000 字）
    if (known) {
      const partial = partialSummary(name, raw)
      if (partial) return clip(partial)
    }
    const text = clip(raw, 96)
    if (!text) return '（无参数）'
    return clip(`${name || '工具'} · ${text}`)
  }

  if (!known) {
    const first = firstScalar(args)
    const detail = first ? `${first.key}=${first.text}` : clip(raw, 80)
    return clip(`${name || '工具'} · ${detail}`)
  }

  let summary = ''
  switch (name) {
    case 'orchestrator_eval':
      summary = summarizeEval(args)
      break
    case 'orchestrator_eval_decide':
      summary = summarizeEvalDecide(args)
      break
    case 'orchestrator_route':
      summary = summarizeRoute(args)
      break
    case 'orchestrator_read':
      summary = summarizeRead(args)
      break
    case 'orchestrator_reply':
      summary = summarizeReply(args)
      break
    case 'orchestrator_ticket':
      summary = summarizeTicket(args)
      break
    default:
      summary = ''
      break
  }
  if (!summary) summary = genericSummary(args)
  if (!summary) {
    const first = firstScalar(args)
    summary = first ? first.text : ''
  }
  return summary ? clip(summary) : '（无摘要）'
}

// ───────────────────────── 结果摘要 ─────────────────────────

/**
 * 工具结果 → 结果摘要（≤120 字，单行）。
 *
 * - `done === false` → 「执行中…」（实时行还没等到结果）
 * - 输出不是 JSON → 原文单行截断（`is_error` 加「失败 · 」前缀）
 * - JSON → status / decision / ok / results / items / count / ticket_id，
 *   都没有时退回 error / message / reason / detail
 *
 * `callItem` 预留给「结果行没带 name」的合并场景（当前只用于保持调用签名稳定）。
 */
export function supervisorToolResult(
  item: SupervisorToolItemLike,
  callItem?: SupervisorToolItemLike,
): string {
  const isError = item.isError === true
  if (item.done === false) return '执行中…'
  const raw = outputTextOf(item)
  if (!raw.trim()) return isError ? '失败（无输出）' : '完成（无输出）'

  const value = parseOutput(raw)
  const record =
    value && typeof value === 'object' && !Array.isArray(value) ? (value as JsonRecord) : null

  if (!record) {
    // 顶层数组（有些工具直接返回列表）：只给条数，不铺原始 JSON
    if (Array.isArray(value)) {
      const body = `${value.length} 项结果`
      return isError ? clip(`失败 · ${body}`) : body
    }
    // 输出被后端截断（实测 4000 字）：能提取 status/decision/total_chars 就先给出来
    const partial = partialResultSummary(raw, isError)
    if (partial) return partial
    const body = clip(raw)
    return clip(isError ? `失败 · ${body}` : body)
  }

  const parts: string[] = []
  const status = record.status ?? record.state
  const statusText = textOf(status)
  if (statusText) parts.push(`状态 ${clip(statusText, 24)}`)

  const decision = decisionLabel(record.decision ?? record.verdict)
  if (decision) parts.push(`决定 ${decision}`)

  if (typeof record.ok === 'boolean') parts.push(record.ok ? '成功' : '失败')

  const results = record.results
  if (Array.isArray(results)) {
    parts.push(`${results.length} 项结果`)
  } else if (typeof results === 'number' && Number.isFinite(results)) {
    parts.push(`${results} 项结果`)
  } else if (results && typeof results === 'object') {
    const count = (results as JsonRecord).count
    parts.push(
      typeof count === 'number' && Number.isFinite(count)
        ? `${count} 项结果`
        : `${Object.keys(results).length} 项结果`,
    )
  }

  const items = record.items
  if (Array.isArray(items)) {
    parts.push(`${items.length} 条`)
  } else if (typeof items === 'number' && Number.isFinite(items)) {
    parts.push(`${items} 条`)
  }

  const count = record.count
  if (
    typeof count === 'number' &&
    Number.isFinite(count) &&
    !parts.some((part) => part.endsWith('条'))
  ) {
    parts.push(`${count} 条`)
  }

  const id = ticketId(record)
  if (id) parts.push(`工单 ${id}`)

  // 结构化字段之外的错误/说明：字段少的时候补进去（"失败"两个字没有排障价值）
  const message =
    textOf(record.error) ||
    textOf(record.message) ||
    textOf(record.reason) ||
    textOf(record.detail)
  if (message && parts.length < 3 && !parts.some((part) => part.includes(message))) {
    parts.push(clip(message, TEXT_MAX))
  }

  // 只有正文的工具（读取/检索类）：给正文开头，比"完成"两个字有用
  if (!parts.length) {
    const text = textOf(record.text)
    if (text) parts.push(clip(text, TEXT_MAX))
  }
  if (!parts.length) {
    const totalChars = record.total_chars
    if (typeof totalChars === 'number' && Number.isFinite(totalChars)) {
      parts.push(`${totalChars} 字`)
    }
  }

  if (!parts.length) {
    // 结构化但没有任何可读字段：至少说明"有输出"，不留空行
    return isError ? '失败（结构化输出）' : '完成（结构化输出）'
  }

  const body = parts.join(' · ')
  if (isError) {
    // 已从 ok=false 得到「失败」时不重复；否则加红色语义前缀
    return body.startsWith('失败') ? clip(body) : clip(`失败 · ${body}`)
  }
  return clip(body)
}

/**
 * 展开详情用的参数/结果文本：合法 JSON 格式化（2 空格缩进），否则原文。
 *
 * `argsFull` / `outputFull` 可能已被后端/前端截断（末尾 `…`），这时 JSON 不合法，
 * 直接显示原文即可，不报错。
 */
export function prettySupervisorToolJson(text?: string | null): string {
  const raw = typeof text === 'string' ? text.trim() : ''
  if (!raw) return ''
  let value = parseJson(raw)
  if (value === undefined) return raw
  // 兼容「JSON 字符串里再套一层 JSON」（二次序列化的工具参数）：解析后格式化内层
  if (typeof value === 'string') {
    const inner = parseJson(value)
    if (inner !== undefined) value = inner
  }
  try {
    const pretty = JSON.stringify(value, null, 2)
    return typeof pretty === 'string' ? pretty : raw
  } catch {
    return raw
  }
}

// ───────────────────────── 耗时 ─────────────────────────

/**
 * 工具耗时（只在实时 SSE 行上显示）。
 *
 * 历史 timeline 的 `startedAt` 是页面加载时间，不是工具运行时间，所以必须
 * `live === true` 才计算；跨重连/补拉的时间差（>120s）也视为不可信，省略。
 */
export function supervisorToolDuration(item: SupervisorToolItemLike): string {
  if (item.live !== true) return ''
  const start = item.startedAt ? Date.parse(item.startedAt) : NaN
  const end = item.finishedAt ? Date.parse(item.finishedAt) : NaN
  if (!Number.isFinite(start) || !Number.isFinite(end)) return ''
  const ms = end - start
  if (ms < 0 || ms > DURATION_MAX_MS) return ''
  if (ms < 1_000) return `${Math.round(ms)}ms`
  const seconds = ms / 1_000
  return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`
}
