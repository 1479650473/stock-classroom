<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Icon from '@/components/Icon.vue'
import Skeleton from '@/components/Skeleton.vue'
import EmptyState from '@/components/EmptyState.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { useToastStore } from '@/stores/toast'
import {
  getCommitteeDecision,
  getCompanyRisk,
  getShadowNav,
  listCommitteeDecisions,
  listShadowRuns,
} from '@/api/company'
import type {
  CommitteeDecisionRow,
  CommitteeDetail,
  CompanyBook,
  CompanyRisk,
  RiskLimits,
  ShadowNav,
  ShadowRun,
} from '@/api/company'
import {
  COMMITTEE_RESULT_LABEL,
  COMMITTEE_RULE_LABEL,
  LIMIT_KEYS,
  LIMIT_LABEL,
  RISK_LEVEL_LABEL,
  committeeStatusTone,
  errLabel,
  fmtDate,
  fmtLimit,
  fmtMoney,
  fmtPct,
  fmtRatio,
  fmtSignedPct,
  fmtTime,
  riskKindLabel,
  riskLevelTone,
  shortId,
} from './shared'

/**
 * 风控：限额（生效值）+ 风险事件（level 着色）+ 影子实盘 runs/nav 简表 + 投委会决议（只读）。
 *
 * 限额的"生效值"来自 `/api/company/risk`（未配置项已由后端补默认值），
 * 与总览卡片上的"库内显式配置"不是一回事 —— 这里才是真正约束账户的口径。
 */
const props = defineProps<{ books: CompanyBook[] }>()

const toast = useToastStore()

const selectedBook = ref<string>('')
const risk = ref<CompanyRisk | null>(null)
const loadingRisk = ref(true)
const riskError = ref('')

const shadowBook = ref<string>('')
const runs = ref<ShadowRun[]>([])
const nav = ref<ShadowNav | null>(null)
const loadingShadow = ref(true)
const shadowError = ref('')

const decisions = ref<CommitteeDecisionRow[]>([])
const loadingCommittee = ref(true)
const committeeError = ref('')
const detail = ref<CommitteeDetail | null>(null)
const detailLoading = ref(false)

const shadowBooks = computed(() => props.books.filter((b) => b.state === 'shadow'))

function defaultShadowBook(): string {
  return shadowBooks.value[0]?.id || props.books[0]?.id || ''
}

async function loadRisk() {
  loadingRisk.value = true
  riskError.value = ''
  try {
    risk.value = await getCompanyRisk(selectedBook.value || undefined)
  } catch (e) {
    riskError.value = errLabel(e)
    risk.value = null
    toast.error(`风控读取失败：${riskError.value}`)
  } finally {
    loadingRisk.value = false
  }
}

async function loadShadow() {
  loadingShadow.value = true
  shadowError.value = ''
  const book = shadowBook.value
  if (!book) {
    runs.value = []
    nav.value = null
    loadingShadow.value = false
    return
  }
  const [runsRes, navRes] = await Promise.allSettled([
    listShadowRuns({ book, limit: 30 }),
    getShadowNav(book),
  ])
  runs.value = runsRes.status === 'fulfilled' ? runsRes.value.items : []
  nav.value = navRes.status === 'fulfilled' ? navRes.value : null
  const failure = [runsRes, navRes].find((r) => r.status === 'rejected')
  if (failure && failure.status === 'rejected') shadowError.value = errLabel(failure.reason)
  loadingShadow.value = false
}

async function loadCommittee() {
  loadingCommittee.value = true
  committeeError.value = ''
  try {
    const resp = await listCommitteeDecisions({ limit: 20 })
    decisions.value = resp.items
  } catch (e) {
    committeeError.value = errLabel(e)
    decisions.value = []
  } finally {
    loadingCommittee.value = false
  }
}

onMounted(() => {
  selectedBook.value = props.books[0]?.id || ''
  shadowBook.value = defaultShadowBook()
  void loadRisk()
  void loadShadow()
  void loadCommittee()
})

