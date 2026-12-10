<script setup lang="ts">
/**
 * 精英因子库：400 条/种子的公式候选，支持搜索、排序、过滤、分页与详情抽屉。
 *
 * 交互取舍：
 *   · 排序/过滤全部走**服务端**（400 条全量排序才有意义），表格本身不再点列排序；
 *   · 表格用全站 DataTable 保证视觉一致（列宽可拖、列可隐藏），分页自绘；
 *   · 公式用 FormulaText 着色 —— 这是本页最核心的可读性改造。
 */
import { computed, onMounted, ref, watch } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import DataTable from '@/components/ui/DataTable.vue'
import Drawer from '@/components/ui/Drawer.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import FormField from '@/components/ui/FormField.vue'
import Icon from '@/components/Icon.vue'
import { useToastStore } from '@/stores/toast'
import { getEliteDetail, getElites } from '@/api/alphaGpt'
import type { EliteDetailResp, EliteRow, ElitesResp } from '@/api/alphaGpt'
import FormulaText from './FormulaText.vue'
import MetricRibbon from './MetricRibbon.vue'
import type { MetricItem } from './MetricRibbon.vue'

const toast = useToastStore()

const loading = ref(true)
const error = ref('')
const data = ref<ElitesResp | null>(null)
const seeds = ref<string[]>([])

// 查询状态
const seed = ref('')
const q = ref('')
const sort = ref('reward')
const order = ref<'asc' | 'desc'>('desc')
const showFilters = ref(false)
const minIc = ref('')
const maxTurnover = ref('')
const minCoverage = ref('')
const maxLen = ref('')
const statusFilter = ref('')
const page = ref(1)
const PAGE_SIZE = 50

const SORTS = [
  { value: 'reward', label: '奖励 reward' },
  { value: 'ic', label: 'IC' },
  { value: 'icir', label: 'ICIR' },
  { value: 'long', label: '多头收益' },
  { value: 'long_win', label: '多头胜率' },
  { value: 'turnover', label: '换手率' },
  { value: 'coverage', label: '覆盖率' },
  { value: 'seg_min', label: '分段最差' },
  { value: 'len', label: '表达式长度' },
]

let timer: ReturnType<typeof setTimeout> | null = null
function debouncedLoad() {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    page.value = 1
    void load()
  }, 260)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const r = await getElites({
      seed: seed.value || undefined,
      q: q.value.trim() || undefined,
      sort: sort.value,
      order: order.value,
      limit: PAGE_SIZE,
      offset: (page.value - 1) * PAGE_SIZE,
      min_ic: minIc.value || undefined,
      max_turnover: maxTurnover.value || undefined,
      min_coverage: minCoverage.value || undefined,
      max_len: maxLen.value || undefined,
      status: statusFilter.value || undefined,
    })
    data.value = r
    seeds.value = r.seeds
    if (!seed.value) seed.value = r.seed
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
  } finally {
    loading.value = false
  }
}

watch([sort, order], () => { page.value = 1; void load() })
watch([minIc, maxTurnover, minCoverage, maxLen, statusFilter], () => { page.value = 1; void load() })
watch(seed, () => { page.value = 1; void load() })
watch(page, () => { void load() })
onMounted(load)

function resetFilters() {
  q.value = ''
  minIc.value = ''
  maxTurnover.value = ''
  minCoverage.value = ''
  maxLen.value = ''
  statusFilter.value = ''
  sort.value = 'reward'
  order.value = 'desc'
  page.value = 1
  void load()
}

const totalPages = computed(() => {
  const n = data.value?.filtered ?? 0
  return Math.max(1, Math.ceil(n / PAGE_SIZE))
})

const rows = computed<Record<string, unknown>[]>(() => (data.value?.items || []) as unknown as Record<string, unknown>[])

