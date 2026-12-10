<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { EVIDENCE_STATES, listEvidence, recordEvidence } from '@/api/company'
import type { EvidenceEntry, EvidenceInput, EvidenceState } from '@/api/company'
import { useToastStore } from '@/stores/toast'
import { usePersistedRef } from '@/composables/usePersistedRef'
import {
  ACTOR_KEY,
  DEFAULT_ACTOR,
  EVIDENCE_STATE_LABEL,
  errCode,
  errLabel,
  evidenceStateTone,
  fmtTime,
  shortId,
} from './shared'

/**
 * 研究流水线：证据库（按 state 过滤）+ 记录证据表单。
 *
 * 后端语义（决定这里的交互）：
 * - 必填 hypothesis / run_id / manifest_hash / protocol_version，state 默认 pending；
 * - 同一 hypothesis **未撤回**时重复登记不同内容 → 409 `company_evidence_conflict`
 *   （"先撤后改"），所以冲突时要引导去「审计」撤回，而不是当成表单错误；
 * - 内容完全相同 → 幂等命中，`duplicate=true` 且不新增审计。
 */
const toast = useToastStore()
const emit = defineEmits<{ changed: [] }>()

const items = ref<EvidenceEntry[]>([])
const loading = ref(true)
const listError = ref('')
const stateFilter = ref<'' | EvidenceState>('')
const saving = ref(false)
const formError = ref('')

const actor = usePersistedRef(ACTOR_KEY, DEFAULT_ACTOR)

const form = reactive<Required<Pick<EvidenceInput, 'hypothesis' | 'strategy' | 'run_id' | 'state' | 'summary' | 'protocol_version' | 'metric_definition_version' | 'manifest_hash' | 'limitations'>>>({
  hypothesis: '',
  strategy: '',
  run_id: '',
  state: 'pending',
  summary: '',
  protocol_version: 'wb-proto-v0',
  metric_definition_version: 'wb-metrics-v0',
  manifest_hash: '',
  limitations: '',
})

async function load() {
  loading.value = true
  listError.value = ''
  try {
    const resp = await listEvidence(stateFilter.value || undefined, 50)
    items.value = resp.items
  } catch (e) {
    listError.value = errLabel(e)
    if (!items.value.length) toast.error(`证据列表读取失败：${listError.value}`)
  } finally {
    loading.value = false
  }
}

onMounted(load)

function validate(): string {
  if (!form.hypothesis.trim()) return 'hypothesis 必填（证据的唯一索引，撤回/改版都靠它）'
  if (!form.run_id.trim()) return 'run_id 必填（指向产生该结论的回测/运行）'
  if (!form.protocol_version.trim()) return 'protocol_version 必填（口径版本）'
  if (!form.manifest_hash.trim()) return 'manifest_hash 必填（结论对应的 manifest 哈希）'
  return ''
}

async function submit() {
  formError.value = ''
  const problem = validate()
  if (problem) {
    formError.value = problem
    toast.error(problem)
    return
  }
  saving.value = true
  try {
    const resp = await recordEvidence({
      hypothesis: form.hypothesis.trim(),
      strategy: form.strategy.trim(),
      run_id: form.run_id.trim(),
      state: form.state,
      summary: form.summary,
      protocol_version: form.protocol_version.trim(),
      metric_definition_version: form.metric_definition_version.trim(),
      manifest_hash: form.manifest_hash.trim(),
      limitations: form.limitations,
      actor: actor.value.trim() || DEFAULT_ACTOR,
    })
    if (resp.duplicate) {
      toast.info(`内容相同，幂等命中：${resp.evidence.hypothesis}（v${resp.evidence.version}，未新增审计）`)
    } else {
      toast.success(
        `证据已登记：${resp.evidence.hypothesis}（v${resp.evidence.version}，` +
          `当前 ${EVIDENCE_STATE_LABEL[resp.evidence.state] || resp.evidence.state}）`,
      )
    }
    await load()
    emit('changed')
  } catch (e) {
    const code = errCode(e)
    const hint =
      code === 'company_evidence_conflict'
        ? '该 hypothesis 已有未撤回证据（先撤后改）：请到「审计」页撤回后再记录新版本。'
        : code === 'company_evidence_incomplete'
          ? '后端判定缺少必需字段，请补全 hypothesis / run_id / protocol_version / manifest_hash。'
          : ''
    formError.value = hint ? `${errLabel(e)} — ${hint}` : errLabel(e)
    toast.error(`登记失败：${formError.value}`)
  } finally {
    saving.value = false
  }
}

function resetForm() {
  form.hypothesis = ''
  form.strategy = ''
  form.run_id = ''
  form.state = 'pending'
  form.summary = ''
  form.manifest_hash = ''
  form.limitations = ''
  formError.value = ''
}
</script>

