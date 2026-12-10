/**
 * 公司群聊与多 main-agent 编排（P17 M1）。
 *
 * 重要边界（见 docs/agent/P17_GROUP_CHAT.md）：
 * - 主管与 8 位员工都是彼此独立的 main-agent，各自拥有独立 SessionStore；
 * - 员工不是主管的 subagent；TaskRunner 的 task-* 会话仍只代表某个 main-agent 的子代理任务；
 * - 群消息是展示/审计事实，不替代各 main-agent 的私有上下文。
 */
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs'
import { join } from 'node:path'
import { AgentLoop } from './agent.ts'
import type { EngineConfig } from './config.ts'
import { DEPARTMENTS, departmentById, type Department } from './departments.ts'
import type { EngineEvent } from './protocol.ts'
import { SessionStore } from './session.ts'
import { TeamStore, type TeamMember } from './team.ts'
import type { TaskRecord, TaskRunner } from './tasks.ts'
import { ToolRegistry } from './tools.ts'

export type GroupMemberKind = 'user' | 'main-agent'
export type GroupSenderKind = 'user' | 'main-agent'
export type GroupMessageKind =
  | 'user'
  | 'agent'
  | 'task'
  | 'audit'
  | 'system'
  | 'subagent'
  | 'final'

export interface GroupMember {
  id: string
  kind: GroupMemberKind
  role: 'user' | 'supervisor' | 'employee'
  name: string
  title: string
}

export interface GroupMessage {
  seq: number
  id: string
  at: string
  turn: number
  sender: { kind: GroupSenderKind; id: string; name: string }
  kind: GroupMessageKind
  text: string
  mentions: string[]
  reply_to?: string
  final?: boolean
  meta?: Record<string, unknown>
}

export interface GroupMemberStats {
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

export interface GroupState {
  status: 'idle' | 'running'
  turn: number
  active_member?: string
  last_message_seq: number
  members: GroupMember[]
  member_stats: GroupMemberStats[]
  retention?: { days: number; keep_last: number; interval_ms: number }
  backup_keep: number
  /** 员工独立会话当前正在执行（与群聊 busy 分离）。 */
  direct_busy?: string
}

export const GROUP_MEMBERS: GroupMember[] = [
  { id: 'user', kind: 'user', role: 'user', name: '老板', title: '人类' },
  { id: 'supervisor', kind: 'main-agent', role: 'supervisor', name: '公司主管', title: '统筹、审计与对老板汇报' },
  ...DEPARTMENTS.map<GroupMember>((department) => ({
    id: department.id,
    kind: 'main-agent',
    role: 'employee',
    name: department.name,
    title: department.title,
  })),
]

const EMPLOYEE_IDS = new Set(DEPARTMENTS.map((department) => department.id))

export function isEmployeeId(id: string): boolean {
  return EMPLOYEE_IDS.has(id)
}

export function memberById(id: string): GroupMember | undefined {
  return GROUP_MEMBERS.find((member) => member.id === id)
}

/** 群消息 append-only 存储。 */
export class GroupStore {
  private readonly path: string
  private readonly dir: string
  private readonly seqPath: string
  private readonly auditPath: string
  private readonly settingsPath: string
  private backupKeep: number
  private messages: GroupMessage[] = []
  private seq = 0

  constructor(stateDir: string, backupKeep = 20) {
    this.dir = join(stateDir, 'group')
    this.backupKeep = Math.max(0, Math.floor(backupKeep))
    mkdirSync(this.dir, { recursive: true })
    this.path = join(this.dir, 'messages.jsonl')
    this.seqPath = join(this.dir, 'seq.txt')
    this.auditPath = join(this.dir, 'audit.jsonl')
    this.settingsPath = join(this.dir, 'settings.json')
    if (existsSync(this.path)) {
      for (const line of readFileSync(this.path, 'utf8').split('\n')) {
        const text = line.trim()
        if (!text) continue
        try {
          const parsed = JSON.parse(text) as GroupMessage
          if (typeof parsed.seq === 'number' && parsed.seq > this.seq) this.seq = parsed.seq
          this.messages.push(parsed)
        } catch {
          // 撕裂尾行忽略
        }
      }
    }
    try {
      const storedSeq = Number(readFileSync(this.seqPath, 'utf8').trim())
      if (Number.isFinite(storedSeq) && storedSeq > this.seq) this.seq = storedSeq
    } catch {
      // 首次运行或尚未写入
    }
    try {
      const settings = JSON.parse(readFileSync(this.settingsPath, 'utf8')) as {
        backup_keep?: unknown
      }
      if (
        typeof settings.backup_keep === 'number' &&
        Number.isFinite(settings.backup_keep) &&
        settings.backup_keep >= 0
      ) {
        this.backupKeep = Math.min(Math.floor(settings.backup_keep), 500)
      }
    } catch {
      // 没有运行时设置
    }
  }

  getBackupKeep(): number {
    return this.backupKeep
  }

  getSettings(): Record<string, unknown> {
    try {
      return JSON.parse(readFileSync(this.settingsPath, 'utf8')) as Record<string, unknown>
    } catch {
      return {}
    }
  }

  updateSettings(patch: Record<string, unknown>): void {
    const settings = this.getSettings()
    writeFileSync(
      this.settingsPath,
      `${JSON.stringify({ ...settings, ...patch }, null, 2)}\n`,
      'utf8',
    )
  }

  setBackupKeep(value: number): number {
    this.backupKeep = Math.min(Math.max(0, Math.floor(value)), 500)
    this.updateSettings({ backup_keep: this.backupKeep })
    this.pruneBackups()
    this.recordAudit('settings', { backup_keep: this.backupKeep })
    return this.backupKeep
  }

  /**
   * 手动归档清理：删除 before 之前、且不在最近 keepLast 条内的消息。
   * 先写备份文件再原子替换；seq 不回退，避免清理后 seq 冲突。
   */
  prune(
    beforeIso: string,
    keepLast = 50,
    reason = 'manual-prune',
  ): { removed: number; backup: string; remaining: number } {
    const cutoff = Date.parse(beforeIso)
    if (!Number.isFinite(cutoff)) throw new Error('invalid_before')
    const keep = Math.max(0, Math.floor(keepLast))
    const preserveFrom = Math.max(0, this.messages.length - keep)
    const removed = this.messages.filter(
      (message, index) => index < preserveFrom && Date.parse(message.at) < cutoff,
    )
    if (removed.length === 0) {
      return { removed: 0, backup: '', remaining: this.messages.length }
    }
    const stamp = new Date().toISOString().replace(/[:.]/g, '-')
    const backupPath = join(this.dir, `messages.backup-${stamp}.jsonl`)
    writeFileSync(
      backupPath,
      removed.map((message) => JSON.stringify(message)).join('\n') + '\n',
      'utf8',
    )
    this.writeBackupMeta(backupPath, {
      source: reason,
      before: beforeIso,
      keep_last: keep,
      removed: removed.length,
    })
    const removedIds = new Set(removed.map((message) => message.seq))
    const remaining = this.messages.filter((message) => !removedIds.has(message.seq))
    const tmpPath = `${this.path}.tmp`
    writeFileSync(
      tmpPath,
      remaining.map((message) => JSON.stringify(message)).join('\n') +
        (remaining.length > 0 ? '\n' : ''),
      'utf8',
    )
    renameSync(tmpPath, this.path)
    this.messages = remaining
    this.persistSeq()
    this.pruneBackups()
    const backupName = backupPath.split(/[\\/]/).pop() ?? ''
    this.recordAudit('prune', {
      source: reason,
      before: beforeIso,
      keep_last: keep,
      removed: removed.length,
      remaining: remaining.length,
      backup: backupName,
    })
    return { removed: removed.length, backup: backupName, remaining: remaining.length }
  }

  private persistSeq(): void {
    writeFileSync(this.seqPath, String(this.seq), 'utf8')
  }

  /** 群消息归档备份列表（messages.backup-* / messages.before-restore-*）。 */
  listBackups(): Array<{
    name: string
    bytes: number
    modified_at: string
    message_count: number
    first_at: string
    last_at: string
    source: string
  }> {
    const pattern = /^messages\.(backup|before-restore)-.+\.jsonl$/
    const items: Array<{
      name: string
      bytes: number
      modified_at: string
      message_count: number
      first_at: string
      last_at: string
      source: string
    }> = []
    for (const name of readdirSync(this.dir)) {
      if (!pattern.test(name)) continue
      const path = join(this.dir, name)
      let bytes = 0
      let modifiedAt = ''
      try {
        const stat = statSync(path)
        bytes = stat.size
        modifiedAt = stat.mtime.toISOString()
      } catch {
        continue
      }
      let count = 0
      let firstAt = ''
      let lastAt = ''
      try {
        for (const line of readFileSync(path, 'utf8').split('\n')) {
          const text = line.trim()
          if (!text) continue
          try {
            const message = JSON.parse(text) as GroupMessage
            if (typeof message.seq !== 'number') continue
            count += 1
            if (!firstAt) firstAt = message.at
            lastAt = message.at
          } catch {
            // 忽略损坏行
          }
        }
      } catch {
        continue
      }
      let source = 'unknown'
      try {
        const meta = JSON.parse(readFileSync(`${path}.meta.json`, 'utf8')) as {
          source?: unknown
        }
        if (typeof meta.source === 'string') source = meta.source
      } catch {
        // 旧备份没有 sidecar
      }
      items.push({
        name,
        bytes,
        modified_at: modifiedAt,
        message_count: count,
        first_at: firstAt,
        last_at: lastAt,
        source,
      })
    }
    return items.sort((a, b) => (a.modified_at < b.modified_at ? 1 : -1))
  }

