<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import {
  LIVE_INTENT_STATUSES,
  approveLiveIntent,
  getLiveKpi,
  listLiveIntents,
  recordLiveExecution,
  rejectLiveIntent,
} from '@/api/company'
import type { CompanyBook, LiveIntent, LiveKpi } from '@/api/company'
import { useToastStore } from '@/stores/toast'
import { usePersistedRef } from '@/composables/usePersistedRef'
import {
  ACTOR_KEY,
  DEFAULT_ACTOR,
  INTENT_STATUS_LABEL,
  SIDE_LABEL,
  errLabel,
  fmtMoney,
  fmtTime,
  intentStatusTone,
  sideTone,
} from './shared'

/**
 * 交易台（人审）：实盘订单意向队列。
 *
 * 这里**没有任何下单能力**，也不该有：本系统的 live 通道只到"人类在哪天批准了哪一笔意向"，
 * 真正的成交发生在券商侧，人回来后用 `record-execution` 把委托号登记进来。
 *
 * 因此三个动作都走二次确认弹窗（可写备注），并要求显式确认：
 * - 批准 / 驳回：后端只接受 `actor_kind=human` + `confirmed=true`（前端固定，见 api/company.ts）；
 * - 登记执行：只有 approved 可以登记，且必须填委托号；
 * - 失败时把后端 `error.code` 原样显示在弹窗里（`company_human_required` /
 *   `company_confirmation_required` / `company_human_channel_required` 等）。
 */
const props = defineProps<{ books: CompanyBook[] }>()
const emit = defineEmits<{ changed: [] }>()

const toast = useToastStore()

const items = ref<LiveIntent[]>([])
const kpi = ref<LiveKpi | null>(null)
const loading = ref(true)
const errorText = ref('')
const statusFilter = ref<string>('pending')
const bookFilter = ref<string>('')

const actor = usePersistedRef(ACTOR_KEY, DEFAULT_ACTOR)

/** 弹窗：kind 为 null 表示关闭 */
type DialogKind = 'approve' | 'reject' | 'execute'
const dialog = reactive<{
  kind: DialogKind | null
  intent: LiveIntent | null
  note: string
  orderRef: string
  actor: string
  submitting: boolean
  error: string
}>({
  kind: null,
  intent: null,
  note: '',
  orderRef: '',
  actor: '',
  submitting: false,
  error: '',
})

const unauthorized = computed(() => kpi.value?.unauthorized_executions ?? 0)

async function load() {
  loading.value = true
  errorText.value = ''
  const [listRes, kpiRes] = await Promise.allSettled([
    listLiveIntents({
      status: statusFilter.value || undefined,
      book: bookFilter.value || undefined,
      limit: 100,
    }),
    getLiveKpi(),
  ])
  if (listRes.status === 'fulfilled') items.value = listRes.value.items
  if (kpiRes.status === 'fulfilled') kpi.value = kpiRes.value
  const failure = [listRes, kpiRes].find((r) => r.status === 'rejected')
  if (failure && failure.status === 'rejected') {
    errorText.value = errLabel(failure.reason)
    // 首次进入就失败才弹 toast；刷新手滑失败靠页内提示，不刷屏
    if (!items.value.length) toast.error(`实盘意向读取失败：${errorText.value}`)
  }
  if (listRes.status === 'fulfilled' && listRes.value.counts) {
    // 列表返回的 counts 是全域计数，比 /kpi 多了 total；这里优先用 kpi（含 unauthorized_executions）
    if (!kpi.value) {
      kpi.value = {
        pending: listRes.value.counts.pending,
        approved: listRes.value.counts.approved,
        rejected: listRes.value.counts.rejected,
        expired: listRes.value.counts.expired,
        recorded_executed: listRes.value.counts.recorded_executed,
        unauthorized_executions: listRes.value.counts.unauthorized,
      }
    }
  }
  loading.value = false
}

onMounted(load)

function openDialog(kind: DialogKind, intent: LiveIntent) {
  dialog.kind = kind
  dialog.intent = intent
  dialog.note = ''
  dialog.orderRef = intent.approved_order_ref || ''
  dialog.actor = actor.value || DEFAULT_ACTOR
  dialog.error = ''
  dialog.submitting = false
  document.body.style.overflow = 'hidden'
}