watch(selectedBook, () => void loadRisk())
watch(shadowBook, () => void loadShadow())

/** 限额：scope=book 直接是对象；scope=all 是按簿的映射 */
function limitsFor(book: string): RiskLimits | null {
  const value = risk.value?.limits
  if (!value) return null
  if (risk.value?.scope === 'book') return value as RiskLimits
  return (value as Record<string, RiskLimits>)[book] ?? null
}

const allLimitRows = computed(() => {
  if (risk.value?.scope !== 'all') return []
  const map = (risk.value.limits || {}) as Record<string, RiskLimits>
  return Object.entries(map).map(([book, limits]) => ({ book, limits }))
})

/** 影子 NAV：首末与累计收益（只作速览，不替代报告） */
const navSummary = computed(() => {
  const series = nav.value?.series ?? []
  if (!series.length) return null
  const first = series[0]
  const last = series[series.length - 1]
  const change = first.nav ? last.nav / first.nav - 1 : null
  return { first, last, change }
})

/** 新到旧，最多 12 条 */
const navTail = computed(() => [...(nav.value?.series ?? [])].reverse().slice(0, 12))

async function openDecision(id: string) {
  if (detail.value?.decision.decision_id === id) {
    detail.value = null
    return
  }
  detailLoading.value = true
  try {
    detail.value = await getCommitteeDecision(id)
  } catch (e) {
    committeeError.value = errLabel(e)
  } finally {
    detailLoading.value = false
  }
}
</script>

