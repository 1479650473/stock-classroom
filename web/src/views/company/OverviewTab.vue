<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { useToastStore } from '@/stores/toast'
import {
  getCompanyReplies,
  initCompany,
  listCompanyHumanReplies,
  postCompanyHumanReply,
  writeErrorDetails,
} from '@/api/company'
import type {
  CompanyHumanReply,
  CompanyOverview,
  CompanyReply,
  RuntimeHealth,
  RuntimeStatus,
} from '@/api/company'
import {
  BOOK_STATE_LABEL,
  EVIDENCE_STATE_LABEL,
  LIMIT_KEYS,
  LIMIT_LABEL,
  REPLY_FILTERS,
  bookStateTone,
  errCode,
  errHttp,
  errLabel,
  errText,
  evidenceStateTone,
  fmtLimit,
  fmtLocalTime,
  fmtMoney,
  fmtMoneyShort,
  fmtRelTime,
  fmtTime,
  replyKindClass,
  replyKindLabel,
  replyRoleLabel,
  replyRoleTone,
  replySourceLabel,
  replySourceTone,
} from './shared'
import type { ReplyKindFilter } from './shared'

/**
 * 总览：资金簿（state/capital/nav/cash/限额）+ 公司库问题提示 + 最近公司回复。
 *
 * 这一页的定位是"公司体检"：数据不全时给**下一步怎么做**（初始化/启动运行时），
 * 而不是把后端错误栈摔给用户。
 */
const props = defineProps<{
  overview: CompanyOverview | null
  runtime: RuntimeStatus | null
  health: RuntimeHealth | null
  loading: boolean
  errorCode: string
  errorText: string
}>()

const emit = defineEmits<{ retry: []; go: [tab: string] }>()

const toast = useToastStore()
const initializing = ref(false)

/** 一键初始化：免命令行，点完自动重新检测（失败给可读错误码）。 */
async function bootstrapCompany() {
  if (initializing.value) return
  initializing.value = true
  try {
    const result = await initCompany(localStorage.getItem('sc_company.actor') || '桌面端')
    const created = result.created.length
    toast.success(created ? `已初始化 ${created} 个资金簿` : '公司库已就绪，无需重复初始化')
    emit('retry')
  } catch (error) {
    const code = (error as { code?: string }).code
    toast.error(code === 'company_human_channel_required'
      ? '初始化只能从桌面客户端发起'
      : `初始化失败（${code || '网络错误'}）`)
  } finally {
    initializing.value = false
  }
}

const books = computed(() => props.overview?.books ?? [])

/** 证据状态分布（by_state 只含出现过的状态，这里补齐 0） */
const evidenceChips = computed(() => {
  const by = props.overview?.evidence.by_state ?? {}
  return (['accepted', 'pending', 'rejected', 'retracted'] as const).map((state) => ({
    state,
    label: EVIDENCE_STATE_LABEL[state],
    count: Number(by[state] ?? 0),
    tone: evidenceStateTone(state),
  }))
})

const runtimeOffline = computed(() => !props.runtime?.running)
const runtimeSick = computed(() => Boolean(props.runtime?.running) && props.health?.ready === false)

/** 限额只展示"库里显式配置"的项；一项都没配也要说清楚默认值在哪看 */
function limitChips(limits: Record<string, number>) {
  return LIMIT_KEYS.filter((key) => typeof limits?.[key] === 'number').map((key) => ({
    key,
    text: fmtLimit(key, Number(limits[key])),
  }))
}