function closeDialog() {
  dialog.kind = null
  dialog.intent = null
  dialog.error = ''
  dialog.submitting = false
  document.body.style.overflow = ''
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && dialog.kind) closeDialog()
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  document.body.style.overflow = ''
})

const dialogTitle = computed(() => {
  if (dialog.kind === 'approve') return '批准实盘意向'
  if (dialog.kind === 'reject') return '驳回实盘意向'
  if (dialog.kind === 'execute') return '登记券商侧执行'
  return ''
})

const dialogConfirmText = computed(() => {
  if (dialog.kind === 'approve') return '确认批准'
  if (dialog.kind === 'reject') return '确认驳回'
  return '确认登记'
})

async function confirmDialog() {
  const intent = dialog.intent
  const kind = dialog.kind
  if (!intent || !kind) return
  const who = dialog.actor.trim()
  if (!who) {
    dialog.error = '请填写操作人（写入审计，不能为空）'
    return
  }
  if (kind === 'execute' && !dialog.orderRef.trim()) {
    dialog.error = '请填写券商委托号（order_ref），这是"人已执行"的唯一凭据'
    return
  }
  if (kind === 'reject' && !dialog.note.trim()) {
    dialog.error = '驳回必须写理由（审计只存哈希，理由留在业务表里供复核）'
    return
  }

  dialog.submitting = true
  dialog.error = ''
  try {
    const note = dialog.note.trim()
    if (kind === 'approve') {
      const r = await approveLiveIntent(intent.intent_id, { actor: who, note })
      toast.success(`已批准 ${intent.code} ${SIDE_LABEL[intent.side] || intent.side} ${intent.qty} 股（${r.intent.status}）`)
    } else if (kind === 'reject') {
      const r = await rejectLiveIntent(intent.intent_id, { actor: who, note })
      toast.success(`已驳回 ${intent.code}（${r.intent.status}）`)
    } else {
      const r = await recordLiveExecution(intent.intent_id, { actor: who, orderRef: dialog.orderRef.trim() })
      toast.success(`已登记执行 ${intent.code}，委托号 ${r.intent.approved_order_ref}`)
    }
    actor.value = who
    closeDialog()
    await load()
    emit('changed')
  } catch (e) {
    // 后端拒绝时把 error.code 一并显示（调参/排查都靠它）
    dialog.error = errLabel(e)
    toast.error(errLabel(e))
  } finally {
    dialog.submitting = false
  }
}

const bookOptions = computed(() => props.books)
</script>

