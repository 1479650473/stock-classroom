<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import CompanyApprovalCard from './CompanyApprovalCard.vue'
import { useToastStore } from '@/stores/toast'
import { getAgentModels, getCompanyReplies, listCompanyHumanReplies } from '@/api/company'
import type {
  AgentModelsConfig,
  CompanyAlert,
  CompanyAlertList,
  CompanyAlertSilence,
  CompanyHumanReply,
  CompanyOverview,
  CompanyReply,
  LiveKpi,
  RuntimeHealth,
  RuntimeStatus,
} from '@/api/company'
import {
  BOOK_STATE_LABEL,
  alertCode,
  alertLevelTone,
  bookStateTone,
  errLabel,
  fmtClock,
  fmtMoneyShort,
  fmtSilenceUntil,
  fmtTime,
  silenceRemainingLabel,
  silenceScopeLabel,
  type Tone,
} from './shared'
import './company-rail.css'

/**
 * 右侧「公司态势栏」（P12 对话优先公司驾驶舱）。
 *
 * 定位：对话是主交互，本栏只做**对话旁边的态势与待决**，不重复聊天内容，也不产生订单。
 * - 页级数据（overview / kpi / runtime / health / alerts / silence）由父组件传入，可全为 null；
 * - 「待你决定」由本栏自己拉取：`GET /api/company/replies?kind=attention` +
 *   `GET /api/company/replies/human`（与总览 / AI 控制台同一口径），并提供卡片内直接作答；
 * - 模型默认 provider/model 走 `getAgentModels()`（桌面通道）；拿不到就整行省略，不报错；
 * - 待决列表 30s 刷新一次，`document.hidden` 时跳过；卸载时清理定时器与监听；
 * - 折叠/展开由父组件控制 class（本组件只渲染内容，不含开关按钮）；
 * - `navigate(tab)` 交给父组件切到总览/交易台/风控/设置等 tab。
 *
 * 不轮询聊天数据；不调用任何写端点（人工作答由审批卡片自己提交）。
 */
const props = defineProps<{
  overview: CompanyOverview | null
  kpi: LiveKpi | null
  runtime: RuntimeStatus | null
  health: RuntimeHealth | null
  alerts: CompanyAlertList | null
  silence: CompanyAlertSilence | null
}>()

const emit = defineEmits<{ navigate: [tab: string] }>()
const toast = useToastStore()

/** 待决窗口（与「总览 · 最近公司回复」同口径：最近 50 条，服务端按 kind=attention 过滤） */
const ATTENTION_LIMIT = 50
/** 人工作答窗口：答复一定比被答复的待决新，窗口拉满（后端上限 200） */
const HUMAN_REPLY_LIMIT = 200
/** 待决自动刷新间隔（页面隐藏时跳过，不轮询聊天数据） */
const POLL_MS = 30_000

const pending = ref<CompanyReply[]>([])
const humanReplies = ref<CompanyHumanReply[]>([])
const decisionsLoading = ref(true)
/** 首次拉取完成（之后 30s 刷新不再用 skeleton 顶掉已有空态/列表） */
const decisionsLoaded = ref(false)
const decisionsError = ref('')
const humanError = ref('')
const decisionsAt = ref('')
/** 本次会话里刚提交成功的 reply_to（在服务端列表刷新前先把卡片移出待决） */
const answeredLocally = ref<Record<string, boolean>>({})

let decisionsInFlight = false
let pollTimer: number | undefined

function atMs(iso: string | null | undefined): number {
  const ms = iso ? Date.parse(iso) : NaN
  return Number.isFinite(ms) ? ms : 0
}

/**
 * reply_to → 人工作答（同一 reply_to 有多条时取时间最新）。
 *
 * 「已答复」状态的**服务端唯一依据**；本地提交成功只补一条内存标记，不做持久化。
 * 读取失败时保留旧值，只降级展示并提示可能重复（后端 409 会兜底）。
 */
const answeredByReplyTo = computed(() => {
  const map = new Map<string, CompanyHumanReply>()
  for (const item of humanReplies.value) {
    if (!item?.reply_to) continue
    const prev = map.get(item.reply_to)
    if (!prev || atMs(item.at) > atMs(prev.at)) map.set(item.reply_to, item)
  }
  return map
})

/** 待决（服务端已按 kind=attention 过滤；这里再防一手） */
const attentionItems = computed(() =>
  pending.value.filter((reply) => reply.kind === 'attention'),
)

