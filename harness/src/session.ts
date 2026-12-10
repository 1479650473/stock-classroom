/**
 * Durable session log for the native harness.
 *
 * P0 uses one append-only JSONL event log per session (the same event-sourced
 * shape as the reference DSH session), which keeps restart/replay trivial and
 * avoids an SQLite dependency in the engine process. Later milestones can swap
 * the storage backend without changing the projection API.
 */
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs'
import { basename, dirname, join } from 'node:path'

export interface StoredEvent {
  seq: number
  type: string
  at: string
  data: Record<string, unknown>
}

export interface TextMessage {
  seq: number
  role: 'user' | 'assistant'
  text: string
  at: string
  requestId?: string
  reasoning?: string
  durationMs?: number
  usage?: Record<string, unknown>
  attachments?: Array<Record<string, unknown>>
}

export class SessionStore {
  readonly sessionId: string
  readonly path: string
  private seq = 0
  private readonly events: StoredEvent[] = []

  constructor(stateDir: string, sessionId = 'native-supervisor') {
    this.sessionId = sessionId
    this.path = join(stateDir, 'sessions', `${sessionId}.events.jsonl`)
    mkdirSync(dirname(this.path), { recursive: true })
    if (existsSync(this.path)) this.load()
  }

  private load(): void {
    const lines = readFileSync(this.path, 'utf8').split('\n')
    for (const line of lines) {
      const text = line.trim()
      if (!text) continue
      try {
        const parsed = JSON.parse(text) as StoredEvent
        if (typeof parsed.seq !== 'number' || typeof parsed.type !== 'string') continue
        this.events.push(parsed)
        if (parsed.seq > this.seq) this.seq = parsed.seq
      } catch {
        // A torn trailing line is ignored; the engine never rewrites old events.
      }
    }
  }

  private static metaPath(stateDir: string, sessionId: string): string {
    return join(stateDir, 'sessions', `${sessionId}.meta.json`)
  }

  static sessionName(stateDir: string, sessionId: string): string {
    try {
      const parsed = JSON.parse(
        readFileSync(SessionStore.metaPath(stateDir, sessionId), 'utf8'),
      ) as { name?: unknown }
      return typeof parsed.name === 'string' ? parsed.name : ''
    } catch {
      return ''
    }
  }

  static renameSession(stateDir: string, sessionId: string, name: string): void {
    const trimmed = name.trim().slice(0, 40)
    writeFileSync(
      SessionStore.metaPath(stateDir, sessionId),
      `${JSON.stringify({ name: trimmed }, null, 2)}\n`,
      'utf8',
    )
  }

  static deleteSession(stateDir: string, sessionId: string): boolean {
    const events = join(stateDir, 'sessions', `${sessionId}.events.jsonl`)
    const meta = SessionStore.metaPath(stateDir, sessionId)
    let removed = false
    for (const path of [events, meta]) {
      try {
        if (existsSync(path)) {
          unlinkSync(path)
          removed = true
        }
      } catch {
        // ignore locked files; caller reports failure if nothing removed
      }
    }
    return removed
  }

  /** 会话列表（DSH 侧栏用）：扫描 `<state>/sessions/*.events.jsonl`，只读。 */
  static listSessions(stateDir: string): Array<{
    id: string
    name: string
    message_count: number
    last_at: string
    bytes: number
  }> {
    const dir = join(stateDir, 'sessions')
    if (!existsSync(dir)) return []
    const out: Array<{
      id: string
      name: string
      message_count: number
      last_at: string
      bytes: number
    }> = []
    for (const name of readdirSync(dir)) {
      if (!name.endsWith('.events.jsonl')) continue
      // 部门任务 worker 的会话不是用户会话，DSH 侧栏不展示。
      if (name.startsWith('task-')) continue
      const path = join(dir, name)
      let bytes = 0
      let mtime = 0
      try {
        const stat = statSync(path)
        bytes = stat.size
        mtime = stat.mtimeMs
      } catch {
        continue
      }
      let count = 0
      let lastAt = ''
      try {
        for (const line of readFileSync(path, 'utf8').split('\n')) {
          const text = line.trim()
          if (!text) continue
          try {
            const event = JSON.parse(text) as StoredEvent
            if (event.type !== 'user/message' && event.type !== 'assistant/message') continue
            if (typeof event.data?.text !== 'string' || !event.data.text.trim()) continue
            count += 1
            lastAt = event.at
          } catch {
            // 撕裂的尾行忽略
          }
        }
      } catch {
        continue
      }
      const id = basename(name, '.events.jsonl')
      out.push({
        id,
        name: SessionStore.sessionName(stateDir, id),
        message_count: count,
        last_at: lastAt,
        bytes,
      })
      void mtime
    }
    out.sort((a, b) => (a.last_at < b.last_at ? 1 : a.last_at > b.last_at ? -1 : 0))
    return out
  }

  /**
   * 从当前会话分叉：复制 seq < beforeSeq 的事件到新会话（重新编号），
   * 原会话保持不变。用于“编辑后重发 / 重新生成”。
   */
  static fork(
    source: SessionStore,
    stateDir: string,
    newSessionId: string,
    beforeSeq: number,
  ): SessionStore {
    const forked = new SessionStore(stateDir, newSessionId)
    for (const event of source.all) {
      if (event.seq >= beforeSeq) continue
      forked.append(event.type, event.data)
    }
    return forked
  }

  get lastSeq(): number {
    return this.seq
  }

  get all(): readonly StoredEvent[] {
    return this.events
  }

