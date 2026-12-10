/** 内部任务：主管派给部门 agent，结果回到主管；不产生用户可见会话。 */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { AgentLoop } from './agent.ts'
import type { EngineConfig } from './config.ts'
import { departmentById, DEPARTMENTS, type Department } from './departments.ts'
import type { EngineEvent } from './protocol.ts'
import { SessionStore } from './session.ts'
import { ToolRegistry } from './tools.ts'

export type TaskStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled'

export interface TaskRecord {
  id: string
  department: string
  department_name: string
  title: string
  instruction: string
  status: TaskStatus
  result?: string
  error?: string
  created_at: string
  updated_at: string
  session_id: string
  /** 该部门任务使用的模型（按部门/worker 覆盖）。 */
  model?: string
  /** 归属的 main-agent；subagent 不属于公司群成员。 */
  owner_main_agent?: string
}

interface TaskFile {
  version: 1
  tasks: TaskRecord[]
}

export class TaskStore {
  private readonly path: string
  private tasks: TaskRecord[] = []

  constructor(stateDir: string) {
    mkdirSync(stateDir, { recursive: true })
    this.path = join(stateDir, 'tasks.json')
    try {
      const parsed = JSON.parse(readFileSync(this.path, 'utf8')) as TaskFile
      if (Array.isArray(parsed.tasks)) this.tasks = parsed.tasks
    } catch {
      this.tasks = []
    }
  }

  create(
    department: Department,
    title: string,
    instruction: string,
    model = '',
    ownerMainAgent = '',
    sessionId = '',
  ): TaskRecord {
    const now = new Date().toISOString()
    const id = `task-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`
    const task: TaskRecord = {
      id,
      department: department.id,
      department_name: department.name,
      title,
      instruction,
      status: 'queued',
      created_at: now,
      updated_at: now,
      session_id: sessionId || `task-${id}`,
      ...(model ? { model } : {}),
      ...(ownerMainAgent ? { owner_main_agent: ownerMainAgent } : {}),
    }
    this.tasks = [...this.tasks, task]
    this.save()
    return task
  }

  update(id: string, patch: Partial<TaskRecord>): TaskRecord | undefined {
    let updated: TaskRecord | undefined
    this.tasks = this.tasks.map((task) => {
      if (task.id !== id) return task
      updated = { ...task, ...patch, updated_at: new Date().toISOString() }
      return updated
    })
    this.save()
    return updated
  }

  get(id: string): TaskRecord | undefined {
    return this.tasks.find((task) => task.id === id)
  }

  /**
   * 引擎重启后没有存活的 worker：把上次进程遗留的 queued/running 任务
   * 标记为 failed，避免任务板永久卡在“进行中”。返回修复条数。
   */
  reconcileOrphans(): number {
    let count = 0
    const now = new Date().toISOString()
    this.tasks = this.tasks.map((task) => {
      if (task.status !== 'queued' && task.status !== 'running') return task
      count += 1
      return {
        ...task,
        status: 'failed',
        error: '引擎重启，任务中断（可使用原任务说明重新派单）',
        updated_at: now,
      }
    })
    if (count > 0) this.save()
    return count
  }

  list(limit = 50, ownerMainAgent = ''): TaskRecord[] {
    const scoped = ownerMainAgent
      ? this.tasks.filter((task) => task.owner_main_agent === ownerMainAgent)
      : this.tasks
    return scoped.slice(-limit).reverse()
  }

  departments(): Department[] {
    return DEPARTMENTS
  }

  private save(): void {
    const payload: TaskFile = { version: 1, tasks: this.tasks }
    writeFileSync(this.path, `${JSON.stringify(payload)}\n`, 'utf8')
  }
}

export class TaskRunner {
  private readonly config: EngineConfig
  private readonly store: TaskStore
  private readonly workerTools: ToolRegistry
  private readonly emit: (event: EngineEvent) => void
  private readonly skillsPrompt: string

  constructor(
    config: EngineConfig,
    store: TaskStore,
    workerTools: ToolRegistry,
    emit: (event: EngineEvent) => void,
    skillsPrompt = '',
  ) {
    this.config = config
    this.store = store
    this.workerTools = workerTools
    this.emit = emit
    this.skillsPrompt = skillsPrompt
  }

  private readonly active = new Map<string, AgentLoop>()
  private readonly cancelRequested = new Set<string>()

  async dispatch(
    departmentId: string,
    title: string,
    instruction: string,
    wait = true,
    ownerMainAgent = 'legacy-supervisor',
    sessionId = '',
    extraTools: ToolRegistry | null = null,
  ): Promise<TaskRecord> {
    const department = departmentById(departmentId)
    if (department === undefined) throw new Error(`unknown_department:${departmentId}`)
    const model =
      this.config.departmentModels[department.id] ||
      this.config.workerModel ||
      this.config.model
    const task = this.store.create(
      department,
      title || department.title,
      instruction,
      model,
      ownerMainAgent,
      sessionId,
    )
    this.emitTask(task)
    const running = this.store.update(task.id, { status: 'running' })!
    this.emitTask(running)

    const worker = this.createWorker(task, department, extraTools)
    this.active.set(task.id, worker)
    if (wait) return await this.runWorker(task, worker)
    void this.runWorker(task, worker)
    return running
  }

  /** 取消一个进行中的部门任务；worker 被中断，状态记为 cancelled。 */
  cancel(taskId: string, ownerMainAgent = ''): boolean {
    const task = this.store.get(taskId)
    if (
      task !== undefined &&
      ownerMainAgent &&
      task.owner_main_agent !== ownerMainAgent
    ) {
      return false
    }
    const worker = this.active.get(taskId)
    if (worker === undefined) return false
    this.cancelRequested.add(taskId)
    worker.interrupt()
    return true
  }

