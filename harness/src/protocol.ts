/**
 * Wire protocol between the Python host and the native harness engine.
 *
 * Transport: newline-delimited JSON over stdin/stdout (engine -> host events,
 * host -> engine commands). No network port, no token on disk.
 *
 * The event vocabulary follows the DeepSeek Harness reference implementation so
 * later modules (timeline, SSE, approvals) can port over without a second model.
 */

export interface Command {
  id: string
  cmd:
    | 'state'
    | 'messages'
    | 'prompt'
    | 'interrupt'
    | 'approval'
    | 'approvals'
    | 'tasks'
    | 'task_detail'
    | 'task_cancel'
    | 'sessions'
    | 'new_session'
    | 'switch_session'
    | 'branch'
    | 'tools_meta'
    | 'stats'
    | 'configure_reasoning'
    | 'group_state'
    | 'group_messages'
    | 'group_prompt'
    | 'group_interrupt'
    | 'group_prune'
    | 'group_backups'
    | 'group_restore'
    | 'group_backup_delete'
    | 'group_audit'
    | 'group_import'
    | 'employee_prompt'
    | 'team_state'
    | 'team_op'
    | 'configure_backup_keep'
    | 'configure_retention'
    | 'rename_session'
    | 'delete_session'
    | 'shutdown'
    | 'configure'
  text?: string
  after?: number
  before?: number
  limit?: number
  requestId?: string
  model?: string
  baseURL?: string
  approvalId?: string
  approved?: boolean
  reason?: string
  task_id?: string
  session_id?: string
  before_seq?: number
  name?: string
  reasoning_effort?: string
  attachments?: Array<{
    id?: string
    name?: string
    media_type?: string
    kind?: string
    size?: number
  }>
  images?: Array<{ media_type?: string; data?: string; filename?: string }>
  mentions?: string[]
  before_iso?: string
  keep_last?: number
  backup_name?: string
  messages?: Array<Record<string, unknown>>
  backup_keep?: number
  employee_id?: string
  team_action?: string
  teammate_name?: string
  team_title?: string
  task_id?: string
  revision?: number
  task_status?: string
  task_owner?: string
  retention_days?: number
  retention_keep_last?: number
  retention_interval_ms?: number
  dedupe?: boolean
}

export interface EngineEvent {
  type: string
  seq?: number
  at: string
  [key: string]: unknown
}

export function event(type: string, payload: Record<string, unknown> = {}): EngineEvent {
  return { type, at: new Date().toISOString(), ...payload }
}

export function serialize(record: unknown): string {
  return `${JSON.stringify(record)}\n`
}