/** 真正需要人动手的待决（未答复） */
const pendingList = computed(() =>
  attentionItems.value.filter(
    (reply) =>
      !answeredByReplyTo.value.has(reply.id) &&
      answeredLocally.value[reply.id] !== true,
  ),
)

const answeredCount = computed(() => attentionItems.value.length - pendingList.value.length)

async function loadDecisions() {
  if (decisionsInFlight) return
  decisionsInFlight = true
  decisionsLoading.value = true
  decisionsError.value = ''
  humanError.value = ''
  try {
    // 两份数据并行拉；人工作答失败只影响「已答复」还原，不影响待决展示（与总览同一取舍）
    const [attentionResp, humanResp] = await Promise.allSettled([
      getCompanyReplies(ATTENTION_LIMIT, 'attention'),
      listCompanyHumanReplies(HUMAN_REPLY_LIMIT),
    ])
    if (attentionResp.status === 'fulfilled') {
      pending.value = Array.isArray(attentionResp.value.items) ? attentionResp.value.items : []
      decisionsAt.value = new Date().toISOString()
    } else {
      // 已有列表时保留：后台刷新失败不该把已看到的待决清空
      decisionsError.value = errLabel(attentionResp.reason)
    }
    if (humanResp.status === 'fulfilled') {
      humanReplies.value = Array.isArray(humanResp.value.items) ? humanResp.value.items : []
    } else {
      humanError.value = errLabel(humanResp.reason)
    }
  } finally {
    decisionsLoading.value = false
    decisionsInFlight = false
    decisionsLoaded.value = true
  }
}

/** 卡片提交成功：先把该条从待决移出（卡片自身已展示"已答复"），服务端列表随后刷新校准 */
function onSubmitted(result: { replyTo: string; text: string }) {
  if (!result.replyTo) return
  answeredLocally.value = { ...answeredLocally.value, [result.replyTo]: true }
  toast.success('已答复，已从「待你决定」移除')
}

// ── 模型（可选行） ──
const models = ref<AgentModelsConfig | null>(null)

/**
 * 默认模型（provider 显示名 / model id）。
 *
 * 拿不到（运行时未启动、端点未部署、非桌面通道）就返回空串，整行省略 ——
 * "模型接入"不是态势栏的核心信息，不该因为它让整栏显示错误。
 */
async function loadModels() {
  try {
    models.value = await getAgentModels()
  } catch {
    models.value = null
  }
}

const modelLabel = computed(() => {
  const cfg = models.value
  const def = cfg?.default
  if (!cfg || !def?.provider) return ''
  const provider = cfg.providers.find((item) => item.id === def.provider)
  const providerName = provider?.displayName || def.provider
  return `${providerName} / ${def.model || '—'}`
})

/** 手动刷新：待决 + 模型（模型不是轮询项；改动后一般靠重进页面/点刷新） */
function refreshRail() {
  void loadModels()
  void loadDecisions()
}

// ── 公司状态 ──
const books = computed(() => props.overview?.books ?? [])
const railBooks = computed(() => books.value.slice(0, 3))
const bookCountLabel = computed(() =>
  props.overview ? `${books.value.length} 个` : '—',
)
const liveBooks = computed(() => books.value.filter((book) => book.state === 'live').length)
const shadowBooks = computed(() => books.value.filter((book) => book.state === 'shadow').length)

const pendingIntents = computed<number | null>(() => props.kpi?.pending ?? null)
const unauthorized = computed<number | null>(() => props.kpi?.unauthorized_executions ?? null)

const runtimeTone = computed<Tone | 'unknown'>(() => {
  const status = props.runtime
  if (!status) return 'unknown'
  if (!status.running) return 'muted'
  if (props.health?.paused) return 'warn'
  if (props.health?.ready && status.ready) return 'ok'
  if (!props.health) return 'warn'
  return 'bad'
})

/** 运行时一句话状态（与页头徽标同口径：ready / paused / starting / error / 未启动） */
const runtimeLabel = computed(() => {
  const status = props.runtime
  if (!status) return '不可读'
  if (!status.running) return '未启动'
  if (props.health?.paused) return '已暂停'
  if (props.health?.ready && status.ready) return 'ready · 运行中'
  if (!props.health) return 'starting…'
  return '未就绪'
})

