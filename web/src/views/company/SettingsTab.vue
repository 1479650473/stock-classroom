<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { useToastStore } from '@/stores/toast'
import {
  applyFirstRun,
  getCompanyHealth,
  getFirstRunStatus,
  getRuntimeLogs,
  getSchedulerStatus,
  getWatchdogStatus,
  readCompanyAlerts,
  silenceCompanyAlerts,
} from '@/api/company'
import type {
  CompanyAlertList,
  CompanyAlertSilence,
  CompanyHealth,
  CompanyOverview,
  FirstRunApplyResult,
  FirstRunStatus,
  RuntimeHealth,
  RuntimeStatus,
  SchedulerStatus,
  WatchdogStatus,
} from '@/api/company'
import {
  ALERT_LEVEL_LABEL,
  ALERT_SILENCE_DEFAULT_MINUTES,
  LIMIT_KEYS,
  LIMIT_LABEL,
  SCHEDULE_STATUS_LABEL,
  alertCode,
  alertLevelTone,
  errCode,
  errHttp,
  errLabel,
  errText,
  firstRunGroupLabel,
  firstRunStepLabel,
  firstRunStepTone,
  fmtLimit,
  fmtMoney,
  fmtSeconds,
  fmtSilenceUntil,
  fmtTime,
  schedulePhaseLabel,
  scheduleStatusTone,
  shortId,
  silenceRemainingLabel,
  silenceScopeLabel,
  watchdogActionLabel,
  watchdogActionTone,
} from './shared'

/**
 * 设置/诊断：运行时状态与日志、自动化（调度器/看门狗）、公司告警、公司库健康、章程（限额）摘要。
 *
 * 这一页是"运行时/自动化出问题时第一个该开的地方"：
 * 状态徽标只说 ready/paused/error，具体原因（setup 阻塞项 / 管理 API 不可达 / 日志）在这里。
 * 启停按钮由父级（Company.vue）执行，避免出现两个地方各自维护运行时状态；
 * 公司告警也由父级轮询后传入，保证顶部告警条与这里列表是同一份数据。
 */
const props = defineProps<{
  runtime: RuntimeStatus | null
  health: RuntimeHealth | null
  overview: CompanyOverview | null
  runtimeLoading: boolean
  /** 公司类告警（页级轮询；`null` = 还没拉到） */
  alerts: CompanyAlertList | null
  alertsLoading: boolean
  alertsError: string
  /** 公司告警静默状态（页级轮询；`null` = 还没拉到） */
  silence: CompanyAlertSilence | null
  silenceLoading: boolean
  silenceError: string
}>()

const emit = defineEmits<{
  start: [force: boolean]
  stop: []
  refresh: []
  'refresh-alerts': []
  'refresh-silence': []
  /** 首启同步改了公司配置（资金簿/规则可能变）→ 父级刷新总览 */
  changed: []
}>()

const toast = useToastStore()

const lines = ref<string[]>([])
const loadingLogs = ref(true)
const logError = ref('')

const dbHealth = ref<CompanyHealth | null>(null)
const dbError = ref('')
const loadingDb = ref(true)

// ── P1 自动化可观测：经营调度器 + 运行时看门狗 ──
const scheduler = ref<SchedulerStatus | null>(null)
const schedulerError = ref('')
const loadingScheduler = ref(true)

const watchdog = ref<WatchdogStatus | null>(null)
const watchdogError = ref('')
const loadingWatchdog = ref(true)

const LOG_LINES = 120

async function loadLogs() {
  loadingLogs.value = true
  logError.value = ''
  try {
    const resp = await getRuntimeLogs(LOG_LINES)
    lines.value = resp.lines
  } catch (e) {
    logError.value = errLabel(e)
    lines.value = []
  } finally {
    loadingLogs.value = false
  }
}

async function loadDbHealth() {
  loadingDb.value = true
  dbError.value = ''
  try {
    dbHealth.value = await getCompanyHealth()
  } catch (e) {
    dbError.value = errLabel(e)
    dbHealth.value = null
  } finally {
    loadingDb.value = false
  }
}

async function loadScheduler() {
  loadingScheduler.value = true
  schedulerError.value = ''
  try {
    scheduler.value = await getSchedulerStatus()
  } catch (e) {
    schedulerError.value = errLabel(e)
    scheduler.value = null
  } finally {
    loadingScheduler.value = false
  }
}

async function loadWatchdog() {
  loadingWatchdog.value = true
  watchdogError.value = ''
  try {
    watchdog.value = await getWatchdogStatus()
  } catch (e) {
    watchdogError.value = errLabel(e)
    watchdog.value = null
  } finally {
    loadingWatchdog.value = false
  }
}

/** 「刷新」同时刷新调度器与看门狗（告警由父级 emit 刷新） */
async function loadAutomation() {
  await Promise.all([loadScheduler(), loadWatchdog()])
}

// ── 首启配置（DSH 章程同步）：状态 + 一键 apply ──
const firstRun = ref<FirstRunStatus | null>(null)
const firstRunError = ref('')
const loadingFirstRun = ref(true)
const applyingFirstRun = ref(false)
/** POST 的返回值（GET 的 last 为 null 时兜底展示刚同步的结果） */
const applyResult = ref<FirstRunApplyResult | null>(null)
const applyError = ref('')
const applyErrorCode = ref('')
const applyErrorHttp = ref(0)

