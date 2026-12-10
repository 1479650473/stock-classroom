<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppPage from '@/components/ui/AppPage.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import Icon from '@/components/Icon.vue'
import { useToastStore } from '@/stores/toast'
import {
  getAlertSilence,
  getCompanyAlerts,
  getCompanyOverview,
  getLiveKpi,
  getRuntimeHealth,
  getRuntimeStatus,
  startRuntime,
  stopRuntime,
} from '@/api/company'
import type {
  CompanyAlert,
  CompanyAlertList,
  CompanyAlertSilence,
  CompanyOverview,
  LiveKpi,
  RuntimeHealth,
  RuntimeStatus,
} from '@/api/company'
import OverviewTab from './company/OverviewTab.vue'
import ResearchTab from './company/ResearchTab.vue'
import TradingTab from './company/TradingTab.vue'
import RiskTab from './company/RiskTab.vue'
import AuditTab from './company/AuditTab.vue'
import SettingsTab from './company/SettingsTab.vue'
import AiTab from './company/AiTab.vue'
import DshChat from './DshChat.vue'
import CompanyMessenger from './CompanyMessenger.vue'
import CompanyRail from './company/CompanyRail.vue'
import './company/company.css'
import './company/company-shell.css'
import {
  COMPANY_NAME,
  LEGACY_AI_TAB_SUB,
  errCode,
  errLabel,
  errText,
  fmtSilenceUntil,
  silenceRemainingLabel,
  silenceScopeLabel,
  type Tone,
} from './company/shared'

/**
 * 公司驾驶舱（2026-11 **对话优先**改版）—— 量化虚拟公司的唯一人机界面。
 *
 * 信息架构：**首页 = 公司对话**。`/` 重定向到本页，默认 `tab=chat`：
 * 中间是主管对话主区（`AiTab`，flex:1），右侧是公司态势栏（`CompanyRail`，320–380px，可折叠）。
 * 总览 / 研究流水线 / 交易台 / 风控 / 审计 / 设置降级为**页内次级 tab**，保持原组件与数据逻辑。
 *
 * | tab | 用途 | 主要端点 |
 * | --- | --- | --- |
 * | chat（默认） | 与主管对话（公司状态/审批/工单/风险/安排工作） | 主管会话端点（AiTab 内部） |
 * | overview | 资金簿体检 + 运行时/公司库问题引导 | /company/overview、/agent_runtime/{status,health} |
 * | research | 证据库 + 记录证据 | /company/evidence (GET/POST) |
 * | trading  | live 意向人审（批准/驳回/登记执行） | /company/live/{intents,kpi} + 三个写端点 |
 * | risk     | 限额/风险事件/影子实盘/投委会（只读） | /company/{risk,shadow/*,committee/decisions} |
 * | audit    | 审计链 + 撤回证据 | /company/audit、/company/evidence/<h>/retract |
 * | settings | 运行时启停/日志/公司库健康/首启配置/自动化与告警 | /agent_runtime/*、/company/{health,alerts,scheduler,first-run} |
 *
 * 页级数据（运行时状态 / 公司告警 / overview / live KPI）仍放在本壳：
 * 页头小状态、告警条、对话右侧态势栏、以及设置/诊断 tab 共用同一份事实，
 * 避免子组件各拉一份、各说各话。启停运行时在页头与设置页两处都能执行。
 *
 * 旧 URL 兼容（`/ai`、`/agent`、`/agentops` 由路由重定向到本页）：
 * `?tab=ai|chat|tools|auto|trader` 一律归一到 chat（对话就是第一版面），
 * `?tab=overview|research|trading|risk|audit|settings` 原样保留；
 * `?sub=`、`?panel=` 是旧 AI 页锚点 / 旧对话抽屉的深链，进页即丢弃。
 */
type Tab = 'chat' | 'overview' | 'research' | 'trading' | 'risk' | 'audit' | 'settings'