// 列名刻意写全口径：这里最容易误读成「收益」和「赚钱概率」
const COLUMNS = [
  { key: 'rank', title: '#', width: '54px', align: 'right' as const },
  { key: 'formula', title: '表达式', width: 'auto' },
  { key: 'reward', title: 'reward', width: '84px', align: 'right' as const },
  { key: 'ic', title: 'IC', width: '76px', align: 'right' as const },
  { key: 'icir', title: 'ICIR', width: '74px', align: 'right' as const },
  { key: 'long', title: '超额z', width: '78px', align: 'right' as const },
  { key: 'long_win', title: '日胜率', width: '76px', align: 'right' as const },
  { key: 'turnover', title: '换手', width: '68px', align: 'right' as const },
  { key: 'coverage', title: '覆盖', width: '68px', align: 'right' as const },
  { key: 'seg_min', title: '分段最差', width: '84px', align: 'right' as const },
  { key: 'len', title: '长度', width: '60px', align: 'right' as const },
]

// ─────────── 格式化 ───────────
const pct = (v: number | null | undefined, d = 2) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`
const raw = (v: number | null | undefined, d = 3) => (v == null ? '—' : v.toFixed(d))
/** 无符号百分比：胜率/占比这类 [0,1] 的量不该带正负号 */
const pctp = (v: number | null | undefined, d = 2) => (v == null ? '—' : (v * 100).toFixed(d) + '%')

/** 数值语气：IC/reward 越高越好（红涨），换手越高越差（绿跌），用 A 股约定 */
function toneOf(key: string, v: unknown): string {
  const n = Number(v)
  if (!Number.isFinite(n)) return ''
  if (key === 'turnover' || key === 'len') return ''
  return n > 0 ? 'alp-tone-pos' : n < 0 ? 'alp-tone-neg' : ''
}

// ─────────── 详情抽屉 ───────────
const drawerOpen = ref(false)
const detail = ref<EliteDetailResp | null>(null)
const detailLoading = ref(false)

async function openDetail(row: Record<string, unknown>) {
  const r = row as unknown as EliteRow
  drawerOpen.value = true
  detailLoading.value = true
  detail.value = null
  try {
    detail.value = await getEliteDetail(r.seed, r.id)
  } catch (e) {
    toast.error(e instanceof Error ? e.message : '详情加载失败')
  } finally {
    detailLoading.value = false
  }
}

const detailMetrics = computed<MetricItem[]>(() => {
  const r = detail.value?.record
  if (!r) return []
  return [
    { k: 'reward', v: raw(r.reward, 4), hint: '搜索段综合分，只用于筛选候选，不是收益' },
    { k: 'IC', v: raw(r.ic, 4), tone: (r.ic || 0) >= 0 ? 'up' : 'down', hint: '秩相关，搜索段样本内' },
    { k: 'ICIR', v: raw(r.icir, 3), tone: (r.icir || 0) >= 0 ? 'up' : 'down' },
    { k: 'IC_std', v: raw(r.ic_std, 4) },
    { k: '超额z', v: raw(r.long, 3), tone: (r.long || 0) >= 0 ? 'up' : 'down',
      hint: '标准化超额：mean((Top10% − 等权池) / 当日离散度)，不是收益率' },
    { k: '日相对胜率', v: pctp(r.long_win), hint: '当天跑赢等权池的天数占比（基准≈50%），不是赚钱概率' },
    { k: '换手', v: pct(r.turnover) },
    { k: '覆盖率', v: pct(r.coverage) },
    { k: '分段最差', v: raw(r.seg_min, 3) },
    { k: '唯一性', v: raw(r.unique, 2) },
    { k: '长度', v: r.len == null ? '—' : String(r.len) },
    { k: '最大相似', v: raw(r.max_sim, 3), hint: '与已收因子池的最大相似度（越低越新）' },
    { k: '方向', v: r.orient == null ? '—' : r.orient > 0 ? '正向' : '反向', hint: '验证段决定的方向，评估时乘 orient' },
    { k: '有效天数', v: r.n_days == null ? '—' : String(r.n_days) },
  ]
})

async function copyText(text: string, what: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success(`已复制${what}`)
  } catch {
    toast.error('复制失败（浏览器限制）')
  }
}

/** 导出当前筛选结果（最多 400 条）为 CSV */
const exporting = ref(false)
async function exportCsv() {
  exporting.value = true
  try {
    const r = await getElites({
      seed: seed.value || undefined,
      q: q.value.trim() || undefined,
      sort: sort.value,
      order: order.value,
      limit: 400,
      offset: 0,
      min_ic: minIc.value || undefined,
      max_turnover: maxTurnover.value || undefined,
      min_coverage: minCoverage.value || undefined,
      max_len: maxLen.value || undefined,
      status: statusFilter.value || undefined,
    })
    const head = ['id', 'rank', 'formula', 'reward', 'ic', 'icir', 'long', 'long_win',
      'turnover', 'coverage', 'seg_min', 'len', 'orient', 'n_days', 'max_sim']
    const lines = [head.join(',')]
    for (const it of r.items) {
      lines.push([
        it.id, it.rank, `"${(it.formula || '').replace(/"/g, '""')}"`,
        it.reward ?? '', it.ic ?? '', it.icir ?? '', it.long ?? '', it.long_win ?? '',
        it.turnover ?? '', it.coverage ?? '', it.seg_min ?? '', it.len ?? '',
        it.orient ?? '', it.n_days ?? '', it.max_sim ?? '',
      ].join(','))
    }
    const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `alpha_elites_${seed.value}_${Date.now()}.csv`
    a.click()
    URL.revokeObjectURL(a.href)
    toast.success(`已导出 ${r.items.length} 条`)
  } catch (e) {
    toast.error(e instanceof Error ? e.message : '导出失败')
  } finally {
    exporting.value = false
  }
}