/** 缺失项折叠：默认展示前 10 条，超出部分手动展开 */
const MISSING_VISIBLE = 10
const missingExpanded = ref(false)

async function loadFirstRun() {
  loadingFirstRun.value = true
  firstRunError.value = ''
  try {
    firstRun.value = await getFirstRunStatus()
  } catch (e) {
    firstRunError.value = errLabel(e)
  } finally {
    loadingFirstRun.value = false
  }
}

const missingItems = computed(() => (firstRun.value?.missing ?? []).filter(Boolean))

const visibleMissing = computed(() =>
  missingExpanded.value ? missingItems.value : missingItems.value.slice(0, MISSING_VISIBLE),
)

/** 最近一次 apply：后端 last 优先（刷新后仍能看），其次本次 POST 结果 */
const lastApply = computed<FirstRunApplyResult | null>(
  () => firstRun.value?.last ?? applyResult.value,
)

const lastSteps = computed(() => lastApply.value?.steps ?? [])

const lastSummary = computed(() => lastApply.value?.summary ?? null)

/** 缺失项 → 中文分组提示（`rules:risk-breach` → `规则 · risk-breach`） */
function missingHint(item: string): string {
  const idx = item.indexOf(':')
  if (idx <= 0) return item
  return `${firstRunGroupLabel(item.slice(0, idx))} · ${item.slice(idx + 1)}`
}

/** 失败提示按错误类型给下一步（502 = 运行时不可达；404 = 端点未部署） */
const applyErrorHint = computed(() => {
  if (applyErrorHttp.value === 502) return '运行时不可达：先到上面的「运行时」卡片启动后重试。'
  if (applyErrorHttp.value === 404) return '后端还没有 /api/company/first-run 端点（版本较旧）。'
  if (applyErrorCode.value === 'company_human_channel_required') {
    return '该写请求只允许桌面通道（缺 X-Company-Channel: desktop）。'
  }
  if (applyErrorCode.value === 'company_unavailable') {
    return '公司库未初始化或打不开：先在「总览」一键初始化公司库。'
  }
  return '可重试一次；反复失败请查运行时日志与公司库健康。'
})

/**
 * 一键同步公司宪章（写请求，先二次确认）。
 *
 * 成功：toast 给出规则/簿/source 数量 + 刷新首启状态 + 通知父级刷新总览（资金簿可能变）；
 * 失败：把 reason/HTTP 码留在卡片里，不只靠 toast 一闪而过。
 */
async function syncFirstRun() {
  if (applyingFirstRun.value) return
  const confirmed = window.confirm(
    '一键同步会把 DSH 章程里的规则 / 资金簿 / Source Channel 合并进公司配置：\n' +
      '· 幂等：只补缺失项，不覆盖已有配置；\n' +
      '· 走桌面通道写请求（X-Company-Channel: desktop）；\n' +
      '· 运行时不可达时会失败（可能 502）。\n\n继续同步？',
  )
  if (!confirmed) return

  applyingFirstRun.value = true
  applyError.value = ''
  applyErrorCode.value = ''
  applyErrorHttp.value = 0
  try {
    const result = await applyFirstRun()
    applyResult.value = result
    const s = result.summary
    if (result.applied) {
      toast.success(
        s
          ? `公司宪章已同步：规则 ${s.rules} · 资金簿 ${s.books} · Source ${s.sources}`
          : '公司宪章已同步',
      )
    } else {
      toast.info(`没有需要补的项（${result.reason || '章程已是最新'}）`)
    }
    missingExpanded.value = false
    await loadFirstRun()
    emit('changed')
  } catch (e) {
    applyError.value = errText(e)
    applyErrorCode.value = errCode(e)
    applyErrorHttp.value = errHttp(e)
    toast.error(`同步失败：${errLabel(e)}`)
  } finally {
    applyingFirstRun.value = false
  }
}

onMounted(() => {
  void loadLogs()
  void loadDbHealth()
  void loadAutomation()
  void loadFirstRun()
})

/** 启停之后日志文件会换内容：running 状态一变就重读尾部（父级负责真正启停） */
watch(
  () => props.runtime?.running,
  (running, previous) => {
    if (previous !== undefined && running !== previous) void loadLogs()
  },
)

