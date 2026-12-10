// 原生 Harness（P16-P0）API：/api/harness/*
// 安全：所有请求带桌面通道头；事件流用 fetch ReadableStream（EventSource 不能带头）。
import { API_BASE } from './client'

const CHANNEL_HEADER = 'X-Company-Channel'
const CHANNEL = 'desktop'

export interface HarnessUsage {
  inputTokens: number
  outputTokens: number
  totalTokens: number
  cachedTokens?: number
  reasoningTokens?: number
}

export interface HarnessContext {
  used: number
  limit: number
  percent: number
}

export interface HarnessState {
  status: 'idle' | 'running' | 'error' | 'stopped'
  sessionId?: string
  model?: string
  lastSeq?: number
  messageCount?: number
  turn?: number
  tools?: string[]
  usage?: HarnessUsage
  context?: HarnessContext
  thinkingMode?: 'enabled' | 'disabled'
  reasoningEffort?: '' | 'low' | 'high' | 'max'
  runtime?: { alive: boolean }
}

export interface HarnessStats {
  stats: {
    messages: number
    user_messages: number
    assistant_messages: number
    tool_calls: number
    tool_errors: number
    first_at: string
    last_at: string
    duration_ms: number
    usage: { input: number; output: number; total: number; cached: number; reasoning: number }
  }
  usage: HarnessUsage
  context: HarnessContext
  reasoning_effort: '' | 'low' | 'high' | 'max'
  thinking?: 'enabled' | 'disabled'
}

export interface HarnessAttachment {
  id: string
  name: string
  media_type: string
  size: number
  kind: 'image' | 'file'
}

export interface HarnessSession {
  id: string
  name?: string
  message_count: number
  last_at?: string
}

export interface HarnessSessions {
  current: string
  sessions: HarnessSession[]
}

export interface HarnessMessage {
  seq: number
  role: 'user' | 'assistant'
  text: string
  at: string
  requestId?: string
  reasoning?: string
  durationMs?: number
  usage?: HarnessUsage
  attachments?: HarnessAttachment[]
}

export interface HarnessMessages {
  items: HarnessMessage[]
  next_after: number
  message_count: number
}

export type GroupMemberRole = 'user' | 'supervisor' | 'employee'

export interface HarnessGroupMember {
  id: string
  kind: 'user' | 'main-agent'
  role: GroupMemberRole
  name: string
  title: string
}

export interface HarnessGroupMessage {
  seq: number
  id: string
  at: string
  turn: number
  sender: { kind: 'user' | 'main-agent'; id: string; name: string }
  kind: 'user' | 'agent' | 'task' | 'audit' | 'system' | 'subagent' | 'final'
  text: string
  mentions: string[]
  reply_to?: string
  final?: boolean
  meta?: Record<string, unknown>
}

export interface HarnessCompanyAutonomy {
  enabled: boolean
  interval_seconds: number
  max_runs_per_day: number
  cursor: number
  sent: number
  runs_today: number
  last_sent_at: string
  last_prompt: string
  last_error: string
  agenda: Array<{ id: string; title: string; prompt: string }>
  recent: Array<{ title: string; at: string; status: string }>
}

export function getCompanyAutonomy(): Promise<HarnessCompanyAutonomy> {
  return readJson('/api/harness/company/autonomy')
}

export function setCompanyAutonomy(
  action: 'start' | 'stop' | 'run_now' | 'update',
  payload: Record<string, unknown> = {},
): Promise<HarnessCompanyAutonomy> {
  return readJson('/api/harness/company/autonomy', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, ...payload }),
  })
}

export interface HarnessGroupMemberStats {
  member_id: string
  messages: number
  user_messages: number
  assistant_messages: number
  tool_calls: number
  tool_errors: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
}

export interface HarnessGroupState {
  status: 'idle' | 'running'
  turn: number
  active_member?: string
  last_message_seq: number
  members: HarnessGroupMember[]
  member_stats?: HarnessGroupMemberStats[]
  retention?: { days: number; keep_last: number; interval_ms: number }
  backup_keep?: number
  direct_busy?: string
}

export interface HarnessTask {
  id: string
  department: string
  department_name: string
  owner_main_agent?: string
  title: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  result?: string | null
  error?: string | null
  created_at: string
  updated_at?: string
  session_id?: string
  instruction?: string
}

export interface HarnessTaskEvent {
  seq: number
  type: 'message' | 'tool_call' | 'tool_result'
  role?: 'user' | 'assistant'
  text?: string
  name?: string
  arguments?: string
  output?: string
  is_error?: boolean
  at?: string
}