const runtimeDetail = computed(() => {
  const status = props.runtime
  if (!status) return '运行时端点不可达（后端未启动？）'
  if (!status.running) return '部门 agent 不会产出；公司库仍可读'
  if (props.health?.paused) return '运行时已暂停（paused=true），需在 DSH 侧恢复'
  if (props.health?.ready && status.ready) {
    const bits: string[] = []
    if (status.profile) bits.push(`profile ${status.profile}`)
    if (status.pid) bits.push(`pid ${status.pid}`)
    return bits.length ? bits.join(' · ') : '管理 API ready'
  }
  return props.health?.detail || status.detail || '管理 API 未就绪'
})

const loadLabel = computed(() => {
  const load = props.health?.load
  if (!load) return ''
  const bits: string[] = []
  if (typeof load.running === 'number') bits.push(`running ${load.running}`)
  if (typeof load.queued === 'number') bits.push(`queued ${load.queued}`)
  if (typeof load.maxWorkers === 'number') bits.push(`max ${load.maxWorkers}`)
  return bits.join(' · ')
})

// ── 告警 ──
const unreadAlerts = computed(() => props.alerts?.unread ?? 0)
const alertItems = computed<CompanyAlert[]>(() => (props.alerts?.items ?? []).slice(0, 3))
const silenced = computed(() => props.silence?.active === true)

const silenceText = computed(() => {
  if (!silenced.value) return ''
  const scope = silenceScopeLabel(props.silence?.codes)
  const remaining = silenceRemainingLabel(props.silence?.remaining_seconds)
  return `已静默至 ${fmtSilenceUntil(props.silence?.until)}（${scope}${remaining ? `，${remaining}` : ''}）`
})

/** 告警 ts 是 'YYYY-MM-DD HH:mm:ss'（后端本地时间）：列表里只显示 MM-DD HH:mm */
function alertTime(alert: CompanyAlert): string {
  const ts = alert.ts || ''
  return ts.length >= 16 ? ts.slice(5, 16) : ts || '—'
}

function alertTitle(alert: CompanyAlert): string {
  const detail = (alert.detail || '').trim()
  return `${alert.title}${detail ? `\n${detail}` : ''}\n点击查看总览`
}

// ── 导航 / 生命周期 ──
function go(tab: string) {
  emit('navigate', tab)
}

const NAV_ITEMS = [
  { tab: 'overview', label: '总览', icon: 'overview', hint: '资金簿 · 证据水位' },
  { tab: 'trading', label: '交易台', icon: 'trade', hint: '实盘意向逐单人审' },
  { tab: 'risk', label: '风控', icon: 'shield', hint: '限额 · 风险事件 · 投委会' },
  { tab: 'settings', label: '设置', icon: 'settings', hint: '运行时 · 告警 · 诊断' },
] as const

/** 页面重新可见时补一次（页面隐藏期间不做网络请求） */
function onVisibilityChange() {
  if (document.visibilityState === 'visible') void loadDecisions()
}