const route = useRoute()
const router = useRouter()
const toast = useToastStore()

/** 次级 tab：对话在前，其余保持原有顺序与图标 */
const TABS: { value: Tab; label: string; icon: string; badge?: string }[] = [
  { value: 'chat', label: '对话', icon: 'chat' },
  { value: 'overview', label: '总览', icon: 'overview' },
  { value: 'research', label: '研究流水线', icon: 'research' },
  { value: 'trading', label: '交易台', icon: 'trade' },
  { value: 'risk', label: '风控', icon: 'shield' },
  { value: 'audit', label: '审计', icon: 'scroll' },
  { value: 'settings', label: '设置', icon: 'settings' },
]

const VALID_TABS: Tab[] = TABS.map((t) => t.value)

/** 旧 AI 页的合法 tab 值（`/ai?tab=chat|tools|auto|trader`）——全部归一到对话 */
const LEGACY_CHAT_TABS = new Set<string>(['ai', 'chat', ...Object.keys(LEGACY_AI_TAB_SUB)])

function isTab(v: unknown): v is Tab {
  return typeof v === 'string' && (VALID_TABS as string[]).includes(v)
}

/**
 * `?tab=` 归一：对话是默认页，未知值/旧 AI 值都落到 chat。
 */
function normalizeTab(v: unknown): Tab {
  const s = String(v ?? '').trim().toLowerCase()
  if (!s || LEGACY_CHAT_TABS.has(s)) return 'chat'
  return isTab(s) ? s : 'chat'
}

const tab = ref<Tab>(normalizeTab(route.query.tab))

// P3 迁移：对话默认走原生 Harness 主管；`?legacy=1` 可回退旧 DSH 对话验证/对比。
const nativeSupervisor = computed(
  () => route.query.legacy !== '1' && route.query.native !== '0',
)

// ── 对话双栏：右侧公司态势栏（桌面常驻、窄屏抽屉、可折叠） ──
const NARROW_MEDIA = '(max-width: 1099px)'

function isNarrowViewport(): boolean {
  return typeof window !== 'undefined' && window.matchMedia(NARROW_MEDIA).matches
}

// 对话优先：右栏默认关闭，避免状态/审批信息挤占对话；需要时从 tab 行「态势」打开。
const railOpen = ref(false)

function toggleRail() {
  railOpen.value = !railOpen.value
}

function onRailMqlChange(e: MediaQueryListEvent) {
  // 只处理"变窄"：变宽不强行展开，尊重用户手动折叠
  if (e.matches) railOpen.value = false
}

let railMql: MediaQueryList | undefined

/** 态势栏内的导航：tab 名 → 切页内 tab；`/` 开头 → 按普通路由跳转 */
function onRailNavigate(target: string) {
  const next = String(target ?? '').trim()
  if (!next) return
  if (next.startsWith('/')) {
    void router.push(next)
    return
  }
  setTab(next)
}

/**
 * URL 归一：chat 是默认页 → 不写 `tab`；其它 tab 写合法值。
 *
 * 用 replace（不是 push）：归一属于"修正地址"而不是一次用户导航，不该产生历史记录。
 * `sub` / `panel` 是旧 AI 页锚点与对话抽屉的深链（新版没有这些子视图），直接丢弃。
 */
function buildQuery(): Record<string, string | string[]> {
  const out: Record<string, string | string[]> = {}
  for (const [k, v] of Object.entries(route.query)) {
    if (k === 'tab' || k === 'sub' || k === 'panel') continue
    if (typeof v === 'string') out[k] = v
    else if (Array.isArray(v)) out[k] = v.filter((item): item is string => typeof item === 'string')
  }
  if (tab.value !== 'chat') out.tab = tab.value
  return out
}

function queryIsCanonical(): boolean {
  if (String(route.query.tab ?? '') !== (tab.value === 'chat' ? '' : tab.value)) return false
  if (String(route.query.sub ?? '') !== '') return false
  if (String(route.query.panel ?? '') !== '') return false
  return true
}