export interface HarnessTaskDetail {
  task: HarnessTask
  events: HarnessTaskEvent[]
}

export interface HarnessChange {
  id: string
  title: string
  summary: string
  diff: string
  status: 'proposed' | 'applied' | 'rejected' | 'rolled_back' | 'failed'
  created_at: string
  applied_at?: string | null
  files?: string[]
  error?: string | null
}

export interface HarnessDiagnostics {
  runtime: { alive: boolean }
  engine: {
    status?: string
    model?: string
    preset?: string
    tools?: number
    skills?: string[]
    mcp?: { ready: boolean } | null
  }
  approvals: { count: number }
  tasks: { total: number; running: number }
  changes: { count: number; proposed: number }
  attachments: { count: number; dir: string }
  legacy_dsh_runtime: { url: string; required_by_harness: boolean }
}

export interface HarnessDepartment {
  id: string
  name: string
  title: string
}

export interface HarnessApproval {
  approval_id: string
  call_id?: string
  name?: string
  arguments?: string
  reason?: string
  task_id?: string
  employee_id?: string
  member_id?: string
  at?: string
}

export type HarnessEvent =
  | { type: 'state'; state: HarnessState }
  | { type: 'status'; status: HarnessState['status']; at: string }
  | {
      type: 'message'
      role: 'user' | 'assistant'
      text: string
      seq: number
      at: string
      reasoning?: string
      duration_ms?: number
      usage?: HarnessUsage
      attachments?: HarnessAttachment[]
    }
  | { type: 'assistant_start'; turn: number; step: number; at: string }
  | { type: 'assistant_delta'; turn: number; step: number; text: string; at: string }
  | { type: 'reasoning_delta'; turn: number; step: number; text: string; at: string }
  | { type: 'assistant_end'; outcome: string; seq?: number; at: string }
  | { type: 'tool_call'; call_id: string; name: string; arguments: string; seq?: number; at: string }
  | { type: 'tool_result'; call_id: string; name: string; output: string; is_error: boolean; seq?: number; at: string; duration_ms?: number }
  | { type: 'turn'; action: 'start' | 'end'; turn: number; outcome?: string; at: string }
  | { type: 'task'; task: HarnessTask; at: string }
  | { type: 'approval_request'; approval_id: string; call_id: string; name: string; arguments: string; reason: string; at: string; employee_id?: string; member_id?: string; task_id?: string }
  | { type: 'approval_resolved'; approval_id: string; call_id: string; approved: boolean; approval_reason?: string; at: string }
  | { type: 'error'; code: string; message: string; at: string }
  | { type: 'group_message'; message: HarnessGroupMessage; at: string }
  | {
      type: 'group_delta'
      member_id: string
      member_name: string
      turn: number
      text: string
      at: string
    }
  | { type: 'group_stream_end'; member_id: string; turn: number; at: string }
  | {
      type: 'group_status'
      status: 'idle' | 'running'
      turn: number
      active_member?: string
      at: string
    }
  | { type: 'group_turn'; action: 'start' | 'end'; turn: number; at: string }
  | { type: 'group_error'; message: string; at: string }
  | {
      type: 'group_retention'
      removed: number
      remaining: number
      backup: string
      at: string
    }
  | {
      type: 'employee_delta'
      employee_id: string
      member_name?: string
      text: string
      at: string
    }
  | { type: 'employee_direct_end'; employee_id: string; at: string }
  | { type: 'employee_direct_error'; employee_id: string; message: string; at: string }
  | {
      type: 'subagent_event'
      task_id: string
      owner_main_agent?: string
      event: Record<string, unknown>
      at?: string
    }
  | { type: 'engine_stopped'; at: string }

function headers(): Record<string, string> {
  return { [CHANNEL_HEADER]: CHANNEL }
}

async function readJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { ...headers(), Accept: 'application/json', ...(init?.headers ?? {}) },
    cache: 'no-store',
  })
  let body: { code: number; data: T; error?: { message?: string } }
  try {
    body = (await response.json()) as typeof body
  } catch {
    throw new Error(
      response.status === 0
        ? '无法连接内置 Harness 后端'
        : `内置 Harness 返回异常（${response.status}）`,
    )
  }
  if (!response.ok || body.code !== 0) {
    throw new Error(body.error?.message || `请求失败（${response.status}）`)
  }
  return body.data
}

export function getHarnessState(): Promise<HarnessState> {
  return readJson<HarnessState>('/api/harness/state')
}