// ── 最近公司回复（worker 结论回流 + 人工作答） ──
// 父组件没有 replies 的 props 通道：本区块自己 onMounted 拉一次 + 自带刷新按钮；
// 父级「刷新」换新 overview 对象时顺带重拉（有并发/节流保护，避免首屏双请求）。
// 类型筛选走**客户端**：窗口只有几十条，过滤不需要额外请求，也不会出现"请求竞态"。
//
// P6-1：待决（attention）可以在行内直接答复。已答复状态以**服务端**的人工作答列表
// （GET /replies/human）为唯一依据，按 reply_to 关联回待决行 —— 刷新/重开页面后不会丢；
// 本地只在发送成功后做一次乐观插入。
const REPLY_LIMIT = 50
/** 人工作答窗口：答复一定比被答复的待决新，窗口放大以覆盖窗口内的待决行（后端上限 200） */
const HUMAN_REPLY_LIMIT = 200
/** 答复正文上限（与后端约定一致；前端只做提示，最终以后端校验为准） */
const ANSWER_MAX = 4000
/** 内联表单 placeholder：引导"决定 + 依据"的写法，而不是写一句"好的" */
const ANSWER_PLACEHOLDER =
  '写明你的决定/依据，例如：按真实纸面簿处置，明日开盘卖出全部并暂停新开仓'

const replies = ref<CompanyReply[]>([])
const repliesLoading = ref(true)
const repliesError = ref('')
const repliesPath = ref('')
let repliesInFlight = false
let repliesLoadedAt = 0

/** 已发出的人工作答（最新在前；只用于还原"已答复"状态与展示答复原文） */
const humanReplies = ref<CompanyHumanReply[]>([])
const humanLoading = ref(true)
const humanError = ref('')
let humanInFlight = false

/** 当前类型筛选（全部 / 结论 / 待决 / 答复） */
const replyKindFilter = ref<ReplyKindFilter>('all')

/** 各类型在本窗口内的条数（筛选 chip 上显示；"全部"=已加载条数） */
const replyKindCounts = computed<Record<ReplyKindFilter, number>>(() => {
  const counts: Record<ReplyKindFilter, number> = {
    all: replies.value.length,
    result: 0,
    attention: 0,
    answer: 0,
  }
  for (const reply of replies.value) {
    if (reply.kind === 'result') counts.result += 1
    else if (reply.kind === 'attention') counts.attention += 1
    else if (reply.kind === 'answer') counts.answer += 1
  }
  return counts
})

/** 筛选后的列表（acknowledgement / unknown 只在"全部"里出现） */
const filteredReplies = computed(() => {
  const active = replyKindFilter.value
  if (active === 'all') return replies.value
  return replies.value.filter((reply) => reply.kind === active)
})

// ── 人工作答状态 ──

/** 当前展开表单的待决 id（同一时间只展开一个；'' = 全部收起） */
const answeringId = ref('')
/** 按待决 id 暂存草稿：切换/收起行不丢已写内容 */
const drafts = ref<Record<string, string>>({})
const sending = ref(false)
const answerError = ref('')
const answerInput = ref<HTMLTextAreaElement | null>(null)

/** 宽松时间戳：非法/缺省 → 0（用于比较同一 reply_to 的多次答复） */
function atMs(iso: string | null | undefined): number {
  const ms = iso ? Date.parse(iso) : NaN
  return Number.isFinite(ms) ? ms : 0
}

/**
 * reply_to → 人工作答（同一 reply_to 有多条时取时间最新的）。
 *
 * 这是「已答复」状态的**唯一依据**，不做本地持久化：GET 恢复后按 reply_to
 * 直接命中 `CompanyReply.id`，所以关掉/刷新页面状态不丢。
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

/** 行内取答复（模板里会多次读取，避免非空断言） */
function answerOf(reply: CompanyReply): CompanyHumanReply | undefined {
  return answeredByReplyTo.value.get(reply.id)
}

/**
 * 把后端返回的一行人工作答收成 `CompanyHumanReply`（POST 的 `item` 与 409 的
 * `details.item` 同形：都是 human-chat.jsonl 的一行）。
 *
 * 形状不对（缺 id / text / reply_to）→ null，调用方退回"刷新 GET"：
 * 后端契约演进时不因为一行怪数据把整块 UI 打挂。
 */