function syncQuery() {
  if (!queryIsCanonical()) router.replace({ query: buildQuery() })
}

watch(tab, (next) => {
  // 窄屏下切回对话时不自动弹抽屉：用户需要时再从页头打开态势栏
  if (next === 'chat' && isNarrowViewport()) railOpen.value = false
  syncQuery()
})

// 浏览器前进/后退、或外部链接带着旧 tab/sub/panel 进来时同步（并归一地址）
watch(
  () => [route.query.tab, route.query.sub, route.query.panel],
  () => {
    const nextTab = normalizeTab(route.query.tab)
    if (nextTab !== tab.value) tab.value = nextTab
    // 旧值/带 sub|panel 的地址：tab 可能已经等于目标值（watch(tab) 不会触发），这里主动归一
    else syncQuery()
  },
)

// ── 页级数据：总览 + live KPI + 运行时 + 公司告警 ──
const overview = ref<CompanyOverview | null>(null)
const kpi = ref<LiveKpi | null>(null)
const runtime = ref<RuntimeStatus | null>(null)
const health = ref<RuntimeHealth | null>(null)
const alerts = ref<CompanyAlertList | null>(null)
const silence = ref<CompanyAlertSilence | null>(null)

const loading = ref(true)
const loadError = ref('')
const loadErrorCode = ref('')
const runtimeError = ref('')
const runtimeLoading = ref(false)
const alertsLoading = ref(false)
const alertsError = ref('')
const silenceLoading = ref(false)
const silenceError = ref('')
const lastLoadedAt = ref('')

/** 本次会话已关闭的告警 id（sessionStorage；关浏览器标签页即忘记） */
const ALERT_DISMISS_KEY = 'company.alerts.dismissed'

function readDismissedAlerts(): number[] {
  try {
    const raw = window.sessionStorage.getItem(ALERT_DISMISS_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed)
      ? parsed.filter((value): value is number => typeof value === 'number')
      : []
  } catch {
    return []
  }
}

const dismissedAlertIds = ref<number[]>(readDismissedAlerts())

const books = computed(() => overview.value?.books ?? [])

const unauthorized = computed(() => kpi.value?.unauthorized_executions ?? 0)

// ── 公司告警（P1）：页头未读角标 + 顶部告警条 + KPI 未读数 + 设置页列表 ──
const unreadAlerts = computed(() => alerts.value?.unread ?? 0)

/** 未读公司告警里最严重的级别（error > warn；只有 info 时为空） */
const alertSeverity = computed<'error' | 'warn' | ''>(() => {
  const unread = (alerts.value?.items ?? []).filter((item) => !item.read)
  if (unread.some((item) => item.level === 'error')) return 'error'
  if (unread.some((item) => item.level === 'warn')) return 'warn'
  return ''
})

/** 顶部告警条：最高优先级的未读 warn/error；已在本会话关闭的不再显示 */
const alertBanner = computed<CompanyAlert | null>(() => {
  const candidates = (alerts.value?.items ?? []).filter(
    (item) =>
      !item.read &&
      (item.level === 'warn' || item.level === 'error') &&
      !dismissedAlertIds.value.includes(item.id),
  )
  if (!candidates.length) return null
  const rank: Record<string, number> = { error: 2, warn: 1 }
  return [...candidates].sort(
    (a, b) => (rank[b.level] ?? 0) - (rank[a.level] ?? 0) || b.id - a.id,
  )[0]!
})

const alertChipTone = computed<Tone>(() => {
  if (!alerts.value || unreadAlerts.value === 0) return 'muted'
  if (alertSeverity.value === 'error') return 'bad'
  if (alertSeverity.value === 'warn') return 'warn'
  return 'info'
})

