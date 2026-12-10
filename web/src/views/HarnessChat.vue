<template>
  <div class="hr-page" :class="{ 'is-embedded': embedded }">
    <header class="hr-head">
      <div v-if="!embedded" class="hr-head__id">
        <span class="hr-dot" :class="`is-${state.status}`" />
        <div>
          <h1>原生 Harness · 主管</h1>
          <p>stock-classroom 内置引擎（P0.2）· {{ state.model || 'deepseek-flash' }} · 不依赖外部 DSH 运行时</p>
        </div>
      </div>
      <div class="hr-head__actions">
        <span class="hr-chip" :class="`is-${state.status}`">{{ statusLabel }}</span>
        <button v-if="state.runtime?.alive" class="hr-btn" :disabled="busy" @click="stopEngine">
          停止引擎
        </button>
        <button v-else class="hr-btn hr-btn--primary" :disabled="busy" @click="startEngine">
          启动引擎
        </button>
        <button class="hr-btn" :disabled="busy" title="刷新状态与历史" @click="refresh">刷新</button>
        <button class="hr-btn" :class="{ 'is-on': changesOpen }" title="工程变更提案" @click="changesOpen = !changesOpen">
          变更{{ changes.length ? `（${changes.length}）` : '' }}
        </button>
        <button class="hr-btn" :class="{ 'is-on': diagnosticsOpen }" title="引擎诊断" @click="openDiagnostics">
          诊断
        </button>
        <button
          v-if="state.status === 'running'"
          class="hr-btn hr-btn--danger"
          :disabled="interrupting"
          @click="interrupt"
        >
          {{ interrupting ? '停止中…' : '停止回复' }}
        </button>
      </div>
    </header>

    <p v-if="error" class="hr-error" role="alert">{{ error }}</p>

    <div v-if="tasks.length" class="hr-tasks">
      <span class="hr-tasks__label">内部任务</span>
      <button
        v-for="task in tasks.slice(0, 4)"
        :key="task.id"
        type="button"
        class="hr-task"
        :class="`is-${task.status}`"
        :title="task.result || task.error || task.title"
        @click="openTask(task)"
      >
        <span class="hr-task__dept">{{ task.department_name }}</span>
        <span class="hr-task__title">{{ task.title }}</span>
        <span class="hr-task__state">{{
          task.status === 'running'
            ? '进行中'
            : task.status === 'done'
              ? '完成'
              : task.status === 'failed'
                ? '失败'
                : task.status === 'cancelled'
                  ? '已取消'
                  : '排队'
        }}</span>
      </button>
    </div>

    <div v-if="taskDetail" class="hr-task-mask" @click.self="taskDetail = null">
      <aside class="hr-task-panel" aria-label="任务详情">
        <header class="hr-task-panel__head">
          <div>
            <strong>{{ taskDetail.task.department_name }} · {{ taskDetail.task.title }}</strong>
            <p>{{ taskDetail.task.status }} · {{ taskDetail.task.id }}</p>
          </div>
          <span class="hr-task-panel__spacer" />
          <button
            v-if="taskDetail.task.status === 'running' || taskDetail.task.status === 'queued'"
            class="hr-btn hr-btn--danger"
            @click="cancelTask(taskDetail.task)"
          >
            取消任务
          </button>
          <button class="hr-btn" @click="taskDetail = null">关闭</button>
        </header>
        <div class="hr-task-panel__body">
          <p v-if="taskDetailLoading" class="hr-task-panel__empty">正在读取…</p>
          <template v-else>
            <p v-if="taskDetail.task.result" class="hr-task-panel__result">{{ taskDetail.task.result }}</p>
            <div class="hr-task-panel__events">
              <div
                v-for="event in taskDetail.events"
                :key="event.seq"
                class="hr-task-event"
                :class="`is-${event.type}`"
              >
                <template v-if="event.type === 'message'">
                  <span class="hr-task-event__who">{{ event.role === 'user' ? '派单' : '部门' }}</span>
                  <span class="hr-task-event__text">{{ event.text }}</span>
                </template>
                <template v-else>
                  <span class="hr-task-event__who">{{ event.type === 'tool_call' ? '工具' : '结果' }}</span>
                  <span class="hr-task-event__text">{{
                    event.type === 'tool_call' ? (event.name || '') + ' ' + (event.arguments || '') : (event.name || '') + ' ' + (event.output || '')
                  }}</span>
                </template>
              </div>
            </div>
          </template>
        </div>
      </aside>
    </div>

    <div ref="listRef" class="hr-messages" aria-live="polite">
      <button
        v-if="hasOlder"
        type="button"
        class="hr-load-older"
        :disabled="loadingOlder"
        @click="loadOlder"
      >
        {{ loadingOlder ? '加载中…' : '加载更早消息' }}
      </button>
      <div v-if="!state.runtime?.alive" class="hr-empty">
        <h2>原生引擎尚未启动</h2>
        <p>点击右上角「启动引擎」。模型：deepseek-flash；工具：{{ (state.tools || []).join(' / ') || '—' }}</p>
        <button class="hr-btn hr-btn--primary" :disabled="busy" @click="startEngine">启动引擎</button>
      </div>
      <div v-else-if="messages.length === 0 && !streaming" class="hr-empty">
        <h2>和主管对话</h2>
        <p>这条对话由 stock-classroom 自带引擎驱动，不经过 DSH 前端。</p>
        <div class="hr-examples">
          <button v-for="item in examples" :key="item" class="hr-example" @click="draft = item; focusInput()">
            {{ item }}
          </button>
        </div>
      </div>

      <template v-for="item in messages" :key="`m-${item.seq}`">
        <article class="hr-msg" :class="`is-${item.role}`">
          <div class="hr-bubble">
            <div class="hr-text">{{ item.text }}</div>
            <div class="hr-meta">
              <span>{{ item.role === 'user' ? '你' : '主管' }}</span>
              <time>{{ fmtTime(item.at) }}</time>
              <button class="hr-copy" @click="copy(item.text)">复制</button>
            </div>
          </div>
        </article>
      </template>

      <template v-for="tool in tools" :key="`t-${tool.callId}`">
        <details class="hr-tool" :class="{ 'is-error': tool.isError, 'is-pending': tool.status === 'pending' }">
          <summary>
            <span>🔧</span>
            <span class="hr-tool__name">{{ tool.name }}</span>
            <span class="hr-tool__args">{{ tool.arguments }}</span>
            <span class="hr-tool__state">{{ tool.status === 'pending' ? '执行中…' : tool.isError ? '失败' : '完成' }}</span>
          </summary>
          <div class="hr-tool__body">
            <div class="hr-tool__k">结果</div>
            <pre>{{ tool.output }}</pre>
          </div>
        </details>
      </template>

      <article v-if="streaming" class="hr-msg is-assistant">
        <div class="hr-bubble is-stream">
          <div class="hr-text">{{ streaming.text }}<span class="hr-cursor" /></div>
          <div class="hr-meta"><span>主管</span><span>流式输出中…</span></div>
        </div>
      </article>
    </div>

    <div v-if="changesOpen" class="hr-task-mask" @click.self="changesOpen = false">
      <aside class="hr-task-panel" aria-label="工程变更提案">
        <header class="hr-task-panel__head">
          <div>
            <strong>工程变更提案</strong>
            <p>审批后由宿主应用；测试失败自动回滚</p>
          </div>
          <span class="hr-task-panel__spacer" />
          <button class="hr-btn" @click="loadChanges">刷新</button>
          <button class="hr-btn" @click="changesOpen = false">关闭</button>
        </header>
        <div class="hr-task-panel__body">
          <p v-if="!changes.length" class="hr-task-panel__empty">暂无变更提案。工程部可通过 change_propose 提交。</p>
          <article v-for="change in changes" :key="change.id" class="hr-change">
            <header class="hr-change__head">
              <strong>{{ change.title }}</strong>
              <span class="hr-change__status" :class="`is-${change.status}`">{{ change.status }}</span>
            </header>
            <p class="hr-change__summary">{{ change.summary }}</p>
            <details class="hr-change__diff">
              <summary>查看 diff（{{ (change.files || []).join(' / ') || '—' }}）</summary>
              <pre>{{ change.diff }}</pre>
            </details>
            <div class="hr-change__actions">
              <button
                v-if="change.status === 'proposed'"
                class="hr-btn hr-btn--primary"
                :disabled="changeBusy === change.id"
                @click="actChange(change, 'apply')"
              >
                批准并应用
              </button>
              <button
                v-if="change.status === 'proposed'"
                class="hr-btn hr-btn--danger"
                :disabled="changeBusy === change.id"
                @click="actChange(change, 'reject')"
              >
                拒绝
              </button>
              <button
                v-if="change.status === 'applied'"
                class="hr-btn"
                :disabled="changeBusy === change.id"
                @click="actChange(change, 'rollback')"
              >
                回滚
              </button>
              <span v-if="change.error" class="hr-change__error">{{ change.error }}</span>
            </div>
          </article>
        </div>
      </aside>
    </div>

    <div v-if="diagnosticsOpen" class="hr-task-mask" @click.self="diagnosticsOpen = false">
      <aside class="hr-task-panel" aria-label="引擎诊断">
        <header class="hr-task-panel__head">
          <div>
            <strong>引擎诊断</strong>
            <p>原生 Harness / MCP / 审批 / 任务 / 附件</p>
          </div>
          <span class="hr-task-panel__spacer" />
          <button class="hr-btn" @click="openDiagnostics">刷新</button>
          <button class="hr-btn" @click="diagnosticsOpen = false">关闭</button>
        </header>
        <div class="hr-task-panel__body">
          <pre class="hr-diag-json">{{ JSON.stringify(diagnostics, null, 2) }}</pre>
        </div>
      </aside>
    </div>

    <div v-if="approvals.length" class="hr-approvals">
      <article v-for="item in approvals" :key="item.approval_id" class="hr-approval">
        <div class="hr-approval__head">
          <strong>需要你确认：{{ item.name }}</strong>
          <span v-if="item.task_id">部门任务</span>
          <span>{{ item.reason }}</span>
        </div>
        <pre class="hr-approval__args">{{ item.arguments }}</pre>
        <div class="hr-approval__actions">
          <button
            class="hr-btn hr-btn--primary"
            :disabled="deciding === item.approval_id"
            @click="decideApproval(item, true)"
          >
            批准执行
          </button>
          <button
            class="hr-btn hr-btn--danger"
            :disabled="deciding === item.approval_id"
            @click="decideApproval(item, false)"
          >
            拒绝
          </button>
        </div>
      </article>
    </div>

    <div v-if="attachments.length" class="hr-attachments">
      <span v-for="item in attachments" :key="item.id" class="hr-attachment">
        <a :href="harnessAttachmentUrl(item.id)" target="_blank" rel="noreferrer">{{ item.name }}</a>
        <button type="button" title="移除附件" @click="removeAttachment(item.id)">×</button>
      </span>
    </div>

    <div class="hr-composer">
      <input ref="fileInput" type="file" multiple hidden @change="onFilesPicked" />
      <textarea
        ref="inputRef"
        v-model="draft"
        rows="2"
        :maxlength="8000"
        placeholder="直接对主管说…（Enter 发送，Shift+Enter 换行）"
        @keydown="onKeydown"
      />
      <div class="hr-composer__side">
        <span class="hr-count">{{ draft.length }}/8000</span>
        <button
          class="hr-btn"
          type="button"
          :disabled="uploading || attachments.length >= 8"
          @click="pickFiles"
        >
          {{ uploading ? '上传中…' : '附件' }}
        </button>
        <button
          class="hr-btn hr-btn--primary"
          :disabled="!canSend"
          @click="send"
        >
          {{ sending ? '发送中…' : '发送' }}
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  cancelHarnessTask,
  changeHarnessProposal,
  getHarnessApprovals,
  getHarnessChanges,
  getHarnessDiagnostics,
  getHarnessMessages,
  getHarnessState,
  getHarnessTaskDetail,
  getHarnessTasks,
  harnessAttachmentUrl,
  interruptHarness,
  openHarnessStream,
  resolveHarnessApproval,
  sendHarnessMessage,
  startHarness,
  stopHarness,
  uploadHarnessAttachment,
  type HarnessApproval,
  type HarnessAttachment,
  type HarnessChange,
  type HarnessDepartment,
  type HarnessDiagnostics,
  type HarnessEvent,
  type HarnessMessage,
  type HarnessState,
  type HarnessTask,
  type HarnessTaskDetail,
} from '@/api/harness'

