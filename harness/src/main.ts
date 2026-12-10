/**
 * Native harness engine entry point.
 *
 * Runs as a local child process managed by `backend/native_harness`.
 * Transport: one JSON object per line on stdin/stdout. stdout carries protocol
 * records only; diagnostics go to stderr.
 */
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { AgentLoop } from './agent.ts'
import { registerAttachmentTools } from './attachments.ts'
import { loadConfig } from './config.ts'
import { registerEngineeringTools } from './engineering.ts'
import { GroupOrchestrator, GroupStore } from './group.ts'
import { McpClient } from './mcp.ts'
import { runCode } from './ptc.ts'
import { loadSkills, registerCreatorTools, renderSkillsPrompt } from './skills.ts'
import { serialize, type Command, type EngineEvent } from './protocol.ts'
import { SessionStore } from './session.ts'
import { TaskRunner, TaskStore } from './tasks.ts'
import { createBuiltinTools, ToolRegistry } from './tools.ts'

const config = loadConfig(process.argv.slice(2))
let session = new SessionStore(config.stateDir)
const tools = createBuiltinTools()
const readOnlyTools = new ToolRegistry()
const departmentTools = new ToolRegistry()
const mcp = new McpClient()
const minimal = config.preset === 'minimal'
let mcpReady = false
if (!minimal) {
try {
  const mcpTools = await mcp.start()
  for (const tool of mcpTools) {
    const spec = {
      name: tool.name,
      description: tool.description,
      parameters: tool.inputSchema,
      requiresApproval: !tool.readOnly,
      async handler(args: Record<string, unknown>, context: { signal: AbortSignal }) {
        const result = await mcp.callTool(tool.name, args, context.signal)
        if (result.isError) throw new Error(result.text || 'MCP 工具失败')
        return result.parsed
      },
    }
    tools.register(spec)
    // 部门 worker 拿全部公司工具；写工具由 worker 审批链路拦截。
    departmentTools.register(spec)
    if (tool.readOnly) readOnlyTools.register(spec)
  }
  mcpReady = true
  console.error(`native-harness: MCP ready, ${mcpTools.length} tools`)
} catch (error) {
  console.error(
    `native-harness: MCP unavailable (${error instanceof Error ? error.message : 'error'})`,
  )
}
}

// Creator/技能：启动时加载 harness/skills/*.md；minimal 模式不注入工具。
const skills = loadSkills()
const skillsPrompt = minimal ? '' : renderSkillsPrompt(skills)
if (!minimal) {
  // 工程只读/提案工具：主管与部门 worker 都可用；应用由宿主审批后执行。
  registerEngineeringTools(tools, { stateDir: config.stateDir })
  registerEngineeringTools(readOnlyTools, { stateDir: config.stateDir })
  registerEngineeringTools(departmentTools, { stateDir: config.stateDir })
  if (skillsPrompt) config.systemPrompt = `${config.systemPrompt}\n\n${skillsPrompt}`
  registerCreatorTools(tools, { stateDir: config.stateDir, skills })
  registerCreatorTools(readOnlyTools, { stateDir: config.stateDir, skills })
  registerCreatorTools(departmentTools, { stateDir: config.stateDir, skills })
  const attachmentDir =
    process.env.HARNESS_ATTACHMENTS_DIR || join(process.cwd(), 'data', 'harness', 'attachments')
  registerAttachmentTools(tools, attachmentDir)
  registerAttachmentTools(readOnlyTools, attachmentDir)
  registerAttachmentTools(departmentTools, attachmentDir)
  if (process.env.HARNESS_ENABLE_PROBE === '1') {
    departmentTools.register({
      name: 'approval_probe',
      description: '测试工具：验证部门 worker 审批链路；执行前需要老板审批。',
      parameters: {
        type: 'object',
        properties: { note: { type: 'string' } },
        additionalProperties: false,
      },
      requiresApproval: true,
      handler(args) {
        return { executed: true, note: String(args.note ?? '') }
      },
    })
  }
}

