<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  employeeTeamOperation,
  exportHarnessSession,
  getHarnessApprovals,
  getHarnessEmployeeTeam,
  getHarnessGroup,
  getHarnessTaskDetail,
  getHarnessTasks,
  openHarnessStream,
  promptHarnessEmployee,
  resolveHarnessApproval,
  type HarnessApproval,
  type HarnessEvent,
  type HarnessGroupMember,
  type HarnessGroupState,
  type HarnessTask,
  type HarnessTaskDetail,
  type HarnessTaskEvent,
  type HarnessTeamMember,
  type HarnessTeamProjection,
  type HarnessTeamTask,
} from '@/api/harness'

interface SessionEvent {
  seq: number
  type: string
  at: string
  data: Record<string, unknown>
}

const props = defineProps<{ employeeId?: string; embedded?: boolean }>()
const route = useRoute()
const router = useRouter()
const employeeId = computed(() =>
  String(props.employeeId ?? route.params.id ?? ''),
)
const group = ref<HarnessGroupState | null>(null)
const events = ref<SessionEvent[]>([])
const tasks = ref<HarnessTask[]>([])
const team = ref<HarnessTeamProjection | null>(null)
const teamView = ref<'roster' | 'board'>('roster')
const teamBusy = ref('')
const spawnOpen = ref(false)
const spawnName = ref('')
const spawnTitle = ref('')
const teamNotice = ref('')
const taskDetail = ref<HarnessTaskDetail | null>(null)
const loading = ref(true)
const error = ref('')
const draft = ref('')
const sending = ref(false)
const approvals = ref<HarnessApproval[]>([])
const livePolling = ref(false)
const liveText = ref('')
const eventsRef = ref<HTMLDivElement | null>(null)
let closeStream: (() => void) | null = null
let taskTimer: number | null = null

const member = computed<HarnessGroupMember | undefined>(() =>
  group.value?.members.find((item) => item.id === employeeId.value),
)
const stat = computed(() =>
  group.value?.member_stats?.find((item) => item.member_id === employeeId.value),
)
const runningTask = computed(() => tasks.value.find((task) => task.status === 'running'))
const employeeApprovals = computed(() =>
  approvals.value.filter(
    (item) => item.employee_id === employeeId.value || item.member_id === employeeId.value,
  ),
)
const isBusy = computed(
  () => sending.value || group.value?.direct_busy === employeeId.value,
)

function eventRole(event: SessionEvent): 'user' | 'assistant' | 'tool' | 'system' {
  if (event.type === 'user/message') return 'user'
  if (event.type === 'assistant/message') return 'assistant'
  if (event.type.startsWith('tool/')) return 'tool'
  return 'system'
}

function eventText(event: SessionEvent): string {
  return typeof event.data.text === 'string' ? event.data.text : ''
}

function eventToolName(event: SessionEvent): string {
  return typeof event.data.name === 'string' ? event.data.name : 'tool'
}

function eventToolBody(event: SessionEvent): string {
  if (event.type === 'tool/call') {
    return typeof event.data.arguments === 'string' ? event.data.arguments : ''
  }
  return typeof event.data.output === 'string' ? event.data.output : ''
}

function scrollToBottom(): void {
  void nextTick(() => {
    const element = eventsRef.value
    if (element) element.scrollTop = element.scrollHeight
  })
}

watch([liveText, () => events.value.length], scrollToBottom)

function formatTime(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleTimeString('zh-CN', { hour12: false })
}

function normalizeSessionEvents(rawEvents: Array<Record<string, unknown>>): SessionEvent[] {
  return rawEvents
    .map((record) => ({
      seq: typeof record.seq === 'number' ? record.seq : 0,
      type: typeof record.type === 'string' ? record.type : '',
      at: typeof record.at === 'string' ? record.at : '',
      data:
        record.data && typeof record.data === 'object'
          ? (record.data as Record<string, unknown>)
          : {},
    }))
    .filter((event) =>
      ['user/message', 'assistant/message', 'tool/call', 'tool/result'].includes(event.type),
    )
}

async function refreshLive(): Promise<void> {
  const [groupState, approvalPage, taskPage, teamProjection] = await Promise.all([
    getHarnessGroup(),
    getHarnessApprovals(),
    getHarnessTasks(),
    getHarnessEmployeeTeam(employeeId.value).catch(() => null),
  ])
  group.value = groupState
  approvals.value = approvalPage.items ?? []
  team.value = teamProjection
  if (
    error.value.includes('无法连接后端服务') ||
    error.value.includes('Unexpected end of JSON input') ||
    error.value.includes('服务返回异常')
  ) {
    error.value = ''
  }
  tasks.value = (taskPage.tasks ?? [])
    .filter((task) => task.owner_main_agent === employeeId.value)
    .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
  try {
    const exported = await exportHarnessSession(`employee-${employeeId.value}`)
    events.value = normalizeSessionEvents(exported.events ?? [])
  } catch {
    events.value = []
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const taskPage = await getHarnessTasks()
    tasks.value = (taskPage.tasks ?? [])
      .filter((task) => task.owner_main_agent === employeeId.value)
      .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
    await refreshLive()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取员工工作台失败'
  } finally {
    loading.value = false
  }
}