export interface HarnessModelInfo {
  model: string
  options: string[]
}

export function getHarnessModel(): Promise<HarnessModelInfo> {
  return readJson<HarnessModelInfo>('/api/harness/model')
}

export function setHarnessModel(model: string): Promise<HarnessModelInfo> {
  return readJson<HarnessModelInfo>('/api/harness/model', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
}

export function getHarnessStats(): Promise<HarnessStats> {
  return readJson<HarnessStats>('/api/harness/stats')
}

export interface HarnessProviderModel {
  id: string
  name?: string
  context_window?: number
  max_output_tokens?: number
  input_modalities?: string[]
  output_modalities?: string[]
  effort?: { supported_levels?: string[]; default_level?: string }
}

export interface HarnessProviderBalance {
  is_available: boolean
  balance_infos: Array<{
    currency: string
    total_balance: string
    granted_balance: string
    topped_up_balance: string
  }>
}

export function getProviderModels(): Promise<{ object: string; data: HarnessProviderModel[] }> {
  return readJson('/api/harness/provider/models')
}

export function getProviderBalance(): Promise<HarnessProviderBalance> {
  return readJson('/api/harness/provider/balance')
}

export function setHarnessReasoning(
  effort: 'auto' | 'off' | 'low' | 'high' | 'max',
): Promise<{ reasoning_effort: string; thinking?: string }> {
  return readJson('/api/harness/reasoning', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ effort }),
  })
}

export function getHarnessGroup(): Promise<HarnessGroupState> {
  return readJson<HarnessGroupState>('/api/harness/group')
}

export function getHarnessGroupMessages(
  after = 0,
  limit = 200,
): Promise<{ items: HarnessGroupMessage[]; next_after: number }> {
  return readJson(`/api/harness/group/messages?after=${after}&limit=${limit}`)
}

export function sendHarnessGroupMessage(
  text: string,
  mentions: string[] = [],
): Promise<{ accepted: boolean; request_id: string }> {
  return readJson('/api/harness/group/messages', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, mentions }),
  })
}

export function interruptHarnessGroup(): Promise<{ interrupted: boolean }> {
  return readJson('/api/harness/group/interrupt', { method: 'POST' })
}

export interface HarnessGroupExport {
  format: string
  exported_at: string
  state: HarnessGroupState
  messages: HarnessGroupMessage[]
}

export function exportHarnessGroup(): Promise<HarnessGroupExport> {
  return readJson('/api/harness/group/export')
}

export interface HarnessGroupBackup {
  name: string
  bytes: number
  modified_at: string
  message_count: number
  first_at: string
  last_at: string
  source?: string
}

export function getHarnessGroupBackups(): Promise<{ items: HarnessGroupBackup[] }> {
  return readJson('/api/harness/group/backups')
}

export interface HarnessGroupAuditItem {
  at: string
  action: string
  [key: string]: unknown
}

export interface HarnessTeamMember {
  id: string
  name: string
  role: 'lead' | 'teammate'
  status: 'active' | 'running' | 'inactive' | 'provisioning' | 'failed'
  current?: boolean
  teammate_name?: string
  task_id?: string
  task_status?: string
  model?: string
  session_id?: string
  created_at?: string
}

export interface HarnessTeamTask {
  id: string
  title: string
  description: string
  owner: string
  owner_id: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  ready: boolean
  dependencies: string[]
  write_scopes: string[]
  revision?: number
  created_at: string
  updated_at: string
}

export interface HarnessTeamProjection {
  employee_id: string
  lead: HarnessTeamMember
  roster: HarnessTeamMember[]
  tasks: HarnessTeamTask[]
  counts: { members: number; tasks: number; active_tasks: number }
}

export function employeeTeamOperation(
  employeeId: string,
  action: 'spawn' | 'remove' | 'interrupt' | 'task_update',
  payload: Record<string, unknown>,
): Promise<{ ok: boolean; team: HarnessTeamProjection }> {
  return readJson(`/api/harness/employees/${encodeURIComponent(employeeId)}/team/op`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, ...payload }),
  })
}

export function getHarnessEmployeeTeam(employeeId: string): Promise<HarnessTeamProjection> {
  return readJson<HarnessTeamProjection>(
    `/api/harness/employees/${encodeURIComponent(employeeId)}/team`,
  )
}

export function promptHarnessEmployee(
  employeeId: string,
  text: string,
): Promise<{ accepted: boolean; employee_id: string }> {
  return readJson(`/api/harness/employees/${encodeURIComponent(employeeId)}/prompt`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  })
}