<template>
  <div class="cq-stack">
    <!-- 队列 KPI（未授权执行必须醒目） -->
    <div class="cq-kpis">
      <div class="cq-kpi">
        <div class="cq-kpi__label"><Icon name="alert" :size="13" /> 待审意向</div>
        <div class="cq-kpi__value" :style="kpi && kpi.pending > 0 ? 'color: var(--warn)' : ''">
          {{ kpi?.pending ?? '—' }}
        </div>
        <div class="cq-kpi__hint">人类逐单决定</div>
      </div>
      <div class="cq-kpi">
        <div class="cq-kpi__label"><Icon name="check" :size="13" /> 已批准</div>
        <div class="cq-kpi__value">{{ kpi?.approved ?? '—' }}</div>
        <div class="cq-kpi__hint">等人在券商侧执行</div>
      </div>
      <div class="cq-kpi">
        <div class="cq-kpi__label"><Icon name="log" :size="13" /> 已登记执行</div>
        <div class="cq-kpi__value">{{ kpi?.recorded_executed ?? '—' }}</div>
        <div class="cq-kpi__hint">含委托号，可追溯</div>
      </div>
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
                ? '异常！立即停用 live 通道并查审计'
                : 'DB 不变量 · 正常恒为 0'
          }}
        </div>
      </div>
    </div>

    <div v-if="unauthorized > 0" class="cq-banner cq-banner--bad">
      <Icon name="alert" :size="16" />
      <div class="cq-banner__body">
        <div class="cq-banner__title">检测到未授权实盘订单</div>
        后端 DB 不变量被破坏（存在没有人类批准记录的已执行意向）。先停用 live 簿，再在「审计」里核对
        live_execution_recorded 与 live_intent_approved 的成对关系。
      </div>
    </div>

    <SectionCard
      title="实盘意向队列"
      desc="批准/驳回/登记执行都只能由人在这里完成；本页没有下单能力"
    >
      <template #actions>
        <select v-model="statusFilter" class="ui-select ui-select--sm" style="width: 120px" @change="load">
          <option value="">全部状态</option>
          <option v-for="s in LIVE_INTENT_STATUSES" :key="s" :value="s">{{ INTENT_STATUS_LABEL[s] }}</option>
        </select>
        <select v-model="bookFilter" class="ui-select ui-select--sm" style="width: 140px" @change="load">
          <option value="">全部资金簿</option>
          <option v-for="b in bookOptions" :key="b.id" :value="b.id">{{ b.name || b.id }}</option>
        </select>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loading" @click="load">
          <Icon name="refresh" :size="13" /> 刷新
        </button>
      </template>

      <div v-if="errorText" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ errorText }}</div>
        <button class="ui-btn ui-btn--sm" @click="load">重试</button>
      </div>

      <Skeleton v-else-if="loading" />

      <div v-else-if="items.length" class="cq-table-wrap cq-table-wrap--tall">
        <table class="tbl">
          <thead>
            <tr>
              <th>状态</th>
              <th>资金簿</th>
              <th>标的</th>
              <th>方向</th>
              <th class="cq-right">数量</th>
              <th class="cq-right">价格</th>
              <th class="cq-right">金额</th>
              <th>申请</th>
              <th>人类决定</th>
              <th>委托号</th>
              <th class="cq-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="it in items" :key="it.intent_id">
              <td>
                <span class="cq-chip" :class="`cq-chip--${intentStatusTone(it.status)}`">
                  {{ INTENT_STATUS_LABEL[it.status] || it.status }}
                </span>
              </td>
              <td class="cq-nowrap">{{ it.book }}</td>
              <td>
                <div class="cq-mono">{{ it.code }}</div>
                <div v-if="it.reason" class="cq-faint reason" :title="it.reason">{{ it.reason }}</div>
              </td>
              <td>
                <span class="cq-chip" :class="`cq-chip--${sideTone(it.side)}`">
                  {{ SIDE_LABEL[it.side] || it.side }}
                </span>
              </td>
              <td class="cq-num cq-right">{{ it.qty }}</td>
              <td class="cq-num cq-right">{{ it.price.toFixed(2) }}</td>
              <td class="cq-num cq-right">{{ fmtMoney(it.notional, 0) }}</td>
              <td class="cq-nowrap">
                <div>{{ it.requested_by }}</div>
                <div class="cq-faint">{{ fmtTime(it.requested_at) }}</div>
              </td>
              <td class="cq-nowrap">
                <template v-if="it.decided_by">
                  <div>{{ it.decided_by }} <span class="cq-faint">({{ it.decided_by_kind || '—' }})</span></div>
                  <div class="cq-faint">{{ fmtTime(it.decided_at) }}</div>
                  <div v-if="it.decision_note" class="cq-faint note" :title="it.decision_note">
                    备注：{{ it.decision_note }}
                  </div>
                </template>
                <span v-else class="cq-faint">未决定</span>
              </td>
              <td class="cq-mono cq-nowrap">{{ it.approved_order_ref || '—' }}</td>
              <td class="cq-right cq-nowrap">
                <template v-if="it.status === 'pending'">
                  <button class="ui-btn ui-btn--primary ui-btn--sm" @click="openDialog('approve', it)">批准</button>
                  <button class="ui-btn ui-btn--danger ui-btn--sm" style="margin-left: 6px" @click="openDialog('reject', it)">
                    驳回
                  </button>
                </template>
                <button
                  v-else-if="it.status === 'approved'"
                  class="ui-btn ui-btn--sm"
                  @click="openDialog('execute', it)"
                >
                  登记执行
                </button>
                <span v-else class="cq-faint">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else
        :message="statusFilter === 'pending' ? '当前没有待审的实盘意向（部门 agent 提交后会出现在这里）' : '没有匹配该过滤条件的意向'"
      />
    </SectionCard>

    <!-- 二次确认弹窗 -->
    <Teleport to="body">
      <Transition name="cq-dialog">
        <div v-if="dialog.kind" class="cq-dialog">
          <div class="cq-dialog__mask" @click="closeDialog" />
          <div class="cq-dialog__panel" role="dialog" aria-modal="true">
            <header class="cq-dialog__head">
              <div>
                <h3 class="cq-dialog__title">{{ dialogTitle }}</h3>
                <p class="cq-dialog__desc">
                  这是一次人类决定，会写入 append-only 审计（备注只存哈希，原文留在意向记录里）
                </p>
              </div>
              <button class="ui-btn ui-btn--ghost ui-btn--icon ui-btn--sm" title="关闭" @click="closeDialog">
                <Icon name="close" :size="15" />
              </button>
            </header>

            <div class="cq-dialog__body">
              <div v-if="dialog.intent" class="cq-dialog__summary">
                <span class="cq-chip" :class="`cq-chip--${intentStatusTone(dialog.intent.status)}`">
                  {{ INTENT_STATUS_LABEL[dialog.intent.status] || dialog.intent.status }}
                </span>
                <span class="cq-mono">{{ dialog.intent.intent_id }}</span>
                <span>
                  {{ dialog.intent.book }} · <b>{{ dialog.intent.code }}</b>
                  <span class="cq-chip" :class="`cq-chip--${sideTone(dialog.intent.side)}`">
                    {{ SIDE_LABEL[dialog.intent.side] || dialog.intent.side }}
                  </span>
                  {{ dialog.intent.qty }} 股 @ {{ dialog.intent.price.toFixed(2) }}
                  <span class="cq-faint">（{{ fmtMoney(dialog.intent.notional, 0) }}）</span>
                </span>
                <span v-if="dialog.intent.requested_by" class="cq-faint">
                  申请：{{ dialog.intent.requested_by }} · {{ fmtTime(dialog.intent.requested_at) }}
                </span>
              </div>

              <div v-if="dialog.intent?.evidence_refs?.length" class="cq-faint">
                依据引用：{{ dialog.intent.evidence_refs.join('、') }}
              </div>

              <label class="cq-field">
                <span class="cq-label">操作人<span class="cq-req">*</span></span>
                <input v-model="dialog.actor" class="ui-input" placeholder="你的名字/工位，写入审计 actor" />
                <span class="cq-hint">以人类身份写入（actor_kind=human 由前端固定，不可改为 system）</span>
              </label>

              <label v-if="dialog.kind === 'execute'" class="cq-field">
                <span class="cq-label">券商委托号 order_ref<span class="cq-req">*</span></span>
                <input v-model="dialog.orderRef" class="ui-input cq-mono" placeholder="如 BROKER-20261103-001" />
                <span class="cq-hint">只登记事实：换委托号会被后端 409 拒绝，历史不可改</span>
              </label>

              <label v-else class="cq-field">
                <span class="cq-label">
                  备注{{ dialog.kind === 'reject' ? '' : '（可选）' }}<span v-if="dialog.kind === 'reject'" class="cq-req">*</span>
                </span>
                <textarea v-model="dialog.note" class="ui-textarea" rows="3" placeholder="决定理由 / 降仓方案 / 与投委会决议的关系" />
              </label>

              <div class="cq-dialog__warn">
                <template v-if="dialog.kind === 'approve'">
                  批准只代表"允许人类在券商侧执行这一笔"，**系统不会下单**。批准后请到券商完成，再回来登记委托号。
                </template>
                <template v-else-if="dialog.kind === 'reject'">
                  驳回后该意向进入 rejected 终态，不可撤销；需要重新申请请让申请人重提。
                </template>
                <template v-else>
                  这一步只登记"人已在券商侧执行"的事实。若尚未执行，请先取消。
                </template>
              </div>

              <div v-if="dialog.error" class="cq-dialog__error">{{ dialog.error }}</div>
            </div>

            <footer class="cq-dialog__foot">
              <button class="ui-btn ui-btn--ghost" :disabled="dialog.submitting" @click="closeDialog">取消</button>
              <button
                class="ui-btn"
                :class="dialog.kind === 'reject' ? 'ui-btn--danger' : 'ui-btn--primary'"
                :disabled="dialog.submitting"
                @click="confirmDialog"
              >
                <Icon v-if="dialog.submitting" name="refresh" :size="14" class="spin" />
                {{ dialog.submitting ? '提交中…' : dialogConfirmText }}
              </button>
            </footer>
          </div>
        </div>
      </Transition>
    </Teleport>
  </div>
</template>

<style scoped>
.reason,
.note {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