async function sendDirect(): Promise<void> {
  const text = draft.value.trim()
  if (!text || isBusy.value) return
  sending.value = true
  error.value = ''
  liveText.value = ''
  const baseline = events.value.length
  try {
    await promptHarnessEmployee(employeeId.value, text)
    draft.value = ''
    livePolling.value = true
    const started = Date.now()
    let sawRunning = false
    while (Date.now() - started < 600_000) {
      await new Promise((resolve) => window.setTimeout(resolve, 1500))
      await refreshLive()
      if (group.value?.direct_busy === employeeId.value) sawRunning = true
      if (sawRunning && group.value?.direct_busy !== employeeId.value) break
      if (!sawRunning && events.value.length > baseline + 1) break
    }
    await refreshLive()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '发送失败'
  } finally {
    sending.value = false
    livePolling.value = false
  }
}

async function approveDirect(item: HarnessApproval, approved: boolean): Promise<void> {
  try {
    await resolveHarnessApproval(item.approval_id, approved, approved ? '' : '工作台拒绝')
    await refreshLive()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '审批失败'
  }
}

async function openTask(task: HarnessTask): Promise<void> {
  try {
    taskDetail.value = await getHarnessTaskDetail(task.id)
    if (taskTimer !== null) window.clearInterval(taskTimer)
    taskTimer = window.setInterval(() => {
      void refreshTaskDetail(task.id)
    }, 1500)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取子 agent 任务失败'
  }
}

async function refreshTaskDetail(taskId: string): Promise<void> {
  if (taskDetail.value?.task.id !== taskId) return
  try {
    taskDetail.value = await getHarnessTaskDetail(taskId)
  } catch {
    // 保留上一帧
  }
}

function closeTask(): void {
  taskDetail.value = null
  if (taskTimer !== null) window.clearInterval(taskTimer)
  taskTimer = null
}

function onEvent(event: HarnessEvent): void {
  if (event.type === 'employee_delta' && event.employee_id === employeeId.value) {
    liveText.value = event.text
    return
  }
  if (event.type === 'employee_direct_end' && event.employee_id === employeeId.value) {
    liveText.value = ''
    void refreshLive()
    void getHarnessTasks().then((page) => {
      tasks.value = (page.tasks ?? [])
        .filter((task) => task.owner_main_agent === employeeId.value)
        .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
    })
    return
  }
  if (event.type === 'employee_direct_error' && event.employee_id === employeeId.value) {
    liveText.value = ''
    error.value = event.message
    return
  }
  if (event.type === 'subagent_event' && event.owner_main_agent === employeeId.value) {
    if (taskDetail.value?.task.id === event.task_id) void refreshTaskDetail(event.task_id)
    return
  }
  if (event.type === 'approval_request' || event.type === 'approval_resolved') {
    void getHarnessApprovals().then((page) => {
      approvals.value = page.items ?? []
    })
  }
}

const teamTeammates = computed<HarnessTeamMember[]>(() =>
  (team.value?.roster ?? []).filter((member) => member.role === 'teammate'),
)

function teamMemberLabel(status: HarnessTeamMember['status']): string {
  return (
    {
      active: '运行中',
      running: '运行中',
      inactive: '空闲',
      provisioning: '准备中',
      failed: '失败',
    }[status] ?? status
  )
}

function boardStatusLabel(status: HarnessTeamTask['status']): string {
  return (
    {
      queued: '就绪',
      running: '进行中',
      done: '完成',
      failed: '失败',
      cancelled: '取消',
    }[status] ?? status
  )
}

async function teamOperation(
  action: 'spawn' | 'remove' | 'interrupt' | 'task_update',
  payload: Record<string, unknown>,
  label: string,
): Promise<void> {
  teamBusy.value = label
  teamNotice.value = ''
  try {
    const result = await employeeTeamOperation(employeeId.value, action, payload)
    team.value = result.team
    teamNotice.value = `${label}完成`
    await refreshLive()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : `${label}失败`
  } finally {
    teamBusy.value = ''
  }
}