defineProps<{ embedded?: boolean }>()

const state = ref<HarnessState>({ status: 'stopped' })
const messages = ref<HarnessMessage[]>([])
const hasOlder = ref(false)
const loadingOlder = ref(false)
const streaming = ref<{ text: string } | null>(null)
const tools = ref<
  Array<{
    callId: string
    name: string
    arguments: string
    output: string
    isError: boolean
    status: 'pending' | 'done'
  }>
>([])
const approvals = ref<HarnessApproval[]>([])
const tasks = ref<HarnessTask[]>([])
const departments = ref<HarnessDepartment[]>([])
const taskDetail = ref<HarnessTaskDetail | null>(null)
const taskDetailLoading = ref(false)
const changes = ref<HarnessChange[]>([])
const changesOpen = ref(false)
const changeBusy = ref('')
const diagnosticsOpen = ref(false)
const diagnostics = ref<HarnessDiagnostics | null>(null)
const deciding = ref<string>('')
const draft = ref('')
const attachments = ref<HarnessAttachment[]>([])
const uploading = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const error = ref('')
const busy = ref(false)
const sending = ref(false)
const interrupting = ref(false)
const listRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLTextAreaElement | null>(null)
let closeStream: (() => void) | null = null

const examples = [
  '公司现在在做什么？',
  '有哪些事需要我决定？',
  '现在几点了？',
  '请用工具查一下公司健康状态。',
]