<template>
  <div class="cq-stack">
    <!-- 限额 + 风险事件 -->
    <SectionCard
      title="风控限额与事件"
      desc="限额为生效值（库内未配置项由后端补默认）；事件只在 watch/breach/critical 时产生"
    >
      <template #actions>
        <select v-model="selectedBook" class="ui-select ui-select--sm" style="width: 150px">
          <option value="">全部资金簿</option>
          <option v-for="b in books" :key="b.id" :value="b.id">{{ b.name || b.id }}</option>
        </select>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingRisk" @click="loadRisk">
          <Icon name="refresh" :size="13" /> 刷新
        </button>
      </template>

      <div v-if="riskError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ riskError }}</div>
        <button class="ui-btn ui-btn--sm" @click="loadRisk">重试</button>
      </div>
      <Skeleton v-else-if="loadingRisk" />

      <template v-else>
        <!-- 单簿：四格限额 -->
        <div
          v-if="risk?.scope === 'book' && limitsFor(risk.book || '')"
          class="limits"
        >
          <div v-for="key in LIMIT_KEYS" :key="key" class="limit">
            <div class="limit__k">{{ LIMIT_LABEL[key] }}</div>
            <div class="limit__v cq-num">{{ fmtLimit(key, limitsFor(risk.book || '')![key]) }}</div>
          </div>
        </div>

        <!-- 全部簿：限额矩阵 -->
        <div v-else-if="allLimitRows.length" class="cq-table-wrap">
          <table class="tbl">
            <thead>
              <tr>
                <th>资金簿</th>
                <th v-for="key in LIMIT_KEYS" :key="key" class="cq-right">{{ LIMIT_LABEL[key] }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in allLimitRows" :key="row.book">
                <td class="cq-nowrap">{{ row.book }}</td>
                <td v-for="key in LIMIT_KEYS" :key="key" class="cq-right cq-num">
                  {{ fmtLimit(key, row.limits[key]) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <EmptyState v-else message="还没有资金簿限额可读（公司库为空或该簿未注册）" />

        <hr class="cq-divider" />

        <div class="cq-row cq-row--between" style="margin-bottom: var(--sp-2)">
          <div class="cq-sub">风险事件（新到旧，最多 20 条）</div>
          <div class="cq-faint">口径：value / limit = ratio；≥1.0 越限、≥1.2 严重</div>
        </div>

        <div v-if="risk?.events?.length" class="cq-table-wrap">
          <table class="tbl">
            <thead>
              <tr>
                <th>时间</th>
                <th>资金簿</th>
                <th>等级</th>
                <th>指标</th>
                <th class="cq-right">当前值</th>
                <th class="cq-right">限额</th>
                <th class="cq-right">倍数</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(ev, i) in risk.events" :key="`${ev.risk_event_id}-${ev.dedup_key}-${i}`">
                <td class="cq-nowrap">{{ fmtTime(ev.at) }}</td>
                <td class="cq-nowrap">{{ ev.book }}</td>
                <td>
                  <span class="cq-chip" :class="`cq-chip--${riskLevelTone(ev.level)}`">
                    {{ RISK_LEVEL_LABEL[ev.level] || ev.level }}
                  </span>
                </td>
                <td class="cq-nowrap">{{ riskKindLabel(ev.kind) }}</td>
                <td class="cq-right cq-num">
                  {{ ev.kind === 'maxDailyTurnover' ? fmtRatio(ev.value) : fmtPct(ev.value) }}
                </td>
                <td class="cq-right cq-num">
                  {{ ev.kind === 'maxDailyTurnover' ? fmtRatio(ev.limit) : fmtPct(ev.limit) }}
                </td>
                <td class="cq-right cq-num" :class="ev.ratio >= 1 ? 'up' : ''">{{ fmtRatio(ev.ratio) }}</td>
                <td class="msg">{{ ev.message }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <EmptyState v-else message="该范围暂无风控事件（未触发 0.9× 关注线）" />
      </template>
    </SectionCard>

    <!-- 影子实盘 -->
    <SectionCard
      title="影子实盘"
      desc="真实收盘价 + 纸面成交：先在这里长跑，再谈 live；缺价日整日不记账（status=failed）"
    >
      <template #actions>
        <select v-model="shadowBook" class="ui-select ui-select--sm" style="width: 150px">
          <option v-if="!books.length" value="">（无资金簿）</option>
          <option v-for="b in shadowBooks.length ? shadowBooks : books" :key="b.id" :value="b.id">
            {{ b.name || b.id }}
          </option>
        </select>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingShadow" @click="loadShadow">
          <Icon name="refresh" :size="13" /> 刷新
        </button>
      </template>

      <div v-if="shadowError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ shadowError }}</div>
        <button class="ui-btn ui-btn--sm" @click="loadShadow">重试</button>
      </div>
      <Skeleton v-else-if="loadingShadow" />

      <template v-else>
        <div v-if="navSummary" class="nav-sum">
          <div>
            <span class="cq-faint">区间</span>
            <b>{{ fmtDate(navSummary.first.trade_date) }}</b> →
            <b>{{ fmtDate(navSummary.last.trade_date) }}</b>
          </div>
          <div>
            <span class="cq-faint">最新 NAV</span>
            <b class="cq-num">{{ fmtMoney(navSummary.last.nav, 2) }}</b>
          </div>
          <div>
            <span class="cq-faint">区间收益</span>
            <b class="cq-num" :class="(navSummary.change ?? 0) >= 0 ? 'up' : 'down'">
              {{ navSummary.change === null ? '—' : fmtSignedPct(navSummary.change) }}
            </b>
          </div>
          <div class="cq-faint">共 {{ nav?.count ?? 0 }} 个成功交易日</div>
        </div>
        <div v-else class="cq-faint" style="margin-bottom: var(--sp-2)">尚无成功记账的 NAV 序列</div>

        <div class="shadow-grid">
          <div>
            <div class="cq-sub" style="margin-bottom: var(--sp-2)">运行记录（新到旧）</div>
            <div v-if="runs.length" class="cq-table-wrap">
              <table class="tbl">
                <thead>
                  <tr>
                    <th>交易日</th>
                    <th>状态</th>
                    <th class="cq-right">NAV</th>
                    <th class="cq-right">当日收益</th>
                    <th class="cq-right">成交</th>
                    <th>错误</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="r in runs" :key="r.trade_date">
                    <td class="cq-nowrap">{{ fmtDate(r.trade_date) }}</td>
                    <td>
                      <span class="cq-chip" :class="`cq-chip--${r.status === 'ok' ? 'ok' : 'bad'}`">
                        {{ r.status }}
                      </span>
                    </td>
                    <td class="cq-right cq-num">{{ r.nav === null ? '—' : fmtMoney(r.nav, 2) }}</td>
                    <td class="cq-right cq-num" :class="(r.ret ?? 0) >= 0 ? 'up' : 'down'">
                      {{ r.ret === null ? '—' : fmtSignedPct(r.ret) }}
                    </td>
                    <td class="cq-right cq-num">{{ r.fills_count }}</td>
                    <td class="msg">{{ r.error || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <EmptyState v-else message="该簿还没有影子实盘运行记录" />
          </div>

          <div>
            <div class="cq-sub" style="margin-bottom: var(--sp-2)">NAV 序列（最近 {{ navTail.length }} 个交易日）</div>
            <div v-if="navTail.length" class="nav-list">
              <div v-for="p in navTail" :key="p.trade_date" class="nav-item">
                <span class="cq-faint cq-num">{{ fmtDate(p.trade_date) }}</span>
                <span class="cq-num">{{ fmtMoney(p.nav, 2) }}</span>
              </div>
            </div>
            <EmptyState v-else message="暂无 NAV 序列" />
          </div>
        </div>
      </template>
    </SectionCard>

    <!-- 投委会（只读） -->
    <SectionCard
      title="投委会决议"
      desc="只读：票数、法定人数、分歧留痕；开票/投票在 MCP 与后续面板完成（本页不做写操作）"
    >
      <template #actions>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="loadingCommittee" @click="loadCommittee">
          <Icon name="refresh" :size="13" /> 刷新
        </button>
      </template>

      <div v-if="committeeError" class="cq-banner cq-banner--bad">
        <Icon name="alert" :size="16" />
        <div class="cq-banner__body">{{ committeeError }}</div>
        <button class="ui-btn ui-btn--sm" @click="loadCommittee">重试</button>
      </div>
      <Skeleton v-else-if="loadingCommittee" />

      <div v-else-if="decisions.length" class="cq-table-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th>议题</th>
              <th>资金簿</th>
              <th>规则</th>
              <th>状态</th>
              <th class="cq-right">赞成/反对/弃权</th>
              <th class="cq-right">法定人数</th>
              <th>下一步</th>
              <th>时间</th>
              <th class="cq-right">详情</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in decisions" :key="d.decision_id">
              <td>
                <div class="topic" :title="d.topic">{{ d.topic }}</div>
                <div class="cq-faint cq-mono">{{ shortId(d.decision_id, 16) }}</div>
              </td>
              <td class="cq-nowrap">{{ d.book || '—' }}</td>
              <td class="cq-nowrap">{{ COMMITTEE_RULE_LABEL[d.rule] || d.rule }}</td>
              <td>
                <span class="cq-chip" :class="`cq-chip--${committeeStatusTone(d.status, d.result)}`">
                  {{ d.status === 'open' ? '进行中' : COMMITTEE_RESULT_LABEL[d.result || ''] || d.result }}
                </span>
              </td>
              <td class="cq-right cq-num">
                {{ d.tally.approve }} / {{ d.tally.reject }} / {{ d.tally.abstain }}
              </td>
              <td class="cq-right cq-num">
                {{ d.tally.participation }}/{{ d.tally.quorum_required }}
                <span v-if="!d.tally.quorum_ok" class="cq-faint">（不足）</span>
              </td>
              <td class="cq-nowrap">
                {{ d.next === 'closed' ? '已收口' : d.next === 'finalize' ? '可收口' : '待投票' }}
              </td>
              <td class="cq-nowrap">{{ fmtTime(d.decided_at || d.created_at) }}</td>
              <td class="cq-right">
                <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="openDecision(d.decision_id)">
                  {{ detail?.decision.decision_id === d.decision_id ? '收起' : '查看' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else message="还没有投委会决议（agent 通过 MCP 开票后会出现在这里）" />

      <div v-if="detailLoading" class="cq-faint" style="margin-top: var(--sp-2)">正在读取决议详情…</div>
      <div v-else-if="detail" class="decision-detail">
        <div class="cq-row cq-row--between">
          <div class="cq-sub">
            决议 {{ shortId(detail.decision.decision_id, 20) }} · 成员
            {{ detail.summary.tally.members_count }} 人
          </div>
          <div class="cq-faint">
            缺席：{{ detail.summary.absent.length ? detail.summary.absent.join('、') : '无' }}
          </div>
        </div>
        <div v-if="detail.votes.length" class="votes">
          <div v-for="v in detail.votes" :key="v.member_id" class="vote">
            <span
              class="cq-chip"
              :class="`cq-chip--${v.vote === 'approve' ? 'ok' : v.vote === 'reject' ? 'bad' : 'muted'}`"
            >
              {{ v.vote }}
            </span>
            <span class="vote__who">
              {{ v.member_id }}<span v-if="v.role" class="cq-faint">（{{ v.role }}）</span>
            </span>
            <span class="vote__why">{{ v.rationale || '—' }}</span>
            <span class="cq-faint cq-nowrap">{{ fmtTime(v.created_at) }}</span>
          </div>
        </div>
        <div v-else class="cq-faint">还没有票。</div>
        <div v-if="detail.decision.dissent.length" class="dissent">
          <div class="cq-faint" style="margin-bottom: 4px">分歧留痕</div>
          <div v-for="(d, i) in detail.decision.dissent" :key="i" class="vote__why">
            {{ d.member_id }}（{{ d.vote }}）：{{ d.rationale }}
          </div>
        </div>
      </div>
    </SectionCard>
  </div>
</template>

<style scoped>
.limits {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--sp-3);
}
.limit {
  padding: var(--sp-3);
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-md);
  background: var(--bg-raised);
}
.limit__k { font-size: var(--fs-xs); color: var(--text-faint); }
.limit__v { font-size: var(--fs-xl); font-weight: 650; color: var(--text); }
.msg {
  max-width: 320px;
  min-width: 200px;
  color: var(--text-sub);
  line-height: 1.5;
}
.nav-sum {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2) var(--sp-5);
  align-items: baseline;
  margin-bottom: var(--sp-3);
  font-size: var(--fs-sm);
  color: var(--text-sub);
}
.shadow-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr);
  gap: var(--sp-4);
}
@media (max-width: 960px) {
  .shadow-grid { grid-template-columns: 1fr; }
}
.nav-list { display: flex; flex-direction: column; gap: 2px; max-height: 260px; overflow: auto; }
.nav-item {
  display: flex;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 3px 6px;
  border-radius: var(--radius-sm);
  font-size: var(--fs-sm);
}
.nav-item:nth-child(odd) { background: var(--row-alt); }
.topic { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.decision-detail {
  margin-top: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-md);
  background: var(--bg-raised);
}
.votes { display: flex; flex-direction: column; gap: 4px; margin-top: var(--sp-2); }
.vote { display: flex; align-items: baseline; gap: var(--sp-2); font-size: var(--fs-sm); }
.vote__who { color: var(--text); white-space: nowrap; }
.vote__why { flex: 1; color: var(--text-sub); }
.dissent {
  margin-top: var(--sp-2);
  padding-top: var(--sp-2);
  border-top: 1px dashed var(--border-soft);
  font-size: var(--fs-sm);
  color: var(--text-sub);
}
.up { color: var(--up); }
.down { color: var(--down); }
</style>