async function spawnTeammate(): Promise<void> {
  const name = spawnName.value.trim()
  if (!name) return
  await teamOperation(
    'spawn',
    { name, title: spawnTitle.value.trim() },
    `创建 ${name}`,
  )
  spawnName.value = ''
  spawnTitle.value = ''
  spawnOpen.value = false
}

async function removeTeammate(item: HarnessTeamMember): Promise<void> {
  if (!window.confirm(`移除 teammate ${item.name}？名字不可复用。`)) return
  await teamOperation('remove', { name: item.teammate_name ?? item.id }, `移除 ${item.name}`)
}

async function interruptTeammate(item: HarnessTeamMember): Promise<void> {
  await teamOperation(
    'interrupt',
    { name: item.teammate_name ?? item.id },
    `中断 ${item.name}`,
  )
}

async function updateBoardTask(task: HarnessTeamTask, status: string): Promise<void> {
  await teamOperation(
    'task_update',
    { task_id: task.id, revision: (task as HarnessTeamTask & { revision?: number }).revision ?? 1, status },
    `任务 ${status}`,
  )
}

async function openTeammate(item: HarnessTeamMember): Promise<void> {
  if (item.task_id) {
    await openTeamTask(item.task_id)
    return
  }
  if (!item.session_id) return
  try {
    const exported = await exportHarnessSession(item.session_id)
    const events = (exported.events ?? []).flatMap<HarnessTaskEvent>((raw) => {
      const record = raw as Record<string, unknown>
      const data =
        record.data && typeof record.data === 'object'
          ? (record.data as Record<string, unknown>)
          : {}
      const seq = typeof record.seq === 'number' ? record.seq : 0
      if (record.type === 'user/message') {
        return [{ seq, type: 'message' as const, role: 'user' as const, text: String(data.text ?? '') }]
      }
      if (record.type === 'assistant/message') {
        return [{ seq, type: 'message' as const, role: 'assistant' as const, text: String(data.text ?? '') }]
      }
      if (record.type === 'tool/call') {
        return [
          {
            seq,
            type: 'tool_call' as const,
            name: String(data.name ?? ''),
            arguments: String(data.arguments ?? ''),
          },
        ]
      }
      if (record.type === 'tool/result') {
        return [
          {
            seq,
            type: 'tool_result' as const,
            name: String(data.name ?? ''),
            output: String(data.output ?? ''),
            is_error: Boolean(data.is_error),
          },
        ]
      }
      return []
    })
    taskDetail.value = {
      task: {
        id: item.session_id,
        title: item.name,
        department: 'teammate',
        department_name: 'teammate',
        status: 'done',
        created_at: item.created_at ?? '',
        updated_at: '',
      },
      events,
    }
    if (taskTimer !== null) window.clearInterval(taskTimer)
    taskTimer = null
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取 teammate 会话失败'
  }
}

async function openTeamTask(taskId: string | undefined): Promise<void> {
  if (!taskId) return
  try {
    taskDetail.value = await getHarnessTaskDetail(taskId)
    if (taskTimer !== null) window.clearInterval(taskTimer)
    taskTimer = window.setInterval(() => {
      void refreshTaskDetail(taskId)
    }, 1500)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取子 agent 任务失败'
  }
}

function taskStatusLabel(status: HarnessTask['status']): string {
  return (
    {
      queued: '排队',
      running: '运行中',
      done: '完成',
      failed: '失败',
      cancelled: '取消',
    }[status] ?? status
  )
}

watch(employeeId, () => {
  closeTask()
  liveText.value = ''
  void load()
})

onMounted(async () => {
  await load()
  closeStream = openHarnessStream({
    onEvent,
    onError: (message) => {
      livePolling.value = false
      error.value = message
    },
  })
})

onBeforeUnmount(() => {
  closeStream?.()
  closeStream = null
  if (taskTimer !== null) window.clearInterval(taskTimer)
})
</script>