onMounted(() => {
  void loadDecisions()
  void loadModels()
  pollTimer = window.setInterval(() => {
    if (document.visibilityState !== 'visible') return
    if (!decisionsInFlight) void loadDecisions()
  }, POLL_MS)
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  if (pollTimer) window.clearInterval(pollTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <aside class="cq-rail" aria-label="公司态势">
    <p class="cq-rail__sr-only" aria-live="polite">
      {{ pendingList.length ? `待你决定：${pendingList.length} 条` : '暂无待你决定' }}
    </p>

    <!-- ── 1. 待你决定（卡片内直接作答） ── -->
    <section class="cq-rail__section cq-rail__section--decisions">
      <header class="cq-rail__head">
        <h2 class="cq-rail__title">
          <Icon name="alert" :size="14" />
          待你决定
          <span v-if="pendingList.length" class="cq-chip cq-chip--warn">{{ pendingList.length }}</span>
        </h2>
        <button
          type="button"
          class="ui-btn ui-btn--ghost ui-btn--sm cq-rail__refresh"
          :disabled="decisionsLoading"
          :title="decisionsLoading ? '正在读取待决…' : '刷新待决与模型（待决每 30 秒自动刷新，页面隐藏时暂停）'"
          @click="refreshRail"
        >
          <Icon name="refresh" :size="13" />
          {{ decisionsLoading && !decisionsLoaded ? '读取中' : '刷新' }}
        </button>
      </header>

      <div v-if="decisionsError" class="cq-banner cq-banner--bad cq-rail__banner" role="alert">
        <Icon name="alert" :size="15" />
        <div class="cq-banner__body">
          <div>待决列表没读到：{{ decisionsError }}</div>
          <div class="cq-rail__detail">
            公司回复文件还没生成时后端返回空列表（不是错误）；这里失败通常是后端未启动或端点未部署。
          </div>
        </div>
        <button
          type="button"
          class="ui-btn ui-btn--sm"
          :disabled="decisionsLoading"
          @click="loadDecisions"
        >
          重试
        </button>
      </div>

      <!-- 「已答复」状态读失败：不影响待决展示，但可能把已答复的条目误显示为待决 -->
      <p v-if="humanError" class="cq-rail__note" role="status">
        <Icon name="info" :size="13" />
        <span>
          「已答复」状态没读到（可能重复显示已答复的待决；提交时后端会拒绝重复答复）：
          {{ humanError }}
        </span>
      </p>

      <Skeleton v-if="!decisionsLoaded" />

      <div v-if="pendingList.length" class="cq-rail__approvals">
        <CompanyApprovalCard
          v-for="reply in pendingList"
          :key="reply.id"
          :reply="reply"
          compact
          @submitted="onSubmitted"
        />
      </div>
      <div v-else-if="decisionsLoaded && !decisionsError" class="cq-rail__empty">
        <Icon :name="answeredCount ? 'check' : 'info'" :size="18" />
        <p class="cq-rail__empty-title">
          {{ answeredCount ? `已全部答复（${answeredCount} 条）` : '暂无待你决定' }}
        </p>
        <p class="cq-rail__empty-hint">
          {{
            answeredCount
              ? '新的待决出现时会自动刷新；答复记录已写回人机会话'
              : '公司需要你授权/审批时会写到这里；答复会直接写回人机会话'
          }}
        </p>
      </div>

      <footer class="cq-rail__foot">
        <span class="cq-rail__foot-hint" :title="decisionsAt ? fmtTime(decisionsAt) : ''">
          最近读取 {{ decisionsAt ? fmtClock(decisionsAt) : '—' }}
          <template v-if="answeredCount"> · 已答复 {{ answeredCount }} 条</template>
        </span>
        <button type="button" class="cq-rail__link" @click="go('overview')">全部回复</button>
      </footer>
    </section>

    <!-- ── 2. 公司状态（运行时 / 模型 / 资金簿 / live KPI） ── -->
    <section class="cq-rail__section">
      <header class="cq-rail__head">
        <h2 class="cq-rail__title">
          <Icon name="building" :size="14" />
          公司状态
        </h2>
      </header>
      <dl class="cq-rail__status">
        <div class="cq-rail__row">
          <dt class="cq-rail__k">运行时</dt>
          <dd class="cq-rail__v">
            <span class="cq-rail__status-inline" :class="`is-${runtimeTone}`">
              <span class="cq-rail__dot" aria-hidden="true" />
              {{ runtimeLabel }}
            </span>
            <span class="cq-rail__detail" :title="runtimeDetail">{{ runtimeDetail }}</span>
          </dd>
        </div>
        <div v-if="modelLabel" class="cq-rail__row">
          <dt class="cq-rail__k">模型</dt>
          <dd class="cq-rail__v cq-rail__mono" :title="modelLabel">{{ modelLabel }}</dd>
        </div>
        <div v-if="loadLabel" class="cq-rail__row">
          <dt class="cq-rail__k">负载</dt>
          <dd class="cq-rail__v cq-rail__mono">{{ loadLabel }}</dd>
        </div>
        <div class="cq-rail__row">
          <dt class="cq-rail__k">资金簿</dt>
          <dd class="cq-rail__v">
            {{ bookCountLabel }}
            <span class="cq-rail__detail">live {{ liveBooks }} · shadow {{ shadowBooks }}</span>
          </dd>
        </div>
        <div class="cq-rail__row">
          <dt class="cq-rail__k">待审意向</dt>
          <dd class="cq-rail__v">
            <span :class="{ 'is-warn': (pendingIntents ?? 0) > 0 }">
              {{ pendingIntents === null ? '—' : pendingIntents }}
            </span>
            <span class="cq-rail__detail">live 意向需逐单人工决定</span>
          </dd>
        </div>
        <div class="cq-rail__row">
          <dt class="cq-rail__k">未授权执行</dt>
          <dd class="cq-rail__v">
            <span :class="unauthorized === null ? '' : unauthorized > 0 ? 'is-bad' : 'is-ok'">
              {{ unauthorized === null ? '—' : unauthorized }}
            </span>
            <span class="cq-rail__detail">DB 不变量 · 正常恒 0</span>
          </dd>
        </div>
      </dl>
    </section>

    <!-- ── 3. 资金簿（前 3 个；完整信息在总览/交易台） ── -->
    <section class="cq-rail__section">
      <header class="cq-rail__head">
        <h2 class="cq-rail__title">
          <Icon name="layers" :size="14" />
          资金簿
        </h2>
        <button type="button" class="cq-rail__link" @click="go('overview')">总览</button>
      </header>

      <div v-if="railBooks.length" class="cq-rail__books">
        <button
          v-for="book in railBooks"
          :key="book.id"
          type="button"
          class="cq-rail__book"
          :title="`${book.name || book.id} · 点击去交易台`"
          @click="go('trading')"
        >
          <span class="cq-rail__book-head">
            <span class="cq-rail__book-name">{{ book.name || book.id }}</span>
            <span class="cq-chip" :class="`cq-chip--${bookStateTone(book.state)}`">
              {{ BOOK_STATE_LABEL[book.state] || book.state }}
            </span>
          </span>
          <span class="cq-rail__book-nums">
            <span>NAV <b>{{ fmtMoneyShort(book.nav) }}</b></span>
            <span>现金 <b>{{ fmtMoneyShort(book.cash) }}</b></span>
          </span>
        </button>
        <p v-if="books.length > railBooks.length" class="cq-rail__foot-hint">
          另有 {{ books.length - railBooks.length }} 个簿，到「总览」查看
        </p>
      </div>
      <p v-else class="cq-rail__empty-hint">
        {{
          overview
            ? '公司库已就绪，但还没有登记资金簿'
            : '资金簿数据不可读（公司库未初始化或后端未启动）'
        }}
      </p>
    </section>

    <!-- ── 4. 告警（前 3 条 + 未读数；点击看总览，风控事件在风控页） ── -->
    <section class="cq-rail__section">
      <header class="cq-rail__head">
        <h2 class="cq-rail__title">
          <Icon name="bell" :size="14" />
          告警
          <span v-if="unreadAlerts" class="cq-chip cq-chip--warn">{{ unreadAlerts }} 未读</span>
          <span v-else-if="alerts" class="cq-chip cq-chip--muted">0 未读</span>
        </h2>
        <button type="button" class="cq-rail__link" @click="go('risk')">风控</button>
      </header>

      <p v-if="silenced" class="cq-rail__note cq-rail__note--muted" :title="silenceText">
        <Icon name="bell" :size="13" />
        <span>{{ silenceText }}；静默只停新告警，未读仍需处理。</span>
      </p>

      <div v-if="alertItems.length" class="cq-rail__alerts">
        <button
          v-for="alert in alertItems"
          :key="alert.id"
          type="button"
          class="cq-rail__alert"
          :class="{ 'is-unread': !alert.read }"
          :title="alertTitle(alert)"
          @click="go('overview')"
        >
          <span class="cq-rail__dot" :class="`is-${alertLevelTone(alert.level)}`" aria-hidden="true" />
          <span class="cq-rail__alert-body">
            <span class="cq-rail__alert-title">{{ alert.title }}</span>
            <span class="cq-rail__alert-meta">
              {{ alertTime(alert) }}
              <template v-if="alertCode(alert)"> · {{ alertCode(alert) }}</template>
            </span>
          </span>
          <span v-if="!alert.read" class="cq-rail__unread" role="img" aria-label="未读" />
        </button>
        <button type="button" class="cq-rail__more" @click="go('overview')">
          查看全部告警{{ unreadAlerts ? `（${unreadAlerts} 条未读）` : '' }} · 去总览
        </button>
      </div>
      <p v-else class="cq-rail__empty-hint">
        {{ alerts ? '暂无公司告警' : '告警数据暂不可读（到「设置/诊断」查看）' }}
      </p>
    </section>

    <!-- ── 5. 快速入口（只导航，不重复表单） ── -->
    <section class="cq-rail__section cq-rail__section--nav">
      <header class="cq-rail__head">
        <h2 class="cq-rail__title">
          <Icon name="flow" :size="14" />
          快速入口
        </h2>
      </header>
      <div class="cq-rail__nav">
        <button
          v-for="item in NAV_ITEMS"
          :key="item.tab"
          type="button"
          class="cq-rail__nav-btn"
          :title="item.hint"
          @click="go(item.tab)"
        >
          <Icon :name="item.icon" :size="15" />
          <span>{{ item.label }}</span>
        </button>
      </div>
      <p class="cq-rail__disclaimer">
        本栏只做态势聚合与待决答复；不产生订单，实盘意向仍到「交易台」逐单人审。
      </p>
    </section>
  </aside>
</template>
