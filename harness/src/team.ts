import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

export type TeamMemberStatus = 'provisioning' | 'inactive' | 'running' | 'failed'

export interface TeamMember {
  name: string
  title: string
  role: 'lead' | 'teammate'
  status: TeamMemberStatus
  session_id: string
  created_at: string
  last_active_at?: string
  last_task_id?: string
}

export interface TeamMessage {
  id: string
  from: string
  to: string
  text: string
  created_at: string
  delivered_at?: string
}

export interface TeamTask {
  id: string
  title: string
  description: string
  owner: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  dependencies: string[]
  write_scopes: string[]
  revision: number
  created_at: string
  updated_at: string
}

interface TeamFile {
  version: 1
  lead: string
  members: TeamMember[]
  messages: TeamMessage[]
  tasks: TeamTask[]
  retired?: string[]
}

/**
 * 每个员工 main-agent 一份持久 Team 文件。
 * 注意：这里只负责 roster / inbox / 任务板；真正执行 teammate 消息仍复用 TaskRunner。
 */
export class TeamStore {
  private readonly dir: string
  private readonly cache = new Map<string, TeamFile>()

  constructor(stateDir: string) {
    this.dir = join(stateDir, 'teams')
    mkdirSync(this.dir, { recursive: true })
  }

  private path(employeeId: string): string {
    return join(this.dir, `${employeeId}.json`)
  }

  private load(employeeId: string, leadName: string): TeamFile {
    const cached = this.cache.get(employeeId)
    if (cached) return cached
    let file: TeamFile | undefined
    try {
      const parsed = JSON.parse(readFileSync(this.path(employeeId), 'utf8')) as TeamFile
      if (parsed && Array.isArray(parsed.members)) file = parsed
    } catch {
      // 首次创建
    }
    if (!file) {
      file = {
        version: 1,
        lead: leadName,
        members: [],
        messages: [],
        tasks: [],
        retired: [],
      }
    }
    if (!Array.isArray(file.retired)) file.retired = []
    this.cache.set(employeeId, file)
    return file
  }

  private save(employeeId: string, file: TeamFile): void {
    writeFileSync(this.path(employeeId), `${JSON.stringify(file, null, 2)}\n`, 'utf8')
    this.cache.set(employeeId, file)
  }

  private now(): string {
    return new Date().toISOString()
  }

  list(employeeId: string, leadName: string): {
    lead: TeamMember
    members: TeamMember[]
    messages: TeamMessage[]
    tasks: TeamTask[]
  } {
    const file = this.load(employeeId, leadName)
    const lead: TeamMember = {
      name: leadName,
      title: 'Lead · main-agent',
      role: 'lead',
      status: 'inactive',
      session_id: `employee-${employeeId}`,
      created_at: '',
    }
    return { lead, members: file.members, messages: file.messages, tasks: file.tasks }
  }

  spawn(
    employeeId: string,
    leadName: string,
    name: string,
    title: string,
  ): { member: TeamMember; members: TeamMember[] } {
    const clean = name.trim().toLowerCase()
    if (!/^[a-z][a-z0-9-]{1,31}$/.test(clean)) {
      throw new Error('teammate name 必须是 2..32 位小写字母/数字/连字符，且以字母开头')
    }
    const file = this.load(employeeId, leadName)
    if (file.members.some((member) => member.name === clean) || file.retired?.includes(clean)) {
      throw new Error(`teammate_exists:${clean}`)
    }
    if (file.members.length >= 16) throw new Error('team_member_limit')
    const now = this.now()
    const member: TeamMember = {
      name: clean,
      title: title.trim().slice(0, 120) || 'teammate',
      role: 'teammate',
      status: 'inactive',
      session_id: `team-${employeeId}-${clean}`,
      created_at: now,
    }
    file.members.push(member)
    this.save(employeeId, file)
    return { member, members: file.members }
  }

  getMember(employeeId: string, leadName: string, name: string): TeamMember {
    const file = this.load(employeeId, leadName)
    const member = file.members.find((item) => item.name === name.trim().toLowerCase())
    if (!member) throw new Error(`unknown_teammate:${name}`)
    return member
  }

  updateMember(
    employeeId: string,
    leadName: string,
    name: string,
    patch: Partial<Pick<TeamMember, 'status' | 'last_active_at' | 'title' | 'last_task_id'>>,
  ): TeamMember {
    const file = this.load(employeeId, leadName)
    const member = file.members.find((item) => item.name === name.trim().toLowerCase())
    if (!member) throw new Error(`unknown_teammate:${name}`)
    Object.assign(member, patch)
    this.save(employeeId, file)
    return member
  }