  /** 把审批决定转发给持有该 approval 的部门 worker。 */
  resolveApproval(approvalId: string, approved: boolean): boolean {
    for (const worker of this.active.values()) {
      if (worker.resolveApproval(approvalId, approved)) return true
    }
    return false
  }

  pendingApprovals(): Array<Record<string, unknown>> {
    const items: Array<Record<string, unknown>> = []
    for (const [taskId, worker] of this.active) {
      for (const item of worker.pendingApprovals()) {
        items.push({ ...item, task_id: taskId })
      }
    }
    return items
  }

  private createWorker(
    task: TaskRecord,
    department: Department,
    extraTools: ToolRegistry | null = null,
  ): AgentLoop {
    const session = new SessionStore(this.config.stateDir, task.session_id)
    const workerConfig: EngineConfig = {
      ...this.config,
      model: task.model || this.config.workerModel || this.config.model,
      maxSteps: 10,
      systemPrompt: [
        department.prompt,
        '读工具可直接使用；写公司账本的工具会触发老板审批，等待审批结果后再继续，不要绕过审批。',
        '回答用中文、简洁，先给结论，再给依据；不要编造公司数据。',
        ...(this.skillsPrompt ? [this.skillsPrompt] : []),
      ].join('\n'),
    }
    const workerTools = extraTools
      ? this.workerTools.clone().merge(extraTools)
      : this.workerTools
    return new AgentLoop(workerConfig, session, workerTools, (event) => {
      // 只把审批事件带回宿主（带 task_id）；其余 worker 事件不进入主管对话。
      if (event.type === 'approval_request' || event.type === 'approval_resolved') {
        this.emit({ ...event, task_id: task.id })
      } else if (
        ['assistant_delta', 'tool_call', 'tool_result', 'message'].includes(event.type)
      ) {
        // 子 agent 实时轨迹：只走事件流，不进主管/群聊消息。
        this.emit({
          type: 'subagent_event',
          task_id: task.id,
          owner_main_agent: task.owner_main_agent,
          event,
          at: new Date().toISOString(),
        })
      }
    })
  }

  private async runWorker(task: TaskRecord, worker: AgentLoop): Promise<TaskRecord> {
    try {
      await worker.run(task.instruction, task.id)
      if (this.cancelRequested.has(task.id)) throw new Error('task_cancelled')
      const session = new SessionStore(this.config.stateDir, task.session_id)
      const messages = session.messages(0, Number.MAX_SAFE_INTEGER)
      const assistant = [...messages].reverse().find((message) => message.role === 'assistant')
      const result = assistant?.text?.trim() ?? ''
      if (!result) throw new Error('empty_department_result')
      const done = this.store.update(task.id, { status: 'done', result })!
      this.emitTask(done)
      return done
    } catch (error) {
      const cancelled = this.cancelRequested.has(task.id)
      const finalTask = this.store.update(task.id, {
        status: cancelled ? 'cancelled' : 'failed',
        error: cancelled
          ? '用户取消'
          : error instanceof Error
            ? error.message
            : 'task_failed',
      })!
      this.emitTask(finalTask)
      return finalTask
    } finally {
      this.active.delete(task.id)
      this.cancelRequested.delete(task.id)
    }
  }

  private emitTask(task: TaskRecord): void {
    this.emit({
      type: 'task',
      task: {
        id: task.id,
        department: task.department,
        department_name: task.department_name,
        title: task.title,
        status: task.status,
        result: task.result ?? null,
        error: task.error ?? null,
        model: task.model ?? null,
        owner_main_agent: task.owner_main_agent ?? null,
        created_at: task.created_at,
        updated_at: task.updated_at,
      },
      at: new Date().toISOString(),
    })
  }

  list(limit = 50, ownerMainAgent = ''): TaskRecord[] {
    return this.store.list(limit, ownerMainAgent)
  }

  get(id: string, ownerMainAgent = ''): TaskRecord | undefined {
    const task = this.store.get(id)
    if (task === undefined) return undefined
    if (ownerMainAgent && task.owner_main_agent !== ownerMainAgent) return undefined
    return task
  }

  /** 任务详情：记录 + 部门 worker 的持久事件（消息/工具调用/结果）。 */
  detail(
    id: string,
    ownerMainAgent = '',
  ): { task: TaskRecord; events: Array<Record<string, unknown>> } | undefined {
    const task = this.get(id, ownerMainAgent)
    if (task === undefined) return undefined
    const session = new SessionStore(this.config.stateDir, task.session_id)
    const events: Array<Record<string, unknown>> = []
    for (const stored of session.all) {
      const data = stored.data
      switch (stored.type) {
        case 'user/message':
        case 'assistant/message':
          events.push({
            seq: stored.seq,
            type: 'message',
            role: stored.type === 'user/message' ? 'user' : 'assistant',
            text: typeof data.text === 'string' ? data.text : '',
            at: stored.at,
          })
          break
        case 'tool/call':
          events.push({
            seq: stored.seq,
            type: 'tool_call',
            name: data.name,
            arguments: data.arguments,
            at: stored.at,
          })
          break
        case 'tool/result':
          events.push({
            seq: stored.seq,
            type: 'tool_result',
            name: data.name,
            output: data.output,
            is_error: data.is_error === true,
            at: stored.at,
          })
          break
        default:
          break
      }
    }
    return { task, events }
  }
}