  append(type: string, data: Record<string, unknown> = {}): StoredEvent {
    const stored: StoredEvent = {
      seq: ++this.seq,
      type,
      at: new Date().toISOString(),
      data,
    }
    this.events.push(stored)
    appendFileSync(this.path, `${JSON.stringify(stored)}\n`, 'utf8')
    return stored
  }

  userMessage(
    text: string,
    requestId?: string,
    extra: Record<string, unknown> = {},
  ): StoredEvent {
    return this.append('user/message', {
      role: 'user',
      text,
      ...(requestId === undefined ? {} : { request_id: requestId }),
      ...extra,
    })
  }

  assistantMessage(text: string, extra: Record<string, unknown> = {}): StoredEvent {
    return this.append('assistant/message', { role: 'assistant', text, ...extra })
  }

  toolCall(
    callId: string,
    name: string,
    args: string,
    extra: Record<string, unknown> = {},
  ): StoredEvent {
    return this.append('tool/call', { call_id: callId, name, arguments: args, ...extra })
  }

  toolResult(
    callId: string,
    name: string,
    output: string,
    isError: boolean,
    extra: Record<string, unknown> = {},
  ): StoredEvent {
    return this.append('tool/result', {
      call_id: callId,
      name,
      output,
      is_error: isError,
      ...extra,
    })
  }

  /** Newest-first pages of durable text messages (for the chat UI). */
  messages(after = 0, limit = 100): TextMessage[] {
    const out: TextMessage[] = []
    for (const event of this.events) {
      if (event.seq <= after) continue
      if (event.type !== 'user/message' && event.type !== 'assistant/message') continue
      const text = typeof event.data.text === 'string' ? event.data.text : ''
      if (!text.trim()) continue
      const role = event.type === 'user/message' ? 'user' : 'assistant'
      out.push({
        seq: event.seq,
        role,
        text,
        at: event.at,
        ...(typeof event.data.request_id === 'string'
          ? { requestId: event.data.request_id }
          : {}),
        ...(typeof event.data.reasoning === 'string' && event.data.reasoning.trim()
          ? { reasoning: event.data.reasoning }
          : {}),
        ...(typeof event.data.duration_ms === 'number'
          ? { durationMs: event.data.duration_ms }
          : {}),
        ...(event.data.usage !== null && typeof event.data.usage === 'object'
          ? { usage: event.data.usage as Record<string, unknown> }
          : {}),
        ...(Array.isArray(event.data.attachments)
          ? { attachments: event.data.attachments as Array<Record<string, unknown>> }
          : {}),
      })
      if (out.length >= limit) break
    }
    return out
  }

  /** One page of durable text messages older than `before`（升序，供“加载更早”）。 */
  messagesBefore(before: number, limit = 100): TextMessage[] {
    if (before <= 0) return []
    const all = this.messages(0, Number.MAX_SAFE_INTEGER).filter(
      (message) => message.seq < before,
    )
    return all.slice(-Math.max(1, limit))
  }

  /** All durable text messages in order, used to rebuild model history on restart. */
  historyMessages(): Array<{ role: 'user' | 'assistant'; text: string; reasoning?: string }> {
    return this.messages(0, Number.MAX_SAFE_INTEGER).map(({ role, text, reasoning }) => ({
      role,
      text,
      ...(reasoning ? { reasoning } : {}),
    }))
  }

  /** 会话统计（用量、消息数、工具调用、时间跨度）。 */
  stats(): {
    messages: number
    user_messages: number
    assistant_messages: number
    tool_calls: number
    tool_errors: number
    first_at: string
    last_at: string
    duration_ms: number
    usage: { input: number; output: number; total: number; cached: number; reasoning: number }
  } {
    let user = 0
    let assistant = 0
    let toolCalls = 0
    let toolErrors = 0
    let firstAt = ''
    let lastAt = ''
    const usage = { input: 0, output: 0, total: 0, cached: 0, reasoning: 0 }
    for (const event of this.events) {
      if (!firstAt) firstAt = event.at
      lastAt = event.at
      if (event.type === 'user/message') user += 1
      if (event.type === 'assistant/message') {
        assistant += 1
        const item = event.data.usage
        if (item !== null && typeof item === 'object') {
          const u = item as Record<string, unknown>
          usage.input += Number(u.inputTokens ?? 0)
          usage.output += Number(u.outputTokens ?? 0)
          usage.total += Number(u.totalTokens ?? 0)
          usage.cached += Number(u.cachedTokens ?? 0)
          usage.reasoning += Number(u.reasoningTokens ?? 0)
        }
      }
      if (event.type === 'tool/call') toolCalls += 1
      if (event.type === 'tool/result' && event.data.is_error === true) toolErrors += 1
    }
    const start = firstAt ? Date.parse(firstAt) : Number.NaN
    const end = lastAt ? Date.parse(lastAt) : Number.NaN
    return {
      messages: user + assistant,
      user_messages: user,
      assistant_messages: assistant,
      tool_calls: toolCalls,
      tool_errors: toolErrors,
      first_at: firstAt,
      last_at: lastAt,
      duration_ms:
        Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, end - start) : 0,
      usage,
    }
  }

  /** 让空会话也落一个 event 文件，从而出现在会话列表中（不产生消息）。 */
  ensureFile(): void {
    if (this.events.length === 0) this.append('session/start', {})
  }

  messageCount(): number {
    return this.events.filter(
      (event) => event.type === 'user/message' || event.type === 'assistant/message',
    ).length
  }
}