/**
 * 静默状态（P4）：与告警列表一起轮询。
 *
 * 静默**不清空未读数**：后端只是不再写入新告警，已有未读还在；UI 仍显示告警条/KPI，
 * 但加「已静默」提示并弱化，避免把"暂时不提醒"误读成"没有告警"。
 */
const silencedNow = computed(() => silence.value?.active === true)

const silenceUntilText = computed(() =>
  silencedNow.value ? fmtSilenceUntil(silence.value?.until) : '',
)

const silenceScopeText = computed(() => silenceScopeLabel(silence.value?.codes))

const silenceRemainingText = computed(() =>
  silencedNow.value ? silenceRemainingLabel(silence.value?.remaining_seconds) : '',
)

/** 页头未读告警 chip 的 title：静默中说明范围与截止，避免只看到一个模糊的徽标 */
const alertsChipTitle = computed(() => {
  const base = '公司类未读告警（company 通知）：点击查看「设置」'
  if (!silencedNow.value) return base
  const until = silenceUntilText.value
  const remaining = silenceRemainingText.value
  return `${base}；已静默至 ${until}（${silenceScopeText.value}${remaining ? `，${remaining}` : ''}）`
})

/** 告警条的 title：静默中说明范围与截止，避免只看到一个模糊的黄色徽标 */
const alertBannerHint = computed(() => {
  if (!silencedNow.value) return ''
  const until = silenceUntilText.value
  const remaining = silenceRemainingText.value
  return `告警已静默至 ${until}（${silenceScopeText.value}${remaining ? `，${remaining}` : ''}）`
})

function dismissAlert(id: number) {
  const next = [...new Set([...dismissedAlertIds.value, id])].slice(-50)
  dismissedAlertIds.value = next
  try {
    window.sessionStorage.setItem(ALERT_DISMISS_KEY, JSON.stringify(next))
  } catch {
    // 隐私模式/配额满：本次会话仍按内存里的 dismissedAlertIds 隐藏
  }
}

const tabs = computed(() =>
  TABS.map((t) =>
    t.value === 'trading' && kpi.value?.pending
      ? { ...t, badge: String(kpi.value.pending) }
      : t,
  ),
)

type Badge = { label: string; tone: Tone; icon: string; detail: string }

/**
 * 状态徽标：ready / paused / error 三个词来自 agent_runtime 的 health；
 * 额外补 未启动（进程不在）与 starting（在跑但还没 ready，常见于 start 后几秒）。
 */
const runtimeBadge = computed<Badge>(() => {
  const st = runtime.value
  if (!st) {
    return {
      label: 'error',
      tone: 'bad',
      icon: 'alert',
      detail: runtimeError.value || '无法读取运行时状态（后端未启动？）',
    }
  }
  if (!st.running) {
    return { label: '未启动', tone: 'muted', icon: 'stop', detail: '运行时进程未运行：部门 agent 不会产出' }
  }
  const h = health.value
  if (h?.paused) {
    return { label: 'paused', tone: 'warn', icon: 'minus', detail: '运行时已暂停（paused=true），需在 DSH 侧恢复' }
  }
  if (h?.ready && st.ready) {
    return { label: 'ready', tone: 'ok', icon: 'check', detail: '运行时就绪（管理 API ready）' }
  }
  if (!h) {
    return {
      label: 'starting',
      tone: 'warn',
      icon: 'refresh',
      detail: st.detail || '管理 API 暂不可达（可能正在启动）',
    }
  }
  return {
    label: 'error',
    tone: 'bad',
    icon: 'alert',
    detail: h.detail || st.detail || '运行时未就绪（health.ready=false）',
  }
})