const statusLabel = computed(() => {
  if (state.value.status === 'running') return '处理中'
  if (state.value.status === 'idle') return '就绪'
  if (state.value.status === 'error') return '错误'
  return state.value.runtime?.alive ? '已启动' : '未启动'
})

const canSend = computed(
  () =>
    (draft.value.trim().length > 0 || attachments.value.length > 0) &&
    !uploading.value &&
    !sending.value &&
    state.value.status !== 'running' &&
    state.value.runtime?.alive === true,
)

function fmtTime(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const el = listRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function focusInput(): void {
  void nextTick(() => inputRef.value?.focus())
}

function appendMessage(row: HarnessMessage): void {
  if (messages.value.some((item) => item.seq === row.seq)) return
  messages.value = [...messages.value, row].sort((a, b) => a.seq - b.seq)
}

function onEvent(event: HarnessEvent): void {
  switch (event.type) {
    case 'state':
      state.value = { ...state.value, ...event.state }
      break
    case 'status':
      state.value = { ...state.value, status: event.status }
      if (event.status === 'idle') {
        sending.value = false
        streaming.value = null
        interrupting.value = false
      }
      break
    case 'assistant_start':
      streaming.value = { text: '' }
      break
    case 'assistant_delta':
      streaming.value = { text: (streaming.value?.text ?? '') + event.text }
      void scrollToBottom()
      break
    case 'message':
      if (event.role === 'assistant' && !event.text.trim()) {
        streaming.value = null
        break
      }
      appendMessage({
        seq: event.seq,
        role: event.role,
        text: event.text,
        at: event.at,
      })
      if (event.role === 'assistant') streaming.value = null
      void scrollToBottom()
      break
    case 'tool_call':
      tools.value = [
        ...tools.value,
        {
          callId: event.call_id,
          name: event.name,
          arguments: event.arguments,
          output: '',
          isError: false,
          status: 'pending',
        },
      ]
      void scrollToBottom()
      break
    case 'tool_result':
      tools.value = tools.value.map((tool) =>
        tool.callId === event.call_id
          ? { ...tool, output: event.output, isError: event.is_error, status: 'done' }
          : tool,
      )
      void scrollToBottom()
      break
    case 'task': {
      const next = tasks.value.filter((item) => item.id !== event.task.id)
      tasks.value = [event.task, ...next].slice(0, 30)
      break
    }
    case 'approval_request':
      if (!approvals.value.some((item) => item.approval_id === event.approval_id)) {
        approvals.value = [
          ...approvals.value,
          {
            approval_id: event.approval_id,
            call_id: event.call_id,
            name: event.name,
            arguments: event.arguments,
            reason: event.reason,
            at: event.at,
          },
        ]
      }
      void scrollToBottom()
      break
    case 'approval_resolved':
      approvals.value = approvals.value.filter(
        (item) => item.approval_id !== event.approval_id,
      )
      break
    case 'assistant_end':
      streaming.value = null
      break
    case 'error':
      error.value = event.message
      sending.value = false
      break
    case 'engine_stopped':
      state.value = { ...state.value, status: 'stopped', runtime: { alive: false } }
      sending.value = false
      break
    default:
      break
  }
}

function openStream(): void {
  closeStream?.()
  error.value = ''
  closeStream = openHarnessStream({
    onEvent,
    onError(message) {
      error.value = message
    },
  })
}

async function loadState(): Promise<void> {
  state.value = await getHarnessState()
}

async function loadMessages(): Promise<void> {
  const page = await getHarnessMessages(0, 200)
  messages.value = page.items
  hasOlder.value = (page.message_count || 0) > page.items.length
  void scrollToBottom()
}

async function loadOlder(): Promise<void> {
  const oldest = messages.value[0]?.seq
  if (oldest === undefined || loadingOlder.value) return
  loadingOlder.value = true
  try {
    const page = await getHarnessMessages(0, 100, oldest)
    messages.value = [...page.items, ...messages.value]
    hasOlder.value = page.items.length === 100
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '加载更早消息失败'
  } finally {
    loadingOlder.value = false
  }
}

async function loadApprovals(): Promise<void> {
  const page = await getHarnessApprovals()
  approvals.value = page.items
}

async function loadTasks(): Promise<void> {
  const page = await getHarnessTasks()
  tasks.value = page.tasks
  departments.value = page.departments
}

async function openDiagnostics(): Promise<void> {
  diagnosticsOpen.value = true
  try {
    diagnostics.value = await getHarnessDiagnostics()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取诊断失败'
  }
}

async function loadChanges(): Promise<void> {
  const page = await getHarnessChanges()
  changes.value = page.items
}

async function actChange(change: HarnessChange, action: 'apply' | 'reject' | 'rollback'): Promise<void> {
  changeBusy.value = change.id
  error.value = ''
  try {
    const updated = await changeHarnessProposal(change.id, action)
    changes.value = changes.value.map((item) => (item.id === updated.id ? updated : item))
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '变更操作失败'
  } finally {
    changeBusy.value = ''
  }
}

async function openTask(task: HarnessTask): Promise<void> {
  taskDetailLoading.value = true
  try {
    taskDetail.value = await getHarnessTaskDetail(task.id)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取任务详情失败'
  } finally {
    taskDetailLoading.value = false
  }
}

async function cancelTask(task: HarnessTask): Promise<void> {
  try {
    await cancelHarnessTask(task.id)
    await loadTasks()
    if (taskDetail.value?.task.id === task.id) {
      taskDetail.value = await getHarnessTaskDetail(task.id)
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '取消任务失败'
  }
}

async function refresh(): Promise<void> {
  busy.value = true
  error.value = ''
  try {
    await loadState()
    if (state.value.runtime?.alive) {
      await loadMessages()
      await loadApprovals()
      await loadTasks()
      await loadChanges()
      openStream()
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '刷新失败'
  } finally {
    busy.value = false
  }
}

async function startEngine(): Promise<void> {
  busy.value = true
  error.value = ''
  try {
    await startHarness()
    await loadState()
    await loadMessages()
    await loadApprovals()
    await loadTasks()
    await loadChanges()
    openStream()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '启动失败'
  } finally {
    busy.value = false
  }
}

async function stopEngine(): Promise<void> {
  busy.value = true
  try {
    closeStream?.()
    closeStream = null
    await stopHarness()
    await loadState()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '停止失败'
  } finally {
    busy.value = false
  }
}

async function interrupt(): Promise<void> {
  interrupting.value = true
  try {
    await interruptHarness()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '中断失败'
  } finally {
    interrupting.value = false
  }
}

async function decideApproval(approval: HarnessApproval, approved: boolean): Promise<void> {
  deciding.value = approval.approval_id
  error.value = ''
  try {
    await resolveHarnessApproval(approval.approval_id, approved)
    approvals.value = approvals.value.filter(
      (item) => item.approval_id !== approval.approval_id,
    )
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '审批失败'
  } finally {
    deciding.value = ''
  }
}

function pickFiles(): void {
  fileInput.value?.click()
}

async function onFilesPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (files.length === 0) return
  uploading.value = true
  try {
    for (const file of files.slice(0, Math.max(0, 8 - attachments.value.length))) {
      const meta = await uploadHarnessAttachment(file)
      attachments.value = [...attachments.value, meta]
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '附件上传失败'
  } finally {
    uploading.value = false
  }
}

function removeAttachment(attachmentId: string): void {
  attachments.value = attachments.value.filter((item) => item.id !== attachmentId)
}

async function send(): Promise<void> {
  const text = draft.value.trim()
  if (!canSend.value) return
  sending.value = true
  error.value = ''
  try {
    if (!closeStream) openStream()
    await sendHarnessMessage(
      text,
      attachments.value.map((item) => item.id),
    )
    draft.value = ''
    attachments.value = []
    if (state.value.runtime?.alive !== true) await loadState()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '发送失败'
    sending.value = false
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
  }
}

async function copy(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // 忽略剪贴板权限失败
  }
}

onMounted(async () => {
  await refresh()
})

onBeforeUnmount(() => {
  closeStream?.()
  closeStream = null
})
</script>

<style scoped>
.hr-page {
  display: flex;
  flex-direction: column;
  gap: 10px;
  height: calc(100dvh - var(--titlebar-h, 48px) - 48px);
  min-height: 420px;
  padding: 16px 22px;
  color: var(--text);
}
.hr-page.is-embedded {
  height: 100%;
  min-height: 0;
  padding: 0;
  gap: 8px;
}
.hr-page.is-embedded .hr-head {
  justify-content: flex-end;
  min-height: 0;
}
.hr-page.is-embedded .hr-messages {
  border-radius: 9px;
}
.hr-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}
.hr-head__id { display: flex; align-items: center; gap: 10px; min-width: 0; }
.hr-head h1 { margin: 0; font-size: 17px; font-weight: 650; }
.hr-head p { margin: 2px 0 0; color: var(--text-faint); font-size: 11.5px; }
.hr-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--text-faint); flex: none; }
.hr-dot.is-idle { background: var(--ok); }
.hr-dot.is-running { background: var(--gold); animation: hr-pulse 1.4s ease-in-out infinite; }
.hr-dot.is-error { background: var(--up); }
@keyframes hr-pulse { 50% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--gold) 24%, transparent); } }
.hr-head__actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.hr-chip {
  padding: 2px 9px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-pill);
  color: var(--text-sub);
  font-size: 11px;
}
.hr-chip.is-running { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.hr-chip.is-idle { color: var(--ok); }
.hr-btn {
  height: 27px;
  padding: 0 11px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-sub);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}