  private recordAudit(action: string, details: Record<string, unknown>): void {
    try {
      appendFileSync(
        this.auditPath,
        `${JSON.stringify({ at: new Date().toISOString(), action, ...details })}\n`,
        'utf8',
      )
    } catch {
      // 审计写失败不阻断主操作
    }
  }

  recordSettingsAudit(details: Record<string, unknown>): void {
    this.recordAudit('settings', details)
  }

  listAudit(limit = 50): Array<Record<string, unknown>> {
    if (!existsSync(this.auditPath)) return []
    const items: Array<Record<string, unknown>> = []
    for (const line of readFileSync(this.auditPath, 'utf8').split('\n')) {
      const text = line.trim()
      if (!text) continue
      try {
        const parsed = JSON.parse(text) as Record<string, unknown>
        if (typeof parsed.at === 'string') items.push(parsed)
      } catch {
        // 忽略损坏行
      }
    }
    return items.slice(-Math.max(1, Math.min(limit, 500))).reverse()
  }

  /** 导入归档消息：只允许受控字段；追加而非覆盖。 */
  importMessages(
    messages: Array<Record<string, unknown>>,
    dedupe = true,
  ): { imported: number; skipped: number; duplicates: number } {
    if (messages.length > 500) throw new Error('too_many_messages')
    let imported = 0
    let skipped = 0
    let duplicates = 0
    const existing = new Set(
      this.messages.map((message) => `${message.sender.id}\u0000${message.kind}\u0000${message.text.trim()}`),
    )
    for (const raw of messages) {
      try {
        const senderRaw = raw.sender
        if (senderRaw === null || typeof senderRaw !== 'object') {
          skipped += 1
          continue
        }
        const sender = senderRaw as Record<string, unknown>
        const senderId = typeof sender.id === 'string' ? sender.id : ''
        const senderKind = sender.kind === 'user' ? 'user' : 'main-agent'
        if (!senderId || !memberById(senderId)) {
          skipped += 1
          continue
        }
        const kindRaw = typeof raw.kind === 'string' ? raw.kind : 'agent'
        const allowedKinds = new Set([
          'user',
          'agent',
          'task',
          'audit',
          'system',
          'subagent',
          'final',
        ])
        const kind: GroupMessageKind = allowedKinds.has(kindRaw)
          ? (kindRaw as GroupMessageKind)
          : 'agent'
        const text = typeof raw.text === 'string' ? raw.text : ''
        if (!text.trim()) {
          skipped += 1
          continue
        }
        const mentions = Array.isArray(raw.mentions)
          ? raw.mentions.filter(
              (item): item is string => typeof item === 'string' && isEmployeeId(item),
            )
          : []
        const turn = typeof raw.turn === 'number' && raw.turn > 0 ? Math.floor(raw.turn) : 1
        const at =
          typeof raw.at === 'string' && Number.isFinite(Date.parse(raw.at))
            ? raw.at
            : new Date().toISOString()
        const key = `${senderId}\u0000${kind}\u0000${text.trim()}`
        if (dedupe && existing.has(key)) {
          duplicates += 1
          continue
        }
        existing.add(key)
        this.append({
          turn,
          sender: {
            kind: senderKind,
            id: senderId,
            name: typeof sender.name === 'string' ? sender.name : memberById(senderId)?.name ?? senderId,
          },
          kind,
          text: text.slice(0, 12_000),
          mentions,
          ...(typeof raw.reply_to === 'string' ? { reply_to: raw.reply_to } : {}),
          ...(raw.final === true ? { final: true } : {}),
          at,
        })
        imported += 1
      } catch {
        skipped += 1
      }
    }
    this.recordAudit('import', { imported, skipped, duplicates, dedupe })
    return { imported, skipped, duplicates }
  }

  private writeBackupMeta(path: string, meta: Record<string, unknown>): void {
    try {
      writeFileSync(
        `${path}.meta.json`,
        `${JSON.stringify({ ...meta, created_at: new Date().toISOString() }, null, 2)}\n`,
        'utf8',
      )
    } catch {
      // 元数据失败不影响备份本身
    }
  }

  /** 删除一个归档备份及其 sidecar；不允许删除当前消息文件。 */
  deleteBackup(name: string): boolean {
    if (!/^messages\.(backup|before-restore)-.+\.jsonl$/.test(name) || name.includes('/') || name.includes('\\')) {
      throw new Error('invalid_backup')
    }
    const path = join(this.dir, name)
    if (!existsSync(path)) throw new Error('backup_not_found')
    unlinkSync(path)
    try {
      unlinkSync(`${path}.meta.json`)
    } catch {
      // 没有 sidecar
    }
    this.recordAudit('backup_delete', { backup: name })
    return true
  }

  /**
   * 从备份恢复群消息；先备份当前 messages.jsonl（before-restore），再原子替换。
   * seq 不回退：恢复后继续使用清理/恢复前的最大 seq。
   */
  restoreBackup(name: string): { restored: number; safety_backup: string; last_seq: number } {
    if (!/^messages\.(backup|before-restore)-.+\.jsonl$/.test(name) || name.includes('/') || name.includes('\\')) {
      throw new Error('invalid_backup')
    }
    const backupPath = join(this.dir, name)
    if (!existsSync(backupPath)) throw new Error('backup_not_found')
    const messages: GroupMessage[] = []
    for (const line of readFileSync(backupPath, 'utf8').split('\n')) {
      const text = line.trim()
      if (!text) continue
      const message = JSON.parse(text) as GroupMessage
      if (typeof message.seq !== 'number' || typeof message.text !== 'string') {
        throw new Error('invalid_backup_content')
      }
      messages.push(message)
    }
    const stamp = new Date().toISOString().replace(/[:.]/g, '-')
    const safetyPath = join(this.dir, `messages.before-restore-${stamp}.jsonl`)
    const current = this.messages.map((message) => JSON.stringify(message)).join('\n')
    writeFileSync(safetyPath, current + (current ? '\n' : ''), 'utf8')
    this.writeBackupMeta(safetyPath, {
      source: 'before-restore',
      restored_from: name,
      current_count: this.messages.length,
    })
    const tmpPath = `${this.path}.tmp`
    writeFileSync(
      tmpPath,
      messages.map((message) => JSON.stringify(message)).join('\n') +
        (messages.length > 0 ? '\n' : ''),
      'utf8',
    )
    renameSync(tmpPath, this.path)
    this.messages = messages
    this.seq = Math.max(this.seq, ...messages.map((message) => message.seq))
    this.persistSeq()
    this.pruneBackups()
    const safetyName = safetyPath.split(/[\\/]/).pop() ?? ''
    this.recordAudit('restore', {
      backup: name,
      restored: messages.length,
      safety_backup: safetyName,
      last_seq: this.seq,
    })
    return {
      restored: messages.length,
      safety_backup: safetyName,
      last_seq: this.seq,
    }
  }

  /** 备份生命周期：只保留最近 backupKeep 个备份（0=不限制），删最旧。 */
  private pruneBackups(): void {
    if (this.backupKeep <= 0) return
    const pattern = /^messages\.(backup|before-restore)-.+\.jsonl$/
    const files = readdirSync(this.dir)
      .filter((name) => pattern.test(name))
      .map((name) => {
        try {
          return { name, mtime: statSync(join(this.dir, name)).mtimeMs }
        } catch {
          return null
        }
      })
      .filter((item): item is { name: string; mtime: number } => item !== null)
      .sort((a, b) => a.mtime - b.mtime)
    const excess = files.length - this.backupKeep
    for (let i = 0; i < excess; i += 1) {
      const name = files[i].name
      try {
        unlinkSync(join(this.dir, name))
        unlinkSync(join(this.dir, `${name}.meta.json`))
      } catch {
        // 已经不存在
      }
    }
    if (excess > 0) {
      this.recordAudit('backup_retention', {
        keep: this.backupKeep,
        removed: excess,
      })
    }
  }

  append(
    input: Omit<GroupMessage, 'seq' | 'id' | 'at'> & { at?: string },
  ): GroupMessage {
    const seq = ++this.seq
    const message: GroupMessage = {
      ...input,
      seq,
      id: `group-${seq}`,
      at: input.at ?? new Date().toISOString(),
    }
    this.messages.push(message)
    appendFileSync(this.path, `${JSON.stringify(message)}\n`, 'utf8')
    this.persistSeq()
    return message
  }

  list(after = 0, limit = 100): GroupMessage[] {
    const safeLimit = Math.min(Math.max(Math.floor(limit), 1), 500)
    const source =
      after > 0
        ? this.messages.filter((message) => message.seq > after).slice(0, safeLimit)
        : this.messages.slice(-safeLimit)
    return source
  }