const hasFilters = computed(() =>
  !!(q.value || minIc.value || maxTurnover.value || minCoverage.value || maxLen.value || statusFilter.value),
)

/** 样本内 → 样本外 校准：把"因子库的漂亮指标"和"测试段真实结果"并排放 */
const calib = computed(() => data.value?.calibration || null)
const zfmt = (v: number | null | undefined) => (v == null ? '—' : (v >= 0 ? '+' : '') + v.toFixed(3))
</script>

<template>
  <SectionCard
    title="精英因子库"
    desc="每个种子 400 条候选表达式。点行看详情；公式已按算子/特征/常数着色。"
    :padded="false"
  >
    <template #actions>
      <div class="alp-tools">
        <button class="ui-btn ui-btn--sm" :disabled="exporting" @click="exportCsv">
          <Icon name="download" :size="14" />{{ exporting ? '导出中…' : '导出 CSV' }}
        </button>
        <button class="ui-btn ui-btn--sm" :class="{ 'ui-btn--primary': showFilters || hasFilters }" @click="showFilters = !showFilters">
          <Icon name="filter" :size="14" />筛选{{ hasFilters ? '·' : '' }}
        </button>
      </div>
    </template>

    <!-- 口径校准条：先说清"这些数字是什么"，再让人看表 -->
    <div v-if="calib" class="calib">
      <div class="calib__warn">
        <Icon name="alert" :size="14" />
        <span>
          下表全部是<b>搜索段（2010–2020）样本内</b>指标。
          <b>日胜率</b>是「Top10% 当天跑赢等权池」的天数占比（基准≈50%），<b>不是赚钱概率</b>；
          <b>超额z</b>是标准化超额（z 值），<b>不是收益率</b>。
        </span>
      </div>
      <div class="calib__grid">
        <div class="calib__col">
          <div class="calib__k">搜索段 · 样本内<b>（本表）</b></div>
          <template v-if="calib.search_segment">
            <div class="calib__row"><span>IC 中位</span><b class="alp-num">{{ zfmt(calib.search_segment.ic_median) }}</b></div>
            <div class="calib__row"><span>日胜率 中位</span><b class="alp-num">{{ pctp(calib.search_segment.daily_win_median) }}</b></div>
            <div class="calib__row"><span>超额z 中位</span><b class="alp-num">{{ zfmt(calib.search_segment.excess_z_median) }}</b></div>
          </template>
        </div>
        <div class="calib__arrow">→</div>
        <div class="calib__col" v-if="calib.out_of_sample">
          <div class="calib__k">验证段 · 非搜索段</div>
          <div class="calib__row"><span>IC 中位</span><b class="alp-num">{{ zfmt(calib.out_of_sample.validation.ic_median) }}</b></div>
          <div class="calib__row"><span>日胜率 中位</span><b class="alp-num">{{ pctp(calib.out_of_sample.validation.daily_win_median) }}</b></div>
          <div class="calib__row"><span>随机基线日胜率</span><b class="alp-num faint">{{ pctp(calib.out_of_sample.random_baseline.validation_daily_win_median) }}</b></div>
        </div>
        <div class="calib__arrow">→</div>
        <div class="calib__col calib__col--bad" v-if="calib.out_of_sample">
          <div class="calib__k">测试段 · 2024–2026（已污染）</div>
          <div class="calib__row"><span>GPT 组合超额</span><b class="alp-num alp-tone-neg">{{ pct(calib.out_of_sample.test.excess_median) }}</b></div>
          <div class="calib__row"><span>跑赢基准占比</span><b class="alp-num alp-tone-neg">{{ pctp(calib.out_of_sample.test.beat_bench) }}</b></div>
          <div class="calib__row"><span>随机基线超额</span><b class="alp-num">{{ pct(calib.out_of_sample.random_baseline.test_excess_median) }}</b></div>
          <div class="calib__row"><span>随机基线跑赢占比</span><b class="alp-num">{{ pctp(calib.out_of_sample.random_baseline.beat_bench) }}</b></div>
        </div>
      </div>
      <div v-if="calib.out_of_sample" class="calib__note">
        {{ calib.out_of_sample.note }}
        <span class="alp-faint">（验证/测试段取 eval/summary.json · seed {{ calib.out_of_sample.eval_seed }} · 5 日调仓口径）</span>
      </div>
    </div>

    <!-- 工具条 -->
    <div class="elite-tools">
      <div class="alp-tools">
        <select v-model="seed" class="ui-select ui-select--sm" style="width: 150px" title="种子（不同随机初始化）">
          <option v-for="s in seeds" :key="s" :value="s">{{ s }}</option>
        </select>
        <input
          v-model="q"
          class="ui-input ui-input--sm"
          style="width: 200px"
          placeholder="搜索表达式，如 STD5 / turnover"
          @input="debouncedLoad"
        />
        <select v-model="sort" class="ui-select ui-select--sm" style="width: 130px">
          <option v-for="o in SORTS" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
        <button class="ui-btn ui-btn--sm" :title="order === 'desc' ? '当前降序' : '当前升序'"
                @click="order = order === 'desc' ? 'asc' : 'desc'">
          <Icon name="trending" :size="14" :style="{ transform: order === 'desc' ? 'none' : 'scaleY(-1)' }" />
          {{ order === 'desc' ? '降序' : '升序' }}
        </button>
        <button v-if="hasFilters" class="ui-btn ui-btn--sm ui-btn--ghost" @click="resetFilters">重置</button>
      </div>

      <div v-if="showFilters" class="elite-filters">
        <FormField label="最小 |IC|" hint="例如 0.03">
          <input v-model="minIc" class="ui-input ui-input--sm" style="width: 92px" placeholder="0.03" />
        </FormField>
        <FormField label="最大换手" hint="0~1，越小越省成本">
          <input v-model="maxTurnover" class="ui-input ui-input--sm" style="width: 92px" placeholder="0.30" />
        </FormField>
        <FormField label="最小覆盖" hint="0~1，要求横截面覆盖">
          <input v-model="minCoverage" class="ui-input ui-input--sm" style="width: 92px" placeholder="0.90" />
        </FormField>
        <FormField label="最大长度" hint="表达式树 token 数">
          <select v-model="maxLen" class="ui-select ui-select--sm" style="width: 92px">
            <option value="">不限</option>
            <option value="5">≤ 5</option>
            <option value="8">≤ 8</option>
            <option value="12">≤ 12</option>
            <option value="20">≤ 20</option>
          </select>
        </FormField>
        <FormField label="状态" hint="搜索期是否有效">
          <select v-model="statusFilter" class="ui-select ui-select--sm" style="width: 96px">
            <option value="">全部</option>
            <option value="ok">ok</option>
          </select>
        </FormField>
      </div>
    </div>

    <!-- 概要 -->
    <div v-if="data" class="elite-summary">
      <span class="alp-faint">
        命中 <b class="alp-num" style="color: var(--text)">{{ data.filtered }}</b> / {{ data.total }} 条
        · 第 {{ page }} / {{ totalPages }} 页
      </span>
      <span class="alp-faint">
        默认展示 {{ data.seed }}；表达式长度分布
        <span class="mono">{{ Object.keys(data.facets.len).length }}</span> 档
      </span>
    </div>

    <!-- 表格 -->
    <div v-if="loading" style="padding: var(--sp-4)"><LoadingBlock :rows="8" /></div>
    <div v-else-if="error" class="alp-empty">
      <Icon name="alert" :size="22" /><div>{{ error }}</div>
      <button class="ui-btn ui-btn--sm" @click="load">重试</button>
    </div>
    <DataTable
      v-else
      :columns="COLUMNS"
      :rows="rows"
      row-key="id"
      :page-size="0"
      compact
      storage-key="alpha-elites"
      @row-click="openDetail"
    >
      <template #cell-rank="{ row }">
        <span class="alp-num faint">{{ (row as unknown as EliteRow).rank }}</span>
      </template>
      <template #cell-formula="{ row }">
        <FormulaText :formula="(row as unknown as EliteRow).formula" size="sm" />
      </template>
      <template #cell-reward="{ row }">
        <span class="alp-num">{{ raw((row as unknown as EliteRow).reward, 3) }}</span>
      </template>
      <template #cell-ic="{ row }">
        <span class="alp-num" :class="toneOf('ic', (row as unknown as EliteRow).ic)">
          {{ raw((row as unknown as EliteRow).ic, 4) }}
        </span>
      </template>
      <template #cell-icir="{ row }">
        <span class="alp-num" :class="toneOf('icir', (row as unknown as EliteRow).icir)">
          {{ raw((row as unknown as EliteRow).icir, 2) }}
        </span>
      </template>
      <template #cell-long="{ row }">
        <span class="alp-num" :class="toneOf('long', (row as unknown as EliteRow).long)"
              :title="`标准化超额 z = mean((Top10%收益 − 等权池收益) / 当日横截面离散度)；不是收益率`">
          {{ raw((row as unknown as EliteRow).long, 3) }}
        </span>
      </template>
      <template #cell-long_win="{ row }">
        <span class="alp-num faint"
              :title="`日相对胜率 = Top10% 组合当天跑赢等权池的天数占比（基准线≈50%）；不是赚钱概率，且为搜索段样本内`">
          {{ pctp((row as unknown as EliteRow).long_win) }}
        </span>
      </template>
      <template #cell-turnover="{ row }">
        <span class="alp-num faint">{{ pct((row as unknown as EliteRow).turnover) }}</span>
      </template>
      <template #cell-coverage="{ row }">
        <span class="alp-num faint">{{ pct((row as unknown as EliteRow).coverage) }}</span>
      </template>
      <template #cell-seg_min="{ row }">
        <span class="alp-num faint">{{ raw((row as unknown as EliteRow).seg_min, 2) }}</span>
      </template>
      <template #cell-len="{ row }">
        <span class="alp-tag">{{ (row as unknown as EliteRow).len }}</span>
      </template>
    </DataTable>

    <!-- 分页 -->
    <div v-if="!loading && !error && data && totalPages > 1" class="elite-pager">
      <button class="ui-btn ui-btn--sm" :disabled="page <= 1" @click="page = 1">首页</button>
      <button class="ui-btn ui-btn--sm" :disabled="page <= 1" @click="page--">上一页</button>
      <span class="alp-faint alp-num">{{ page }} / {{ totalPages }}</span>
      <button class="ui-btn ui-btn--sm" :disabled="page >= totalPages" @click="page++">下一页</button>
      <button class="ui-btn ui-btn--sm" :disabled="page >= totalPages" @click="page = totalPages">末页</button>
    </div>
  </SectionCard>

  <!-- 详情抽屉 -->
  <Drawer v-model:open="drawerOpen" title="因子详情" :desc="detail ? `${detail.record.id} · reward 排名 ${detail.reward_rank}/${detail.total}` : '加载中'" :width="560">
    <div v-if="detailLoading" class="alp-drawer"><LoadingBlock :rows="6" /></div>
    <div v-else-if="detail" class="alp-drawer">
      <div>
        <div class="alp-kicker" style="margin-bottom: 6px">Expression</div>
        <div class="alp-formula-box" style="cursor: text">
          <FormulaText :formula="detail.record.formula" size="lg" />
        </div>
        <div class="alp-tools" style="margin-top: 8px">
          <button class="ui-btn ui-btn--sm" @click="copyText(detail.record.formula, '表达式')">
            <Icon name="save" :size="13" />复制表达式
          </button>
          <button class="ui-btn ui-btn--sm" @click="copyText(JSON.stringify(detail.record, null, 2), '完整指标 JSON')">
            <Icon name="columns" :size="13" />复制 JSON
          </button>
          <span class="alp-tag alp-tag--gold">reward 排名 {{ detail.reward_rank }} / {{ detail.total }}</span>
        </div>
      </div>

      <div>
        <div class="alp-kicker" style="margin-bottom: 6px">Metrics（验证段）</div>
        <MetricRibbon :items="detailMetrics" :min-width="104" />
      </div>

      <div>
        <div class="alp-kicker" style="margin-bottom: 6px">Token 序列</div>
        <div class="alp-tools" style="gap: 4px">
          <span v-for="(t, i) in detail.record.tokens || []" :key="i" class="alp-tag mono">{{ t }}</span>
        </div>
        <div class="alp-faint" style="margin-top: 6px">
          token 是模型词表下标，与后端 expr.py 的 vocab 一一对应；公式由 token 序列解码得到。
        </div>
      </div>

      <div>
        <div class="alp-kicker" style="margin-bottom: 6px">按 reward 的邻居</div>
        <table class="alp-table">
          <thead><tr><th>#</th><th class="num">reward</th><th class="num">IC</th><th>表达式</th></tr></thead>
          <tbody>
            <tr v-for="n in detail.neighbors" :key="n.id">
              <td class="num">{{ n.rank }}</td>
              <td class="num">{{ raw(n.reward, 3) }}</td>
              <td class="num">{{ raw(n.ic, 4) }}</td>
              <td><FormulaText :formula="n.formula" size="sm" /></td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="alp-verdict alp-verdict--warn">
        <Icon name="alert" :size="14" />
        <span>
          这里的指标全部来自<b>搜索段（2010–2020）</b>，是样本内数值：
          「超额z」是标准化超额（不是收益率），「日胜率」是跑赢等权池的天数占比（不是赚钱概率）。
          同一批因子在测试段的真实结果是<b>负超额</b>（见「搜索与对照」页）—— 这正是本项目最大的教训。
        </span>
      </div>
    </div>
  </Drawer>