.hr-btn:hover:not(:disabled) { color: var(--text); border-color: var(--border-strong); background: var(--bg-overlay); }
.hr-btn:disabled { opacity: 0.45; cursor: default; }
.hr-btn--primary { border-color: color-mix(in srgb, var(--gold) 45%, transparent); color: var(--gold); }
.hr-btn--danger { border-color: color-mix(in srgb, var(--up) 45%, transparent); color: var(--up); }
.hr-error { margin: 0; padding: 7px 10px; border: 1px solid color-mix(in srgb, var(--up) 40%, transparent); border-radius: 8px; color: var(--up); font-size: 12.5px; }
.hr-messages {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border: 1px solid var(--border-soft);
  border-radius: 12px;
  background: var(--bg-panel, var(--bg));
}
.hr-load-older { align-self: center; flex: none; padding: 4px 12px; border: 1px dashed var(--border-strong); border-radius: var(--radius-pill); background: transparent; color: var(--text-sub); font: inherit; font-size: 11px; cursor: pointer; }
.hr-load-older:hover:not(:disabled) { color: var(--text); border-color: var(--gold); }
.hr-load-older:disabled { opacity: 0.5; cursor: default; }
.hr-empty { margin: auto; text-align: center; display: flex; flex-direction: column; gap: 8px; align-items: center; color: var(--text-sub); }
.hr-empty h2 { margin: 0; font-size: 16px; color: var(--text); }
.hr-empty p { margin: 0; font-size: 12.5px; color: var(--text-faint); max-width: 520px; line-height: 1.7; }
.hr-examples { display: flex; flex-wrap: wrap; gap: 6px; justify-content: center; }
.hr-example { padding: 4px 10px; border: 1px dashed var(--border-strong); border-radius: var(--radius-pill); background: transparent; color: var(--text-sub); font: inherit; font-size: 11.5px; cursor: pointer; }
.hr-example:hover { color: var(--text); border-color: var(--gold); }
.hr-msg { display: flex; }
.hr-msg.is-user { justify-content: flex-end; }
.hr-msg.is-assistant { justify-content: flex-start; }
.hr-bubble { max-width: 78%; padding: 8px 11px; border: 1px solid var(--border-soft); border-radius: 11px; background: var(--bg); }
.hr-msg.is-user .hr-bubble { border-color: color-mix(in srgb, var(--gold) 28%, var(--border-soft)); }
.hr-bubble.is-stream { border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.hr-text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; line-height: 1.65; }
.hr-meta { display: flex; align-items: center; gap: 8px; margin-top: 4px; color: var(--text-faint); font-size: 10.5px; }
.hr-msg.is-user .hr-meta { justify-content: flex-end; }
.hr-copy { border: 0; background: transparent; color: var(--text-faint); font: inherit; font-size: 10.5px; cursor: pointer; padding: 0; }
.hr-copy:hover { color: var(--text); }
.hr-cursor { display: inline-block; width: 2px; height: 1em; margin-left: 2px; vertical-align: -0.12em; background: var(--gold); animation: hr-caret 1s steps(2, start) infinite; }
@keyframes hr-caret { 50% { opacity: 0; } }
.hr-tool { border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); font-size: 11.5px; }
.hr-tool > summary { display: flex; align-items: center; gap: 6px; padding: 5px 9px; cursor: pointer; list-style: none; }
.hr-tool > summary::-webkit-details-marker { display: none; }
.hr-tool__name { color: var(--text); font-weight: 600; }
.hr-tool__args { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-faint); }
.hr-tool__state { margin-left: auto; color: var(--ok); }
.hr-tool.is-pending .hr-tool__state { color: var(--gold); }
.hr-tool.is-error { border-color: color-mix(in srgb, var(--up) 40%, transparent); }
.hr-tool.is-error .hr-tool__state { color: var(--up); }
.hr-tool__body { padding: 2px 10px 8px; border-top: 1px dashed var(--border-soft); }
.hr-tool__k { margin-top: 5px; color: var(--text-faint); font-size: 10px; }
.hr-tool pre { margin: 3px 0 0; white-space: pre-wrap; word-break: break-word; color: var(--text-sub); font-size: 11px; }
.hr-tasks { flex: none; display: flex; align-items: center; gap: 6px; overflow-x: auto; padding-bottom: 1px; }
.hr-tasks__label { flex: none; color: var(--text-faint); font-size: 10.5px; letter-spacing: 0.04em; }
.hr-task {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 360px;
  padding: 3px 9px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-pill);
  background: var(--bg-panel, var(--bg));
  color: var(--text-sub);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
}
.hr-task__dept { color: var(--gold); font-weight: 600; }
.hr-task__title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hr-task__state { flex: none; color: var(--text-faint); }
.hr-task.is-running { border-color: color-mix(in srgb, var(--gold) 42%, transparent); }
.hr-task.is-done { border-color: color-mix(in srgb, var(--ok) 34%, transparent); }
.hr-task.is-failed { border-color: color-mix(in srgb, var(--up) 42%, transparent); }
.hr-diag-json { margin: 0; white-space: pre-wrap; word-break: break-word; color: var(--text-sub); font-size: 11px; line-height: 1.6; }
.hr-change { padding: 8px 10px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); }
.hr-change__head { display: flex; align-items: center; gap: 8px; }
.hr-change__head strong { min-width: 0; font-size: 12.5px; }
.hr-change__status { margin-left: auto; padding: 1px 7px; border-radius: var(--radius-pill); border: 1px solid var(--border-soft); color: var(--text-faint); font-size: 10.5px; }
.hr-change__status.is-proposed { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.hr-change__status.is-applied { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 38%, transparent); }
.hr-change__status.is-failed, .hr-change__status.is-rolled_back { color: var(--up); }
.hr-change__summary { margin: 5px 0; color: var(--text-sub); font-size: 11.5px; line-height: 1.6; }
.hr-change__diff summary { color: var(--text-faint); font-size: 11px; cursor: pointer; }
.hr-change__diff pre { margin: 5px 0; max-height: 220px; overflow: auto; padding: 6px 8px; border-radius: 6px; background: var(--bg-panel, var(--bg)); color: var(--text-sub); font-size: 10.5px; white-space: pre; }
.hr-change__actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.hr-change__error { color: var(--up); font-size: 11px; }
.hr-task-mask { position: fixed; inset: 0; z-index: 200; display: flex; justify-content: flex-end; background: rgba(0, 0, 0, 0.36); }
.hr-task-panel { display: flex; flex-direction: column; width: min(560px, 94vw); height: 100%; background: var(--bg-panel, var(--bg)); border-left: 1px solid var(--border-strong); box-shadow: -18px 0 48px rgba(0, 0, 0, 0.35); }
.hr-task-panel__head { display: flex; align-items: center; gap: 10px; padding: 12px 14px; border-bottom: 1px solid var(--border-soft); }
.hr-task-panel__head strong { font-size: 13px; }
.hr-task-panel__head p { margin: 2px 0 0; color: var(--text-faint); font-size: 10.5px; }
.hr-task-panel__spacer { flex: 1 1 auto; }
.hr-task-panel__body { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 12px 14px 20px; display: flex; flex-direction: column; gap: 8px; }
.hr-task-panel__empty { margin: 0; color: var(--text-faint); font-size: 12px; }
.hr-task-panel__result { margin: 0 0 4px; padding: 8px 10px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); color: var(--text-sub); font-size: 12px; line-height: 1.7; white-space: pre-wrap; }
.hr-task-panel__events { display: flex; flex-direction: column; gap: 5px; }
.hr-task-event { display: flex; gap: 8px; padding: 5px 8px; border: 1px solid var(--border-soft); border-radius: 6px; background: var(--bg); font-size: 11px; }
.hr-task-event.is-tool_call, .hr-task-event.is-tool_result { border-style: dashed; }
.hr-task-event__who { flex: none; color: var(--gold); font-weight: 600; }
.hr-task-event__text { min-width: 0; color: var(--text-sub); white-space: pre-wrap; word-break: break-word; }
.hr-approvals { flex: none; display: flex; flex-direction: column; gap: 6px; max-height: 30vh; overflow-y: auto; }
.hr-approval {
  padding: 8px 10px;
  border: 1px solid color-mix(in srgb, var(--gold) 42%, var(--border-soft));
  border-radius: 9px;
  background: color-mix(in srgb, var(--gold) 7%, var(--bg-panel, var(--bg)));
}
.hr-approval__head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.hr-approval__head strong { color: var(--gold); font-weight: 650; }
.hr-approval__head span { color: var(--text-faint); font-size: 11px; }
.hr-approval__args { margin: 5px 0; max-height: 90px; overflow: auto; padding: 5px 7px; border-radius: 6px; background: var(--bg); color: var(--text-sub); font-size: 10.5px; white-space: pre-wrap; word-break: break-word; }
.hr-approval__actions { display: flex; gap: 6px; }
.hr-attachments { flex: none; display: flex; flex-wrap: wrap; gap: 5px; }
.hr-attachment { display: inline-flex; align-items: center; gap: 4px; max-width: 260px; padding: 2px 7px; border: 1px solid var(--border-soft); border-radius: var(--radius-pill); background: var(--bg-panel, var(--bg)); font-size: 11px; }
.hr-attachment a { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-sub); text-decoration: none; }
.hr-attachment button { border: 0; background: transparent; color: var(--text-faint); cursor: pointer; font: inherit; padding: 0; }
.hr-attachment button:hover { color: var(--up); }
.hr-composer { flex: none; display: flex; gap: 8px; align-items: flex-end; padding: 9px 10px; border: 1px solid var(--border-soft); border-radius: 12px; background: var(--bg-panel, var(--bg)); }
.hr-composer textarea { flex: 1 1 auto; min-height: 46px; max-height: 160px; resize: vertical; padding: 8px 10px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); color: var(--text); font: inherit; font-size: 13px; line-height: 1.5; }
.hr-composer textarea:focus { outline: none; border-color: var(--gold); }
.hr-composer__side { display: flex; flex-direction: column; align-items: flex-end; gap: 4px; }
.hr-count { color: var(--text-faint); font-size: 10.5px; }
@media (max-width: 720px) {
  .hr-page { padding: 10px 12px; height: calc(100dvh - var(--titlebar-h, 48px) - 20px); }
  .hr-bubble { max-width: 90%; }
}
</style>