function humanReplyFrom(value: unknown, fallbackReplyTo = ''): CompanyHumanReply | null {
  if (!value || typeof value !== 'object') return null
  const row = value as Record<string, unknown>
  if (typeof row.id !== 'string' || typeof row.text !== 'string') return null
  const replyTo =
    typeof row.reply_to === 'string' && row.reply_to ? row.reply_to : fallbackReplyTo
  if (!replyTo) return null
  return {
    id: row.id,
    at: typeof row.at === 'string' ? row.at : '',
    conversation: typeof row.conversation === 'string' ? row.conversation : '',
    thread: typeof row.thread === 'string' ? row.thread : undefined,
    text: row.text,
    sender: typeof row.sender === 'string' ? row.sender : '',
    sender_name: typeof row.sender_name === 'string' ? row.sender_name : undefined,
    reply_to: replyTo,
    ticket_id: typeof row.ticket_id === 'string' ? row.ticket_id : undefined,
  }
}

/** 乐观插入一条答复（幂等：同 id 先删再放最前；答复 map 按时间取最新，顺序不敏感） */
function upsertHumanReply(item: CompanyHumanReply) {
  humanReplies.value = [item, ...humanReplies.value.filter((prev) => prev.id !== item.id)]
}

/** 未答复的待决 = 真正需要人动手的条数（已答复不计入，但仍留在列表里） */
const pendingAttentionCount = computed(
  () =>
    replies.value.filter(
      (reply) => reply.kind === 'attention' && !answeredByReplyTo.value.has(reply.id),
    ).length,
)

/** 已答复的待决（窗口内；头部 chip 的 title 用来说明"待决 N"的口径） */
const answeredAttentionCount = computed(
  () =>
    replies.value.filter(
      (reply) => reply.kind === 'attention' && answeredByReplyTo.value.has(reply.id),
    ).length,
)

/** 筛选后为空的提示（只在选中某类型时才会走到） */
const replyFilteredEmptyText = computed(() => {
  const active = replyKindFilter.value
  const label = REPLY_FILTERS.find((item) => item.value === active)?.label || '该'
  return `当前窗口里还没有「${label}」类型的回复（只加载最近 ${REPLY_LIMIT} 条）`
})

function setReplyKindFilter(value: ReplyKindFilter) {
  replyKindFilter.value = value
}

/**
 * 拉取已发出的人工作答（可单独重试）。
 *
 * 失败时**保留**已有 humanReplies：后台刷新失败不该把已显示的「已答复」清空；
 * 后端还没部署该端点（404）也只提示，不影响结论列表。
 */
async function loadHumanReplies() {
  if (humanInFlight) return
  humanInFlight = true
  humanLoading.value = true
  humanError.value = ''
  try {
    const resp = await listCompanyHumanReplies(HUMAN_REPLY_LIMIT)
    humanReplies.value = Array.isArray(resp.items) ? resp.items : []
  } catch (e) {
    humanError.value = errLabel(e)
  } finally {
    humanInFlight = false
    humanLoading.value = false
  }
}

async function loadReplies() {
  if (repliesInFlight) return
  repliesInFlight = true
  repliesLoading.value = true
  repliesError.value = ''
  // 已答复状态与结论列表**并行**拉；人工作答接口失败不影响结论展示（单独提示 + 可重试）
  void loadHumanReplies()
  try {
    const resp = await getCompanyReplies(REPLY_LIMIT)
    replies.value = resp.items
    repliesPath.value = resp.path
  } catch (e) {
    repliesError.value = errLabel(e)
    // 已有数据时保留列表：后台刷新失败不该把已看到的结论清空
  } finally {
    repliesInFlight = false
    repliesLoading.value = false
    repliesLoadedAt = Date.now()
  }
}

/** 草稿读取（缺省给空串，模板里不用判空） */
function draftText(id: string): string {
  return drafts.value[id] ?? ''
}

/** 当前展开表单的正文（发送按钮可用性只看它） */
const currentDraft = computed(() => (answeringId.value ? draftText(answeringId.value) : ''))
const canSend = computed(
  () =>
    !sending.value &&
    currentDraft.value.trim().length > 0 &&
    currentDraft.value.length <= ANSWER_MAX,
)