function write(record: unknown): void {
  process.stdout.write(serialize(record))
}

function emit(event: EngineEvent): void {
  write({ type: 'event', event })
}

function ack(id: string, data: Record<string, unknown> = {}): void {
  write({ type: 'ack', id, ok: true, data })
}

function nack(id: string, code: string, message: string): void {
  write({ type: 'ack', id, ok: false, error: { code, message } })
}

const taskStore = new TaskStore(config.stateDir)
const orphanTasks = taskStore.reconcileOrphans()
if (orphanTasks > 0) {
  console.error(`native-harness: reconciled ${orphanTasks} orphan task(s)`)
}
const taskRunner = new TaskRunner(config, taskStore, departmentTools, emit, skillsPrompt)

if (!minimal) {
tools.register({
  name: 'task_dispatch',
  description:
    '把一件工作派给某个部门 agent（内部任务，不产生用户会话）。部门会只读核查并返回结论。可用部门：data/research/model/strategy/factor/risk/trading-ops/engineering。',
  parameters: {
    type: 'object',
    properties: {
      department: {
        type: 'string',
        enum: ['data', 'research', 'model', 'strategy', 'factor', 'risk', 'trading-ops', 'engineering'],
        description: '部门 id',
      },
      title: { type: 'string', description: '任务标题（简短）' },
      instruction: { type: 'string', description: '给部门的具体任务说明' },
      wait: {
        type: 'boolean',
        description: 'true=等任务完成后返回结果（默认）；false=立即返回 task_id，稍后用 task_status 查询',
      },
    },
    required: ['department', 'instruction'],
    additionalProperties: false,
  },
  async handler(args) {
    const departmentId = String(args.department ?? '').trim()
    const instruction = String(args.instruction ?? '').trim()
    if (!departmentId || !instruction) throw new Error('department/instruction 不能为空')
    if (instruction.length > 4000) throw new Error('instruction 过长（最多 4000 字）')
    const title = String(args.title ?? '').trim().slice(0, 120)
    return await taskRunner.dispatch(departmentId, title, instruction, args.wait !== false)
  },
})

tools.register({
  name: 'task_list',
  description: '列出最近的内部任务及状态（只读）。',
  parameters: {
    type: 'object',
    properties: { limit: { type: 'integer', minimum: 1, maximum: 50 } },
    additionalProperties: false,
  },
  handler(args) {
    const limit = Number(args.limit ?? 20)
    return { tasks: taskRunner.list(Number.isFinite(limit) ? Math.min(Math.max(Math.floor(limit), 1), 50) : 20) }
  },
})

tools.register({
  name: 'task_status',
  description: '按 task_id 查询内部任务状态与结果。',
  parameters: {
    type: 'object',
    properties: { task_id: { type: 'string', minLength: 1 } },
    required: ['task_id'],
    additionalProperties: false,
  },
  handler(args) {
    const task = taskRunner.get(String(args.task_id ?? ''))
    return task ?? { error: 'task_not_found' }
  },
})

tools.register({
  name: 'task_cancel',
  description: '取消一个进行中的部门任务（会中断 worker）。',
  parameters: {
    type: 'object',
    properties: { task_id: { type: 'string', minLength: 1 } },
    required: ['task_id'],
    additionalProperties: false,
  },
  handler(args) {
    const taskId = String(args.task_id ?? '')
    return { task_id: taskId, cancelled: taskRunner.cancel(taskId) }
  },
})

tools.register({
  name: 'task_dispatch_many',
  description:
    '并行派发多个部门任务（最多 6 个），立即返回 task_id 列表；配合 task_status 查询结果。',
  parameters: {
    type: 'object',
    properties: {
      tasks: {
        type: 'array',
        minItems: 1,
        maxItems: 6,
        items: {
          type: 'object',
          properties: {
            department: {
              type: 'string',
              enum: ['data', 'research', 'model', 'strategy', 'factor', 'risk', 'trading-ops', 'engineering'],
            },
            title: { type: 'string' },
            instruction: { type: 'string' },
          },
          required: ['department', 'instruction'],
          additionalProperties: false,
        },
      },
    },
    required: ['tasks'],
    additionalProperties: false,
  },
  async handler(args) {
    const raw = args.tasks
    if (!Array.isArray(raw) || raw.length === 0) throw new Error('tasks 不能为空')
    if (raw.length > 6) throw new Error('最多同时派发 6 个任务')
    const dispatched: Array<Record<string, unknown>> = []
    for (const item of raw) {
      if (item === null || typeof item !== 'object') throw new Error('tasks 项必须是对象')
      const record = item as Record<string, unknown>
      const department = String(record.department ?? '').trim()
      const instruction = String(record.instruction ?? '').trim()
      if (!department || !instruction) throw new Error('department/instruction 不能为空')
      if (instruction.length > 4000) throw new Error('instruction 过长（最多 4000 字）')
      const title = String(record.title ?? '').trim().slice(0, 120)
      const task = await taskRunner.dispatch(department, title, instruction, false)
      dispatched.push({
        task_id: task.id,
        department: task.department,
        title: task.title,
        status: task.status,
      })
    }
    return { count: dispatched.length, tasks: dispatched }
  },
})
}