  get lastSeq(): number {
    return this.seq
  }

  recent(limit = 8): GroupMessage[] {
    return this.messages.slice(-Math.max(1, limit))
  }
}

const GROUP_SUPERVISOR_PROMPT = [
  '你是「量化虚拟公司」的公司主管 main-agent，正在一个公司群聊里直接面对老板。',
  '群成员：老板、你（公司主管）、以及 8 位独立员工 main-agent：数据部/研究部/量化模型部/策略部/因子挖掘部/风控部/交易运营部/工程部。',
  '员工不是你的 subagent，不能被你继承上下文或替代；他们是独立 main-agent，只在你 @ 他们时被唤醒。',
  '处理老板消息的强制流程：',
  '1) 先判断是否需要员工；需要时用 employee_task 工具派活，工具参数 employee/instruction/acceptance。',
  '2) 等待员工在群里回复（工具结果会返回员工回复）。',
  '3) 员工回复后必须调用 audit_employee 审计：对照老板目标与 acceptance；数据/结论是否有依据、是否越权、是否回答了问题。verdict=pass/fail。',
  '3.1) 多个互不依赖的员工任务用 employee_task_many 一次并行派发（最多 4 个），不要串行等待。',
  '4) verdict=fail：给出具体退回原因，再次调用 employee_task 要求同一员工或换员工返工，最多 3 轮；重新派发后必须重新审计。',
  '5) 所有已派发员工都 audit_employee(pass) 后，必须调用 final_answer 提交最终汇报（先结论、再依据、未验证项明确标注）。没有 final_answer 的文本不会发给老板。',
  '科研结论先派研究部。研究部参与时，final_answer 只允许完整 citation_block，或仅写「无登记结论」。',
  '简单寒暄/不需要员工时，直接调用 final_answer，不必派活。',
  '不允许把员工没做的工作说成已完成，不允许编造公司数据；工具失败要如实说明。',
].join('\n')

const EMPLOYEE_PROMPT_SUFFIX = [
  '你是公司的独立员工 main-agent，不是主管的 subagent，也不是临时任务 worker。',
  '你只有在被主管（或老板）@ 时接收任务；回复直接进入公司群聊并 @主管，由主管审计后再汇报老板。',
  '在自己的独立会话中保留上下文；不要冒充主管，不要直接向老板做最终承诺。',
  '先给结论，再给依据；没有工具证据的数字不要编造。',
  '必须持续推进到可交付结论：不要只回复计划或开场白；工具调用后继续，完成或确认无法完成时给出明确结论。',
].join('\n')

type EmployeeRuntime = {
  department: Department
  session: SessionStore
  agent: AgentLoop
  lastReply: string
  streamText: string
  streamTurn: number
}

export class GroupOrchestrator {
  private readonly config: EngineConfig
  private readonly store: GroupStore
  private readonly emit: (event: EngineEvent) => void
  private readonly supervisorTools: ToolRegistry
  private readonly employeeTools: ToolRegistry
  private readonly taskRunner: TaskRunner | null
  private readonly teamStore: TeamStore
  private readonly skillsPrompt: string
  private readonly supervisorSession: SessionStore
  private readonly supervisorAgent: AgentLoop
  private readonly employees = new Map<string, EmployeeRuntime>()
  private status: 'idle' | 'running' = 'idle'
  private turn = 0
  private activeMember = ''
  private activeAgent: AgentLoop | null = null
  private readonly activeAgents = new Set<AgentLoop>()
  private supervisorLastReply = ''
  private supervisorStreamText = ''
  private activeTurn = 0
  private dispatchesThisTurn = 0
  private finalSubmitted = false
  private cancelRequested = false
  private readonly audits = new Map<
    string,
    { verdict: 'pass' | 'fail'; reason: string; at: string; round: number }
  >()
  private readonly dispatchedEmployees = new Set<string>()
  private researchReply = ''
  private researchUsed = false
  private dispatchesByEmployee = new Map<string, number>()
  private retentionTimer: ReturnType<typeof setInterval> | null = null
  private retentionFirstTimer: ReturnType<typeof setTimeout> | null = null
  private directEmployeeId: string | null = null