/** 函数 ref：同一时间只有一个 textarea，直接拿到元素用于聚焦 */
function setAnswerInput(el: unknown) {
  answerInput.value = el instanceof HTMLTextAreaElement ? el : null
}

async function openAnswer(reply: CompanyReply) {
  if (sending.value || humanLoading.value) return
  answeringId.value = reply.id
  answerError.value = ''
  if (typeof drafts.value[reply.id] !== 'string') drafts.value[reply.id] = ''
  await nextTick()
  answerInput.value?.focus()
}

function cancelAnswer(reply: CompanyReply) {
  if (sending.value) return
  delete drafts.value[reply.id]
  if (answeringId.value === reply.id) {
    answeringId.value = ''
    answerError.value = ''
  }
}

/** 发送失败 → 可读文案（区分 通道 / unknown_reply / not_attention / text / 网络 / 端点未部署） */
function answerProblem(e: unknown, textLength: number): string {
  const code = errCode(e)
  if (code === 'network') return '网络错误：连不上后端，答复没有发送出去（确认后端已启动后重试）'
  if (code === 'company_human_channel_required') {
    return '答复只能从桌面客户端提交（缺少桌面通道头）'
  }
  if (code === 'company_unavailable') return `公司库不可用，答复没有写入：${errText(e)}`
  if (errHttp(e) === 503) {
    return `答复写入失败（后端存储暂不可用，可稍后重试）：${errText(e)}`
  }
  if (code === 'bad_response') {
    return `答复接口返回异常（${errHttp(e) || '未知状态'}）：后端可能尚未部署该端点，升级后重试`
  }
  if (code === 'company_invalid_argument') {
    // 后端把具体原因放在 details（reason/code/detail/field）或 message 里：两处都看
    const details = writeErrorDetails(e)
    const extra = [details?.reason, details?.code, details?.detail, details?.field]
      .filter((value): value is string => typeof value === 'string')
      .join(' ')
    const hay = `${extra} ${errText(e)}`
    if (/not_attention|不是待决|已不是待决/i.test(hay)) {
      return '这条回复已经不是「待决」状态，不能再答复（刷新列表看看最新状态）'
    }
    if (/unknown_reply|不存在|找不到|未知/i.test(hay)) {
      return '找不到这条待决回复（可能已被清理），请刷新回复列表'
    }
    if (/missing_conversation/i.test(hay)) {
      return '原回复缺少会话信息，无法写回人机会话（后端数据问题；可刷新后重试或联系维护）'
    }
    if (/text|长度|字符|内容|空/i.test(hay)) {
      return `答复内容不合法：需 1–${ANSWER_MAX} 字且不能只有空白（当前 ${textLength} 字）`
    }
    return `答复内容不合法：${errLabel(e)}`
  }
  return `发送失败：${errLabel(e)}`
}

async function submitAnswer(reply: CompanyReply) {
  if (sending.value) return
  const text = draftText(reply.id).trim()
  if (!text) {
    answerError.value = '请先写明答复内容（不能只有空白）'
    return
  }
  if (text.length > ANSWER_MAX) {
    answerError.value = `答复最长 ${ANSWER_MAX} 字，当前 ${text.length} 字`
    return
  }
  sending.value = true
  answerError.value = ''
  try {
    const resp = await postCompanyHumanReply({ reply_to: reply.id, text })
    // 乐观插入：reply_to 缺失时回退到被答复的 id（后端契约里有，防御旧实现）
    const item = humanReplyFrom(resp.item, reply.id)
    if (item) upsertHumanReply(item)
    answeringId.value = ''
    delete drafts.value[reply.id]
    toast.success('已发送，等待公司处理')
    if (!item) await loadHumanReplies()
  } catch (e) {
    const code = errCode(e)
    if (code === 'company_already_answered') {
      // 后端 409 的 details.item 就是已有答复：先本地展示（GET 失败也不至于空着），再刷新校准
      const existing = humanReplyFrom(writeErrorDetails(e)?.item, reply.id)
      if (existing) upsertHumanReply(existing)
      answerError.value = '该问题已被答复过（可能来自另一个窗口或客户端）'
      await loadHumanReplies()
      if (answerOf(reply)) {
        answeringId.value = ''
        delete drafts.value[reply.id]
        answerError.value = ''
        toast.info('该问题已被答复过，已显示已有答复')
      } else {
        answerError.value = '该问题已被答复过，但已有答复暂时没读到；请点「刷新回复」重试'
      }
      return
    }
    answerError.value = answerProblem(e, text.length)
    toast.error(answerError.value)
  } finally {
    sending.value = false
  }
}