if (!minimal) {
tools.register({
  name: 'run_code',
  description:
    'PTC 程序化工具调用：写一段 async JavaScript，通过 tools.sc_xxx(args) 调用只读公司工具，' +
    '用 return 返回结果。仅暴露只读工具；执行前需要老板/主管审批。',
  parameters: {
    type: 'object',
    properties: {
      code: {
        type: 'string',
        description: 'async JS 代码体（可用 tools.*，用 return 返回 JSON 可序列化结果）',
      },
    },
    required: ['code'],
    additionalProperties: false,
  },
  requiresApproval: true,
  async handler(args) {
    const available = [...new Set([...readOnlyTools.names(), 'now', 'harness_info'])]
    const result = await runCode(String(args.code ?? ''), tools, available)
    return { result: result.result, text: result.text }
  },
})
}

let agent = new AgentLoop(config, session, tools, emit)

function activateSession(sessionId: string): void {
  session = new SessionStore(config.stateDir, sessionId)
  session.ensureFile()
  agent = new AgentLoop(config, session, tools, emit)
}

function sessionPayload(): Record<string, unknown> {
  const sessions = SessionStore.listSessions(config.stateDir)
  if (!sessions.some((item) => item.id === session.sessionId)) {
    sessions.unshift({
      id: session.sessionId,
      name: SessionStore.sessionName(config.stateDir, session.sessionId),
      message_count: 0,
      last_at: '',
      bytes: 0,
    })
  }
  return { current: session.sessionId, sessions }
}

const groupStore = new GroupStore(config.stateDir, config.groupBackupKeep)
const group = new GroupOrchestrator(
  config,
  groupStore,
  tools,
  departmentTools,
  emit,
  skillsPrompt,
  taskRunner,
)

write({
  type: 'ready',
  engine: 'stock-classroom-native-harness',
  version: '0.1.0',
  model: config.model,
  workerModel: config.workerModel,
  preset: config.preset,
  reasoningEffort: config.reasoningEffort,
  thinking: config.thinkingMode,
  contextWindow: config.contextWindow,
  sessionId: session.sessionId,
  stateDir: config.stateDir,
  tools: tools.names(),
  group: group.state(),
  apiKeyConfigured: config.apiKey.length > 0,
  mcp: { ready: mcpReady, toolCount: tools.names().length },
  skills: skills.map((skill) => skill.id),
})

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity })

rl.on('line', (line: string) => {
  const text = line.trim()
  if (!text) return
  let command: Command
  try {
    command = JSON.parse(text) as Command
  } catch {
    console.error('native-harness: ignored a non-JSON command line')
    return
  }
  if (typeof command.id !== 'string' || command.id.length === 0) {
    console.error('native-harness: ignored a command without id')
    return
  }
  try {
    switch (command.cmd) {
      case 'state':
        ack(command.id, { state: agent.snapshot() })
        break
      case 'group_state':
        ack(command.id, group.state())
        break
      case 'group_messages': {
        const after =
          typeof command.after === 'number' && command.after >= 0 ? command.after : 0
        const limit =
          typeof command.limit === 'number' && command.limit > 0
            ? Math.min(Math.floor(command.limit), 500)
            : 100
        ack(command.id, group.messages(after, limit))
        break
      }
      case 'group_prompt': {
        const text = typeof command.text === 'string' ? command.text.trim() : ''
        if (!text) {
          nack(command.id, 'group_invalid_text', '消息不能为空')
          break
        }
        if (text.length > 8000) {
          nack(command.id, 'group_text_too_long', '消息不能超过 8000 字')
          break
        }
        if (group.state().status === 'running') {
          nack(command.id, 'group_busy', '群聊正在处理上一条消息')
          break
        }
        const mentions = Array.isArray(command.mentions)
          ? command.mentions.filter((item): item is string => typeof item === 'string')
          : []
        ack(command.id, { accepted: true, request_id: `group-${Date.now().toString(36)}` })
        void group.submitUser(text, mentions).catch((error: unknown) => {
          emit({
            type: 'group_error',
            message: error instanceof Error ? error.message : 'group failed',
            at: new Date().toISOString(),
          })
        })
        break
      }
      case 'group_interrupt':
        ack(command.id, { interrupted: group.interrupt() })
        break
      case 'group_backups':
        ack(command.id, { items: group.backups() })
        break
      case 'employee_prompt': {
        const employeeId =
          typeof command.employee_id === 'string' ? command.employee_id.trim() : ''
        const text = typeof command.text === 'string' ? command.text.trim() : ''
        if (!employeeId || !text) {
          nack(command.id, 'employee_invalid_prompt', 'employee_id/text 不能为空')
          break
        }
        try {
          if (group.state().status === 'running' || group.state().direct_busy) {
            nack(command.id, 'group_busy', '群聊或员工独立会话正在处理')
            break
          }
          void group.promptEmployeeDirect(employeeId, text).catch((error: unknown) => {
            emit({
              type: 'employee_direct_error',
              employee_id: employeeId,
              message: error instanceof Error ? error.message : String(error),
              at: new Date().toISOString(),
            })
          })
          ack(command.id, { accepted: true, employee_id: employeeId })
        } catch (error) {
          nack(
            command.id,
            'employee_prompt_failed',
            error instanceof Error ? error.message : 'prompt failed',
          )
        }
        break
      }
      case 'team_op': {
        const employeeId =
          typeof command.employee_id === 'string' ? command.employee_id.trim() : ''
        const action = typeof command.team_action === 'string' ? command.team_action : ''
        if (!employeeId || !action) {
          nack(command.id, 'team_invalid_op', '缺少 employee_id/team_action')
          break
        }
        try {
          ack(
            command.id,
            group.teamOperation(employeeId, action, {
              name: command.teammate_name,
              title: command.team_title,
              task_id: command.task_id,
              revision: command.revision,
              status: command.task_status,
              owner: command.task_owner,
            }),
          )
        } catch (error) {
          nack(
            command.id,
            'team_op_failed',
            error instanceof Error ? error.message : 'team op failed',
          )
        }
        break
      }
      case 'team_state': {
        const employeeId =
          typeof command.employee_id === 'string' ? command.employee_id.trim() : ''
        if (!employeeId) {
          nack(command.id, 'team_invalid_employee', '缺少 employee_id')
          break
        }
        try {
          ack(command.id, group.teamProjection(employeeId))
        } catch (error) {
          nack(
            command.id,
            'team_state_failed',
            error instanceof Error ? error.message : 'team state failed',
          )
        }
        break
      }
      case 'configure_backup_keep': {
        if (typeof command.backup_keep !== 'number' || command.backup_keep < 0) {
          nack(command.id, 'group_invalid_backup_keep', 'backup_keep 必须 >= 0')
          break
        }
        try {
          ack(command.id, { backup_keep: group.setBackupKeep(command.backup_keep) })
        } catch (error) {
          nack(
            command.id,
            'group_backup_keep_failed',
            error instanceof Error ? error.message : 'configure failed',
          )
        }
        break
      }
      case 'configure_retention': {
        const days = command.retention_days
        const keepLast = command.retention_keep_last
        const intervalMs = command.retention_interval_ms
        if (
          typeof days !== 'number' ||
          typeof keepLast !== 'number' ||
          typeof intervalMs !== 'number'
        ) {
          nack(command.id, 'group_invalid_retention', 'retention 参数不完整')
          break
        }
        try {
          ack(command.id, group.configureRetention(days, keepLast, intervalMs))
        } catch (error) {
          nack(
            command.id,
            'group_retention_failed',
            error instanceof Error ? error.message : 'configure failed',
          )
        }
        break
      }
      case 'group_audit': {
        const limit =
          typeof command.limit === 'number' && command.limit > 0
            ? Math.min(Math.floor(command.limit), 200)
            : 50
        ack(command.id, group.audit(limit))
        break
      }
      case 'group_import': {
        if (!Array.isArray(command.messages)) {
          nack(command.id, 'group_invalid_import', 'messages 必须是数组')
          break
        }
        try {
          ack(
            command.id,
            group.importMessages(command.messages, command.dedupe !== false),
          )
        } catch (error) {
          nack(
            command.id,
            'group_import_failed',
            error instanceof Error ? error.message : 'import failed',
          )
        }
        break
      }
      case 'group_backup_delete': {
        const backupName =
          typeof command.backup_name === 'string' ? command.backup_name.trim() : ''
        if (!backupName) {
          nack(command.id, 'group_invalid_backup', '缺少 backup_name')
          break
        }
        try {
          ack(command.id, group.deleteBackup(backupName))
        } catch (error) {
          nack(
            command.id,
            'group_backup_delete_failed',
            error instanceof Error ? error.message : 'delete failed',
          )
        }
        break
      }
      case 'group_restore': {
        const backupName =
          typeof command.backup_name === 'string' ? command.backup_name.trim() : ''
        if (!backupName) {
          nack(command.id, 'group_invalid_backup', '缺少 backup_name')
          break
        }
        try {
          ack(command.id, group.restoreBackup(backupName))
        } catch (error) {
          nack(
            command.id,
            'group_restore_failed',
            error instanceof Error ? error.message : 'restore failed',
          )
        }
        break
      }
      case 'group_prune': {
        const beforeIso =
          typeof command.before_iso === 'string' ? command.before_iso.trim() : ''
        if (!beforeIso || !Number.isFinite(Date.parse(beforeIso))) {
          nack(command.id, 'group_invalid_before', 'before_iso 不合法')
          break
        }
        const keepLast =
          typeof command.keep_last === 'number' && command.keep_last >= 0
            ? Math.min(Math.floor(command.keep_last), 500)
            : 50
        try {
          ack(command.id, group.prune(beforeIso, keepLast))
        } catch (error) {
          nack(
            command.id,
            'group_prune_failed',
            error instanceof Error ? error.message : 'prune failed',
          )
        }
        break
      }
      case 'messages': {
        const after = typeof command.after === 'number' && command.after >= 0 ? command.after : 0
        const limit =
          typeof command.limit === 'number' && command.limit > 0
            ? Math.min(Math.floor(command.limit), 500)
            : 100
        const before =
          typeof command.before === 'number' && command.before > 0
            ? Math.floor(command.before)
            : 0
        ack(command.id, {
          items:
            before > 0
              ? session.messagesBefore(before, limit)
              : session.messages(after, limit),
          next_after: session.lastSeq,
          message_count: session.messageCount(),
          ...(before > 0 ? { before } : {}),
        })
        break
      }
      case 'prompt': {
        const promptText = typeof command.text === 'string' ? command.text.trim() : ''
        if (!promptText) {
          nack(command.id, 'harness_invalid_text', '消息不能为空')
          break
        }
        if (promptText.length > 8000) {
          nack(command.id, 'harness_text_too_long', '消息不能超过 8000 字')
          break
        }
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理上一条消息')
          break
        }
        const requestId =
          typeof command.requestId === 'string' && command.requestId
            ? command.requestId
            : `native-${Date.now().toString(36)}`
        const promptAttachments = Array.isArray(command.attachments)
          ? command.attachments.filter(
              (item): item is Record<string, unknown> =>
                item !== null && typeof item === 'object' && !Array.isArray(item),
            )
          : []
        const promptImages = Array.isArray(command.images)
          ? command.images
              .filter(
                (item): item is { media_type?: string; data?: string; filename?: string } =>
                  item !== null &&
                  typeof item === 'object' &&
                  typeof item.data === 'string' &&
                  item.data.length > 0,
              )
              .slice(0, 20)
          : []
        ack(command.id, { accepted: true, request_id: requestId })
        void agent.run(promptText, requestId, promptAttachments, promptImages).catch((error: unknown) => {
          emit({
            type: 'error',
            code: 'harness_run_failed',
            message: error instanceof Error ? error.message : 'run failed',
            at: new Date().toISOString(),
          })
        })
        break
      }
      case 'interrupt':
        ack(command.id, { interrupted: agent.interrupt() })
        break
      case 'approvals':
        ack(command.id, {
          items: [
          ...agent.pendingApprovals(),
          ...group.pendingApprovals(),
          ...taskRunner.pendingApprovals(),
        ],
        })
        break
      case 'tasks':
        ack(command.id, { tasks: taskRunner.list(50), departments: taskStore.departments() })
        break
      case 'task_detail': {
        const taskId = typeof command.task_id === 'string' ? command.task_id : ''
        if (!taskId) {
          nack(command.id, 'harness_invalid_task', '缺少 task_id')
          break
        }
        const detail = taskRunner.detail(taskId)
        if (detail === undefined) {
          nack(command.id, 'harness_task_not_found', '任务不存在')
          break
        }
        ack(command.id, detail)
        break
      }
      case 'task_cancel': {
        const taskId = typeof command.task_id === 'string' ? command.task_id : ''
        if (!taskId) {
          nack(command.id, 'harness_invalid_task', '缺少 task_id')
          break
        }
        ack(command.id, { task_id: taskId, cancelled: taskRunner.cancel(taskId) })
        break
      }
      case 'approval': {
        const approvalId = typeof command.approvalId === 'string' ? command.approvalId : ''
        if (!approvalId) {
          nack(command.id, 'harness_invalid_approval', '缺少 approvalId')
          break
        }
        const approved = command.approved === true
        const resolved =
          agent.resolveApproval(approvalId, approved) ||
          group.resolveApproval(approvalId, approved) ||
          taskRunner.resolveApproval(approvalId, approved)
        ack(command.id, { resolved, approved })
        break
      }
      case 'configure': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能切换模型')
          break
        }
        const model = typeof command.model === 'string' ? command.model.trim() : ''
        if (!/^[a-zA-Z0-9._:/-]{1,120}$/.test(model)) {
          nack(command.id, 'harness_invalid_model', '模型 id 不合法')
          break
        }
        config.model = model
        ack(command.id, { model: config.model, workerModel: config.workerModel })
        break
      }
      case 'stats':
        ack(command.id, {
          stats: session.stats(),
          usage: agent.snapshot().usage,
          context: agent.snapshot().context,
          reasoning_effort: config.reasoningEffort,
          thinking: config.thinkingMode,
        })
        break
      case 'configure_reasoning': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能切换思考强度')
          break
        }
        const effort =
          typeof command.reasoning_effort === 'string'
            ? command.reasoning_effort.trim().toLowerCase()
            : ''
        if (
          effort !== '' &&
          effort !== 'auto' &&
          effort !== 'off' &&
          effort !== 'low' &&
          effort !== 'high' &&
          effort !== 'max'
        ) {
          nack(command.id, 'harness_invalid_reasoning', '思考强度必须是 auto/low/high/max/off')
          break
        }
        if (effort === 'off') {
          config.thinkingMode = 'disabled'
          config.reasoningEffort = ''
        } else if (effort === 'auto' || effort === '') {
          config.thinkingMode = 'enabled'
          config.reasoningEffort = ''
        } else {
          config.thinkingMode = 'enabled'
          config.reasoningEffort = effort
        }
        ack(command.id, {
          reasoning_effort: config.reasoningEffort,
          thinking: config.thinkingMode,
        })
        break
      }
      case 'sessions':
        ack(command.id, sessionPayload())
        break
      case 'new_session': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能新建会话')
          break
        }
        const id = `native-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`
        activateSession(id)
        ack(command.id, { ...sessionPayload(), session_id: id })
        break
      }
      case 'switch_session': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能切换会话')
          break
        }
        const target = typeof command.session_id === 'string' ? command.session_id.trim() : ''
        if (!/^[a-zA-Z0-9._-]{1,80}$/.test(target)) {
          nack(command.id, 'harness_invalid_session', '会话 id 不合法')
          break
        }
        activateSession(target)
        ack(command.id, { ...sessionPayload(), session_id: target })
        break
      }
      case 'branch': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能分叉会话')
          break
        }
        const beforeSeq =
          typeof command.before_seq === 'number' && command.before_seq > 0
            ? Math.floor(command.before_seq)
            : 0
        if (beforeSeq === 0) {
          nack(command.id, 'harness_invalid_branch', '缺少 before_seq')
          break
        }
        const id = `native-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`
        const forked = SessionStore.fork(session, config.stateDir, id, beforeSeq)
        forked.ensureFile()
        session = forked
        agent = new AgentLoop(config, session, tools, emit)
        ack(command.id, { ...sessionPayload(), session_id: id, before_seq: beforeSeq })
        break
      }
      case 'tools_meta':
        ack(command.id, { preset: config.preset, tools: tools.meta() })
        break
      case 'rename_session': {
        const target = typeof command.session_id === 'string' ? command.session_id.trim() : ''
        const name = typeof command.name === 'string' ? command.name.trim() : ''
        if (!/^[a-zA-Z0-9._-]{1,80}$/.test(target)) {
          nack(command.id, 'harness_invalid_session', '会话 id 不合法')
          break
        }
        if (!name || name.length > 40) {
          nack(command.id, 'harness_invalid_name', '会话名称需为 1..40 字')
          break
        }
        SessionStore.renameSession(config.stateDir, target, name)
        ack(command.id, { ...sessionPayload(), session_id: target })
        break
      }
      case 'delete_session': {
        if (agent.snapshot().status === 'running') {
          nack(command.id, 'harness_busy', '主管正在处理消息，暂时不能删除会话')
          break
        }
        const target = typeof command.session_id === 'string' ? command.session_id.trim() : ''
        if (!/^[a-zA-Z0-9._-]{1,80}$/.test(target)) {
          nack(command.id, 'harness_invalid_session', '会话 id 不合法')
          break
        }
        if (target === session.sessionId) {
          nack(command.id, 'harness_cannot_delete_current', '不能删除当前会话，请先切换')
          break
        }
        if (!SessionStore.deleteSession(config.stateDir, target)) {
          nack(command.id, 'harness_session_not_found', '会话不存在')
          break
        }
        ack(command.id, sessionPayload())
        break
      }
      case 'shutdown':
        ack(command.id, { stopped: true })
        mcp.close()
        setTimeout(() => process.exit(0), 10)
        break
      default:
        nack(command.id, 'harness_unknown_command', '未知命令')
    }
  } catch (error) {
    nack(
      command.id,
      'harness_command_failed',
      error instanceof Error ? error.message : 'command failed',
    )
  }
})

rl.on('close', () => {
  process.exit(0)
})

process.on('SIGTERM', () => process.exit(0))
process.on('SIGINT', () => process.exit(0))