export function getHarnessGroupAudit(limit = 50): Promise<{ items: HarnessGroupAuditItem[] }> {
  return readJson(`/api/harness/group/audit?limit=${limit}`)
}

export function setHarnessGroupBackupKeep(keep: number): Promise<{ backup_keep: number }> {
  return readJson('/api/harness/group/backup-keep', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ keep }),
  })
}

export function importHarnessGroupMessages(
  messages: Array<Record<string, unknown>>,
): Promise<{ imported: number; skipped: number; duplicates: number }> {
  return readJson('/api/harness/group/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ messages }),
  })
}

export function configureHarnessGroupRetention(
  days: number,
  keepLast: number,
  intervalMs: number,
): Promise<{ days: number; keep_last: number; interval_ms: number }> {
  return readJson('/api/harness/group/retention', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ days, keep_last: keepLast, interval_ms: intervalMs }),
  })
}

export function deleteHarnessGroupBackup(
  backup: string,
): Promise<{ deleted: boolean; backup: string }> {
  return readJson(`/api/harness/group/backups/${encodeURIComponent(backup)}`, {
    method: 'DELETE',
  })
}

export function restoreHarnessGroupBackup(
  backup: string,
): Promise<{ restored: number; safety_backup: string; last_seq: number }> {
  return readJson('/api/harness/group/restore', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ backup }),
  })
}

export function pruneHarnessGroup(
  before: string,
  keepLast = 50,
): Promise<{ removed: number; backup: string; remaining: number }> {
  return readJson('/api/harness/group/prune', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ before, keep_last: keepLast }),
  })
}

export function getHarnessSessions(): Promise<HarnessSessions> {
  return readJson<HarnessSessions>('/api/harness/sessions')
}

export function newHarnessSession(): Promise<HarnessSessions & { session_id: string }> {
  return readJson('/api/harness/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'new' }),
  })
}

export function switchHarnessSession(
  sessionId: string,
): Promise<HarnessSessions & { session_id: string }> {
  return readJson('/api/harness/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'switch', session_id: sessionId }),
  })
}

export interface HarnessToolMeta {
  name: string
  description: string
  requiresApproval: boolean
}

export interface HarnessPermissions {
  preset: string
  tools: HarnessToolMeta[]
}

export function getHarnessPermissions(): Promise<HarnessPermissions> {
  return readJson<HarnessPermissions>('/api/harness/permissions')
}

export interface HarnessSessionExport {
  format: string
  session: { id: string; name: string }
  event_count: number
  events: Array<Record<string, unknown>>
}

export function exportHarnessSession(sessionId: string): Promise<HarnessSessionExport> {
  return readJson(`/api/harness/sessions/${encodeURIComponent(sessionId)}/export`)
}

export function importHarnessSession(
  name: string,
  events: Array<Record<string, unknown>>,
): Promise<{ session_id: string; name: string; event_count: number }> {
  return readJson('/api/harness/sessions/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, events }),
  })
}

export function branchHarnessSession(
  beforeSeq: number,
): Promise<HarnessSessions & { session_id: string; before_seq: number }> {
  return readJson('/api/harness/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'branch', before_seq: beforeSeq }),
  })
}

export function renameHarnessSession(
  sessionId: string,
  name: string,
): Promise<HarnessSessions> {
  return readJson('/api/harness/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'rename', session_id: sessionId, name }),
  })
}

export function deleteHarnessSession(sessionId: string): Promise<HarnessSessions> {
  return readJson('/api/harness/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'delete', session_id: sessionId }),
  })
}

export function getHarnessMessages(
  after = 0,
  limit = 100,
  before = 0,
): Promise<HarnessMessages> {
  const query = before > 0 ? `before=${before}&limit=${limit}` : `after=${after}&limit=${limit}`
  return readJson<HarnessMessages>(`/api/harness/messages?${query}`)
}

export function sendHarnessMessage(
  text: string,
  attachments: string[] = [],
  fileRefs: string[] = [],
): Promise<{ accepted: boolean; request_id: string }> {
  return readJson('/api/harness/messages', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      text,
      attachments: attachments.map((id) => ({ id })),
      file_refs: fileRefs,
    }),
  })
}

export interface HarnessFileItem {
  path: string
  size: number
}

export function searchHarnessFiles(query: string): Promise<{ items: HarnessFileItem[]; count: number }> {
  return readJson(`/api/harness/files?q=${encodeURIComponent(query)}`)
}

