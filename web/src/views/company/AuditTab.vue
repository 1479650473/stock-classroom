<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { listAudit, retractEvidence } from '@/api/company'
import type { AuditEntry } from '@/api/company'
import { useToastStore } from '@/stores/toast'
import { usePersistedRef } from '@/composables/usePersistedRef'
import {
  ACTOR_KEY,
  DEFAULT_ACTOR,
  actionLabel,
  errCode,
  errLabel,
  fmtTime,
  shortId,
} from './shared'

/**
 * 审计：append-only 哈希链（只读）+ 证据撤回入口。
 *
 * 两个刻意的限制要在 UI 上说清楚：
 * 1. 审计**只存 payload 的 sha256**，回读不到备注/理由原文 —— 想看原文要去业务对象（意向/证据）；
 * 2. 撤回不是删除：证据行保留、state→retracted，改结论的正确路径是"先撤回、再记录新版本"。
 */
const toast = useToastStore()
const emit = defineEmits<{ changed: [] }>()

const items = ref<AuditEntry[]>([])
const loading = ref(true)
const errorText = ref('')
const limit = ref(100)

const actor = usePersistedRef(ACTOR_KEY, DEFAULT_ACTOR)
const retract = reactive({ hypothesis: '', reason: '', saving: false, error: '' })

async function load() {
  loading.value = true
  errorText.value = ''
  try {
    const resp = await listAudit(limit.value)
    items.value = resp.items
  } catch (e) {
    errorText.value = errLabel(e)
    if (!items.value.length) toast.error(`审计读取失败：${errorText.value}`)
  } finally {
    loading.value = false
  }
}

onMounted(load)

/** 审计动作 → 色调（人审链用金色强调，撤回/失败用红，风控用黄） */
function actionTone(action: string): string {
  if (action === 'live_intent_approved' || action === 'live_execution_recorded') return 'gold'
  if (action === 'live_intent_rejected' || action === 'evidence_retracted' || action === 'shadow_day_failed') return 'bad'
  if (action === 'risk_event') return 'warn'
  if (action === 'live_intent_submitted' || action === 'committee_opened' || action === 'committee_vote_cast') {
    return 'info'
  }
  if (action.startsWith('evidence_') || action === 'committee_finalized') return 'ok'
  return 'muted'
}

async function doRetract() {
  retract.error = ''
  const hypothesis = retract.hypothesis.trim()
  const reason = retract.reason.trim()
  if (!hypothesis) {
    retract.error = '请填写要撤回的 hypothesis'
    return
  }
  if (!reason) {
    retract.error = '撤回必须写理由（会记入审计；原证据行保留但 state 变为 retracted）'
    return
  }
  if (!window.confirm(`确认撤回证据「${hypothesis}」？\n原行保留，state → retracted；此后可登记该 hypothesis 的新版本。`)) {
    return
  }
  retract.saving = true
  try {
    const resp = await retractEvidence(hypothesis, reason, actor.value.trim() || DEFAULT_ACTOR)
    if (resp.duplicate) {
      toast.info(`「${hypothesis}」已是撤回状态（幂等，未新增审计）`)
    } else {
      toast.success(`已撤回「${hypothesis}」（v${resp.evidence.version}）`)
    }
    retract.hypothesis = ''
    retract.reason = ''
    await load()
    emit('changed')
  } catch (e) {
    const code = errCode(e)
    retract.error =
      code === 'company_evidence_not_found'
        ? `${errLabel(e)} — 该 hypothesis 不存在，请核对拼写`
        : errLabel(e)
    toast.error(`撤回失败：${retract.error}`)
  } finally {
    retract.saving = false
  }
}
</script>

<template>
  <div class="cq-stack">
    <SectionCard
      title="审计链"
      desc="append-only + 哈希链：表上 UPDATE/DELETE 会被触发器拒绝；payload 只存 sha256"
    >
      <template #actions>
        <select v-model.number="limit" class="ui-select ui-select--sm" style="width: 120px" @change="load">
          <option :value="50">最近 50 条</option>
          <option :value="100">最近 100 条</option>
          <option :value="200">最近 200 条</option>
          <option :value="500">最近 500 条</option>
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
              <th class="cq-right">#</th>
              <th>时间</th>
              <th>动作</th>
              <th>操作人</th>
              <th>对象</th>
              <th>payload sha256</th>
              <th class="cq-right">字节</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="a in items" :key="a.audit_id">
              <td class="cq-right cq-num cq-faint">{{ a.audit_id }}</td>
              <td class="cq-nowrap">{{ fmtTime(a.ts) }}</td>
              <td class="cq-nowrap">
                <span class="cq-chip" :class="`cq-chip--${actionTone(a.action)}`">{{ actionLabel(a.action) }}</span>
                <div class="cq-faint cq-mono">{{ a.action }}</div>
              </td>
              <td class="cq-nowrap">{{ a.actor }}</td>
              <td>
                <div class="cq-faint">{{ a.object_type }}</div>
                <div class="cq-mono obj" :title="a.object_id">{{ shortId(a.object_id, 24) }}</div>
              </td>
              <td class="cq-mono cq-nowrap" :title="a.payload_sha256">{{ shortId(a.payload_sha256, 14) }}</td>
              <td class="cq-right cq-num">{{ a.payload_bytes }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState v-else message="审计链为空（公司库刚初始化时还没有任何动作）" />

      <div class="cq-faint" style="margin-top: var(--sp-2)">
        说明：审计只存 payload 哈希与字节数，不回读原文；备注/理由原文分别在 live 意向与证据行上。
      </div>
    </SectionCard>

    <SectionCard
      title="撤回证据"
      desc="「先撤后改」：撤回保留原行（state→retracted），之后才能为同一 hypothesis 记录新版本"
    >
      <div class="cq-form">
        <FormField label="hypothesis" required hint="要撤回的证据标识（精确匹配）">
          <input v-model="retract.hypothesis" class="ui-input cq-mono" placeholder="如 H-2026-11-MOM20" />
        </FormField>
        <FormField label="撤回理由" required hint="写清为什么撤回（口径错误/前视/样本不足…）">
          <input v-model="retract.reason" class="ui-input" placeholder="如：发现前视，manifest 需重算" />
        </FormField>
        <FormField label="操作人" hint="写入审计 actor 列">
          <input v-model="actor" class="ui-input" placeholder="desktop-user" />
        </FormField>
      </div>

      <div v-if="retract.error" class="cq-banner cq-banner--bad" style="margin-top: var(--sp-3)">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ retract.error }}</div>
      </div>

      <div class="cq-row cq-row--end" style="margin-top: var(--sp-3)">
        <button class="ui-btn ui-btn--danger" :disabled="retract.saving" @click="doRetract">
          <Icon v-if="retract.saving" name="refresh" :size="14" class="spin" />
          {{ retract.saving ? '撤回中…' : '撤回证据' }}
        </button>
      </div>
    </SectionCard>
  </div>
</template>

<style scoped>
.obj { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