/** setup_problem 可能是对象或字符串，统一转成一行可读文本 */
function describeUnknown(v: unknown): string {
  if (v === null || v === undefined) return '无'
  if (typeof v === 'string') return v
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

const loadSummary = computed(() => {
  const load = props.health?.load
  if (!load) return '—'
  return `运行 ${load.running ?? 0} / 排队 ${load.queued ?? 0} / 上限 ${load.maxWorkers ?? '—'}`
})

const books = computed(() => props.overview?.books ?? [])

/** 调度器最近运行（后端已按交易日倒序、phase 排序） */
const recentRuns = computed(() => scheduler.value?.recent_runs ?? [])

/** 看门狗最近一次判定（未跑过 / 未安装 → null） */
const lastResult = computed(() => watchdog.value?.last_result ?? null)

/** 页级传入的公司告警列表（已按 kind=company 过滤） */
const alertItems = computed(() => props.alerts?.items ?? [])

// ── P4：告警已读 / 静默 ──
// 已读与静默都是**页级状态**写操作：成功后 emit 让父级重新拉 alerts / silence，
// 顶部告警条 + KPI 未读数 + 本列表因此始终是同一份数据（不在子页各存一份）。
const unreadItems = computed(() => alertItems.value.filter((alert) => !alert.read))

/** 「全部已读」进行中（防双击；只影响这一颗按钮） */
const markingAll = ref(false)
/** 正在标记已读的单条 id（逐行按钮的 loading / disabled） */
const markingIds = ref<number[]>([])
/** 静默写请求进行中 */
const silenceBusy = ref(false)

const silencedNow = computed(() => props.silence?.active === true)
const silenceUntil = computed(() => fmtSilenceUntil(props.silence?.until))
const silenceScope = computed(() => silenceScopeLabel(props.silence?.codes))
const silenceRemaining = computed(() =>
  silenceRemainingLabel(props.silence?.remaining_seconds),
)

function isMarking(id: number): boolean {
  return markingIds.value.includes(id)
}

/**
 * 全部已读：`ids` 缺省 → 后端只标记 **company** 未读（其它 kind 不动）。
 * 刷新后页级 KPI / 告警条一起归零，所以这里必须 emit 给父级。
 */
async function markAllRead() {
  if (markingAll.value) return
  markingAll.value = true
  try {
    const result = await readCompanyAlerts()
    if (result.marked > 0) {
      toast.success(`已标记 ${result.marked} 条公司告警为已读（剩余未读 ${result.unread}）`)
    } else {
      toast.info('没有未读的公司告警')
    }
    emit('refresh-alerts')
  } catch (e) {
    toast.error(`标记已读失败：${errLabel(e)}`)
  } finally {
    markingAll.value = false
  }
}

/** 单条已读：只传这一个 id；后端会忽略非 company id，不会误标别的通知 */
async function markOneRead(id: number) {
  if (isMarking(id)) return
  markingIds.value = [...markingIds.value, id]
  try {
    const result = await readCompanyAlerts([id])
    if (result.marked > 0) toast.success('已标记为已读')
    else toast.info('这条告警已经是已读状态')
    emit('refresh-alerts')
  } catch (e) {
    toast.error(`标记已读失败：${errLabel(e)}`)
  } finally {
    markingIds.value = markingIds.value.filter((value) => value !== id)
  }
}

/**
 * 静默切换：未静默 → 静默 1 小时；已静默 → 取消（`minutes: 0`，后端幂等）。
 *
 * 静默**不清空未读**：它只让后端不再写新告警；已有未读仍需人工处理，
 * 所以这里只刷新静默状态与告警列表，不承诺"未读归零"。
 */
async function toggleSilence() {
  if (silenceBusy.value) return
  silenceBusy.value = true
  const cancelling = silencedNow.value
  try {
    const state = await silenceCompanyAlerts(
      cancelling ? 0 : ALERT_SILENCE_DEFAULT_MINUTES,
    )
    if (cancelling) toast.success('已取消告警静默（新告警恢复写入通知中心）')
    else toast.success(`告警已静默至 ${fmtSilenceUntil(state.until)}（只停新告警）`)
    emit('refresh-silence')
    emit('refresh-alerts')
  } catch (e) {
    toast.error(`${cancelling ? '取消静默' : '静默告警'}失败：${errLabel(e)}`)
  } finally {
    silenceBusy.value = false
  }
}
</script>

<template>
  <div class="cq-stack">
    <SectionCard title="运行时（DSH 子进程）" desc="公司部门 agent 的执行体；停了不影响公司库读取，但不再产出证据/意向">
      <template #actions>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="runtimeLoading" @click="emit('refresh')">
          <Icon name="refresh" :size="13" /> 刷新状态
        </button>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="runtimeLoading" @click="emit('start', true)">
          强制重启
        </button>
        <button
          class="ui-btn ui-btn--sm"
          :class="runtime?.running ? 'ui-btn--danger' : 'ui-btn--primary'"
          :disabled="runtimeLoading"
          @click="runtime?.running ? emit('stop') : emit('start', false)"
        >
          <Icon :name="runtime?.running ? 'stop' : 'play'" :size="13" />
          {{ runtimeLoading ? '执行中…' : runtime?.running ? '停止' : '启动' }}
        </button>
      </template>

      <div class="diag-grid">
        <div>
          <div class="cq-sub" style="margin-bottom: var(--sp-2)">进程状态</div>
          <div class="cq-kv">
            <span class="cq-kv__k">running</span>
            <span class="cq-kv__v">
              <span class="cq-chip" :class="`cq-chip--${runtime?.running ? 'ok' : 'muted'}`">
                {{ runtime ? (runtime.running ? '是' : '否') : '不可用' }}
              </span>
            </span>
            <span class="cq-kv__k">ready</span>
            <span class="cq-kv__v">{{ runtime ? (runtime.ready ? '是' : '否') : '—' }}</span>
            <span class="cq-kv__k">pid</span>
            <span class="cq-kv__v cq-num">{{ runtime?.pid ?? '—' }}</span>
            <span class="cq-kv__k">port</span>
            <span class="cq-kv__v cq-num">{{ runtime?.port ?? '—' }}</span>
            <span class="cq-kv__k">profile</span>
            <span class="cq-kv__v cq-mono">{{ runtime?.profile || '—' }}</span>
            <span class="cq-kv__k">启动时间</span>
            <span class="cq-kv__v">{{ fmtTime(runtime?.started_at) }}</span>
            <span class="cq-kv__k">日志文件</span>
            <span class="cq-kv__v cq-mono">{{ runtime?.log || '—' }}</span>
            <span class="cq-kv__k">detail</span>
            <span class="cq-kv__v">{{ runtime?.detail || '—' }}</span>
          </div>
        </div>

        <div>
          <div class="cq-sub" style="margin-bottom: var(--sp-2)">管理 API 健康</div>
          <div class="cq-kv">
            <span class="cq-kv__k">ready</span>
            <span class="cq-kv__v">
              <span v-if="health" class="cq-chip" :class="`cq-chip--${health.ready ? 'ok' : 'warn'}`">
                {{ health.ready ? 'ready' : '未就绪' }}
              </span>
              <span v-else class="cq-faint">不可达（运行时未启动）</span>
            </span>
            <span class="cq-kv__k">runtime state</span>
            <span class="cq-kv__v cq-mono">{{ health?.runtime_state || '—' }}</span>
            <span class="cq-kv__k">paused</span>
            <span class="cq-kv__v">{{ health ? (health.paused ? '是（需在 DSH 侧恢复）' : '否') : '—' }}</span>
            <span class="cq-kv__k">负载</span>
            <span class="cq-kv__v">{{ loadSummary }}</span>
            <span class="cq-kv__k">setup 阻塞项</span>
            <span class="cq-kv__v">{{ describeUnknown(health?.setup_problem) }}</span>
            <span class="cq-kv__k">detail</span>
            <span class="cq-kv__v">{{ health?.detail || '—' }}</span>
          </div>
        </div>
      </div>
    </SectionCard>

    <!-- 首启配置（DSH 章程）：状态 + 一键同步 -->
    <SectionCard
      title="首启配置（DSH 章程）"
      desc="把 DSH 章程里的部门/角色/规则/资金簿/Source Channel 合并进公司配置；幂等，只补缺失项"
    >
      <template #actions>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingFirstRun" @click="loadFirstRun">
          <Icon name="refresh" :size="13" /> 刷新状态
        </button>
        <button
          class="ui-btn ui-btn--primary ui-btn--sm"
          :disabled="applyingFirstRun || loadingFirstRun"
          @click="syncFirstRun"
        >
          <Icon name="refresh" :size="13" />
          {{ applyingFirstRun ? '同步中…' : '一键同步公司宪章' }}
        </button>
      </template>

      <div v-if="firstRunError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          {{ firstRunError }}
          <div class="cq-faint">
            首启状态来自 /api/company/first-run；后端版本较旧时该端点可能 404。
            运行时不可达不影响读状态（runtime_ready=false），只有 apply 会 502。
          </div>
        </div>
        <button class="ui-btn ui-btn--sm" @click="loadFirstRun">重试</button>
      </div>

      <Skeleton v-if="!firstRun && loadingFirstRun" />

      <template v-else-if="firstRun">
        <div class="diag-grid">
          <div>
            <div class="cq-sub" style="margin-bottom: var(--sp-2)">配置状态</div>
            <div class="cq-kv">
              <span class="cq-kv__k">configured</span>
              <span class="cq-kv__v">
                <span class="cq-chip" :class="`cq-chip--${firstRun.configured ? 'ok' : 'warn'}`">
                  {{ firstRun.configured ? '已配置' : '未配置' }}
                </span>
              </span>
              <span class="cq-kv__k">runtime_ready</span>
              <span class="cq-kv__v">
                <span class="cq-chip" :class="`cq-chip--${firstRun.runtime_ready ? 'ok' : 'warn'}`">
                  {{ firstRun.runtime_ready ? '就绪' : '不可达' }}
                </span>
                <span v-if="!firstRun.runtime_ready" class="cq-faint">（此时同步会失败/502）</span>
              </span>
              <span class="cq-kv__k">runtime_base</span>
              <span class="cq-kv__v cq-mono">{{ firstRun.runtime_base || '—' }}</span>
              <span class="cq-kv__k">缺失项</span>
              <span class="cq-kv__v">
                <span v-if="missingItems.length" class="cq-chip cq-chip--warn">
                  {{ missingItems.length }} 项
                </span>
                <span v-else class="cq-chip cq-chip--ok">无（章程已同步）</span>
              </span>
            </div>

            <div v-if="missingItems.length" style="margin-top: var(--sp-3)">
              <div class="cq-missing">
                <span
                  v-for="item in visibleMissing"
                  :key="item"
                  class="cq-missing__item"
                  :title="missingHint(item)"
                >
                  {{ item }}
                </span>
              </div>
              <button
                v-if="missingItems.length > MISSING_VISIBLE"
                class="ui-btn ui-btn--ghost ui-btn--sm"
                style="margin-top: 6px"
                @click="missingExpanded = !missingExpanded"
              >
                {{ missingExpanded ? '收起' : `展开剩余 ${missingItems.length - MISSING_VISIBLE} 项` }}
              </button>
            </div>
          </div>

          <div>
            <div class="cq-sub" style="margin-bottom: var(--sp-2)">最近一次同步（last）</div>
            <template v-if="lastApply">
              <div class="cq-kv">
                <span class="cq-kv__k">结果</span>
                <span class="cq-kv__v">
                  <span class="cq-chip" :class="`cq-chip--${lastApply.applied ? 'ok' : 'warn'}`">
                    {{ lastApply.applied ? '已应用' : '未应用' }}
                  </span>
                  <span v-if="lastApply.reason" class="cq-faint">{{ lastApply.reason }}</span>
                </span>
                <span class="cq-kv__k">runtime_ready</span>
                <span class="cq-kv__v">{{ lastApply.runtime_ready ? '是' : '否' }}</span>
                <span class="cq-kv__k">步骤数</span>
                <span class="cq-kv__v">{{ lastSteps.length }}</span>
              </div>
            </template>
            <div v-else class="cq-faint">还没有同步记录（后端 <code>last</code> 为 null）。</div>

            <div v-if="lastSummary" class="cq-facts" style="margin-top: var(--sp-3)">
              <div class="cq-fact">
                <div class="cq-fact__k">规则 rules</div>
                <div class="cq-fact__v">{{ lastSummary.rules }}</div>
              </div>
              <div class="cq-fact">
                <div class="cq-fact__k">资金簿 books</div>
                <div class="cq-fact__v">{{ lastSummary.books }}</div>
              </div>
              <div class="cq-fact">
                <div class="cq-fact__k">Source sources</div>
                <div class="cq-fact__v">{{ lastSummary.sources }}</div>
              </div>
            </div>
          </div>
        </div>

        <div
          v-if="lastApply && !lastApply.applied && lastApply.reason"
          class="cq-banner cq-banner--warn"
          style="margin-top: var(--sp-3)"
        >
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">最近一次同步未生效</div>
            <div>{{ lastApply.reason }}</div>
          </div>
        </div>

        <div v-if="applyError" class="cq-banner cq-banner--bad" style="margin-top: var(--sp-3)">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">同步失败</div>
            <div>
              {{ applyError }}
              <span v-if="applyErrorHttp" class="cq-faint">
                （HTTP {{ applyErrorHttp }}<template v-if="applyErrorCode"> · {{ applyErrorCode }}</template>）
              </span>
              <span v-else-if="applyErrorCode" class="cq-faint">（{{ applyErrorCode }}）</span>
            </div>
            <div class="cq-faint">{{ applyErrorHint }}</div>
          </div>
        </div>

        <hr class="cq-divider" />

        <div class="cq-sub" style="margin-bottom: var(--sp-2)">步骤明细（path / status / error）</div>
        <div v-if="lastSteps.length" class="cq-table-wrap">
          <table class="tbl">
            <thead>
              <tr>
                <th>path</th>
                <th>status</th>
                <th>error</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(step, i) in lastSteps" :key="`${step.path}-${i}`">
                <td class="cq-mono">{{ step.path }}</td>
                <td class="cq-nowrap">
                  <span class="cq-chip" :class="`cq-chip--${firstRunStepTone(step.status)}`">
                    {{ firstRunStepLabel(step.status) }}
                  </span>
                </td>
                <td :title="step.error || ''">{{ step.error || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="cq-faint">没有步骤记录（还没 apply 过，或后端未返回 steps）。</div>

        <hr class="cq-divider" />

        <div class="cq-faint">
          幂等：每次只补缺失/合并同名项，重复执行不会覆盖人工改动。
          桌面壳启动时设 <code>SC_COMPANY_FIRST_RUN=1</code> 会自动尝试一次（失败不阻塞启动）；
          apply 走桌面通道（<code>X-Company-Channel: desktop</code>）。
        </div>
      </template>
    </SectionCard>

    <!-- P1：自动化与告警（调度器 / 看门狗 / 公司类通知） -->
    <SectionCard
      title="自动化与告警"
      desc="经营调度线程、运行时看门狗与公司类通知（notify kind=company；可标记已读 / 临时静默）"
    >
      <template #actions>
        <button
          class="ui-btn ui-btn--ghost ui-btn--sm"
          :disabled="loadingScheduler && loadingWatchdog"
          @click="loadAutomation"
        >
          <Icon name="refresh" :size="13" /> 刷新自动化
        </button>
        <button
          class="ui-btn ui-btn--ghost ui-btn--sm"
          :disabled="alertsLoading"
          @click="emit('refresh-alerts')"
        >
          <Icon name="refresh" :size="13" /> 刷新告警
        </button>
      </template>

      <!-- 经营调度器 -->
      <div class="cq-row cq-row--between" style="margin-bottom: var(--sp-2)">
        <div class="cq-sub">经营调度器（schedule_run）</div>
        <span
          v-if="scheduler"
          class="cq-chip"
          :class="`cq-chip--${scheduler.thread_alive ? 'ok' : 'muted'}`"
        >
          {{ scheduler.thread_alive ? '线程运行中' : '线程未启动' }}
        </span>
      </div>

      <div v-if="schedulerError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          {{ schedulerError }}
          <div class="cq-faint">
            调度器状态来自 /api/company/scheduler；公司库未初始化时会 503
            company_unavailable。桌面壳设 SC_COMPANY_SCHEDULER=1 才会启动调度线程。
          </div>
        </div>
        <button class="ui-btn ui-btn--sm" @click="loadScheduler">重试</button>
      </div>
      <Skeleton v-else-if="loadingScheduler" />
      <div v-else-if="recentRuns.length" class="cq-table-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th>run_key</th>
              <th>phase</th>
              <th>交易日</th>
              <th>状态</th>
              <th class="cq-right">attempt</th>
              <th>开始时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="run in recentRuns" :key="run.run_key">
              <td class="cq-mono">{{ run.run_key }}</td>
              <td class="cq-nowrap">
                {{ schedulePhaseLabel(run.phase) }}
                <span class="cq-faint">{{ run.phase }}</span>
              </td>
              <td class="cq-num cq-nowrap">{{ run.trade_date }}</td>
              <td class="cq-nowrap">
                <span
                  class="cq-chip"
                  :class="`cq-chip--${scheduleStatusTone(run.status)}`"
                  :title="run.detail || ''"
                >
                  {{ SCHEDULE_STATUS_LABEL[run.status] || run.status }}
                </span>
              </td>
              <td class="cq-right cq-num">{{ run.attempt ?? '—' }}</td>
              <td class="cq-nowrap">{{ fmtTime(run.started_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState
        v-else
        message="还没有调度运行记录：后台线程每 30s 检查 cadence，执行/门控跳过后写一条 schedule_run"
      />

      <hr class="cq-divider" />

      <div class="diag-grid">
        <!-- 运行时看门狗 -->
        <div>
          <div class="cq-row cq-row--between" style="margin-bottom: var(--sp-2)">
            <div class="cq-sub">运行时看门狗（watchdog）</div>
            <span
              v-if="watchdog"
              class="cq-chip"
              :class="`cq-chip--${watchdog.installed ? 'ok' : 'warn'}`"
            >
              {{ watchdog.installed ? '已安装' : '未安装' }}
            </span>
          </div>

          <div v-if="watchdogError" class="cq-banner cq-banner--bad">
            <Icon name="alert" :size="16" />
            <div class="cq-banner__body">
              {{ watchdogError }}
              <div class="cq-faint">
                看门狗状态来自 /api/agent_runtime/watchdog；后端版本较旧时该端点可能 404。
              </div>
            </div>
            <button class="ui-btn ui-btn--sm" @click="loadWatchdog">重试</button>
          </div>
          <Skeleton v-else-if="loadingWatchdog" />
          <div v-else-if="watchdog && !watchdog.installed" class="cq-banner cq-banner--warn">
            <Icon name="alert" :size="16" />
            <div class="cq-banner__body">
              <div class="cq-banner__title">看门狗未安装</div>
              <div>
                需设置 <code>SC_AGENT_RUNTIME_WATCHDOG=1</code>（或
                <code>SC_AGENT_RUNTIME_AUTO_START=1</code>）后重启后端；当前进程不会自动拉起/重启运行时。
              </div>
            </div>
          </div>
          <div v-else-if="watchdog" class="cq-kv">
            <span class="cq-kv__k">installed</span>
            <span class="cq-kv__v">
              <span class="cq-chip" :class="`cq-chip--${watchdog.installed ? 'ok' : 'warn'}`">
                {{ watchdog.installed ? '是' : '否' }}
              </span>
            </span>
            <span class="cq-kv__k">running</span>
            <span class="cq-kv__v">
              <span class="cq-chip" :class="`cq-chip--${watchdog.running ? 'ok' : 'muted'}`">
                {{ watchdog.running ? '线程运行中' : '线程未运行' }}
              </span>
            </span>
            <span class="cq-kv__k">auto_start</span>
            <span class="cq-kv__v">
              {{ watchdog.auto_start ? '是（进程不在时自动启动）' : '否（只观察不拉起）' }}
            </span>
            <span class="cq-kv__k">轮询间隔</span>
            <span class="cq-kv__v">{{ fmtSeconds(watchdog.interval) }}</span>
            <span class="cq-kv__k">连续失败阈值</span>
            <span class="cq-kv__v">{{ watchdog.failures_before_restart ?? '—' }} 次</span>
            <span class="cq-kv__k">小时重启上限</span>
            <span class="cq-kv__v">
              {{ watchdog.max_restarts_per_hour ?? '—' }} 次 · 近 1 小时已重启
              {{ watchdog.recent_restarts_count ?? 0 }} 次
            </span>
            <span class="cq-kv__k">启动宽限</span>
            <span class="cq-kv__v">{{ fmtSeconds(watchdog.startup_grace) }}</span>
            <span class="cq-kv__k">上次动作</span>
            <span class="cq-kv__v">
              <span
                v-if="lastResult"
                class="cq-chip"
                :class="`cq-chip--${watchdogActionTone(lastResult.action)}`"
              >
                {{ watchdogActionLabel(lastResult.action) }}
              </span>
              <span v-else class="cq-faint">还没跑过一轮</span>
            </span>
            <span class="cq-kv__k">动作时间</span>
            <span class="cq-kv__v">
              {{ lastResult?.last_action_at ? fmtTime(lastResult.last_action_at) : '—' }}
            </span>
            <span class="cq-kv__k">最近判定</span>
            <span class="cq-kv__v">{{ lastResult?.at ? fmtTime(lastResult.at) : '—' }}</span>
            <span class="cq-kv__k">原因</span>
            <span class="cq-kv__v">{{ lastResult?.reason || '—' }}</span>
            <span class="cq-kv__k">手动停止标记</span>
            <span class="cq-kv__v">
              <span class="cq-chip" :class="`cq-chip--${watchdog.manual_stop ? 'warn' : 'muted'}`">
                {{ watchdog.manual_stop ? '存在（不自动拉起）' : '无' }}
              </span>
            </span>
          </div>
          <div v-else class="cq-faint">还没有看门狗状态。</div>
        </div>

        <!-- 最近公司告警（P1 只读列表 + P4 已读 / 静默） -->
        <div>
          <div class="cq-row cq-row--between cq-alert-head" style="margin-bottom: var(--sp-2)">
            <div class="cq-row cq-alert-head__status">
              <div class="cq-sub">最近公司告警（notify kind=company）</div>
              <span
                v-if="alerts"
                class="cq-chip"
                :class="`cq-chip--${alerts.unread > 0 ? 'warn' : 'muted'}`"
              >
                未读 {{ alerts.unread }}
              </span>
              <span
                v-if="silencedNow"
                class="cq-chip cq-chip--warn"
                :title="`静默范围：${silenceScope}${silenceRemaining ? `（${silenceRemaining}）` : ''}；静默只停新告警`"
              >
                <Icon name="bell" :size="12" /> 告警已静默至 {{ silenceUntil }}
              </span>
            </div>
            <div class="cq-row cq-alert-head__actions">
              <button
                class="ui-btn ui-btn--ghost ui-btn--sm"
                :disabled="markingAll || !unreadItems.length"
                :title="
                  unreadItems.length
                    ? `把 ${unreadItems.length} 条未读公司告警标记为已读（不影响其它通知）`
                    : '没有未读的公司告警'
                "
                @click="markAllRead"
              >
                <Icon name="check" :size="13" /> {{ markingAll ? '标记中…' : '全部已读' }}
              </button>
              <button
                class="ui-btn ui-btn--ghost ui-btn--sm"
                :disabled="silenceBusy || silenceLoading"
                :title="
                  silencedNow
                    ? '取消静默：新告警立刻恢复写入通知中心'
                    : '静默 1 小时：期间后端不写新公司告警（已有未读不受影响）'
                "
                @click="toggleSilence"
              >
                <Icon :name="silencedNow ? 'play' : 'bell'" :size="13" />
                {{ silenceBusy ? '处理中…' : silencedNow ? '取消静默' : '静默 1 小时' }}
              </button>
            </div>
          </div>

          <div v-if="silenceError" class="cq-banner cq-banner--warn">
            <Icon name="alert" :size="16" />
            <div class="cq-banner__body">
              {{ silenceError }}
              <div class="cq-faint">
                读不到静默状态时按「未静默」显示（fail-open）；写操作仍可尝试。
              </div>
            </div>
            <button class="ui-btn ui-btn--sm" @click="emit('refresh-silence')">重试</button>
          </div>
          <div v-if="silencedNow" class="cq-faint cq-silence-note">
            静默范围：{{ silenceScope }}<template v-if="silenceRemaining"> · {{ silenceRemaining }}</template>
            —— 静默期间后端不再写入新告警，已有未读仍需人工处理。
          </div>

          <div v-if="alertsError" class="cq-banner cq-banner--bad">
            <Icon name="alert" :size="16" />
            <div class="cq-banner__body">
              {{ alertsError }}
              <div class="cq-faint">
                通知存储不可用时会 503 company_alerts_unavailable；告警列表不影响公司库与运行时。
              </div>
            </div>
            <button class="ui-btn ui-btn--sm" @click="emit('refresh-alerts')">重试</button>
          </div>
          <Skeleton v-else-if="alertsLoading && !alerts" />
          <div v-else-if="alertItems.length" class="cq-alert-list">
            <div
              v-for="alert in alertItems"
              :key="alert.id"
              class="cq-alert-item"
              :class="{ 'is-unread': !alert.read }"
            >
              <div class="cq-alert-item__head">
                <span class="cq-chip" :class="`cq-chip--${alertLevelTone(alert.level)}`">
                  {{ ALERT_LEVEL_LABEL[alert.level] || alert.level }}
                </span>
                <span class="cq-alert-item__title">{{ alert.title }}</span>
                <span class="cq-faint cq-nowrap">{{ alert.ts }}</span>
              </div>
              <div v-if="alert.detail" class="cq-alert-item__detail" :title="alert.detail">
                {{ alert.detail }}
              </div>
              <div class="cq-alert-item__foot">
                <span class="cq-faint cq-mono">
                  {{ alertCode(alert) || alert.kind }}<template v-if="!alert.read"> · 未读</template>
                </span>
                <button
                  v-if="!alert.read"
                  class="ui-btn ui-btn--ghost ui-btn--sm cq-alert-item__read"
                  :disabled="isMarking(alert.id)"
                  title="只标记这一条公司告警为已读"
                  @click="markOneRead(alert.id)"
                >
                  <Icon name="check" :size="12" />
                  {{ isMarking(alert.id) ? '…' : '已读' }}
                </button>
              </div>
            </div>
          </div>
          <EmptyState v-else message="暂无公司类告警（看门狗自动启动/重启、重启失败会写入；调度失败目前只落 schedule_run/审计）" />
        </div>
      </div>
    </SectionCard>

    <SectionCard
      :title="`运行时日志尾部（最近 ${LOG_LINES} 行，只读）`"
      desc="token 已在后端 tail_log 里脱敏为 ***；磁盘原文件仍含明文，注意权限"
    >
      <template #actions>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingLogs" @click="loadLogs">
          <Icon name="refresh" :size="13" /> 重新读取
        </button>
      </template>

      <div v-if="logError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          {{ logError }}
          <div class="cq-faint">运行时未启动时日志接口会 502/503；先启动运行时再读。</div>
        </div>
      </div>
      <Skeleton v-else-if="loadingLogs" />
      <pre v-else-if="lines.length" class="cq-pre">{{ lines.join('\n') }}</pre>
      <div v-else class="cq-faint">日志为空。</div>
    </SectionCard>

    <SectionCard title="公司库与章程摘要" desc="库路径/schema 来自 /api/company/health；限额是库内显式配置（生效值见「风控」）">
      <template #actions>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingDb" @click="loadDbHealth">
          <Icon name="refresh" :size="13" /> 检测公司库
        </button>
      </template>

      <div v-if="dbError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          {{ dbError }}
          <div class="cq-faint">
            503 `company_unavailable` = 公司库未初始化或打不开（请求内不建库）；用 `python -m backend.company.bootstrap`
            初始化，或 `SC_COMPANY_DB` 指向已初始化的 company.db；桌面壳可设 `SC_COMPANY_AUTO_INIT=1`。
          </div>
        </div>
      </div>
      <Skeleton v-else-if="loadingDb" />
      <div v-else class="cq-kv">
        <span class="cq-kv__k">合规</span>
        <span class="cq-kv__v">
          <span class="cq-chip" :class="`cq-chip--${dbHealth?.ok ? 'ok' : 'bad'}`">
            {{ dbHealth?.ok ? 'ok' : '异常' }}
          </span>
        </span>
        <span class="cq-kv__k">DB 路径</span>
        <span class="cq-kv__v cq-mono">{{ dbHealth?.db || '—' }}</span>
        <span class="cq-kv__k">schema</span>
        <span class="cq-kv__v cq-mono">{{ dbHealth?.schema_version || '—' }}</span>
      </div>

      <hr class="cq-divider" />

      <div class="cq-sub" style="margin-bottom: var(--sp-2)">资金簿限额（库内显式配置）</div>
      <div v-if="books.length" class="cq-table-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th>资金簿</th>
              <th>状态</th>
              <th class="cq-right">本金</th>
              <th v-for="key in LIMIT_KEYS" :key="key" class="cq-right">{{ LIMIT_LABEL[key] }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="b in books" :key="b.id">
              <td>
                <div>{{ b.name || b.id }}</div>
                <div class="cq-faint cq-mono">{{ b.id }}</div>
              </td>
              <td class="cq-nowrap"><span class="cq-chip">{{ b.state }}</span></td>
              <td class="cq-right cq-num">{{ fmtMoney(b.capital, 0) }}</td>
              <td v-for="key in LIMIT_KEYS" :key="key" class="cq-right cq-num">
                <span v-if="typeof b.limits[key] === 'number'">{{ fmtLimit(key, b.limits[key]!) }}</span>
                <span v-else class="cq-faint">默认</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="cq-faint">还没有资金簿。</div>

      <hr class="cq-divider" />

      <div class="cq-faint">
        章程（部门/角色/审批规则）在 DSH profile 的宪章配置里，本页只展示公司库侧的限额；
        人类身份由桌面通道声明（`X-Company-Channel: desktop`），不是密码学认证 ——
        真正的身份边界在 Q5 由桌面壳/OS 账户层提供。
      </div>
    </SectionCard>

    <SectionCard title="端口 / profile 速查" desc="排查「连不上运行时」时的最小信息集">
      <div class="cq-kv">
        <span class="cq-kv__k">后端 API</span>
        <span class="cq-kv__v cq-mono">{{ '/api/company/* · /api/agent_runtime/*' }}</span>
        <span class="cq-kv__k">运行时 profile</span>
        <span class="cq-kv__v cq-mono">{{ runtime?.profile || '—' }}</span>
        <span class="cq-kv__k">运行时端口</span>
        <span class="cq-kv__v cq-num">{{ runtime?.port ?? '—' }}</span>
        <span class="cq-kv__k">写通道</span>
        <span class="cq-kv__v cq-mono">X-Company-Channel: desktop（仅人审写）</span>
        <span class="cq-kv__k">公司库</span>
        <span class="cq-kv__v cq-mono" :title="dbHealth?.db">{{ shortId(dbHealth?.db, 48) }}</span>
      </div>
    </SectionCard>
  </div>
</template>

<style scoped>
.diag-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: var(--sp-5);
}
</style>
