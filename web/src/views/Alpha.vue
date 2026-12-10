<script setup lang="ts">
/**
 * Alpha 因子 —— 独立一级页面（从「策略」页的「因子挖掘」tab 提升而来）。
 *
 * 定位：stock-ml 的 Alpha-GPT / Alpha-Factor 研究**观察台**。
 *   · 只读展示已冻结的研究基线（精英因子、搜索对照、持有期、审计）
 *   · 不在这里发起训练，也不改任何 stock-ml 产物
 *   · 与「本地挖掘」分支（stock-classroom 自带引擎）严格分开，结论不混用
 *
 * 视觉上刻意与站内其他页面区分：坐标纸底纹 + 编号章节 + 等宽公式，
 * 让这一页看起来像"研究台"而不是"行情面板"。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppPage from '@/components/ui/AppPage.vue'
import PageToolbar from '@/components/ui/PageToolbar.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import Icon from '@/components/Icon.vue'
import AlphaMine from '@/components/AlphaMine.vue'
import { getAlphaHealth, getAlphaStatus, getAudit, getCompare, getElites, getSearchAnalysis } from '@/api/alphaGpt'
import type { AuditResp, CompareResp, ElitesResp, HealthResp, SearchAnalysisResp, StatusResp } from '@/api/alphaGpt'
import AlphaHero from './alpha/AlphaHero.vue'
import type { HeroStat } from './alpha/AlphaHero.vue'
import OverviewPanel from './alpha/OverviewPanel.vue'
import ElitePanel from './alpha/ElitePanel.vue'
import SearchPanel from './alpha/SearchPanel.vue'
import HorizonPanel from './alpha/HorizonPanel.vue'
import AuditPanel from './alpha/AuditPanel.vue'
import LabPanel from './alpha/LabPanel.vue'
import './alpha/alpha.css'

type Tab = 'overview' | 'research' | 'elites' | 'search' | 'horizon' | 'audit' | 'lab'
const TABS = [
  { value: 'overview', label: '概览', icon: 'overview' },
  { value: 'research', label: '实验室', icon: 'flask', badge: 'agent' },
  { value: 'elites', label: '因子库', icon: 'database' },
  { value: 'search', label: '搜索与对照', icon: 'activity', badge: '未通过' },
  { value: 'horizon', label: '持有期 · 组合', icon: 'trending' },
  { value: 'audit', label: '数据审计', icon: 'ruler' },
  { value: 'lab', label: '本地挖掘', icon: 'backtest', badge: '独立引擎' },
]
const ALLOWED: Tab[] = ['overview', 'research', 'elites', 'search', 'horizon', 'audit', 'lab']

const route = useRoute()
const router = useRouter()

const tab = ref<Tab>(normalize(route.query.tab))
const heroExpanded = ref(false)
function normalize(v: unknown): Tab {
  const s = String(v || '')
  return (ALLOWED as string[]).includes(s) ? (s as Tab) : 'overview'
}
watch(tab, (v) => {
  if (route.query.tab !== v) router.replace({ query: { ...route.query, tab: v } })
})
watch(() => route.query.tab, (v) => {
  const n = normalize(v)
  if (n !== tab.value) tab.value = n
})

const loading = ref(true)
const error = ref('')
const status = ref<StatusResp | null>(null)
const health = ref<HealthResp | null>(null)

// hero 用到的轻量聚合
const elites = ref<ElitesResp | null>(null)
const sq = ref<SearchAnalysisResp | null>(null)
const cmp = ref<CompareResp | null>(null)
const audit = ref<AuditResp | null>(null)

async function loadShell() {
  loading.value = true
  error.value = ''
  try {
    const [st, he] = await Promise.all([getAlphaStatus(), getAlphaHealth()])
    status.value = st
    health.value = he
    // hero 统计：独立拉取，任一失败不影响主体
    const [el, sa, cp, au] = await Promise.allSettled([
      getElites({ limit: 1 }),
      getSearchAnalysis(),
      getCompare(),
      getAudit(),
    ])
    if (el.status === 'fulfilled') elites.value = el.value
    if (sa.status === 'fulfilled') sq.value = sa.value
    if (cp.status === 'fulfilled') cmp.value = cp.value
    if (au.status === 'fulfilled') audit.value = au.value
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(loadShell)

const pct = (v: number | null | undefined, d = 2) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`

const heroStats = computed<HeroStat[]>(() => {
  const stats: HeroStat[] = []
  // ① 精英因子总量
  const fac = elites.value?.facets.seeds || {}
  const seedCount = Object.keys(fac).length
  const totalElites = Object.values(fac).reduce<number>((a, b) => a + (b || 0), 0)
  stats.push({
    label: '精英因子库',
    value: totalElites ? totalElites.toLocaleString() : '—',
    note: seedCount ? `${seedCount} 个种子 · 每种子 ${elites.value?.total ?? '—'} 条` : '按种子分库',
    tone: 'neutral',
  })
  // ② 搜索唯一率（取 seed7，最有代表性）
  const s7 = sq.value?.seeds?.seed7 || Object.values(sq.value?.seeds || {})[0]
  stats.push({
    label: '搜索唯一率',
    value: s7 ? `${(s7.unique_rate * 100).toFixed(1)}%` : '—',
    note: s7 ? `${s7.unique_total.toLocaleString()} / ${s7.sampled_total.toLocaleString()} 次采样` : '越低越收敛',
    tone: (s7?.unique_rate ?? 0) < 0.15 ? 'warn' : 'neutral',
  })
  // ③ GPT vs 随机（配对均值差）
  const blocks = cmp.value?.blocks || []
  const avgOf = (xs: (number | null | undefined)[]) => {
    const v = xs.filter((x): x is number => typeof x === 'number' && Number.isFinite(x))
    return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null
  }
  const gpt = avgOf(blocks.map((b) => b.gpt.excess))
  const rnd = avgOf(blocks.map((b) => b.random.excess))
  const diff = gpt != null && rnd != null ? gpt - rnd : null
  stats.push({
    label: 'GPT − 随机',
    value: diff == null ? '—' : pct(diff),
    note: blocks.length ? `${blocks.length} 种子配对超额差 · GPT ${pct(gpt)}` : '同预算配对',
    tone: diff == null ? 'neutral' : diff < 0 ? 'down' : 'up',
  })
  // ④ 显著跑赢随机的种子数
  const pairs = Object.values(cmp.value?.pairs || {})
  const better = pairs.filter((p) => p.gpt_better).length
  stats.push({
    label: '跑赢随机的种子',
    value: pairs.length ? `${better} / ${pairs.length}` : '—',
    note: pairs.length ? `显著差异 ${pairs.filter((p) => p.significant).length} 个` : '配对检验',
    tone: pairs.length && better === 0 ? 'down' : better > 0 ? 'warn' : 'neutral',
  })
  // ⑤ 数据规模
  stats.push({
    label: '面板数据',
    value: audit.value ? `${(audit.value.n_rows / 1e6).toFixed(2)}M` : '—',
    note: audit.value ? `${audit.value.n_codes.toLocaleString()} 只股票 · 异常率 ${((audit.value.anomaly_rate || 0) * 100).toFixed(3)}%` : '日频面板',
    tone: 'neutral',
  })
  return stats
})

const freshness = computed(() => {
  const a = health.value?.artifacts?.eval_compare as { mtime?: string } | undefined
  if (a?.mtime) return `评估产物更新于 ${a.mtime}`
  return health.value?.readable ? '产物时间未知' : 'stock-ml 产物不可读'
})

const showEmpty = computed(() => !!error.value || (health.value && !health.value.readable))
</script>

<template>
  <AppPage title="Alpha 因子" subtitle="stock-ml 冻结基线 · 研究观察台">
    <template #actions>
      <div class="alp-tools">
        <span class="alp-tag alp-tag--purple">研究基线</span>
        <button class="ui-btn ui-btn--sm" @click="loadShell">
          <Icon name="refresh" :size="14" :class="{ 'm-spin': loading }" />刷新
        </button>
      </div>
    </template>

    <div v-if="loading && !status" style="padding: var(--sp-6)"><LoadingBlock :rows="10" /></div>

    <div v-else-if="showEmpty" class="alp-empty">
      <Icon name="alert" :size="24" />
      <div style="font-size: var(--fs-md); color: var(--text-sub)">研究数据源不可用</div>
      <div class="alp-faint" style="max-width: 620px; line-height: 1.7">
        {{ error || health?.hint }}
        <br />
        期望路径：<span class="mono">{{ health?.factor_gpt_dir || 'output/factor_gpt' }}</span>
        <br />
        可通过环境变量 <span class="mono">STOCK_ML_HOME</span> 指向 stock-ml 根目录。
      </div>
      <button class="ui-btn ui-btn--sm" @click="loadShell">重试</button>
    </div>

    <template v-else-if="status">
      <!-- 身份区：任何 tab 都在 -->
      <AlphaHero
        :minimal="tab === 'research' && !heroExpanded"
        :compact="tab === 'research' && !heroExpanded"
        @toggle="heroExpanded = !heroExpanded"
        :status="status.research"
        :stats="heroStats"
        :data-version="status.research.data_version"
        :freshness="freshness"
        :source-path="health?.factor_gpt_dir"
      />

      <!-- Tab -->
      <div class="alpha-tabs">
        <PageToolbar v-model="tab" :tabs="TABS" />
      </div>

      <LabPanel v-if="tab === 'research'" />
      <OverviewPanel v-else-if="tab === 'overview'" :status="status" :health="health" @navigate="tab = $event as Tab" />
      <ElitePanel v-else-if="tab === 'elites'" />
      <SearchPanel v-else-if="tab === 'search'" />
      <HorizonPanel v-else-if="tab === 'horizon'" />
      <AuditPanel v-else-if="tab === 'audit'" />

      <!-- 本地挖掘：stock-classroom 自己的引擎（与原「策略 · 因子挖掘」完全一致） -->
      <template v-else>
        <div class="alp-verdict alp-verdict--info">
          <Icon name="info" :size="16" />
          <span>
            <b>{{ status.local_engine.title }}</b>
            {{ status.local_engine.note }}
            它的产出与上面的 stock-ml 研究基线<b>不可混用</b>，所以单独放在这里，不参与任何对照结论。
          </span>
        </div>
        <AlphaMine />
      </template>
    </template>
  </AppPage>
</template>

<style scoped>
.alpha-tabs {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  border-bottom: 1px solid var(--border-soft);
  padding-bottom: 2px;
}
</style>