onMounted(loadReplies)

watch(
  () => props.overview,
  (next) => {
    if (!next) return
    if (Date.now() - repliesLoadedAt < 1200) return
    void loadReplies()
  },
)
</script>

<template>
  <div class="cq-stack">
    <!-- 公司库不可用：给初始化路径，不展示错误栈 -->
    <template v-if="errorCode === 'company_unavailable'">
      <div class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          <div class="cq-banner__title">公司库不可用（未初始化或打不开）</div>
          <div>{{ errorText }}</div>
        </div>
      </div>
      <EmptyState message="公司库还没有就绪，驾驶舱读不到任何资金簿">
        <template #action>
          <div class="guide">
            <p class="guide__step">① 在后端仓库根目录初始化公司库（三资金簿 + 纸面账户，幂等）：<code>python -m backend.company.bootstrap</code></p>
            <p class="guide__step">② 桌面壳首启可设 <code>SC_COMPANY_AUTO_INIT=1</code> 自动初始化；或用 <code>SC_COMPANY_DB</code> 指向已有 <code>company.db</code> 后重启后端</p>
            <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap">
              <button class="ui-btn ui-btn--primary ui-btn--sm" :disabled="initializing" @click="bootstrapCompany">
                <Icon name="refresh" :size="13" /> {{ initializing ? '正在初始化…' : '一键初始化公司库' }}
              </button>
              <button class="ui-btn ui-btn--sm" @click="emit('retry')">
                <Icon name="refresh" :size="13" /> 重新检测
              </button>
            </div>
          </div>
        </template>
      </EmptyState>
    </template>

    <Skeleton v-else-if="loading" />

    <template v-else>
      <!-- 运行时引导 -->
      <div v-if="runtimeOffline" class="cq-banner cq-banner--warn">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          <div class="cq-banner__title">运行时未启动</div>
          <div>
            部门 agent 不会产出证据与实盘意向；公司库仍然是可读的（历史记录不受影响）。
            去「设置/诊断」启动运行时。
          </div>
        </div>
        <button class="ui-btn ui-btn--sm" @click="emit('go', 'settings')">去启动</button>
      </div>
      <div v-else-if="runtimeSick" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">
          <div class="cq-banner__title">运行时未就绪</div>
          <div>{{ health?.detail || runtime?.detail || '管理 API 未返回 ready' }}</div>
        </div>
        <button class="ui-btn ui-btn--sm" @click="emit('go', 'settings')">查看诊断</button>
      </div>

      <div v-if="errorText && errorCode !== 'company_unavailable'" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ errorText }}<span v-if="errorCode" class="cq-faint">（{{ errorCode }}）</span></div>
        <button class="ui-btn ui-btn--sm" @click="emit('retry')">重试</button>
      </div>

      <!-- 资金簿 -->
      <SectionCard title="资金簿" :desc="`${books.length} 个簿 · 状态决定它能做什么（live 只能人审、paper/shadow 可记账）`">
        <template #actions>
          <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="emit('retry')">
            <Icon name="refresh" :size="13" /> 刷新
          </button>
        </template>

        <div v-if="books.length" class="cq-books">
          <div v-for="b in books" :key="b.id" class="cq-book">
            <div class="cq-book__head">
              <div>
                <div class="cq-book__name">{{ b.name || b.id }}</div>
                <div class="cq-book__id">{{ b.id }}</div>
              </div>
              <span class="cq-chip" :class="`cq-chip--${bookStateTone(b.state)}`">
                {{ BOOK_STATE_LABEL[b.state] || b.state }}
              </span>
            </div>

            <div class="cq-book__nums">
              <div>
                <div class="cq-book__k">本金</div>
                <div class="cq-book__v" :title="fmtMoney(b.capital)">{{ fmtMoneyShort(b.capital) }}</div>
              </div>
              <div>
                <div class="cq-book__k">净值 NAV</div>
                <div class="cq-book__v" :title="fmtMoney(b.nav)">
                  {{ b.nav === null ? '未开户' : fmtMoneyShort(b.nav) }}
                </div>
              </div>
              <div>
                <div class="cq-book__k">现金</div>
                <div class="cq-book__v" :title="fmtMoney(b.cash)">
                  {{ b.cash === null ? '—' : fmtMoneyShort(b.cash) }}
                </div>
              </div>
              <div>
                <div class="cq-book__k">口径</div>
                <div class="cq-book__v" style="font-size: var(--fs-sm); color: var(--text-sub)">
                  {{ b.nav === null ? '无纸面账户' : '含持仓市值' }}
                </div>
              </div>
            </div>

            <div class="cq-book__limits">
              <span v-if="!limitChips(b.limits).length" class="cq-chip cq-chip--muted">限额：全部默认</span>
              <span v-for="l in limitChips(b.limits)" :key="l.key" class="cq-chip">
                {{ LIMIT_LABEL[l.key] }} {{ l.text }}
              </span>
            </div>
          </div>
        </div>

        <EmptyState v-else message="公司库已就绪，但还没有登记任何资金簿（运行 python -m backend.company.bootstrap 可建 Alpha 三资金簿）" />
      </SectionCard>

      <!-- 证据/审计水位 -->
      <SectionCard title="研究结论与审计水位" desc="证据按状态计数；审计是 append-only 哈希链，条数只会增加">
        <div class="cq-row" style="gap: var(--sp-4)">
          <div>
            <div class="cq-faint">证据总数</div>
            <div class="cq-kpi__value">{{ overview?.evidence.total ?? 0 }}</div>
          </div>
          <div class="cq-row" style="gap: 6px">
            <span v-for="c in evidenceChips" :key="c.state" class="cq-chip" :class="`cq-chip--${c.tone}`">
              {{ c.label }} {{ c.count }}
            </span>
          </div>
          <div style="margin-left: auto" class="cq-right">
            <div class="cq-faint">审计条数</div>
            <div class="cq-kpi__value">{{ overview?.audit_count ?? 0 }}</div>
          </div>
        </div>
        <hr class="cq-divider" />
        <div class="cq-faint">
          提示：证据遵循「先撤后改」——同一 hypothesis 未撤回时只能登记同一内容；改结论请到「审计」撤回后再记录新版本。
        </div>
      </SectionCard>

      <!-- 最近公司回复：worker 把部门结论回流到人机会话（读 replies.jsonl）；待决可在行内答复 -->
      <SectionCard
        title="最近公司回复"
        :desc="`部门 agent 的结论回流（最近 ${REPLY_LIMIT} 条，最新在前；「待决」可在此直接答复，答复写回人机会话）`"
      >
        <template #actions>
          <span
            v-if="pendingAttentionCount"
            class="cq-chip cq-chip--warn"
            :title="`${pendingAttentionCount} 条待决未答复（窗口内待决共 ${replyKindCounts.attention} 条，已答复 ${answeredAttentionCount} 条）`"
          >
            待决 {{ pendingAttentionCount }}
          </span>
          <span v-if="replies.length" class="cq-chip cq-chip--muted">{{ replies.length }} 条</span>
          <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="repliesLoading" @click="loadReplies">
            <Icon name="refresh" :size="13" /> 刷新回复
          </button>
        </template>

        <div v-if="repliesError" class="cq-banner cq-banner--bad">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            {{ repliesError }}
            <div class="cq-faint">
              <code>replies.jsonl</code> 还没生成时后端返回空列表（不是错误）；这里失败通常是后端未启动，
              或该端点尚未部署（旧版本 404）。
            </div>
          </div>
          <button class="ui-btn ui-btn--sm" @click="loadReplies">重试</button>
        </div>

        <!-- 人工作答读失败：只影响「已答复」状态的显示，不影响结论列表 -->
        <div v-if="humanError" class="cq-banner cq-banner--warn">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">「已答复」状态没读到</div>
            {{ humanError }}
            <div class="cq-faint">
              不影响结论列表与待决展示；后端升级到含
              <code>GET /api/company/replies/human</code> 的版本后即可恢复已答复记录。
            </div>
          </div>
          <button class="ui-btn ui-btn--sm" :disabled="humanLoading" @click="loadHumanReplies">
            {{ humanLoading ? '读取中…' : '重试' }}
          </button>
        </div>

        <!-- 类型筛选：客户端过滤（数据量小，点击即时生效；计数=已加载窗口内） -->
        <div v-if="replies.length" class="cq-reply-filters" role="group" aria-label="按回复类型筛选">
          <button
            v-for="f in REPLY_FILTERS"
            :key="f.value"
            type="button"
            class="cq-reply-filter"
            :class="{ 'is-active': replyKindFilter === f.value }"
            :aria-pressed="replyKindFilter === f.value"
            @click="setReplyKindFilter(f.value)"
          >
            {{ f.label }}
            <span class="cq-reply-filter__count">{{ replyKindCounts[f.value] }}</span>
          </button>
          <span
            v-if="replyKindCounts.attention"
            class="cq-faint cq-reply-filters__hint"
            :class="{ 'cq-reply-filters__hint--done': !pendingAttentionCount }"
          >
            <template v-if="pendingAttentionCount">其中 {{ pendingAttentionCount }} 条未答复</template>
            <template v-else>窗口内的待决已全部答复</template>
          </span>
        </div>

        <Skeleton v-if="repliesLoading && !replies.length" />
        <div v-if="filteredReplies.length" class="cq-replies">
          <article
            v-for="r in filteredReplies"
            :key="r.id"
            class="cq-reply"
            :class="{
              'cq-reply--attention': r.kind === 'attention',
              'is-answered': r.kind === 'attention' && !!answerOf(r),
            }"
          >
            <div class="cq-reply__head">
              <span class="cq-reply__time" :title="fmtTime(r.at)">{{ fmtRelTime(r.at) }}</span>
              <span
                class="cq-chip cq-reply__kind"
                :class="replyKindClass(r.kind)"
                :title="`kind: ${r.kind}${r.kind === 'attention' ? '（待决，需人处理）' : ''}`"
              >
                {{ replyKindLabel(r.kind) }}
              </span>
              <span class="cq-chip" :class="`cq-chip--${replySourceTone(r.source)}`" :title="`来源：${r.source}`">
                {{ replySourceLabel(r.source) }}
              </span>
              <span class="cq-reply__conv" :title="r.thread || r.conversation">{{ r.conversation || '—' }}</span>
              <span v-if="r.ticket_id" class="cq-reply__ticket" :title="`ticket_id: ${r.ticket_id}`">
                {{ r.ticket_id }}
              </span>
              <span v-if="r.role" class="cq-chip" :class="`cq-chip--${replyRoleTone(r.role)}`" :title="`role: ${r.role}`">
                {{ replyRoleLabel(r.role) }}
              </span>
            </div>
            <div class="cq-reply__text" :title="r.text">{{ r.text }}</div>

            <!-- 已答复：绿色徽标 + 答复引用（2 行截断，title 全文）+ 时间 -->
            <div v-if="answerOf(r)" class="cq-reply__answer">
              <div class="cq-reply__answer-head">
                <span class="cq-chip cq-chip--ok">已答复</span>
                <span class="cq-reply__time" :title="fmtLocalTime(answerOf(r)?.at)">
                  答复于 {{ fmtRelTime(answerOf(r)?.at) }}
                </span>
                <span v-if="answerOf(r)?.sender_name || answerOf(r)?.sender" class="cq-faint">
                  {{ answerOf(r)?.sender_name || answerOf(r)?.sender }}
                </span>
              </div>
              <div class="cq-reply__answer-text" :title="answerOf(r)?.text">{{ answerOf(r)?.text }}</div>
            </div>

            <!-- 待决且未答复：答复按钮 → 内联表单（同一待决只能答复一次） -->
            <template v-else-if="r.kind === 'attention'">
              <div class="cq-reply__act">
                <button
                  v-if="answeringId !== r.id"
                  type="button"
                  class="ui-btn ui-btn--sm"
                  :disabled="humanLoading || sending"
                  :title="humanLoading ? '正在读取已答复状态…' : '答复这条待决（写入人机会话，不会直接下单）'"
                  @click="openAnswer(r)"
                >
                  <Icon name="chat" :size="13" /> 答复
                </button>
                <span v-else class="cq-faint">答复会作为人消息写回会话，由公司继续处理</span>
              </div>

              <form v-if="answeringId === r.id" class="cq-answer-form" @submit.prevent="submitAnswer(r)">
                <label class="cq-label" :for="`cq-answer-${r.id}`">
                  答复「{{ r.conversation || '该待决' }}」
                </label>
                <textarea
                  :id="`cq-answer-${r.id}`"
                  :ref="setAnswerInput"
                  v-model="drafts[r.id]"
                  class="ui-textarea cq-answer-form__textarea"
                  rows="3"
                  :placeholder="ANSWER_PLACEHOLDER"
                  :disabled="sending"
                  @keydown.ctrl.enter.prevent="submitAnswer(r)"
                />
                <div class="cq-answer-form__foot">
                  <button type="submit" class="ui-btn ui-btn--primary ui-btn--sm" :disabled="!canSend">
                    {{ sending ? '发送中…' : '发送' }}
                  </button>
                  <button
                    type="button"
                    class="ui-btn ui-btn--ghost ui-btn--sm"
                    :disabled="sending"
                    @click="cancelAnswer(r)"
                  >
                    取消
                  </button>
                  <span class="cq-answer-form__hint">Ctrl+Enter 发送</span>
                  <span
                    class="cq-answer-form__count"
                    :class="{ 'is-over': draftText(r.id).length > ANSWER_MAX }"
                  >{{ draftText(r.id).length }} / {{ ANSWER_MAX }}</span>
                </div>
                <div v-if="draftText(r.id).length > ANSWER_MAX" class="cq-hint cq-answer-form__over">
                  超出 {{ draftText(r.id).length - ANSWER_MAX }} 字，发送已禁用
                </div>
                <div v-if="answerError" class="cq-err" role="alert">{{ answerError }}</div>
                <div class="cq-hint">答复写入人机会话；不构成下单或审批，实盘意向仍到「交易」页人审。</div>
              </form>
            </template>
          </article>
        </div>
        <EmptyState
          v-else-if="!repliesLoading && !repliesError && replies.length"
          :message="replyFilteredEmptyText"
        >
          <template #action>
            <button class="ui-btn ui-btn--sm" @click="setReplyKindFilter('all')">查看全部</button>
          </template>
        </EmptyState>
        <EmptyState
          v-else-if="!repliesLoading && !repliesError"
          message="部门 agent 的结论会回流到这里（需 Source Channel 已启用）；「待决」会带答复入口，答复写回人机会话"
        />

        <div v-if="repliesPath" class="cq-faint cq-mono" style="margin-top: var(--sp-2)">
          来源文件：{{ repliesPath }}
        </div>
      </SectionCard>
    </template>
  </div>
</template>

<style scoped>
.guide { display: flex; flex-direction: column; gap: 6px; align-items: center; }
.guide__step { margin: 0; font-size: var(--fs-sm); color: var(--text-sub); }
.guide code {
  padding: 1px 5px;
  border-radius: var(--radius-sm);
  background: var(--bg-overlay);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
}
</style>
