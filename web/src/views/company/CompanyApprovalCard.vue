<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import Icon from '@/components/Icon.vue'
import { useToastStore } from '@/stores/toast'
import { postCompanyHumanReply, writeErrorDetails } from '@/api/company'
import type { CompanyHumanReply, CompanyReply } from '@/api/company'
import {
  errCode,
  errHttp,
  errLabel,
  errText,
  fmtLocalTime,
  fmtRelTime,
  fmtTime,
  replyKindClass,
  replyKindLabel,
  replyRoleLabel,
  replyRoleTone,
  replySourceLabel,
  replySourceTone,
} from './shared'
import './company-rail.css'

/**
 * 待决审批卡片（P12「对话优先公司驾驶舱」）。
 *
 * 两个使用场景共用同一份实现：
 * - `CompanyRail` 右栏「待你决定」列表（compact）；
 * - `AiTab` 聊天流内联渲染（父组件传入 `reply`，可选传 `answered`）。
 *
 * 契约（受控组件）：
 * - props `reply` 必填；`answered` 由父组件给出**服务端最新**的人工作答（`reply_to` 命中），
 *   卡片自身不持久化已答复状态，只在本次提交成功后做本地展示；
 * - props `compact` 只影响密度，不影响交互；
 * - emit `submitted({replyTo,text})`：仅在 POST 成功后触发。父组件据此把该条从待决列表移除；
 *   409（已答复）不 emit —— 那不是本次提交成功，卡片改为展示后端返回的已有答复。
 *
 * 与 `OverviewTab.vue` 的 P6-1 口径一致：`postCompanyHumanReply({reply_to,text})`，
 * 桌面通道头由 api 层固定附带；答复写回人机会话，**不构成下单或审批**。
 * 正文上限按本卡片契约收紧到 2000 字（后端允许更长，这里只做前端提示与禁用）。
 */
const props = defineProps<{
  reply: CompanyReply
  /** 服务端已存在的人工作答（最新一条）；null/缺省 = 未答复 */
  answered?: CompanyHumanReply | null
  /** 紧凑排版（右栏 / 窄容器）；默认 3 行截断不变 */
  compact?: boolean
}>()

const emit = defineEmits<{
  submitted: [result: { replyTo: string; text: string }]
}>()

const toast = useToastStore()

/** 答复正文上限（前端校验；最终以后端为准） */
const ANSWER_MAX = 2000
/** 内联表单 placeholder：引导"决定 + 依据"，避免只写一句"好的"（与总览同一文案） */
const ANSWER_PLACEHOLDER =
  '写明你的决定/依据，例如：按真实纸面簿处置，明日开盘卖出全部并暂停新开仓'

/** 表单 label/textarea 的唯一 id（同一页面可有多张卡片；useId 由 Vue 保证唯一） */
const fieldId = `cq-approval-${useId()}-text`

const draft = ref('')
const formOpen = ref(false)
const sending = ref(false)
const error = ref('')
const expanded = ref(false)
/** 本次提交成功（或 409 拿到已有答复）后的本地展示；props.answered 优先 */
const localAnswered = ref<CompanyHumanReply | null>(null)
const textareaEl = ref<HTMLTextAreaElement | null>(null)
/** 正文是否真的超过 3 行（用渲染后的 scrollHeight 判断，避免字符数启发式误判） */
const textEl = ref<HTMLElement | null>(null)
const overflowing = ref(false)
let textObserver: ResizeObserver | null = null

const answer = computed<CompanyHumanReply | null>(() => props.answered ?? localAnswered.value)
/** 只有「待决 + 未答复」才允许提交；已答复展示原文，不可再提交 */
const canAnswer = computed(() => props.reply.kind === 'attention' && !answer.value)
/** 无障碍标签：类型 + 会话（未答复时才是「待决」） */
const cardLabel = computed(
  () => `${replyKindLabel(props.reply.kind)}：${props.reply.conversation || props.reply.id}`,
)
const trimmed = computed(() => draft.value.trim())
const tooLong = computed(() => draft.value.length > ANSWER_MAX)
const canSend = computed(() => !sending.value && trimmed.value.length > 0 && !tooLong.value)

/** 收起状态量一次：滚动高度 > 可见高度 → 被 3 行截断，才显示「展开全文」 */
function measureOverflow() {
  const el = textEl.value
  if (!el || expanded.value) return
  overflowing.value = el.scrollHeight > el.clientHeight + 1
}

onMounted(() => {
  void nextTick(measureOverflow)
  if (typeof ResizeObserver !== 'undefined' && textEl.value) {
    textObserver = new ResizeObserver(() => measureOverflow())
    textObserver.observe(textEl.value)
  }
})

onBeforeUnmount(() => {
  textObserver?.disconnect()
  textObserver = null
})