  removeMember(employeeId: string, leadName: string, name: string): TeamMember {
    const file = this.load(employeeId, leadName)
    const clean = name.trim().toLowerCase()
    const index = file.members.findIndex((item) => item.name === clean)
    if (index < 0) throw new Error(`unknown_teammate:${clean}`)
    const member = file.members[index]
    if (member.status === 'running') throw new Error('teammate_running')
    file.members.splice(index, 1)
    if (!file.retired?.includes(clean)) file.retired = [...(file.retired ?? []), clean]
    this.save(employeeId, file)
    return member
  }

  sendMessage(
    employeeId: string,
    leadName: string,
    to: string,
    text: string,
    from = leadName,
  ): TeamMessage {
    const file = this.load(employeeId, leadName)
    const member = file.members.find((item) => item.name === to.trim().toLowerCase())
    if (!member) throw new Error(`unknown_teammate:${to}`)
    const clean = text.trim()
    if (!clean) throw new Error('message 不能为空')
    const message: TeamMessage = {
      id: `team-msg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      from: from.trim().slice(0, 64) || leadName,
      to: member.name,
      text: clean.slice(0, 16_000),
      created_at: this.now(),
    }
    file.messages.push(message)
    if (file.messages.length > 500) file.messages.splice(0, file.messages.length - 500)
    this.save(employeeId, file)
    return message
  }

  /** 取走某个 teammate 的未投递 inbox 消息并标记 delivered。 */
  takeInbox(employeeId: string, leadName: string, toName: string): TeamMessage[] {
    const file = this.load(employeeId, leadName)
    const name = toName.trim().toLowerCase()
    const pending = file.messages.filter(
      (message) => message.to === name && !message.delivered_at,
    )
    if (pending.length === 0) return []
    const now = this.now()
    for (const message of pending) message.delivered_at = now
    this.save(employeeId, file)
    return pending
  }

  markDelivered(employeeId: string, leadName: string, messageId: string): void {
    const file = this.load(employeeId, leadName)
    const message = file.messages.find((item) => item.id === messageId)
    if (message) {
      message.delivered_at = this.now()
      this.save(employeeId, file)
    }
  }

  listMessages(employeeId: string, leadName: string, limit = 50): TeamMessage[] {
    const file = this.load(employeeId, leadName)
    return file.messages.slice(-Math.max(1, Math.min(limit, 500))).reverse()
  }

  createTask(
    employeeId: string,
    leadName: string,
    title: string,
    description: string,
    dependencies: string[] = [],
    writeScopes: string[] = [],
  ): TeamTask {
    const file = this.load(employeeId, leadName)
    if (file.tasks.filter((task) => task.status !== 'cancelled').length >= 256) {
      throw new Error('team_task_limit')
    }
    const now = this.now()
    const task: TeamTask = {
      id: `team-task-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      title: title.trim().slice(0, 200) || 'untitled',
      description: description.trim().slice(0, 4000),
      owner: '',
      status: 'queued',
      dependencies: dependencies.filter((id) => file.tasks.some((item) => item.id === id)),
      write_scopes: writeScopes.slice(0, 30),
      revision: 1,
      created_at: now,
      updated_at: now,
    }
    file.tasks.push(task)
    this.save(employeeId, file)
    return task
  }

  updateTask(
    employeeId: string,
    leadName: string,
    taskId: string,
    expectedRevision: number,
    patch: Partial<Pick<TeamTask, 'status' | 'owner'>>,
  ): TeamTask {
    const file = this.load(employeeId, leadName)
    const task = file.tasks.find((item) => item.id === taskId)
    if (!task) throw new Error(`unknown_team_task:${taskId}`)
    if (task.revision !== expectedRevision) throw new Error('team_task_stale_revision')
    if (patch.owner !== undefined && patch.owner) {
      const member = file.members.find((item) => item.name === patch.owner)
      if (!member) throw new Error(`unknown_teammate:${patch.owner}`)
    }
    if (patch.status === 'running' && task.owner) {
      const blocked = task.dependencies.some((id) => {
        const dep = file.tasks.find((item) => item.id === id)
        return dep !== undefined && dep.status !== 'done'
      })
      if (blocked) throw new Error('team_task_blocked')
    }
    Object.assign(task, patch)
    task.revision += 1
    task.updated_at = this.now()
    this.save(employeeId, file)
    return task
  }

  publicState(employeeId: string, leadName: string): {
    lead: TeamMember
    members: TeamMember[]
    messages: TeamMessage[]
    tasks: TeamTask[]
  } {
    return this.list(employeeId, leadName)
  }
}