// ── 加载 ──
async function loadCompany(showError = true) {
  const [ov, k] = await Promise.allSettled([getCompanyOverview(), getLiveKpi()])
  if (ov.status === 'fulfilled') {
    overview.value = ov.value
    loadError.value = ''
    loadErrorCode.value = ''
  } else if (showError) {
    loadError.value = errText(ov.reason)
    loadErrorCode.value = errCode(ov.reason)
    // 首屏失败额外弹一次 toast（页内 banner 同时保留细节）；后台静默刷新不弹
    if (!overview.value) toast.error(`公司数据读取失败：${errLabel(ov.reason)}`)
  }
  if (k.status === 'fulfilled') kpi.value = k.value
  lastLoadedAt.value = new Date().toISOString()
}

async function loadRuntime() {
  try {
    runtime.value = await getRuntimeStatus()
    runtimeError.value = ''
  } catch (e) {
    runtime.value = null
    runtimeError.value = errText(e)
  }
  try {
    health.value = await getRuntimeHealth()
  } catch {
    // 运行时没起 / 管理 API 不通时这里一定是 5xx；不当作页面错误（顶部徽标已表达）
    health.value = null
  }
}

/**
 * 公司类告警（只读，20s 与运行时一起轮询）。
 *
 * 失败不升级成页面错误：通知存储是旁路能力，页头告警角标消失、设置页显示 banner 即可。
 */
async function loadAlerts(showError = false) {
  alertsLoading.value = true
  try {
    alerts.value = await getCompanyAlerts(50)
    alertsError.value = ''
  } catch (e) {
    alertsError.value = errText(e)
    if (showError && !alerts.value) toast.error(`公司告警读取失败：${errLabel(e)}`)
  } finally {
    alertsLoading.value = false
  }
}

/**
 * 告警静默状态（只读，与告警一起轮询）。
 *
 * 失败不升级成页面错误：静默是 UI 提示的增强，读不到就按"未静默"显示，
 * 设置页会给出 `silenceError` 与重试入口。
 */
async function loadSilence(showError = false) {
  silenceLoading.value = true
  try {
    silence.value = await getAlertSilence()
    silenceError.value = ''
  } catch (e) {
    silenceError.value = errText(e)
    if (showError && !silence.value) {
      toast.error(`告警静默状态读取失败：${errLabel(e)}`)
    }
  } finally {
    silenceLoading.value = false
  }
}

async function refreshAll() {
  if (!overview.value) loading.value = true
  try {
    await Promise.all([loadCompany(), loadRuntime(), loadAlerts(), loadSilence()])
  } finally {
    loading.value = false
  }
}

/** 子 Tab 写成功后：静默刷新公司水位（不弹错误，避免打断子页的交互） */
function onChildChanged() {
  void loadCompany(false)
}

async function doStart(force = false) {
  runtimeLoading.value = true
  let started = false
  try {
    const r = await startRuntime(force)
    started = true
    toast.success(
      r.profile_created
        ? `运行时已启动（新建 profile ${r.profile}）`
        : `运行时已启动${r.pid ? `（pid ${r.pid}）` : ''}`,
    )
  } catch (e) {
    toast.error(`启动失败：${errLabel(e)}`)
  } finally {
    runtimeLoading.value = false
    await loadRuntime()
    // start() 立即返回、ready 要几秒：再补一次探测，徽标不必等 20s 轮询
    if (started) window.setTimeout(() => void loadRuntime(), 2500)
  }
}

async function doStop() {
  if (
    !window.confirm(
      '停止运行时会让公司部门 agent 停止工作（公司库与驾驶舱仍可读）。\n确定停止？',
    )
  ) {
    return
  }
  runtimeLoading.value = true
  try {
    const r = await stopRuntime()
    toast.success(r.stopped ? '运行时已停止' : '运行时本来就未在运行')
  } catch (e) {
    toast.error(`停止失败：${errLabel(e)}`)
  } finally {
    runtimeLoading.value = false
    await loadRuntime()
  }
}

function setTab(next: string) {
  tab.value = normalizeTab(next)
}

/** 运行时/告警状态轮询：只刷新徽标/健康/未读告警/静默状态，不动公司数据（20s，够用且不吵） */
let timer: number | undefined