watch(expanded, (value) => {
  // 展开时容器不再限高，量不出"是否原可展开"；收起来后再量
  if (!value) void nextTick(measureOverflow)
})

/**
 * 后端返回的一行人工作答 → `CompanyHumanReply`（与总览的防御性归一一致）。
 *
 * 形状不对（缺 id / text / reply_to）→ null，调用方退回"刷新 GET"或本地合成一条。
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

/** POST 成功但返回行残缺时的兜底展示（内容就是用户刚写的，不丢） */
function localReplyOf(text: string): CompanyHumanReply {
  return {
    id: `local-${Date.now()}`,
    at: new Date().toISOString(),
    conversation: props.reply.conversation,
    thread: props.reply.thread,
    text,
    sender: 'desktop',
    sender_name: '公司驾驶舱',
    reply_to: props.reply.id,
    ticket_id: props.reply.ticket_id,
  }
}

/** 失败 → 可读文案（区分通道 / 不是待决 / 未知回复 / 正文 / 网络 / 端点未部署） */
function answerProblem(e: unknown, textLength: number): string {
  const code = errCode(e)
  if (code === 'network') {
    return '网络错误：连不上后端，答复没有发送出去（确认后端已启动后重试）'
  }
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
      return '找不到这条待决回复（可能已被清理），请刷新后重试'
    }
    if (/missing_conversation/i.test(hay)) {
      return '原回复缺少会话信息，无法写回人机会话（后端数据问题；可刷新后重试）'
    }
    if (/text|长度|字符|内容|空/i.test(hay)) {
      return `答复内容不合法：需 1–${ANSWER_MAX} 字且不能只有空白（当前 ${textLength} 字）`
    }
    return `答复内容不合法：${errLabel(e)}`
  }
  return `发送失败：${errLabel(e)}`
}

async function openForm() {
  if (!canAnswer.value || sending.value) return
  error.value = ''
  formOpen.value = true
  await nextTick()
  textareaEl.value?.focus()
}

function cancel() {
  if (sending.value) return
  formOpen.value = false
  error.value = ''
  draft.value = ''
}

async function submit() {
  if (!canAnswer.value || sending.value) return
  const text = trimmed.value
  if (!text) {
    error.value = '请先写明答复内容（不能只有空白）'
    return
  }
  if (text.length > ANSWER_MAX) {
    error.value = `答复最长 ${ANSWER_MAX} 字，当前 ${text.length} 字`
    return
  }
  sending.value = true
  error.value = ''
  try {
    const resp = await postCompanyHumanReply({ reply_to: props.reply.id, text })
    localAnswered.value = humanReplyFrom(resp.item, props.reply.id) ?? localReplyOf(text)
    formOpen.value = false
    draft.value = ''
    // 成功提示由父级决定（右栏/聊天内联各有一次 toast；卡片只负责 emit 与已答复展示）
    emit('submitted', { replyTo: props.reply.id, text })
  } catch (e) {
    if (errCode(e) === 'company_already_answered') {
      // 409 的 details.item 就是已有答复：先本地展示（GET 失败也不至于空着）
      const existing = humanReplyFrom(writeErrorDetails(e)?.item, props.reply.id)
      if (existing) {
        localAnswered.value = existing
        formOpen.value = false
        draft.value = ''
        error.value = ''
        toast.info('该问题已被答复过，已显示已有答复')
      } else {
        error.value =
          '该问题已被答复过（可能来自另一个窗口或客户端），但已有答复暂时没读到；请刷新后重试'
        toast.error(error.value)
      }
      return
    }
    error.value = answerProblem(e, text.length)
    toast.error(error.value)
  } finally {
    sending.value = false
  }
}

/** 同一实例被复用到另一条回复时复位（防御性；正常 v-for key 会重建实例） */
watch(
  () => props.reply.id,
  () => {
    draft.value = ''
    formOpen.value = false
    error.value = ''
    expanded.value = false
    overflowing.value = false
    localAnswered.value = null
    void nextTick(measureOverflow)
  },
)

/** 同一条回复的正文被替换（例如重新拉取后改写）：重新判一次截断 */
watch(
  () => props.reply.text,
  () => {
    expanded.value = false
    overflowing.value = false
    void nextTick(measureOverflow)
  },
)

/** 父组件读到了"已答复"（别的窗口/刷新）：收起表单，避免重复提交 */
watch(
  () => props.answered,
  (next) => {
    if (!next) return
    formOpen.value = false
    draft.value = ''
    error.value = ''
  },
)
</script>