  constructor(
    config: EngineConfig,
    store: GroupStore,
    supervisorTools: ToolRegistry,
    employeeTools: ToolRegistry,
    emit: (event: EngineEvent) => void,
    skillsPrompt = '',
    taskRunner: TaskRunner | null = null,
  ) {
    this.config = config
    this.store = store
    this.emit = emit
    this.employeeTools = employeeTools
    this.taskRunner = taskRunner
    this.teamStore = new TeamStore(config.stateDir)
    this.skillsPrompt = skillsPrompt
    this.supervisorTools = supervisorTools.clone([
      'task_dispatch',
      'task_list',
      'task_status',
      'task_cancel',
    ])
    const researchTool = this.supervisorTools.get('research_query')
    if (researchTool) this.supervisorTools.register({
      ...researchTool,
      handler: (args, context) => {
        if (args.action === 'claim' || args.action === 'exp') this.researchUsed = true
        return researchTool.handler(args, context)
      },
    })
    this.supervisorTools.register({
      name: 'employee_task',
      description:
        '把一项工作派给公司某位独立员工 main-agent，并在群里 @ 他。员工会独立执行，完成后在群里 @主管 回复；结果作为工具结果返回给你用于审计。可用员工：data/research/model/strategy/factor/risk/trading-ops/engineering。',
      parameters: {
        type: 'object',
        properties: {
          employee: {
            type: 'string',
            enum: DEPARTMENTS.map((department) => department.id),
            description: '员工 main-agent id',
          },
          instruction: { type: 'string', description: '给该员工的具体任务说明（含交付要求）' },
          acceptance: {
            type: 'string',
            description: '验收标准；你稍后按此审计员工回复',
          },
        },
        required: ['employee', 'instruction'],
        additionalProperties: false,
      },
      handler: async (args) => {
        return await this.employeeTask(args)
      },
    })
    this.supervisorTools.register({
      name: 'employee_task_many',
      description:
        '并行派发多个互不依赖的员工任务（最多 4 个），全部员工会同时在各自独立会话中执行，结果一起返回给你审计。',
      parameters: {
        type: 'object',
        properties: {
          tasks: {
            type: 'array',
            minItems: 2,
            maxItems: 4,
            items: {
              type: 'object',
              properties: {
                employee: { type: 'string', enum: DEPARTMENTS.map((department) => department.id) },
                instruction: { type: 'string' },
                acceptance: { type: 'string' },
              },
              required: ['employee', 'instruction'],
              additionalProperties: false,
            },
          },
        },
        required: ['tasks'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const raw = args.tasks
        if (!Array.isArray(raw) || raw.length < 2 || raw.length > 4) {
          throw new Error('tasks 必须是 2..4 个并行员工任务')
        }
        const ids = raw
          .map((item) =>
            item !== null && typeof item === 'object'
              ? String((item as Record<string, unknown>).employee ?? '')
              : '',
          )
          .filter(Boolean)
        if (new Set(ids).size !== ids.length) throw new Error('同一批任务不能重复同一员工')
        const results = await Promise.all(
          raw.map((item) => this.employeeTask(item as Record<string, unknown>)),
        )
        return { count: results.length, results }
      },
    })
    this.supervisorTools.register({
      name: 'audit_employee',
      description:
        '审计某位员工刚提交的回复。verdict=pass 表示合格，之后才允许 final_answer；verdict=fail 表示退回，需要重新 employee_task 派发。每次重新派发后必须重新审计。',
      parameters: {
        type: 'object',
        properties: {
          employee: { type: 'string', enum: DEPARTMENTS.map((department) => department.id) },
          verdict: { type: 'string', enum: ['pass', 'fail'] },
          reason: { type: 'string', description: '审计理由/退回原因' },
        },
        required: ['employee', 'verdict', 'reason'],
        additionalProperties: false,
      },
      handler: async (args) => this.auditEmployee(args),
    })
    this.supervisorTools.register({
      name: 'final_answer',
      description:
        '向老板提交最终汇报。只有所有已派发员工都 audit_employee 通过后才允许调用；员工未审计/未通过时会被拒绝。',
      parameters: {
        type: 'object',
        properties: { text: { type: 'string', description: '给老板的最终汇报正文' } },
        required: ['text'],
        additionalProperties: false,
      },
      handler: async (args) => this.finalAnswer(args),
    })
    this.supervisorSession = new SessionStore(config.stateDir, 'group-supervisor')
    this.supervisorSession.ensureFile()
    this.supervisorAgent = new AgentLoop(
      {
        ...config,
        maxSteps: 16,
        systemPrompt: [GROUP_SUPERVISOR_PROMPT, ...(skillsPrompt ? [skillsPrompt] : [])].join(
          '\n\n',
        ),
      },
      this.supervisorSession,
      this.supervisorTools,
      (event) => this.onSupervisorEvent(event),
    )
    const saved = this.store.getSettings()
    const savedRetention = saved.retention
    if (savedRetention && typeof savedRetention === 'object') {
      const value = savedRetention as Record<string, unknown>
      if (typeof value.days === 'number' && value.days >= 0) {
        this.config.groupRetentionDays = Math.min(Math.floor(value.days), 3650)
      }
      if (typeof value.keep_last === 'number' && value.keep_last >= 0) {
        this.config.groupRetentionKeepLast = Math.min(Math.floor(value.keep_last), 500)
      }
      if (typeof value.interval_ms === 'number' && value.interval_ms >= 1000) {
        this.config.groupRetentionIntervalMs = Math.floor(value.interval_ms)
      }
    }
    this.scheduleRetention()
  }

  private clearRetentionTimers(): void {
    if (this.retentionTimer !== null) clearInterval(this.retentionTimer)
    if (this.retentionFirstTimer !== null) clearTimeout(this.retentionFirstTimer)
    this.retentionTimer = null
    this.retentionFirstTimer = null
  }

  private scheduleRetention(): void {
    this.clearRetentionTimers()
    if (this.config.groupRetentionDays <= 0) return
    this.retentionTimer = setInterval(() => {
      this.runScheduledRetention()
    }, this.config.groupRetentionIntervalMs)
    ;(this.retentionTimer as { unref?: () => void }).unref?.()
    this.retentionFirstTimer = setTimeout(() => {
      this.runScheduledRetention()
    }, this.config.groupRetentionFirstRunMs)
    ;(this.retentionFirstTimer as { unref?: () => void }).unref?.()
  }

  /** 运行时修改自动归档配置；持久化到 group/settings.json 并重排定时器。 */
  configureRetention(
    days: number,
    keepLast: number,
    intervalMs: number,
  ): { days: number; keep_last: number; interval_ms: number } {
    if (!Number.isFinite(days) || days < 0 || days > 3650) throw new Error('invalid_days')
    if (!Number.isFinite(keepLast) || keepLast < 0 || keepLast > 500) {
      throw new Error('invalid_keep_last')
    }
    if (!Number.isFinite(intervalMs) || intervalMs < 1000) {
      throw new Error('invalid_interval')
    }
    this.config.groupRetentionDays = Math.floor(days)
    this.config.groupRetentionKeepLast = Math.floor(keepLast)
    this.config.groupRetentionIntervalMs = Math.floor(intervalMs)
    this.store.updateSettings({
      retention: {
        days: this.config.groupRetentionDays,
        keep_last: this.config.groupRetentionKeepLast,
        interval_ms: this.config.groupRetentionIntervalMs,
      },
    })
    this.store.recordSettingsAudit?.({
      retention_days: this.config.groupRetentionDays,
      retention_keep_last: this.config.groupRetentionKeepLast,
      retention_interval_ms: this.config.groupRetentionIntervalMs,
    })
    this.scheduleRetention()
    return {
      days: this.config.groupRetentionDays,
      keep_last: this.config.groupRetentionKeepLast,
      interval_ms: this.config.groupRetentionIntervalMs,
    }
  }

  /** 定时归档：只在群 idle 且配置开启时执行；备份由 GroupStore.prune 保证。 */
  private runScheduledRetention(): void {
    if (this.status === 'running') return
    const days = this.config.groupRetentionDays
    if (days <= 0) return
    try {
      const before = new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString()
      const result = this.store.prune(
        before,
        this.config.groupRetentionKeepLast,
        'scheduled-retention',
      )
      if (result.removed > 0) {
        this.emit({
          type: 'group_retention',
          removed: result.removed,
          remaining: result.remaining,
          backup: result.backup,
          at: new Date().toISOString(),
        })
      }
    } catch (error) {
      this.emit({
        type: 'group_error',
        message: `自动归档失败：${error instanceof Error ? error.message : String(error)}`,
        at: new Date().toISOString(),
      })
    }
  }

  state(): GroupState {
    const memberStats: GroupMemberStats[] = []
    const collect = (memberId: string, session: SessionStore, agent: AgentLoop): void => {
      const sessionStats = session.stats()
      const snapshot = agent.snapshot()
      memberStats.push({
        member_id: memberId,
        messages: sessionStats.messages,
        user_messages: sessionStats.user_messages,
        assistant_messages: sessionStats.assistant_messages,
        tool_calls: sessionStats.tool_calls,
        tool_errors: sessionStats.tool_errors,
        input_tokens: snapshot.usage.inputTokens,
        output_tokens: snapshot.usage.outputTokens,
        total_tokens: snapshot.usage.totalTokens,
      })
    }
    collect('supervisor', this.supervisorSession, this.supervisorAgent)
    for (const [employeeId, runtime] of this.employees) {
      collect(employeeId, runtime.session, runtime.agent)
    }
    return {
      status: this.status,
      turn: this.turn,
      ...(this.activeMember ? { active_member: this.activeMember } : {}),
      last_message_seq: this.store.lastSeq,
      members: GROUP_MEMBERS,
      member_stats: memberStats,
      ...(this.config.groupRetentionDays > 0
        ? {
            retention: {
              days: this.config.groupRetentionDays,
              keep_last: this.config.groupRetentionKeepLast,
              interval_ms: this.config.groupRetentionIntervalMs,
            },
          }
        : {}),
      backup_keep: this.store.getBackupKeep(),
      ...(this.directEmployeeId ? { direct_busy: this.directEmployeeId } : {}),
    }
  }

  /** 员工 lead 的持久 team 投影（roster + 任务板）。 */
  teamProjection(employeeId: string): {
    employee_id: string
    lead: Record<string, unknown>
    roster: Array<Record<string, unknown>>
    tasks: Array<Record<string, unknown>>
    messages: Array<Record<string, unknown>>
    counts: { members: number; tasks: number; active_tasks: number }
  } {
    if (!isEmployeeId(employeeId)) throw new Error('unknown_employee')
    const department = departmentById(employeeId)
    const leadName = department?.name ?? employeeId
    const state = this.teamStore.list(employeeId, leadName)
    const lead: TeamMember = {
      ...state.lead,
      status: 'inactive',
      role: 'lead',
    }
    const roster = [
      {
        id: employeeId,
        name: leadName,
        role: 'lead',
        status: 'active',
        current: true,
        session_id: `employee-${employeeId}`,
      },
      ...state.members.map((member) => ({
        id: member.name,
        name: member.title || member.name,
        role: 'teammate',
        status: member.status,
        session_id: member.session_id,
        created_at: member.created_at,
        model: '',
        teammate_name: member.name,
      })),
    ]
    const tasks = state.tasks.map((task) => ({
      id: task.id,
      title: task.title,
      description: task.description,
      owner: task.owner || 'lead',
      owner_id: employeeId,
      status: task.status,
      ready: task.status === 'queued' && task.dependencies.every((id) => {
        const dep = state.tasks.find((item) => item.id === id)
        return dep === undefined || dep.status === 'done'
      }),
      dependencies: task.dependencies,
      write_scopes: task.write_scopes,
      revision: task.revision,
      created_at: task.created_at,
      updated_at: task.updated_at,
    }))
    return {
      employee_id: employeeId,
      lead: {
        id: employeeId,
        name: leadName,
        role: 'lead',
        status: 'active',
        current: true,
        session_id: `employee-${employeeId}`,
      },
      roster,
      tasks,
      messages: state.messages.map((message) => ({ ...message })),
      counts: {
        members: state.members.length,
        tasks: tasks.length,
        active_tasks: tasks.filter((task) => task.status === 'queued' || task.status === 'running').length,
      },
    }
  }

  /** 工作台对 team 的直接操作（spawn/interrupt/remove/task update）。 */
  teamOperation(
    employeeId: string,
    action: string,
    payload: Record<string, unknown>,
  ): Record<string, unknown> {
    if (!isEmployeeId(employeeId)) throw new Error('unknown_employee')
    const leadName = departmentById(employeeId)?.name ?? employeeId
    const name = String(payload.name ?? '').trim()
    if (action === 'spawn') {
      const result = this.teamStore.spawn(
        employeeId,
        leadName,
        name,
        String(payload.title ?? ''),
      )
      return { ok: true, member: result.member, team: this.teamProjection(employeeId) }
    }
    if (action === 'remove') {
      const removed = this.teamStore.removeMember(employeeId, leadName, name)
      return { ok: true, removed, team: this.teamProjection(employeeId) }
    }
    if (action === 'interrupt') {
      const member = this.teamStore.getMember(employeeId, leadName, name)
      const taskId = String(member.last_task_id ?? '')
      const interrupted = taskId && this.taskRunner
        ? this.taskRunner.cancel(taskId, employeeId)
        : false
      if (interrupted) {
        this.teamStore.updateMember(employeeId, leadName, member.name, {
          status: 'inactive',
          last_active_at: new Date().toISOString(),
        })
      }
      return { ok: true, interrupted, team: this.teamProjection(employeeId) }
    }
    if (action === 'task_update') {
      const taskId = String(payload.task_id ?? '')
      const revision = Number(payload.revision ?? 0)
      const patch: { status?: string; owner?: string } = {}
      if (typeof payload.status === 'string') patch.status = payload.status
      if (typeof payload.owner === 'string') patch.owner = payload.owner
      const updated = this.teamStore.updateTask(
        employeeId,
        leadName,
        taskId,
        revision,
        patch as { status?: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'; owner?: string },
      )
      return { ok: true, task: updated, team: this.teamProjection(employeeId) }
    }
    throw new Error(`unknown_team_action:${action}`)
  }

  /**
   * 员工独立主会话：老板直接在工作台发消息。
   * 不进入群聊、不触发主管；会话事件落到 employee-<id>。
   */
  async promptEmployeeDirect(employeeId: string, text: string): Promise<string> {
    if (!isEmployeeId(employeeId)) throw new Error('unknown_employee')
    const clean = text.trim()
    if (!clean) throw new Error('empty_text')
    if (this.status === 'running' || this.directEmployeeId !== null) {
      throw new Error('group_busy')
    }
    const runtime = this.ensureEmployee(employeeId)
    this.directEmployeeId = employeeId
    this.activeAgent = runtime.agent
    this.activeAgents.add(runtime.agent)
    runtime.streamText = ''
    runtime.streamTurn = 0
    try {
      const prompt = [
        await this.researchStartup(employeeId),
        '[老板直接打开你的独立会话，和你单独对话]',
        `老板说：${clean}`,
        '',
        '请直接回复老板，不要发群消息，不要 @主管；需要工具就调用，写操作仍走审批。',
      ].join('\n')
      await this.runAgentWithTimeout(
        runtime.agent,
        prompt,
        `direct-${employeeId}-${Date.now().toString(36)}`,
        this.config.groupEmployeeTimeoutMs,
      )
      if (this.cancelRequested) return ''
      return runtime.lastReply.trim()
    } finally {
      this.activeAgents.delete(runtime.agent)
      this.activeAgent = null
      this.directEmployeeId = null
      runtime.lastReply = ''
      runtime.streamText = ''
      runtime.streamTurn = 0
      this.cancelRequested = false
      this.emit({
        type: 'employee_direct_end',
        employee_id: employeeId,
        at: new Date().toISOString(),
      })
    }
  }

  prune(
    beforeIso: string,
    keepLast = 50,
    reason = 'manual-prune',
  ): { removed: number; backup: string; remaining: number } {
    if (this.status === 'running') throw new Error('group_busy')
    return this.store.prune(beforeIso, keepLast, reason)
  }

  backups(): Array<Record<string, unknown>> {
    return this.store.listBackups()
  }

  setBackupKeep(value: number): number {
    const keep = this.store.setBackupKeep(value)
    return keep
  }

  audit(limit = 50): { items: Array<Record<string, unknown>> } {
    return { items: this.store.listAudit(limit) }
  }

  importMessages(
    messages: Array<Record<string, unknown>>,
    dedupe = true,
  ): { imported: number; skipped: number; duplicates: number } {
    if (this.status === 'running') throw new Error('group_busy')
    return this.store.importMessages(messages, dedupe)
  }

  deleteBackup(name: string): { deleted: boolean; backup: string } {
    if (this.status === 'running') throw new Error('group_busy')
    this.store.deleteBackup(name)
    return { deleted: true, backup: name }
  }

  restoreBackup(name: string): {
    restored: number
    safety_backup: string
    last_seq: number
  } {
    if (this.status === 'running') throw new Error('group_busy')
    return this.store.restoreBackup(name)
  }

  messages(after = 0, limit = 100): { items: GroupMessage[]; next_after: number } {
    const items = this.store.list(after, limit)
    return {
      items,
      next_after: items.length > 0 ? items[items.length - 1].seq : after,
    }
  }

  interrupt(): boolean {
    if (this.status !== 'running') return false
    this.cancelRequested = true
    let interrupted = false
    for (const agent of this.activeAgents) {
      if (agent.interrupt()) interrupted = true
    }
    if (!interrupted && this.activeAgent !== null) {
      interrupted = this.activeAgent.interrupt()
    }
    return true
  }

  /** 单个 main-agent 超时：abort 该 agent 并让编排层继续收拾状态。 */
  private async runAgentWithTimeout(
    agent: AgentLoop,
    text: string,
    requestId: string,
    timeoutMs: number,
  ): Promise<void> {
    let timer: ReturnType<typeof setTimeout> | null = null
    try {
      await Promise.race([
        agent.run(text, requestId),
        new Promise<void>((_resolve, reject) => {
          timer = setTimeout(() => {
            agent.interrupt()
            reject(new Error('agent_timeout'))
          }, timeoutMs)
        }),
      ])
    } finally {
      if (timer !== null) clearTimeout(timer)
    }
  }

  /** 群内审批：主管/员工都是独立 main-agent，各自持有自己的 approval。 */
  resolveApproval(approvalId: string, approved: boolean): boolean {
    if (this.supervisorAgent.resolveApproval(approvalId, approved)) return true
    for (const runtime of this.employees.values()) {
      if (runtime.agent.resolveApproval(approvalId, approved)) return true
    }
    return false
  }

  pendingApprovals(): Array<Record<string, unknown>> {
    const items: Array<Record<string, unknown>> = []
    for (const item of this.supervisorAgent.pendingApprovals()) {
      items.push({ ...item, member_id: 'supervisor' })
    }
    for (const [employeeId, runtime] of this.employees) {
      for (const item of runtime.agent.pendingApprovals()) {
        items.push({ ...item, member_id: employeeId, employee_id: employeeId })
      }
    }
    return items
  }

  async submitUser(text: string, mentions: string[] = []): Promise<void> {
    if (this.status === 'running') throw new Error('group_busy')
    const clean = text.trim()
    if (!clean) throw new Error('group_empty_text')
    const employeeMentions = [...new Set(mentions.filter((id) => isEmployeeId(id)))]
    this.status = 'running'
    this.turn += 1
    const turn = this.turn
    this.activeTurn = turn
    this.supervisorLastReply = ''
    this.supervisorStreamText = ''
    this.dispatchesThisTurn = 0
    this.dispatchesByEmployee.clear()
    this.finalSubmitted = false
    this.cancelRequested = false
    this.audits.clear()
    this.researchReply = ''
    this.researchUsed = false
    this.dispatchedEmployees.clear()
    this.emit({ type: 'group_turn', action: 'start', turn, at: new Date().toISOString() })

    const userMessage = this.store.append({
      turn,
      sender: { kind: 'user', id: 'user', name: '老板' },
      kind: 'user',
      text: clean,
      mentions: employeeMentions,
    })
    this.emitGroupMessage(userMessage)

    try {
      if (employeeMentions.length > 0) {
        const replied: Array<{ id: string; name: string }> = []
        for (const employeeId of employeeMentions) {
          const reply = await this.runEmployee(employeeId, clean, turn, userMessage.id, true)
          if (this.cancelRequested) break
          if (reply.trim() || employeeId === 'research') {
            const name = memberById(employeeId)?.name ?? employeeId
            const message = this.store.append({
              turn,
              sender: { kind: 'main-agent', id: employeeId, name },
              kind: 'agent',
              text: reply.trim() || '研究部回复未通过引用核对。',
              mentions: ['supervisor'],
              reply_to: userMessage.id,
            })
            this.emitGroupMessage(message)
            replied.push({ id: employeeId, name })
          }
        }
        // 老板直接 @ 员工时，员工回复也必须回到主管审计；
        // 直接对话没有走 employee_task，因此这里补登记为“本轮已派发”，允许 audit_employee。
        if (replied.length > 0 && !this.cancelRequested) {
          for (const item of replied) {
            this.dispatchedEmployees.add(item.id)
            this.dispatchesByEmployee.set(item.id, 1)
            this.dispatchesThisTurn += 1
          }
          const names = replied.map((item) => `@${item.name}`).join('、')
          await this.runSupervisor(
            [
              `老板刚才直接 @ 了 ${names}，员工已在群里完成回复。`,
              '本轮唯一任务：审计这些员工并回复老板。',
              '重要：忽略历史中任何未完成的旧指令、旧工具调用或旧审批；不要调用 sc_evidence_record 等写工具，不要派新员工。',
              '请立即：1) 对每位员工调用 audit_employee(verdict="pass" 或 "fail", reason="审计理由")；',
              '2) 审计通过后调用 final_answer(text="给老板的回复")；若不合格，才派回重做。',
            ].join('\n'),
            turn,
            3,
          )
        }
      } else {
        await this.runSupervisor(clean, turn)
      }
    } catch (error) {
      const message = this.store.append({
        turn,
        sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
        kind: 'system',
        text: `群聊执行失败：${error instanceof Error ? error.message : String(error)}`,
        mentions: [],
      })
      this.emitGroupMessage(message)
      this.emit({
        type: 'group_error',
        message: error instanceof Error ? error.message : String(error),
        at: new Date().toISOString(),
      })
    } finally {
      if (this.cancelRequested) {
        const message = this.store.append({
          turn,
          sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
          kind: 'system',
          text: '本轮已由老板停止；未完成的员工任务已中断。',
          mentions: [],
        })
        this.emitGroupMessage(message)
      }
      this.activeAgent = null
      this.activeMember = ''
      this.status = 'idle'
      this.emit({
        type: 'group_status',
        status: this.status,
        turn,
        at: new Date().toISOString(),
      })
      this.emit({ type: 'group_turn', action: 'end', turn, at: new Date().toISOString() })
    }
  }

  private async runSupervisor(text: string, turn: number, contextLimit = 6): Promise<void> {
    this.activeMember = 'supervisor'
    this.activeAgent = this.supervisorAgent
    this.activeAgents.add(this.supervisorAgent)
    this.supervisorStreamText = ''
    this.emit({
      type: 'group_status',
      status: 'running',
      turn,
      active_member: 'supervisor',
      at: new Date().toISOString(),
    })
    const prompt = [
      this.groupContextBlock(contextLimit),
      '[老板刚刚在群里说]',
      text,
      '',
      '请按主管流程处理；需要员工时调用 employee_task。只有审计合格后才给老板最终汇报。',
    ].join('\n')
    try {
      await this.runAgentWithTimeout(
        this.supervisorAgent,
        prompt,
        `group-${turn}-supervisor`,
        this.config.groupSupervisorTimeoutMs,
      )
    } catch (error) {
      this.activeAgents.delete(this.supervisorAgent)
      this.emit({
        type: 'group_stream_end',
        member_id: 'supervisor',
        turn,
        at: new Date().toISOString(),
      })
      this.supervisorStreamText = ''
      throw error
    }
    if (this.cancelRequested) {
      this.activeAgents.delete(this.supervisorAgent)
      this.emit({
        type: 'group_stream_end',
        member_id: 'supervisor',
        turn,
        at: new Date().toISOString(),
      })
      this.supervisorStreamText = ''
      return
    }
    const reply = this.supervisorLastReply.trim()
    if (!this.finalSubmitted) {
      if (this.dispatchesThisTurn > 0) {
        const message = this.store.append({
          turn,
          sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
          kind: 'system',
          text: '本轮员工工作尚未完成审计通过，主管未提交 final_answer；不向老板输出未验收的最终汇报。',
          mentions: [],
        })
        this.emitGroupMessage(message)
      } else if (reply && !this.researchUsed && !/\bCLAIM-/i.test(reply)) {
        // 简单寒暄/无需员工的请求：允许用普通回复收尾。
        const message = this.store.append({
          turn,
          sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
          kind: 'final',
          text: reply,
          mentions: [],
          final: true,
        })
        this.emitGroupMessage(message)
      } else {
        this.emit({
          type: 'group_error',
          message: '主管没有返回可展示的文本',
          at: new Date().toISOString(),
        })
      }
    }
    this.emit({
      type: 'group_stream_end',
      member_id: 'supervisor',
      turn,
      at: new Date().toISOString(),
    })
    this.supervisorStreamText = ''
    this.activeAgents.delete(this.supervisorAgent)
  }

  private async auditEmployee(args: Record<string, unknown>): Promise<Record<string, unknown>> {
    const employeeId = String(args.employee ?? '').trim()
    const verdict = String(args.verdict ?? '').trim()
    const reason = String(args.reason ?? '').trim().slice(0, 1000)
    if (!isEmployeeId(employeeId)) throw new Error(`unknown_employee:${employeeId}`)
    if (verdict !== 'pass' && verdict !== 'fail') throw new Error('verdict 必须是 pass/fail')
    if (!this.dispatchedEmployees.has(employeeId)) {
      throw new Error(`${employeeId} 本轮尚未派发，不能审计`)
    }
    const round = this.dispatchesByEmployee.get(employeeId) ?? 1
    if (employeeId === 'research' && verdict === 'pass') {
      await this.checkResearchCitation(this.researchReply)
      if (round !== this.dispatchesByEmployee.get(employeeId)) throw new Error('研究部回复已更新，请重新审计')
    }
    this.audits.set(employeeId, {
      verdict,
      reason,
      at: new Date().toISOString(),
      round,
    })
    const employeeName = memberById(employeeId)?.name ?? employeeId
    const text =
      `审计 @${employeeName}：${verdict === 'pass' ? '通过' : '退回'}` +
      (reason ? `\n理由：${reason}` : '')
    const message = this.store.append({
      turn: this.activeTurn,
      sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
      kind: 'audit',
      text,
      mentions: [employeeId],
      meta: { employee: employeeId, verdict, reason, round },
    })
    this.emitGroupMessage(message)
    return { employee: employeeId, verdict, reason, recorded: true }
  }

  private async finalAnswer(args: Record<string, unknown>): Promise<Record<string, unknown>> {
    const text = String(args.text ?? '').trim()
    if (!text) throw new Error('final_answer.text 不能为空')
    if (text.length > 12000) throw new Error('final_answer 过长（最多 12000 字）')
    if (this.researchUsed || this.dispatchedEmployees.has('research') || /\bCLAIM-/i.test(text)) {
      await this.checkResearchCitation(text)
    }
    const missing = [...this.dispatchedEmployees].filter(
      (employeeId) => this.audits.get(employeeId)?.verdict !== 'pass',
    )
    if (missing.length > 0) {
      throw new Error(
        `以下员工尚未审计通过，不能提交最终汇报：${missing
          .map((id) => memberById(id)?.name ?? id)
          .join('、')}。请先 audit_employee(pass) 或退回返工。`,
      )
    }
    this.finalSubmitted = true
    const message = this.store.append({
      turn: this.activeTurn,
      sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
      kind: 'final',
      text,
      mentions: [],
      final: true,
      meta: { audited: [...this.dispatchedEmployees] },
    })
    this.emitGroupMessage(message)
    return { submitted: true, audited: [...this.dispatchedEmployees] }
  }

  private async employeeTask(args: Record<string, unknown>): Promise<Record<string, unknown>> {
    const employeeId = String(args.employee ?? '').trim()
    const instruction = String(args.instruction ?? '').trim()
    const acceptance = String(args.acceptance ?? '').trim()
    if (!isEmployeeId(employeeId)) throw new Error(`unknown_employee:${employeeId}`)
    if (!instruction) throw new Error('instruction 不能为空')
    if (instruction.length > 4000) throw new Error('instruction 过长（最多 4000 字）')
    if (this.dispatchesThisTurn >= 8) throw new Error('本轮员工派发次数已达上限（8）')
    const perEmployee = this.dispatchesByEmployee.get(employeeId) ?? 0
    if (perEmployee >= 3) throw new Error(`${employeeId} 本轮被退回次数已达上限（3）`)

    this.dispatchesThisTurn += 1
    this.dispatchesByEmployee.set(employeeId, perEmployee + 1)
    this.dispatchedEmployees.add(employeeId)
    // 新派发 = 新工作，之前对该员工的审计结论失效。
    this.audits.delete(employeeId)
    if (employeeId === 'research') this.researchReply = ''
    const employeeName = memberById(employeeId)?.name ?? employeeId
    const taskText = acceptance ? `${instruction}\n\n验收标准：${acceptance}` : instruction
    const taskMessage = this.store.append({
      turn: this.turn,
      sender: { kind: 'main-agent', id: 'supervisor', name: '公司主管' },
      kind: 'task',
      text: taskText,
      mentions: [employeeId],
      meta: { round: perEmployee + 1, ...(acceptance ? { acceptance } : {}) },
    })
    this.emitGroupMessage(taskMessage)

    const reply = await this.runEmployee(
      employeeId,
      instruction,
      this.turn,
      taskMessage.id,
      false,
    )
    if (reply.trim()) {
      const message = this.store.append({
        turn: this.turn,
        sender: { kind: 'main-agent', id: employeeId, name: employeeName },
        kind: 'agent',
        text: reply.trim(),
        mentions: ['supervisor'],
        reply_to: taskMessage.id,
      })
      this.emitGroupMessage(message)
    }
    return {
      employee: employeeId,
      employee_name: employeeName,
      round: perEmployee + 1,
      reply: reply.trim(),
      status: reply.trim() ? 'done' : 'empty',
    }
  }

  private async runEmployee(
    employeeId: string,
    instruction: string,
    turn: number,
    replyTo: string,
    directFromUser: boolean,
  ): Promise<string> {
    const runtime = this.ensureEmployee(employeeId)
    runtime.streamText = ''
    runtime.streamTurn = turn
    this.activeMember = employeeId
    this.activeAgent = runtime.agent
    this.activeAgents.add(runtime.agent)
    this.emit({
      type: 'group_status',
      status: 'running',
      turn,
      active_member: employeeId,
      at: new Date().toISOString(),
    })
    const audience = directFromUser ? '老板在群里直接 @你' : '主管在群里 @你'
    const prompt = [
      await this.researchStartup(employeeId),
      this.groupContextBlock(8),
      `[${audience}]`,
      instruction,
      '',
      '请独立完成该任务，完成后以员工身份回复群聊，@主管；不要直接给老板最终承诺。',
      `（回复关联消息：${replyTo}）`,
    ].join('\n')
    try {
      await this.runAgentWithTimeout(
        runtime.agent,
        prompt,
        `group-${turn}-${employeeId}-${Date.now().toString(36)}`,
        this.config.groupEmployeeTimeoutMs,
      )
      if (this.cancelRequested) return ''
      const reply = runtime.lastReply.trim()
      if (employeeId === 'research') {
        await this.checkResearchCitation(reply)
        this.researchReply = reply
      }
      if (!reply) {
        const employeeName = runtime.department.name
        const message = this.store.append({
          turn,
          sender: { kind: 'main-agent', id: employeeId, name: employeeName },
          kind: 'system',
          text: `${employeeName} 没有返回可展示内容（模型空响应），请重试或换一种指令。`,
          mentions: ['supervisor'],
          reply_to: replyTo,
        })
        this.emitGroupMessage(message)
      }
      return reply
    } catch (error) {
      const text = error instanceof Error ? error.message : String(error)
      const message = this.store.append({
        turn,
        sender: { kind: 'main-agent', id: employeeId, name: memberById(employeeId)?.name ?? employeeId },
        kind: 'system',
        text: `员工执行失败：${text}`,
        mentions: ['supervisor'],
        reply_to: replyTo,
      })
      this.emitGroupMessage(message)
      return ''
    } finally {
      this.activeAgents.delete(runtime.agent)
      this.emit({
        type: 'group_stream_end',
        member_id: employeeId,
        turn,
        at: new Date().toISOString(),
      })
      runtime.lastReply = ''
      runtime.streamText = ''
      runtime.streamTurn = 0
    }
  }

  private async researchStartup(employeeId: string): Promise<string> {
    if (employeeId !== 'research') return ''
    const outcome = await this.employeeTools.call('research_query', { action: 'startup' }, { signal: AbortSignal.timeout(16000) })
    if (!outcome.ok) return '科研注册表暂不可用。说明证据缺口，不引用登记结论。'
    const result = outcome.result as { now: string; context: string; source_coverage: string }
    return ['以下是本地科研导航资料。', `来源覆盖 ${result.source_coverage}`, result.now, result.context].join('\n')
  }

  private async checkResearchCitation(text: string): Promise<void> {
    const outcome = await this.employeeTools.call('research_query', { action: 'audit', text }, { signal: AbortSignal.timeout(16000) })
    if (!outcome.ok || (outcome.result as { passed?: boolean } | undefined)?.passed !== true) {
      throw new Error(`科研引用审计未通过：${outcome.error || '缺少可核对引用'}`)
    }
  }

  private ensureEmployee(employeeId: string): EmployeeRuntime {
    const existing = this.employees.get(employeeId)
    if (existing) return existing
    const department = departmentById(employeeId)
    if (department === undefined) throw new Error(`unknown_employee:${employeeId}`)
    const session = new SessionStore(this.config.stateDir, `employee-${employeeId}`)
    session.ensureFile()
    const runtime: EmployeeRuntime = {
      department,
      session,
      lastReply: '',
      streamText: '',
      streamTurn: 0,
      agent: undefined as unknown as AgentLoop,
    }
    const employeeConfig: EngineConfig = {
      ...this.config,
      model:
        this.config.departmentModels[employeeId] ||
        this.config.workerModel ||
        this.config.model,
      maxSteps: 24,
      systemPrompt: [
        department.prompt,
        EMPLOYEE_PROMPT_SUFFIX,
        ...(this.skillsPrompt ? [this.skillsPrompt] : []),
      ].join('\n'),
    }
    runtime.agent = new AgentLoop(
      employeeConfig,
      session,
      this.createEmployeeTools(employeeId),
      (event) => {
        if (event.type === 'assistant_delta' && typeof event.text === 'string') {
          if (employeeId === 'research' && this.directEmployeeId !== employeeId) return
          runtime.streamText += event.text
          if (this.directEmployeeId === employeeId) {
            this.emit({
              type: 'employee_delta',
              employee_id: employeeId,
              member_name: department.name,
              text: runtime.streamText,
              at: new Date().toISOString(),
            })
          } else {
            this.emit({
              type: 'group_delta',
              member_id: employeeId,
              member_name: department.name,
              turn: runtime.streamTurn || this.activeTurn,
              text: runtime.streamText,
              at: new Date().toISOString(),
            })
          }
        }
        if (event.type === 'message' && event.role === 'assistant') {
          const text = typeof event.text === 'string' ? event.text : ''
          if (text.trim()) runtime.lastReply = text
        }
        if (event.type === 'approval_request') {
          this.emit({ ...event, employee_id: employeeId })
        }
        if (event.type === 'approval_resolved') {
          this.emit({ ...event, employee_id: employeeId })
        }
      },
    )
    this.employees.set(employeeId, runtime)
    return runtime
  }

  /**
   * 员工 main-agent 的工具集 = 员工公司工具 + 它自己的 subagent 工具。
   * subagent 记录 owner_main_agent，不进入群成员/群消息。
   */
  /** teammate 执行期附加工具：sibling inbox 发送与读取。 */
  private createPeerTeamTools(
    employeeId: string,
    leadName: string,
    senderName: string,
  ): ToolRegistry {
    const tools = new ToolRegistry()
    tools.register({
      name: 'team_send',
      description:
        '给同一 team 的另一个 teammate 发送 inbox 消息；目标会在下次执行时收到，或可用 team_inbox 主动读取。',
      parameters: {
        type: 'object',
        properties: {
          to: { type: 'string', description: '目标 teammate 名字' },
          text: { type: 'string', description: '消息内容' },
        },
        required: ['to', 'text'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const to = String(args.to ?? '').trim().toLowerCase()
        const text = String(args.text ?? '').trim()
        if (!to || !text) throw new Error('to/text 不能为空')
        if (to === senderName) throw new Error('不能给自己发消息')
        const message = this.teamStore.sendMessage(
          employeeId,
          leadName,
          to,
          `[${senderName}] ${text}`,
          senderName,
        )
        return { queued: true, message_id: message.id, to }
      },
    })
    tools.register({
      name: 'team_inbox',
      description: '读取发给自己的团队 inbox 消息（近 20 条）。',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
      handler: async () =>
        this.teamStore
          .listMessages(employeeId, leadName, 100)
          .filter((message) => message.to === senderName)
          .slice(0, 20),
    })
    return tools
  }

  private createEmployeeTools(employeeId: string): ToolRegistry {
    const tools = this.employeeTools.clone()
    const runner = this.taskRunner
    const leadName = departmentById(employeeId)?.name ?? employeeId
    if (runner === null) return tools

    tools.register({
      name: 'team_spawn',
      description:
        '在你的名下创建一个持久具名 teammate（子 agent）。名字一旦创建不可复用；teammate 有自己的会话，不进入公司群成员。',
      parameters: {
        type: 'object',
        properties: {
          name: { type: 'string', description: '唯一小写名字，2..32 位字母/数字/连字符' },
          title: { type: 'string', description: 'teammate 的职责/标题' },
        },
        required: ['name'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const member = this.teamStore.spawn(
          employeeId,
          leadName,
          String(args.name ?? ''),
          String(args.title ?? ''),
        )
        return member
      },
    })

    tools.register({
      name: 'team_list',
      description: '查看你的持久 team：members / inbox 消息 / 共享任务板。',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
      handler: async () => this.teamStore.list(employeeId, leadName),
    })

    tools.register({
      name: 'team_message',
      description:
        '给一个具名 teammate 发送消息并等待它完成（复用该 teammate 的持久会话）。teammate 回复会返回给你。',
      parameters: {
        type: 'object',
        properties: {
          name: { type: 'string', description: 'teammate 名字' },
          text: { type: 'string', description: '消息/任务内容' },
          wait: {
            type: 'boolean',
            description: 'true=等待回复（默认）；false=立即返回 task_id，可用 team_check 查询',
          },
        },
        required: ['name', 'text'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const name = String(args.name ?? '').trim()
        const text = String(args.text ?? '').trim()
        const wait = args.wait !== false
        if (!text) throw new Error('text 不能为空')
        const member = this.teamStore.getMember(employeeId, leadName, name)
        const message = this.teamStore.sendMessage(employeeId, leadName, member.name, text)
        const pendingInbox = this.teamStore.takeInbox(employeeId, leadName, member.name)
        const inboxLines = pendingInbox
          .filter((item) => item.id !== message.id)
          .map((item) => `[来自 ${item.from} 的团队消息] ${item.text}`)
        this.teamStore.updateMember(employeeId, leadName, member.name, {
          status: 'running',
          last_active_at: new Date().toISOString(),
        })
        try {
          const task = await runner.dispatch(
            employeeId,
            `团队消息 → ${member.name}`,
            [
              `你是 ${leadName} 的持久 teammate「${member.name}」，职责：${member.title}。`,
              '你只和 lead 及其他 teammate 对话，不进入公司群聊。',
              ...(inboxLines.length ? ['未读团队消息：', ...inboxLines] : []),
              `Lead 的消息：${text}`,
            ].join('\n'),
            wait,
            employeeId,
            member.session_id,
            this.createPeerTeamTools(employeeId, leadName, member.name),
          )
          this.appendSubagentCard(employeeId, task)
          this.teamStore.updateMember(employeeId, leadName, member.name, {
            last_task_id: task.id,
            ...(wait
              ? {
                  status:
                    task.status === 'done'
                      ? ('inactive' as const)
                      : ('failed' as const),
                  last_active_at: new Date().toISOString(),
                }
              : {}),
          })
          if (wait) this.teamStore.markDelivered(employeeId, leadName, message.id)
          return { message_id: message.id, teammate: member.name, task, reply: task.result ?? '' }
        } catch (error) {
          this.teamStore.updateMember(employeeId, leadName, member.name, {
            status: 'failed',
            last_active_at: new Date().toISOString(),
          })
          throw error
        }
      },
    })

    tools.register({
      name: 'team_check',
      description: '查看某个 teammate 最近一次任务的执行状态；完成后会刷新 teammate 状态。',
      parameters: {
        type: 'object',
        properties: { name: { type: 'string' } },
        required: ['name'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const member = this.teamStore.getMember(employeeId, leadName, String(args.name ?? ''))
        const task = member.last_task_id ? runner.get(member.last_task_id, employeeId) : undefined
        if (task) {
          const status =
            task.status === 'done'
              ? ('inactive' as const)
              : task.status === 'failed' || task.status === 'cancelled'
                ? ('failed' as const)
                : ('running' as const)
          this.teamStore.updateMember(employeeId, leadName, member.name, {
            status,
            ...(task.status === 'done' ? { last_active_at: new Date().toISOString() } : {}),
          })
        }
        return { teammate: member.name, task: task ?? null }
      },
    })

    tools.register({
      name: 'team_interrupt',
      description: '中断某个 teammate 当前任务（仅限 lead）。不会删除 teammate 或消息。',
      parameters: {
        type: 'object',
        properties: { name: { type: 'string' } },
        required: ['name'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const member = this.teamStore.getMember(employeeId, leadName, String(args.name ?? ''))
        const cancelled = member.last_task_id
          ? runner.cancel(member.last_task_id, employeeId)
          : false
        this.teamStore.updateMember(employeeId, leadName, member.name, {
          status: cancelled ? 'inactive' : member.status,
          last_active_at: new Date().toISOString(),
        })
        return { teammate: member.name, interrupted: cancelled }
      },
    })

    tools.register({
      name: 'team_remove',
      description: '移除一个空闲 teammate；名字永久保留，不可复用。运行中的 teammate 不能移除。',
      parameters: {
        type: 'object',
        properties: { name: { type: 'string' } },
        required: ['name'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const removed = this.teamStore.removeMember(
          employeeId,
          leadName,
          String(args.name ?? ''),
        )
        return { removed }
      },
    })

    tools.register({
      name: 'team_task_create',
      description: '在你的共享任务板创建任务；可声明依赖与写入范围提示。',
      parameters: {
        type: 'object',
        properties: {
          title: { type: 'string' },
          description: { type: 'string' },
          dependencies: { type: 'array', items: { type: 'string' } },
          write_scopes: { type: 'array', items: { type: 'string' } },
        },
        required: ['title'],
        additionalProperties: false,
      },
      handler: async (args) =>
        this.teamStore.createTask(
          employeeId,
          leadName,
          String(args.title ?? ''),
          String(args.description ?? ''),
          Array.isArray(args.dependencies)
            ? args.dependencies.map((item) => String(item))
            : [],
          Array.isArray(args.write_scopes)
            ? args.write_scopes.map((item) => String(item))
            : [],
        ),
    })

    tools.register({
      name: 'team_task_update',
      description:
        '更新共享任务板任务（CAS：必须带当前 revision）。可 claim（status=running, owner=teammate）、complete（done）或改 owner。',
      parameters: {
        type: 'object',
        properties: {
          task_id: { type: 'string' },
          revision: { type: 'integer' },
          status: { type: 'string', enum: ['queued', 'running', 'done', 'failed', 'cancelled'] },
          owner: { type: 'string' },
        },
        required: ['task_id', 'revision'],
        additionalProperties: false,
      },
      handler: async (args) =>
        this.teamStore.updateTask(
          employeeId,
          leadName,
          String(args.task_id ?? ''),
          Number(args.revision ?? 0),
          {
            ...(typeof args.status === 'string'
              ? {
                  status: args.status as
                    | 'queued'
                    | 'running'
                    | 'done'
                    | 'failed'
                    | 'cancelled',
                }
              : {}),
            ...(typeof args.owner === 'string' ? { owner: args.owner } : {}),
          },
        ),
    })

    tools.register({
      name: 'subagent_dispatch',
      description:
        '派生一个属于你的 subagent（子代理）来分担你的工作；子代理不属于公司群成员，不会在群里发言，结果只返回给你。适合并行代码/数据核对。',
      parameters: {
        type: 'object',
        properties: {
          title: { type: 'string', description: '子任务标题（简短）' },
          instruction: { type: 'string', description: '给子代理的具体任务说明' },
          wait: {
            type: 'boolean',
            description: 'true=等待结果（默认）；false=立即返回 task_id，稍后用 subagent_status 查询',
          },
        },
        required: ['instruction'],
        additionalProperties: false,
      },
      handler: async (args) => {
        const instruction = String(args.instruction ?? '').trim()
        if (!instruction) throw new Error('instruction 不能为空')
        if (instruction.length > 4000) throw new Error('instruction 过长（最多 4000 字）')
        const task = await runner.dispatch(
          employeeId,
          String(args.title ?? '').trim().slice(0, 120),
          instruction,
          args.wait !== false,
          employeeId,
        )
        this.appendSubagentCard(employeeId, task)
        return task
      },
    })
    tools.register({
      name: 'subagent_list',
      description: '列出你派生的 subagent 任务及状态（只读）。',
      parameters: {
        type: 'object',
        properties: { limit: { type: 'integer', minimum: 1, maximum: 50 } },
        additionalProperties: false,
      },
      handler(args) {
        const limit = Number(args.limit ?? 20)
        return {
          tasks: runner.list(
            Number.isFinite(limit) ? Math.min(Math.max(Math.floor(limit), 1), 50) : 20,
            employeeId,
          ),
        }
      },
    })
    tools.register({
      name: 'subagent_status',
      description: '查询你自己派生的某个 subagent 任务详情。',
      parameters: {
        type: 'object',
        properties: { task_id: { type: 'string', minLength: 1 } },
        required: ['task_id'],
        additionalProperties: false,
      },
      handler(args) {
        return runner.get(String(args.task_id ?? ''), employeeId) ?? { error: 'task_not_found' }
      },
    })
    tools.register({
      name: 'subagent_cancel',
      description: '取消你自己派生的一个 subagent 任务。',
      parameters: {
        type: 'object',
        properties: { task_id: { type: 'string', minLength: 1 } },
        required: ['task_id'],
        additionalProperties: false,
      },
      handler(args) {
        const taskId = String(args.task_id ?? '')
        return { task_id: taskId, cancelled: runner.cancel(taskId, employeeId) }
      },
    })
    return tools
  }

  /** 员工 subagent 的活动以“员工名下子任务卡”入群；不新增群成员。 */
  private appendSubagentCard(employeeId: string, task: TaskRecord): void {
    const employeeName = memberById(employeeId)?.name ?? employeeId
    const statusText =
      { queued: '排队中', running: '运行中', done: '完成', failed: '失败', cancelled: '已取消' }[
        task.status
      ] ?? task.status
    const summary = task.result?.trim().slice(0, 500) ?? task.error?.trim().slice(0, 500) ?? ''
    const message = this.store.append({
      turn: this.activeTurn,
      sender: { kind: 'main-agent', id: employeeId, name: employeeName },
      kind: 'subagent',
      text: `${task.title || '子代理任务'}（${statusText}）${summary ? `\n${summary}` : ''}`,
      mentions: [],
      meta: {
        task_id: task.id,
        owner_main_agent: employeeId,
        status: task.status,
      },
    })
    this.emitGroupMessage(message)
  }

  private onSupervisorEvent(event: EngineEvent): void {
    if (event.type === 'assistant_delta' && typeof event.text === 'string') {
      if (this.researchUsed || this.dispatchedEmployees.has('research')) return
      this.supervisorStreamText += event.text
      this.emit({
        type: 'group_delta',
        member_id: 'supervisor',
        member_name: '公司主管',
        turn: this.activeTurn,
        text: this.supervisorStreamText,
        at: new Date().toISOString(),
      })
    }
    if (event.type === 'message' && event.role === 'assistant') {
      const text = typeof event.text === 'string' ? event.text : ''
      if (text.trim()) this.supervisorLastReply = text
    }
    if (event.type === 'error') {
      this.emit({ ...event, sender_id: 'supervisor' })
    }
    if (event.type === 'approval_request') {
      this.emit({ ...event, sender_id: 'supervisor' })
    }
  }

  private groupContextBlock(limit: number): string {
    const lines = this.store.recent(limit).map((message) => {
      const tag = message.kind === 'task' ? '任务' : message.kind === 'final' ? '汇报' : '消息'
      const mentions = message.mentions.length > 0 ? ` → @${message.mentions.join(' @')}` : ''
      return `[${tag}] ${message.sender.name}${mentions}: ${message.text.slice(0, 500)}`
    })
    return ['[公司群聊近况]', ...lines].join('\n')
  }

  private emitGroupMessage(message: GroupMessage): void {
    this.emit({ type: 'group_message', message, at: message.at })
  }
}