onMounted(() => {
  // 旧 AI 页 URL（/ai?tab=ai|chat|tools|trader、?sub=...）在这里一次性归一成 chat
  syncQuery()
  railMql = window.matchMedia(NARROW_MEDIA)
  railMql.addEventListener('change', onRailMqlChange)
  void refreshAll()
  timer = window.setInterval(() => {
    if (!runtimeLoading.value) void loadRuntime()
    if (!alertsLoading.value) void loadAlerts()
    if (!silenceLoading.value) void loadSilence()
  }, 20_000)
})

onBeforeUnmount(() => {
  if (timer) window.clearInterval(timer)
  if (railMql) railMql.removeEventListener('change', onRailMqlChange)
})
</script>

<template>
  <AppPage :title="COMPANY_NAME" :contained="false" embedded class="cq-page" :class="{ 'cq-page--chat': tab === 'chat' }">
    <!-- 页壳：唯一子元素，自己管纵向节奏（绕开 AppPage 的全局 section-gap） -->
    <div class="cq-shell" :class="{ 'cq-shell--chat': tab === 'chat' }">
      <!-- 紧凑页头：公司名 + 运行时小状态 + 未读告警 + 启停/刷新/态势栏开关。
           对话模式隐藏，让对话独占首屏；其它 tab 保留完整页头。 -->
      <header v-if="tab !== 'chat'" class="cq-pagehead">
        <div class="cq-pagehead__id">
          <h1 class="cq-pagehead__name">{{ COMPANY_NAME }}</h1>
          <span class="cq-pagehead__tag">公司驾驶舱</span>
          <span
            class="cq-chip cq-pagehead__chip"
            :class="`cq-chip--${runtimeBadge.tone}`"
            :title="runtimeBadge.detail"
          >
            <Icon :name="runtimeBadge.icon" :size="12" />
            运行时 {{ runtimeBadge.label }}
          </span>
          <button
            type="button"
            class="cq-chip cq-pagehead__chip cq-pagehead__alerts"
            :class="`cq-chip--${alertChipTone}`"
            :title="alertsChipTitle"
            @click="setTab('settings')"
          >
            <Icon name="bell" :size="12" />
            未读 {{ alerts ? unreadAlerts : '—' }}
          </button>
          <span v-if="silencedNow" class="cq-faint cq-pagehead__silence">已静默至 {{ silenceUntilText }}</span>
        </div>
        <div class="cq-pagehead__actions">
          <button
            class="ui-btn ui-btn--ghost ui-btn--sm"
            :disabled="runtimeLoading"
            title="刷新公司水位与运行时状态"
            @click="refreshAll"
          >
            <Icon name="refresh" :size="13" /> 刷新
          </button>
          <button
            class="ui-btn ui-btn--sm"
            :class="runtime?.running ? 'ui-btn--danger' : 'ui-btn--primary'"
            :disabled="runtimeLoading"
            @click="runtime?.running ? doStop() : doStart(false)"
          >
            <Icon :name="runtime?.running ? 'stop' : 'play'" :size="13" />
            {{ runtimeLoading ? '执行中…' : runtime?.running ? '停止' : '启动' }}
          </button>
        </div>
      </header>

      <!-- 次级 tab：横向滚动（窄屏可横滑），对话永远排第一 -->
      <nav v-if="tab !== 'chat'" class="cq-tabbar" role="tablist" aria-label="公司功能">
        <button
          v-for="t in tabs"
          :key="t.value"
          type="button"
          class="cq-tabbar__tab"
          :class="{ 'is-active': tab === t.value }"
          role="tab"
          :aria-selected="tab === t.value"
          @click="setTab(t.value)"
        >
          <Icon :name="t.icon" :size="14" />
          <span>{{ t.label }}</span>
          <span v-if="t.badge" class="cq-tabbar__badge">{{ t.badge }}</span>
        </button>
        <span class="cq-tabbar__spacer" />
      </nav>

      <!-- 公司告警条（warn/error 未读）：点击进设置，关闭只记本次会话 -->
      <div
        v-if="alertBanner && tab !== 'chat'"
        class="cq-banner cq-alert-bar"
        :class="[
          `cq-banner--${alertBanner.level === 'error' ? 'bad' : 'warn'}`,
          { 'is-silenced': silencedNow },
        ]"
        role="alert"
      >
        <Icon name="alert" :size="16" />
        <button type="button" class="cq-alert-bar__body" @click="setTab('settings')">
          <span class="cq-alert-bar__title">
            {{ alertBanner.level === 'error' ? '公司告警（错误）' : '公司告警（警告）' }}
          </span>
          <span class="cq-alert-bar__msg">{{ alertBanner.title }}</span>
          <span class="cq-faint">
            {{ alertBanner.ts }}<template v-if="alertBanner.detail"> · {{ alertBanner.detail }}</template>
          </span>
          <span
            v-if="silencedNow"
            class="cq-chip cq-chip--warn cq-alert-bar__silenced"
            :title="`${alertBannerHint}；静默只停新告警，未读仍需处理`"
          >
            <Icon name="bell" :size="12" /> 已静默至 {{ silenceUntilText }}
          </span>
        </button>
        <button
          type="button"
          class="cq-alert-bar__close"
          title="本次会话不再提示这条告警"
          aria-label="关闭告警"
          @click.stop="dismissAlert(alertBanner.id)"
        >
          <Icon name="close" :size="14" />
        </button>
      </div>

      <!-- 对话 tab：中间聊天主区 + 右侧公司态势栏（态势栏在窄屏变成抽屉） -->
      <div v-if="tab === 'chat'" class="cq-chat-shell">
        <CompanyMessenger
        v-if="nativeSupervisor && route.query.mode !== 'dsh'"
        class="cq-chat-main"
      />
      <DshChat v-else-if="nativeSupervisor" class="cq-chat-main" embedded />
      <AiTab v-else class="cq-chat-main" @go="setTab" @changed="loadRuntime" />
        <button
          v-if="railOpen"
          type="button"
          class="cq-rail-mask"
          aria-label="关闭公司态势栏"
          @click="railOpen = false"
        />
        <CompanyRail
          class="cq-chat-rail"
          :class="{ 'is-open': railOpen }"
          :overview="overview"
          :kpi="kpi"
          :runtime="runtime"
          :health="health"
          :alerts="alerts"
          :silence="silence"
          @navigate="onRailNavigate"
        />
      </div>

      <!-- 其它公司功能：保留原组件与数据逻辑（全宽、按 tab 懒加载） -->
      <template v-else>
        <!-- KPI 行：公司规模 / 人审队列 / 未读告警 / 安全不变量 / 证据 / 审计 -->
        <div class="cq-kpis">
          <div class="cq-kpi">
            <div class="cq-kpi__label"><Icon name="layers" :size="13" /> 资金簿</div>
            <div class="cq-kpi__value">{{ overview ? books.length : '—' }}</div>
            <div class="cq-kpi__hint">
              live {{ books.filter((b) => b.state === 'live').length }} ·
              shadow {{ books.filter((b) => b.state === 'shadow').length }}
            </div>
          </div>
          <div class="cq-kpi">
            <div class="cq-kpi__label"><Icon name="alert" :size="13" /> 待审实盘意向</div>
            <div class="cq-kpi__value" :style="kpi && kpi.pending > 0 ? 'color: var(--warn)' : ''">
              {{ kpi?.pending ?? '—' }}
            </div>
            <div class="cq-kpi__hint">必须人逐单决定</div>
          </div>
          <button
            type="button"
            class="cq-kpi cq-kpi--alert"
            :class="{ 'is-zero': !alerts || unreadAlerts === 0, 'is-silenced': silencedNow }"
            :title="
              silencedNow
                ? `公司类未读告警（当前已静默至 ${silenceUntilText}：只停新告警，未读仍需处理）`
                : '公司类未读告警：点击查看「设置」'
            "
            @click="setTab('settings')"
          >
            <div class="cq-kpi__label"><Icon name="bell" :size="13" /> 未读告警</div>
            <div class="cq-kpi__value">
              <span class="cq-chip" :class="`cq-chip--${alertChipTone}`">
                {{ alerts ? unreadAlerts : '—' }}
              </span>
            </div>
            <div class="cq-kpi__hint">
              {{ silencedNow ? `已静默至 ${silenceUntilText}` : 'company 通知 · 设置' }}
            </div>
          </button>
          <div class="cq-kpi cq-kpi--guard" :class="{ 'is-danger': unauthorized > 0, 'is-unknown': !kpi }">
            <div class="cq-kpi__label">
              <Icon :name="unauthorized > 0 ? 'alert' : 'shield'" :size="13" /> 未授权实盘订单
            </div>
            <div class="cq-kpi__value">{{ kpi ? unauthorized : '—' }}</div>
            <div class="cq-kpi__hint">
              {{
                !kpi
                  ? '公司库不可读，无法确认'
                  : unauthorized > 0
                    ? '异常！立刻停 live 并查审计'
                    : 'DB 不变量 · 正常恒为 0'
              }}
            </div>
          </div>
          <div class="cq-kpi">
            <div class="cq-kpi__label"><Icon name="research" :size="13" /> 证据</div>
            <div class="cq-kpi__value">{{ overview?.evidence.total ?? '—' }}</div>
            <div class="cq-kpi__hint">
              已接受 {{ overview?.evidence.by_state?.accepted ?? 0 }} ·
              待评估 {{ overview?.evidence.by_state?.pending ?? 0 }}
            </div>
          </div>
          <div class="cq-kpi">
            <div class="cq-kpi__label"><Icon name="scroll" :size="13" /> 审计条数</div>
            <div class="cq-kpi__value">{{ overview?.audit_count ?? '—' }}</div>
            <div class="cq-kpi__hint">append-only 哈希链</div>
          </div>
        </div>

        <SectionCard :padded="false">
          <div class="cq-pane">
            <OverviewTab
              v-if="tab === 'overview'"
              :overview="overview"
              :runtime="runtime"
              :health="health"
              :loading="loading"
              :error-code="loadErrorCode"
              :error-text="loadError"
              @retry="refreshAll"
              @go="setTab"
            />
            <ResearchTab v-else-if="tab === 'research'" @changed="onChildChanged" />
            <TradingTab v-else-if="tab === 'trading'" :books="books" @changed="onChildChanged" />
            <RiskTab v-else-if="tab === 'risk'" :books="books" />
            <AuditTab v-else-if="tab === 'audit'" @changed="onChildChanged" />
            <SettingsTab
              v-else
              :runtime="runtime"
              :health="health"
              :overview="overview"
              :runtime-loading="runtimeLoading"
              :alerts="alerts"
              :alerts-loading="alertsLoading"
              :alerts-error="alertsError"
              :silence="silence"
              :silence-loading="silenceLoading"
              :silence-error="silenceError"
              @start="doStart"
              @stop="doStop"
              @refresh="loadRuntime"
              @refresh-alerts="loadAlerts(true)"
              @refresh-silence="loadSilence(true)"
              @changed="onChildChanged"
            />
          </div>
        </SectionCard>

        <div class="cq-faint cq-pagefoot">
          <span>上次刷新：{{ lastLoadedAt ? lastLoadedAt.replace('T', ' ').slice(0, 19) : '—' }}</span>
          <span>写通道：X-Company-Channel: desktop（仅人审写请求）</span>
          <span>本页不产生任何订单：live 只到「人已执行」的事实登记</span>
        </div>
      </template>
    </div>
  </AppPage>
</template>