<template>
  <article
    class="cq-approval-card"
    :class="{
      'cq-approval-card--compact': compact,
      'is-answered': !!answer,
      'is-static': reply.kind !== 'attention' && !answer,
      'is-sending': sending,
    }"
    :aria-label="cardLabel"
    :aria-busy="sending || undefined"
    :data-reply-id="reply.id"
  >
    <header class="cq-approval-card__head">
      <span class="cq-chip cq-approval-card__kind" :class="replyKindClass(reply.kind)">
        {{ replyKindLabel(reply.kind) }}
      </span>
      <span class="cq-approval-card__conv" :title="reply.thread || reply.conversation">
        {{ reply.conversation || '—' }}
      </span>
      <span
        v-if="reply.ticket_id"
        class="cq-approval-card__ticket"
        :title="`ticket_id: ${reply.ticket_id}`"
      >
        {{ reply.ticket_id }}
      </span>
      <span
        v-if="reply.role"
        class="cq-chip"
        :class="`cq-chip--${replyRoleTone(reply.role)}`"
        :title="`role: ${reply.role}`"
      >
        {{ replyRoleLabel(reply.role) }}
      </span>
      <span
        v-if="reply.source"
        class="cq-chip"
        :class="`cq-chip--${replySourceTone(reply.source)}`"
        :title="`来源：${reply.source}`"
      >
        {{ replySourceLabel(reply.source) }}
      </span>
      <time class="cq-approval-card__time" :datetime="reply.at" :title="fmtTime(reply.at)">
        {{ fmtRelTime(reply.at) }}
      </time>
    </header>

    <p
      ref="textEl"
      class="cq-approval-card__text"
      :class="{ 'is-clamped': !expanded }"
    >
      {{ reply.text }}
    </p>
    <button
      v-if="overflowing"
      type="button"
      class="cq-approval-card__toggle"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      {{ expanded ? '收起' : '展开全文' }}
    </button>

    <!-- 已答复：展示答复原文与状态，不再提供提交入口 -->
    <div v-if="answer" class="cq-approval-card__answer">
      <div class="cq-approval-card__answer-head">
        <span class="cq-chip cq-chip--ok">已答复</span>
        <span class="cq-approval-card__at" :title="fmtLocalTime(answer?.at)">
          答复于 {{ fmtRelTime(answer?.at) }}
        </span>
        <span v-if="answer?.sender_name || answer?.sender" class="cq-approval-card__hint">
          {{ answer?.sender_name || answer?.sender }}
        </span>
      </div>
      <p class="cq-approval-card__answer-text" :title="answer?.text">{{ answer?.text }}</p>
    </div>

    <!-- 待决且未答复：卡片内直接作答 -->
    <template v-else-if="canAnswer">
      <div v-if="!formOpen" class="cq-approval-card__act">
        <button type="button" class="ui-btn ui-btn--primary ui-btn--sm" @click="openForm">
          <Icon name="chat" :size="13" /> 答复
        </button>
        <span class="cq-approval-card__hint">
          直接在本卡片作答；答复写回人机会话，不构成下单或审批
        </span>
      </div>

      <form v-else class="cq-approval-card__form" @submit.prevent="submit">
        <label class="cq-approval-card__label" :for="fieldId">
          答复「{{ reply.conversation || '该待决' }}」
        </label>
        <textarea
          :id="fieldId"
          ref="textareaEl"
          v-model="draft"
          class="ui-textarea cq-approval-card__textarea"
          rows="3"
          :placeholder="ANSWER_PLACEHOLDER"
          :disabled="sending"
          :aria-invalid="tooLong ? 'true' : undefined"
          @keydown.ctrl.enter.prevent="submit"
          @keydown.esc.prevent="cancel"
        />
        <div class="cq-approval-card__foot">
          <button type="submit" class="ui-btn ui-btn--primary ui-btn--sm" :disabled="!canSend">
            {{ sending ? '发送中…' : '发送' }}
          </button>
          <button
            type="button"
            class="ui-btn ui-btn--ghost ui-btn--sm"
            :disabled="sending"
            @click="cancel"
          >
            取消
          </button>
          <span class="cq-approval-card__foot-hint">Ctrl+Enter 发送</span>
          <span class="cq-approval-card__count" :class="{ 'is-over': tooLong }">
            {{ draft.length }} / {{ ANSWER_MAX }}
          </span>
        </div>
        <p v-if="tooLong" class="cq-approval-card__over" role="alert">
          超出 {{ draft.length - ANSWER_MAX }} 字，发送已禁用
        </p>
        <p v-if="error" class="cq-err cq-approval-card__error" role="alert">{{ error }}</p>
        <p class="cq-approval-card__hint">
          答复写入人机会话；不构成下单或审批，实盘意向仍到「交易」页人审。
        </p>
      </form>
    </template>

    <p v-else class="cq-approval-card__hint">该回复不是「待决」，无需答复。</p>
  </article>
</template>