<template>
  <div class="ew">
    <header class="ew-head">
      <button v-if="!embedded" class="ew-back" type="button" @click="router.push('/company')">← 公司群聊</button>
      <div class="ew-identity">
        <span class="ew-avatar">{{ (member?.name ?? employeeId).slice(0, 1) }}</span>
        <div>
          <strong>{{ member?.name ?? employeeId }}</strong>
          <span>{{ member?.title ?? '员工 main-agent' }} · 独立会话</span>
        </div>
      </div>
      <div class="ew-meta">
        <span>{{ stat?.total_tokens ?? 0 }} tok</span>
        <span>{{ stat?.tool_calls ?? 0 }} tools</span>
        <button class="ew-refresh" type="button" @click="load">刷新</button>
      </div>
    </header>

    <div v-if="error" class="ew-error">{{ error }}</div>

    <div class="ew-body">
      <main class="ew-session">
        <div class="ew-session-head">
          <div>
            <h1>主 agent 会话</h1>
            <p>session `employee-{{ employeeId }}` · 与群聊隔离的独立工作循环</p>
          </div>
          <span class="ew-badge" :class="{ 'is-running': group?.active_member === employeeId }">
            {{ group?.active_member === employeeId ? '工作中' : 'idle' }}
          </span>
        </div>

        <div v-if="loading" class="ew-empty">读取会话…</div>
        <div v-else-if="!events.length" class="ew-empty">该员工还没有独立会话记录</div>
        <div v-else ref="eventsRef" class="ew-events">
          <div v-for="event in events" :key="`${event.seq}-${event.type}`" class="ew-event" :class="`is-${eventRole(event)}`">
            <template v-if="event.type === 'user/message'">
              <div class="ew-event-meta">群内指令 · {{ formatTime(event.at) }}</div>
              <div class="ew-bubble is-user">{{ eventText(event) }}</div>
            </template>
            <template v-else-if="event.type === 'assistant/message'">
              <div class="ew-event-meta">{{ member?.name ?? employeeId }} · {{ formatTime(event.at) }}</div>
              <div class="ew-bubble is-assistant">{{ eventText(event) }}</div>
            </template>
            <template v-else-if="event.type === 'tool/call'">
              <details class="ew-tool">
                <summary>调用 {{ eventToolName(event) }}</summary>
                <pre>{{ eventToolBody(event) }}</pre>
              </details>
            </template>
            <template v-else-if="event.type === 'tool/result'">
              <details class="ew-tool is-result">
                <summary>{{ eventToolName(event) }} 返回</summary>
                <pre>{{ eventToolBody(event) }}</pre>
              </details>
            </template>
          </div>
          <div v-if="liveText" class="ew-event is-assistant">
            <div class="ew-event-meta">{{ member?.name ?? employeeId }} · 正在输入…</div>
            <div class="ew-bubble is-assistant is-live">{{ liveText }}<span class="ew-caret">▊</span></div>
          </div>
        </div>

        <div v-if="employeeApprovals.length" class="ew-approvals">
          <div class="ew-approvals-head">待审批 · {{ employeeApprovals.length }}</div>
          <div v-for="item in employeeApprovals" :key="item.approval_id" class="ew-approval">
            <div>
              <strong>{{ item.name }}</strong>
              <span>{{ item.reason || item.arguments || '' }}</span>
            </div>
            <div class="ew-approval-actions">
              <button type="button" @click="approveDirect(item, false)">拒绝</button>
              <button type="button" class="is-primary" @click="approveDirect(item, true)">批准</button>
            </div>
          </div>
        </div>

        <div class="ew-composer">
          <textarea
            v-model="draft"
            rows="1"
            placeholder="直接对员工说…（Enter 发送，Shift+Enter 换行；独立会话，不进群聊）"
            :disabled="isBusy"
            @keydown.enter.exact.prevent="sendDirect"
          />
          <button class="ew-send" type="button" :disabled="!draft.trim() || isBusy" @click="sendDirect">
            {{ isBusy ? '工作中…' : '发送' }}
          </button>
        </div>
        <p class="ew-footnote">
          独立会话：消息只进入 `employee-{{ employeeId }}`，不改变群聊上下文；写操作仍走审批。
        </p>
      </main>

      <aside class="ew-subagents">
        <div class="ew-sub-head">
          <h2>智能体团队</h2>
          <span>
            {{ teamTeammates.length }} 成员 ·
            {{ team?.counts.tasks ?? tasks.length }} 任务
          </span>
        </div>
        <p class="ew-sub-note">
          Lead 是 {{ member?.name ?? employeeId }} 的独立 main-agent；teammate 为它拥有的子 agent，
          不进入公司群成员。
        </p>
        <div class="ew-team-tabs">
          <button type="button" :class="{ 'is-active': teamView === 'roster' }" @click="teamView = 'roster'">
            成员
          </button>
          <button type="button" :class="{ 'is-active': teamView === 'board' }" @click="teamView = 'board'">
            任务板
          </button>
          <button type="button" @click="spawnOpen = !spawnOpen">＋</button>
        </div>
        <div v-if="spawnOpen" class="ew-team-spawn">
          <input v-model="spawnName" placeholder="名字（小写，如 reviewer）" />
          <input v-model="spawnTitle" placeholder="职责（可选）" />
          <button type="button" :disabled="Boolean(teamBusy)" @click="spawnTeammate">创建</button>
        </div>
        <p v-if="teamNotice" class="ew-team-notice">{{ teamNotice }}</p>

        <template v-if="team">
          <div v-if="teamView === 'roster'" class="ew-team-list">
            <div class="ew-team-row is-lead">
              <span class="ew-team-dot is-running" />
              <div class="ew-team-main">
                <strong>{{ team.lead.name }}</strong>
                <span>lead · main-agent · 当前会话</span>
              </div>
              <span class="ew-team-tag">当前</span>
            </div>
            <div
              v-for="item in teamTeammates"
              :key="item.id"
              class="ew-team-row"
              :class="`is-${item.status}`"
            >
              <button type="button" class="ew-team-main-btn" @click="openTeammate(item)">
                <span class="ew-team-dot" :class="`is-${item.status}`" />
                <div class="ew-team-main">
                  <strong>{{ item.name }}</strong>
                  <span>
                    teammate
                    <template v-if="item.model"> · {{ item.model }}</template>
                    <template v-if="item.session_id"> · {{ item.session_id }}</template>
                    <template v-else-if="item.task_id"> · {{ item.task_id }}</template>
                  </span>
                </div>
                <span class="ew-team-tag">{{ teamMemberLabel(item.status) }}</span>
              </button>
              <div class="ew-team-actions">
                <button
                  v-if="item.status === 'running'"
                  type="button"
                  :disabled="Boolean(teamBusy)"
                  @click="interruptTeammate(item)"
                >中断</button>
                <button
                  v-else
                  type="button"
                  :disabled="Boolean(teamBusy)"
                  @click="removeTeammate(item)"
                >移除</button>
              </div>
            </div>
            <div v-if="!teamTeammates.length" class="ew-empty">暂无 teammate</div>
          </div>

          <div v-else class="ew-team-board">
            <div
              v-for="task in team.tasks"
              :key="task.id"
              class="ew-team-card"
              :class="`is-${task.status}`"
            >
              <button type="button" class="ew-team-card-main" @click="openTeamTask(task.id)">
                <span class="ew-team-card-head">
                  <span class="ew-team-dot" :class="`is-${task.status === 'done' ? 'inactive' : task.status}`" />
                  <span>{{ boardStatusLabel(task.status) }}</span>
                  <span class="ew-team-owner">@{{ task.owner }}</span>
                </span>
                <strong>{{ task.title }}</strong>
                <span class="ew-team-desc">{{ task.description }}</span>
                <span class="ew-team-meta">
                  {{ task.id }} · 依赖 {{ task.dependencies.length ? task.dependencies.join(',') : '无' }}
                  · 写入范围 {{ task.write_scopes.length ? task.write_scopes.join(',') : '未声明' }}
                </span>
              </button>
              <div class="ew-team-card-actions">
                <button
                  v-if="task.status !== 'done'"
                  type="button"
                  :disabled="Boolean(teamBusy)"
                  @click="updateBoardTask(task, 'done')"
                >完成</button>
                <button
                  v-else
                  type="button"
                  :disabled="Boolean(teamBusy)"
                  @click="updateBoardTask(task, 'queued')"
                >重开</button>
              </div>
            </div>
            <div v-if="!team.tasks.length" class="ew-empty">共享任务板为空</div>
          </div>
        </template>

        <template v-else>
          <div v-if="!tasks.length" class="ew-empty">团队投影不可用，暂无子 agent 任务</div>
          <button
            v-for="task in tasks"
            :key="task.id"
            type="button"
            class="ew-task"
            :class="`is-${task.status}`"
            @click="openTeamTask(task.id)"
          >
            <span class="ew-task-status">{{ taskStatusLabel(task.status) }}</span>
            <span class="ew-task-title">{{ task.title }}</span>
            <span class="ew-task-id">{{ task.id }}</span>
          </button>
        </template>
      </aside>
    </div>

    <div v-if="taskDetail" class="ew-modal" @click.self="closeTask">
      <section class="ew-task-panel">
        <header class="ew-task-head">
          <div>
            <strong>{{ taskDetail.task.title }}</strong>
            <span>{{ taskDetail.task.id }} · {{ taskStatusLabel(taskDetail.task.status) }}</span>
          </div>
          <button class="ew-refresh" type="button" @click="closeTask">关闭</button>
        </header>
        <div class="ew-task-events">
          <div v-for="event in taskDetail.events" :key="event.seq" class="ew-task-event">
            <template v-if="event.type === 'message'">
              <div class="ew-event-meta">{{ event.role === 'user' ? '子任务指令' : '子 agent' }}</div>
              <div class="ew-bubble" :class="event.role === 'user' ? 'is-user' : 'is-assistant'">{{ event.text }}</div>
            </template>
            <template v-else>
              <details class="ew-tool" :class="{ 'is-result': event.type === 'tool_result' }">
                <summary>
                  {{ event.type === 'tool_call' ? '调用' : '返回' }} {{ event.name }}
                  <span v-if="event.is_error" class="ew-tool-error">error</span>
                </summary>
                <pre>{{ event.type === 'tool_call' ? event.arguments : event.output }}</pre>
              </details>
            </template>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.ew { display: flex; flex-direction: column; height: 100%; min-height: 0; background: var(--bg, #151517); color: var(--text, #f9fafb); }
.ew-head { display: flex; align-items: center; gap: 18px; padding: 10px 18px; border-bottom: 1px solid var(--border, #2c2c2e); }
.ew-back, .ew-refresh { border: 1px solid var(--border, #2c2c2e); border-radius: 7px; background: transparent; color: var(--text-sub, #a1a1aa); padding: 5px 9px; font: inherit; font-size: 11px; cursor: pointer; }
.ew-back:hover, .ew-refresh:hover { color: var(--text, #f9fafb); border-color: var(--text-faint, #52525b); }
.ew-identity { display: flex; align-items: center; gap: 9px; min-width: 0; }
.ew-avatar { display: flex; align-items: center; justify-content: center; width: 30px; height: 30px; border-radius: 8px; background: var(--bg-raised, #1a1b1c); border: 1px solid var(--border, #2c2c2e); color: var(--gold, #c8a96b); font-size: 13px; }
.ew-identity div { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ew-identity strong { font-size: 13px; font-weight: 600; }
.ew-identity span { color: var(--text-faint, #71717a); font-size: 10px; }
.ew-meta { display: flex; align-items: center; gap: 10px; margin-left: auto; color: var(--text-faint, #71717a); font-size: 10px; }
.ew-meta .ew-refresh { margin-left: 4px; }
.ew-error { padding: 6px 18px; color: #f87171; background: rgb(248 113 113 / 8%); font-size: 11px; }
.ew-body { display: flex; flex: 1 1 auto; min-height: 0; }
.ew-session { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
.ew-session-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 18px 24px 12px; border-bottom: 1px solid var(--border-soft, #232326); }
.ew-session-head h1 { margin: 0; font-size: 15px; font-weight: 600; }
.ew-session-head p { margin: 4px 0 0; color: var(--text-faint, #71717a); font-size: 10px; }
.ew-badge { flex: none; padding: 2px 8px; border: 1px solid var(--border, #2c2c2e); border-radius: 999px; color: var(--text-faint, #71717a); font-size: 9.5px; }
.ew-badge.is-running { color: var(--gold, #c8a96b); border-color: rgb(200 169 107 / 35%); }
.ew-events { flex: 1 1 auto; overflow-y: auto; padding: 16px 24px; max-width: 860px; width: 100%; margin: 0 auto; }
.ew-event { margin-bottom: 14px; }
.ew-event-meta { margin-bottom: 4px; color: var(--text-faint, #71717a); font-size: 9.5px; }
.ew-bubble { padding: 9px 12px; border: 1px solid var(--border-soft, #232326); border-radius: 9px; background: var(--bg-raised, #1a1b1c); color: var(--text-sub, #a1a1aa); font-size: 12px; line-height: 1.65; white-space: pre-wrap; word-break: break-word; max-height: 420px; overflow-y: auto; }
.ew-bubble.is-user { border-color: rgb(200 169 107 / 25%); color: var(--text, #f9fafb); }
.ew-bubble.is-assistant { border-color: var(--border, #2c2c2e); }
.ew-bubble.is-live { border-color: rgb(200 169 107 / 25%); }
.ew-caret { margin-left: 2px; color: var(--gold, #c8a96b); animation: ew-blink 1s steps(1) infinite; }
@keyframes ew-blink { 50% { opacity: 0; } }
.ew-tool { margin: 4px 0 10px; border: 1px solid var(--border-soft, #232326); border-radius: 7px; padding: 5px 8px; color: var(--text-faint, #71717a); font-size: 10px; }
.ew-tool summary { cursor: pointer; }
.ew-tool pre { max-height: 260px; overflow: auto; margin: 6px 0 2px; color: var(--text-sub, #a1a1aa); font-family: var(--font-mono, ui-monospace, monospace); font-size: 10px; white-space: pre-wrap; word-break: break-word; }
.ew-tool.is-result { border-color: rgb(74 222 128 / 15%); }
.ew-approvals { margin: 0 24px 8px; border: 1px solid rgb(229 181 103 / 30%); border-radius: 8px; padding: 8px 10px; background: rgb(229 181 103 / 5%); }
.ew-approvals-head { margin-bottom: 6px; color: #e5b567; font-size: 10px; }
.ew-approval { display: flex; align-items: flex-start; gap: 10px; padding: 5px 0; border-top: 1px solid var(--border-soft, #232326); }
.ew-approval:first-of-type { border-top: 0; }
.ew-approval > div:first-child { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.ew-approval strong { color: var(--text, #f9fafb); font-size: 10.5px; }
.ew-approval span { overflow: hidden; color: var(--text-faint, #71717a); font-size: 9.5px; text-overflow: ellipsis; white-space: nowrap; }
.ew-approval-actions { flex: none; display: flex; gap: 5px; }
.ew-approval-actions button { border: 1px solid var(--border, #2c2c2e); border-radius: 5px; background: transparent; color: var(--text-sub, #a1a1aa); font: inherit; font-size: 9.5px; padding: 3px 7px; cursor: pointer; }
.ew-approval-actions button.is-primary { border-color: rgb(200 169 107 / 40%); color: var(--gold, #c8a96b); }
.ew-composer { display: flex; align-items: flex-end; gap: 8px; margin: 0 24px 6px; padding: 7px 8px; border: 1px solid var(--border, #2c2c2e); border-radius: 9px; background: var(--bg-raised, #1a1b1c); }
.ew-composer textarea { flex: 1 1 auto; min-height: 22px; max-height: 120px; resize: vertical; border: 0; outline: none; background: transparent; color: var(--text, #f9fafb); font: inherit; font-size: 12px; line-height: 1.5; }
.ew-composer textarea::placeholder { color: var(--text-faint, #71717a); }
.ew-send { flex: none; padding: 5px 11px; border: 0; border-radius: 7px; background: var(--gold, #c8a96b); color: #151517; font: inherit; font-size: 10.5px; cursor: pointer; }
.ew-send:disabled { opacity: 0.35; cursor: default; }
.ew-footnote { margin: 0; padding: 8px 24px 16px; color: var(--text-faint, #71717a); font-size: 9.5px; line-height: 1.5; }
.ew-subagents { width: 330px; flex: none; border-left: 1px solid var(--border, #2c2c2e); overflow-y: auto; padding: 16px 14px; }
.ew-sub-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.ew-sub-head h2 { margin: 0; font-size: 12px; font-weight: 600; }
.ew-sub-head span { color: var(--text-faint, #71717a); font-size: 9.5px; }
.ew-sub-note { margin: 5px 0 10px; color: var(--text-faint, #71717a); font-size: 9.5px; line-height: 1.45; }
.ew-team-tabs { display: flex; gap: 4px; margin-bottom: 8px; padding-bottom: 7px; border-bottom: 1px solid var(--border-soft, #232326); }
.ew-team-tabs button { flex: 1 1 auto; padding: 3px 6px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-faint, #71717a); font: inherit; font-size: 10px; cursor: pointer; }
.ew-team-tabs button.is-active { border-color: var(--border, #2c2c2e); background: var(--bg-raised, #1a1b1c); color: var(--text, #f9fafb); }
.ew-team-list { display: flex; flex-direction: column; gap: 4px; }
.ew-team-row { display: flex; align-items: center; gap: 4px; width: 100%; min-height: 38px; padding: 3px 4px; border: 1px solid var(--border-soft, #232326); border-radius: 7px; background: transparent; color: var(--text-sub, #a1a1aa); font: inherit; text-align: left; }
.ew-team-row:hover { border-color: var(--text-faint, #52525b); background: var(--bg-raised, #1a1b1c); }
.ew-team-row.is-lead { border-color: rgb(200 169 107 / 25%); background: rgb(200 169 107 / 4%); }
.ew-team-main-btn { flex: 1 1 auto; min-width: 0; display: flex; align-items: center; gap: 7px; padding: 4px; border: 0; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.ew-team-actions { flex: none; display: flex; gap: 3px; }
.ew-team-actions button, .ew-team-card-actions button { border: 1px solid var(--border-soft, #232326); border-radius: 5px; background: transparent; color: var(--text-faint, #71717a); font: inherit; font-size: 8.5px; padding: 2px 5px; cursor: pointer; }
.ew-team-actions button:hover, .ew-team-card-actions button:hover { color: var(--text, #f9fafb); border-color: var(--text-faint, #52525b); }
.ew-team-actions button:disabled, .ew-team-card-actions button:disabled { opacity: .45; cursor: default; }
.ew-team-spawn { display: grid; grid-template-columns: 1fr 1.4fr auto; gap: 4px; margin-bottom: 6px; }
.ew-team-spawn input { min-width: 0; padding: 4px 6px; border: 1px solid var(--border, #2c2c2e); border-radius: 5px; background: var(--bg-raised, #1a1b1c); color: var(--text, #f9fafb); font: inherit; font-size: 9px; }
.ew-team-spawn input:focus { outline: none; border-color: var(--text-faint, #52525b); }
.ew-team-spawn button { padding: 3px 7px; border: 1px solid rgb(200 169 107 / 35%); border-radius: 5px; background: transparent; color: var(--gold, #c8a96b); font: inherit; font-size: 9px; cursor: pointer; }
.ew-team-notice { margin: 0 0 6px; color: #4ade80; font-size: 9px; }
.ew-team-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.ew-team-main strong { overflow: hidden; color: var(--text, #f9fafb); font-size: 10.5px; font-weight: 500; text-overflow: ellipsis; white-space: nowrap; }
.ew-team-main span { overflow: hidden; color: var(--text-faint, #71717a); font-size: 8.5px; text-overflow: ellipsis; white-space: nowrap; }
.ew-team-tag { flex: none; padding: 1px 5px; border-radius: 999px; background: var(--bg-raised, #1a1b1c); color: var(--text-faint, #71717a); font-size: 8px; }
.ew-team-row.is-running .ew-team-tag { color: var(--gold, #c8a96b); }
.ew-team-row.is-failed .ew-team-tag { color: #f87171; }
.ew-team-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--text-faint, #71717a); }
.ew-team-dot.is-running, .ew-team-dot.is-active { background: var(--gold, #c8a96b); }
.ew-team-dot.is-provisioning { background: #93c5fd; }
.ew-team-dot.is-inactive, .ew-team-dot.is-done, .ew-team-dot.is-cancelled { background: #4ade80; }
.ew-team-dot.is-failed { background: #f87171; }
.ew-team-board { display: flex; flex-direction: column; gap: 5px; }
.ew-team-card { display: flex; align-items: flex-start; gap: 3px; width: 100%; padding: 5px 5px 5px 2px; border: 1px solid var(--border-soft, #232326); border-radius: 7px; background: transparent; color: var(--text-sub, #a1a1aa); font: inherit; text-align: left; }
.ew-team-card:hover { border-color: var(--text-faint, #52525b); background: var(--bg-raised, #1a1b1c); }
.ew-team-card-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 3px; padding: 2px 3px; border: 0; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.ew-team-card-actions { flex: none; padding-top: 2px; }
.ew-team-card strong { color: var(--text, #f9fafb); font-size: 10.5px; font-weight: 500; line-height: 1.35; }
.ew-team-card-head { display: flex; align-items: center; gap: 5px; color: var(--text-faint, #71717a); font-size: 8.5px; }
.ew-team-owner { margin-left: auto; color: var(--text-faint, #71717a); }
.ew-team-desc { display: -webkit-box; overflow: hidden; color: var(--text-faint, #71717a); font-size: 9px; line-height: 1.4; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.ew-team-meta { color: var(--text-faint, #71717a); font-family: var(--font-mono, ui-monospace, monospace); font-size: 8px; line-height: 1.4; }
.ew-task { display: flex; flex-direction: column; gap: 3px; width: 100%; margin-bottom: 6px; padding: 8px 9px; border: 1px solid var(--border-soft, #232326); border-radius: 8px; background: transparent; color: var(--text-sub, #a1a1aa); font: inherit; text-align: left; cursor: pointer; }
.ew-task:hover { border-color: var(--text-faint, #52525b); background: var(--bg-raised, #1a1b1c); }
.ew-task-status { color: var(--text-faint, #71717a); font-size: 9px; }
.ew-task.is-running .ew-task-status { color: var(--gold, #c8a96b); }
.ew-task.is-failed .ew-task-status { color: #f87171; }
.ew-task.is-done .ew-task-status { color: #4ade80; }
.ew-task-title { color: var(--text, #f9fafb); font-size: 11px; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.ew-task-id { color: var(--text-faint, #71717a); font-family: var(--font-mono, ui-monospace, monospace); font-size: 8.5px; }
.ew-empty { padding: 20px; color: var(--text-faint, #71717a); font-size: 11px; }
.ew-modal { position: fixed; inset: 0; z-index: 60; display: flex; justify-content: flex-end; background: rgb(0 0 0 / 45%); }
.ew-task-panel { width: min(760px, 94vw); height: 100%; display: flex; flex-direction: column; background: var(--bg, #151517); border-left: 1px solid var(--border, #2c2c2e); }
.ew-task-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--border, #2c2c2e); }
.ew-task-head div { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.ew-task-head strong { font-size: 13px; }
.ew-task-head span { color: var(--text-faint, #71717a); font-size: 10px; }
.ew-task-events { flex: 1 1 auto; overflow-y: auto; padding: 14px 16px; }
.ew-task-event { margin-bottom: 12px; }
.ew-tool-error { color: #f87171; }
@media (max-width: 900px) {
  .ew-subagents { width: 260px; }
  .ew-events { padding: 14px; }
}
</style>