</template>

<style scoped>
.calib {
  border-bottom: 1px solid var(--border-soft);
  background: color-mix(in srgb, var(--warn) 4%, transparent);
}
.calib__warn {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  padding: 9px var(--sp-4);
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--text-sub);
  border-bottom: 1px dashed var(--border-soft);
}
.calib__warn :deep(svg) { color: var(--warn); flex: none; margin-top: 2px; }
.calib__warn b { color: var(--text); font-weight: 650; }
.calib__grid {
  display: flex;
  align-items: stretch;
  gap: var(--sp-3);
  padding: var(--sp-3) var(--sp-4);
  flex-wrap: wrap;
}
.calib__col {
  flex: 1 1 190px;
  min-width: 180px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  background: var(--bg);
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.calib__col--bad { border-color: color-mix(in srgb, var(--down) 30%, var(--border-soft)); }
.calib__k {
  font-size: 10.5px;
  letter-spacing: 0.06em;
  color: var(--text-faint);
  margin-bottom: 3px;
}
.calib__k b { color: var(--text-sub); }
.calib__row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
  color: var(--text-sub);
}
.calib__arrow { align-self: center; color: var(--text-faint); font-family: var(--font-num); }
.calib__note {
  padding: 0 var(--sp-4) var(--sp-3);
  font-size: 11px;
  line-height: 1.65;
  color: var(--text-sub);
}
.elite-tools {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  padding: var(--sp-3) var(--sp-4);
  border-bottom: 1px solid var(--border-soft);
}
.elite-filters {
  display: flex;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--bg);
  border: 1px dashed var(--border-soft);
}
.elite-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 8px var(--sp-4);
  border-bottom: 1px solid var(--border-soft);
  flex-wrap: wrap;
}
.elite-pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: var(--sp-3) var(--sp-4);
  border-top: 1px solid var(--border-soft);
}
</style>