<template>
  <div class="cq-stack">
    <SectionCard
      title="证据库"
      desc="按 state 过滤；证据是研究结论进入公司决策的唯一入口（结论 + 口径 + manifest 三者绑定）"
    >
      <template #actions>
        <select v-model="stateFilter" class="ui-select ui-select--sm" style="width: 120px" @change="load">
          <option value="">全部状态</option>
          <option v-for="s in EVIDENCE_STATES" :key="s" :value="s">{{ EVIDENCE_STATE_LABEL[s] }}</option>
        </select>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loading" @click="load">
          <Icon name="refresh" :size="13" /> 刷新
        </button>
      </template>

      <div v-if="listError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ listError }}</div>
        <button class="ui-btn ui-btn--sm" @click="load">重试</button>
      </div>

      <Skeleton v-else-if="loading" />

      <div v-else-if="items.length" class="cq-table-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th>结论</th>
              <th>状态</th>
              <th>策略</th>
              <th>run_id</th>
              <th>摘要</th>
              <th>manifest</th>
              <th>登记时间</th>
              <th>操作人</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="e in items" :key="e.evidence_id">
              <td>
                <div class="cq-mono">{{ e.hypothesis }}</div>
                <div class="cq-faint">
                  v{{ e.version }} · {{ shortId(e.evidence_id, 14) }}
                  <span v-if="e.retract_reason"> · 撤回原因：{{ e.retract_reason }}</span>
                </div>
              </td>
              <td>
                <span class="cq-chip" :class="`cq-chip--${evidenceStateTone(e.state)}`">
                  {{ EVIDENCE_STATE_LABEL[e.state] || e.state }}
                </span>
              </td>
              <td class="cq-nowrap">{{ e.strategy || '—' }}</td>
              <td class="cq-mono cq-nowrap" :title="e.run_id">{{ shortId(e.run_id, 18) }}</td>
              <td class="summary-cell" :title="e.summary">
                {{ e.summary || '—' }}
                <div v-if="e.limitations" class="cq-faint">局限：{{ e.limitations }}</div>
              </td>
              <td class="cq-mono cq-nowrap" :title="e.manifest_hash">{{ shortId(e.manifest_hash, 10) }}</td>
              <td class="cq-nowrap">{{ fmtTime(e.updated_at || e.created_at) }}</td>
              <td class="cq-nowrap">{{ e.actor }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState v-else :message="stateFilter ? `没有状态为「${EVIDENCE_STATE_LABEL[stateFilter]}」的证据` : '还没有登记任何证据——用下面的表单登记第一条结论'" />
    </SectionCard>

    <SectionCard title="记录证据" desc="提交成功会刷新列表与公司水位；同一 hypothesis 改结论需先在「审计」撤回">
      <div class="cq-form">
        <FormField label="hypothesis" required hint="结论标识，撤回/改版都靠它定位">
          <input v-model="form.hypothesis" class="ui-input" placeholder="如 H-2026-11-MOM20" />
        </FormField>
        <FormField label="strategy" hint="策略/因子标识（可空）">
          <input v-model="form.strategy" class="ui-input" placeholder="如 mom-v1" />
        </FormField>
        <FormField label="run_id" required hint="产生该结论的运行 id">
          <input v-model="form.run_id" class="ui-input cq-mono" placeholder="如 wb-20261103-abcdef" />
        </FormField>
        <FormField label="state" required hint="accepted 才算是可用结论">
          <select v-model="form.state" class="ui-select">
            <option v-for="s in EVIDENCE_STATES" :key="s" :value="s">{{ EVIDENCE_STATE_LABEL[s] }}</option>
          </select>
        </FormField>
        <FormField label="protocol_version" required hint="回测/评估口径版本">
          <input v-model="form.protocol_version" class="ui-input cq-mono" />
        </FormField>
        <FormField label="metric_definition_version" hint="指标定义版本">
          <input v-model="form.metric_definition_version" class="ui-input cq-mono" />
        </FormField>
        <FormField label="manifest_hash" required hint="结论 manifest 的哈希（完整性锚点）">
          <input v-model="form.manifest_hash" class="ui-input cq-mono" placeholder="sha256 / 64 位十六进制" />
        </FormField>
        <FormField label="操作人" hint="写入审计 actor 列，记住上次输入">
          <input v-model="actor" class="ui-input" placeholder="desktop-user" />
        </FormField>
      </div>

      <div class="cq-form cq-form--wide" style="margin-top: var(--sp-3)">
        <FormField label="summary" hint="一句话结论（进了决策就不好改了，写清楚口径与样本）">
          <textarea v-model="form.summary" class="ui-textarea" rows="3" placeholder="如：20 日动量在沪深300 上 2024 后失效，仅在中小盘域保留" />
        </FormField>
        <FormField label="limitations" hint="已知局限（前视/样本/成本假设等）">
          <textarea v-model="form.limitations" class="ui-textarea" rows="2" placeholder="如：未覆盖 2024 年后；成本按 10bp" />
        </FormField>
      </div>

      <div v-if="formError" class="cq-banner cq-banner--bad" style="margin-top: var(--sp-3)">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ formError }}</div>
      </div>

      <div class="cq-row cq-row--end" style="margin-top: var(--sp-3)">
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="saving" @click="resetForm">清空</button>
        <button class="ui-btn ui-btn--primary" :disabled="saving" @click="submit">
          <Icon v-if="saving" name="refresh" :size="14" class="spin" />
          {{ saving ? '提交中…' : '登记证据' }}
        </button>
      </div>
    </SectionCard>
  </div>
</template>

<style scoped>
.summary-cell {
  max-width: 320px;
  min-width: 200px;
  color: var(--text-sub);
  line-height: 1.5;
}
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