export async function uploadHarnessAttachment(file: File): Promise<HarnessAttachment> {
  const form = new FormData()
  form.append('file', file)
  const response = await fetch(`${API_BASE}/api/harness/attachments`, {
    method: 'POST',
    headers: headers(),
    body: form,
    cache: 'no-store',
  })
  const body = (await response.json()) as {
    code: number
    data: HarnessAttachment
    error?: { message?: string }
  }
  if (!response.ok || body.code !== 0) {
    throw new Error(body.error?.message || `附件上传失败（${response.status}）`)
  }
  return body.data
}

export function harnessAttachmentUrl(attachmentId: string): string {
  return `${API_BASE}/api/harness/attachments/${encodeURIComponent(attachmentId)}`
}

export function interruptHarness(): Promise<{ interrupted: boolean }> {
  return readJson('/api/harness/interrupt', { method: 'POST' })
}

export function startHarness(): Promise<{ started: boolean }> {
  return readJson('/api/harness/start', { method: 'POST' })
}

export function stopHarness(): Promise<{ stopped: boolean }> {
  return readJson('/api/harness/stop', { method: 'POST' })
}

export function getHarnessTasks(): Promise<{ tasks: HarnessTask[]; departments: HarnessDepartment[] }> {
  return readJson('/api/harness/tasks')
}

export function getHarnessDiagnostics(): Promise<HarnessDiagnostics> {
  return readJson('/api/harness/diagnostics')
}

export function getHarnessChanges(): Promise<{ items: HarnessChange[]; count: number }> {
  return readJson('/api/harness/changes')
}

export function changeHarnessProposal(
  changeId: string,
  action: 'apply' | 'reject' | 'rollback',
): Promise<HarnessChange> {
  return readJson<HarnessChange>(
    `/api/harness/changes/${encodeURIComponent(changeId)}/${action}`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' },
  )
}

export function cancelHarnessTask(taskId: string): Promise<{ task_id: string; cancelled: boolean }> {
  return readJson(`/api/harness/tasks/${encodeURIComponent(taskId)}/cancel`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  })
}

export function getHarnessTaskDetail(taskId: string): Promise<HarnessTaskDetail> {
  return readJson<HarnessTaskDetail>(`/api/harness/tasks/${encodeURIComponent(taskId)}`)
}

export function getHarnessApprovals(): Promise<{ items: HarnessApproval[]; count: number }> {
  return readJson('/api/harness/approvals')
}

export function resolveHarnessApproval(
  approvalId: string,
  approved: boolean,
  reason = '',
): Promise<{ resolved: boolean; approved: boolean }> {
  return readJson('/api/harness/approvals', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ approval_id: approvalId, approved, reason }),
  })
}

export interface HarnessStreamHandlers {
  onEvent: (event: HarnessEvent) => void
  onError?: (message: string) => void
  onOpen?: () => void
}

/** 建立 SSE 流；返回 close()。断线由视图层重连（P0 先手动刷新/重连）。 */
export function openHarnessStream(handlers: HarnessStreamHandlers): () => void {
  const controller = new AbortController()
  void (async () => {
    const response = await fetch(`${API_BASE}/api/harness/stream?after=0`, {
      headers: { ...headers(), Accept: 'text/event-stream' },
      signal: controller.signal,
      cache: 'no-store',
    })
    if (!response.ok || response.body === null) {
      throw new Error(`事件流连接失败（${response.status}）`)
    }
    handlers.onOpen?.()
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    const consume = (line: string): void => {
      const text = line.trim()
      if (!text.startsWith('data:')) return
      const payload = text.slice(5).trim()
      if (!payload) return
      try {
        handlers.onEvent(JSON.parse(payload) as HarnessEvent)
      } catch {
        // 忽略无法解析的事件行
      }
    }
    for (;;) {
      const { done, value } = await reader.read()
      if (done) {
        if (!controller.signal.aborted) {
          handlers.onError?.('事件流已结束，正在重连')
        }
        break
      }
      buffer += decoder.decode(value, { stream: true })
      let newline = buffer.indexOf('\n')
      while (newline >= 0) {
        consume(buffer.slice(0, newline))
        buffer = buffer.slice(newline + 1)
        newline = buffer.indexOf('\n')
      }
    }
  })().catch((error: unknown) => {
    if (controller.signal.aborted) return
    handlers.onError?.(error instanceof Error ? error.message : '事件流断开')
  })
  return () => controller.abort()
}
