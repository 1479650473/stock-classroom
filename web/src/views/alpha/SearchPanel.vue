<script setup lang="ts">
/**
 * 搜索与对照：搜得到什么（训练曲线 / 唯一率）→ 搜出来的东西值不值钱（GPT vs 随机）。
 *
 * 这是整页最"扎心"的一屏，必须把结论摆在图表前面：
 * 两轮独立切分 × 三种子配对，GPT 全部落后同预算随机搜索。
 */
import { computed, nextTick, onMounted, ref } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import Icon from '@/components/Icon.vue'
import { useEChart } from '@/composables/useEChart'
import { chartTokens } from '@/lib/chartTheme'
import { getCompare, getSearchAnalysis, getTrainLog } from '@/api/alphaGpt'
import type { CompareResp, SearchAnalysisResp, TrainLogResp } from '@/api/alphaGpt'

const loading = ref(true)
const error = ref('')
const log = ref<TrainLogResp | null>(null)
const sq = ref<SearchAnalysisResp | null>(null)
const cmp = ref<CompareResp | null>(null)
const seeds = ref<string[]>([])
const seed = ref('')

// ─────────── 图 1：训练曲线 ───────────
const curveEl = ref<HTMLElement | null>(null)

/** 单调历史最佳：把「本轮最佳」逐点取 running max（缺失点沿用上一值，避免折线开天窗） */
function runningMax(xs: (number | null | undefined)[]): (number | null)[] {
  let best: number | null = null
  return xs.map((v) => {
    if (typeof v === 'number' && Number.isFinite(v) && (best == null || v > best)) best = v
    return best
  })
}

const { draw: drawCurve } = useEChart(curveEl, () => {
  const t = chartTokens()
  const pts = log.value?.points || []
  const iters = pts.map((p) => p.iter)
  const bestReward = runningMax(pts.map((p) => p.reward_max))
  const bestIc = runningMax(pts.map((p) => p.best_ic))
  return {
    animationDuration: 380,
    grid: { left: 52, right: 52, top: 30, bottom: 26 },
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: {
      top: 0, right: 0, itemWidth: 12, itemHeight: 8,
      textStyle: { color: t.textSub, fontSize: 11 },
      data: ['每轮最高', '历史最佳奖励', '历史最佳IC'],
    },
    xAxis: {
      type: 'category', data: iters, boundaryGap: false,
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textFaint, fontSize: 10 },
      splitLine: { show: false },
    },
    yAxis: [
      {
        type: 'value', name: '奖励', nameTextStyle: { color: t.textFaint, fontSize: 10 },
        axisLabel: { color: t.textFaint, fontSize: 10 },
        splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.55 } },
      },
      {
        type: 'value', name: 'IC', nameTextStyle: { color: t.textFaint, fontSize: 10 },
        axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => v.toFixed(3) },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '每轮最高', type: 'line', showSymbol: false,
        data: pts.map((p) => p.reward_max),
        lineStyle: { width: 1, color: t.gold, opacity: 0.5 }, itemStyle: { color: t.gold },
      },
      {
        // 单调不降 → 一眼看出"从第几轮开始不再破纪录"（本模型约在 300 轮后停滞）
        name: '历史最佳奖励', type: 'line', step: 'end', showSymbol: false,
        data: bestReward,
        lineStyle: { width: 2.2, color: t.accent }, itemStyle: { color: t.accent },
        areaStyle: { color: t.accent, opacity: 0.07 },
      },
      {
        name: '历史最佳IC', type: 'line', step: 'end', showSymbol: false, yAxisIndex: 1,
        data: bestIc,
        lineStyle: { width: 1.4, type: 'dashed', color: t.info },
        itemStyle: { color: t.info },
      },
    ],
  } as Record<string, unknown>
})

// ─────────── 图 2：逐种子超额对照 ───────────
const pairEl = ref<HTMLElement | null>(null)
const { draw: drawPair } = useEChart(pairEl, () => {
  const t = chartTokens()
  const blocks = cmp.value?.blocks || []
  return {
    animationDuration: 380,
    grid: { left: 46, right: 16, top: 32, bottom: 24 },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'shadow' },
      valueFormatter: (v: unknown) => (v == null ? '—' : `${(Number(v) * 100).toFixed(2)}%`),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: blocks.map((b) => `seed ${b.seed}`),
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textSub, fontSize: 11 },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value', name: '超额', nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.55 } },
    },
    series: [
      {
        name: 'GPT 搜索', type: 'bar', barWidth: 18,
        data: blocks.map((b) => b.gpt.excess),
        itemStyle: { color: t.accent, borderRadius: [3, 3, 0, 0] },
        label: {
          show: true, position: 'inside', fontSize: 10, color: '#fff',
          formatter: (p: { value: number }) => `${(p.value * 100).toFixed(1)}`,
        },
      },
      {
        name: '随机同预算', type: 'bar', barWidth: 18,
        data: blocks.map((b) => b.random.excess),
        itemStyle: { color: t.gold, borderRadius: [3, 3, 0, 0] },
        label: {
          show: true, position: 'inside', fontSize: 10, color: '#14110b',
          formatter: (p: { value: number }) => `${(p.value * 100).toFixed(1)}`,
        },
      },
    ],
  } as Record<string, unknown>
})

// ─────────── 图 3：预算曲线 ───────────
const budgetEl = ref<HTMLElement | null>(null)
const { draw: drawBudget } = useEChart(budgetEl, () => {
  const t = chartTokens()
  const rows = cmp.value?.budget_curve || []
  return {
    animationDuration: 380,
    grid: { left: 48, right: 20, top: 30, bottom: 30 },
    tooltip: {
      trigger: 'axis',
      valueFormatter: (v: unknown) => (v == null ? '—' : `${(Number(v) * 100).toFixed(2)}%`),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: rows.map((r) => r.budget.toLocaleString()),
      name: '随机搜索预算', nameLocation: 'middle', nameGap: 22,
      nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textSub, fontSize: 10 },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.55 } },
    },
    series: [
      {
        name: '随机组合年化', type: 'line', smooth: true, symbolSize: 6,
        data: rows.map((r) => r.ann), lineStyle: { width: 2, color: t.accent }, itemStyle: { color: t.accent },
      },
      {
        name: '超额', type: 'line', smooth: true, symbolSize: 6,
        data: rows.map((r) => r.excess), lineStyle: { width: 2, color: t.gold }, itemStyle: { color: t.gold },
        areaStyle: { color: t.gold, opacity: 0.08 },
      },
      {
        name: '基准', type: 'line', symbol: 'none', lineStyle: { width: 1, type: 'dashed', color: t.textFaint },
        data: rows.map((r) => r.bench),
      },
    ],
  } as Record<string, unknown>
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [l, s, c] = await Promise.all([getTrainLog(undefined, 160), getSearchAnalysis(), getCompare()])
    log.value = l
    sq.value = s
    cmp.value = c
    seed.value = l.seed
    loading.value = false          // 必须先落下 loading，下方 ref 才会被渲染
    await nextTick()
    drawCurve(); drawPair(); drawBudget()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
    loading.value = false
  }
}

async function switchSeed(v: string) {
  seed.value = v
  const l = await getTrainLog(v, 160)
  log.value = l
  await nextTick()
  drawCurve()
}

onMounted(load)

// ─────────── 派生 ───────────
const pairRows = computed(() => {
  const p = cmp.value?.pairs || {}
  return Object.entries(p).map(([s, v]) => ({ seed: s, ...v }))
})

const verdict = computed(() => {
  const rows = pairRows.value
  if (!rows.length) return null
  const better = rows.filter((r) => r.gpt_better).length
  const sig = rows.filter((r) => r.significant).length
  const worseSig = rows.filter((r) => r.significant && !r.gpt_better).length
  return { better, total: rows.length, sig, worseSig }
})

const gptAvgExcess = computed(() => avg(cmp.value?.blocks.map((b) => b.gpt.excess) || []))
const rndAvgExcess = computed(() => avg(cmp.value?.blocks.map((b) => b.random.excess) || []))

function avg(xs: (number | null | undefined)[]): number | null {
  const v = xs.filter((x): x is number => typeof x === 'number' && Number.isFinite(x))
  if (!v.length) return null
  return v.reduce((a, b) => a + b, 0) / v.length
}
const pct = (v: number | null | undefined, d = 2) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`
const num = (v: number | null | undefined, d = 3) => (v == null ? '—' : v.toFixed(d))

const SQ_ROWS = [
  { key: 'unique_rate', label: '唯一率', hint: '不同表达式 / 采样总数。低 = 搜索严重收敛' },
  { key: 'entropy', label: '熵', hint: '候选分布熵，越低越集中在少数模板' },
  { key: 'family_kinds', label: '族数', hint: '用到的算子族数量' },
  { key: 'unique_total', label: '唯一表达式', hint: '搜索期产出的不同表达式数' },
  { key: 'sampled_total', label: '采样总数', hint: '总采样次数（预算）' },
] as const

function sqVal(k: string, v: number): string {
  if (k === 'unique_rate') return `${(v * 100).toFixed(1)}%`
  if (k === 'entropy') return v.toFixed(2)
  return v.toLocaleString()
}
</script>

<template>
  <div v-if="loading" style="padding: var(--sp-5)"><LoadingBlock :rows="8" /></div>
  <div v-else-if="error" class="alp-empty">
    <Icon name="alert" :size="22" /><div>{{ error }}</div>
    <button class="ui-btn ui-btn--sm" @click="load">重试</button>
  </div>

  <div v-else class="alp-grid" style="grid-template-columns: 1fr">
    <!-- 判定：放在最前面 -->
    <div class="alp-verdict alp-verdict--neg">
      <Icon name="alert" :size="16" />
      <span>
        <b>结论：GPT 搜索没有跑赢同预算随机搜索。</b>
        三种子配对超额差
        <span class="alp-num">GPT {{ pct(gptAvgExcess) }}</span> vs
        <span class="alp-num">随机 {{ pct(rndAvgExcess) }}</span>
        （每种子 {{ cmp?.blocks[0]?.gpt.n ?? '—' }} 个调仓期，时间区块 bootstrap）。
        <template v-if="verdict">
          三个种子里 GPT 胜出 <b>{{ verdict.better }}</b> 个，其中差异显著的
          <b>{{ verdict.sig }}</b> 个，而显著且方向为负的有 <b>{{ verdict.worseSig }}</b> 个。
        </template>
      </span>
    </div>

    <div class="alp-grid alp-grid--2">
      <!-- 训练曲线 -->
      <SectionCard title="搜索训练曲线" desc="奖励上升 ≠ 样本外有效；看曲线是否在收敛后停滞">
        <template #actions>
          <select class="ui-select ui-select--sm" style="width: 150px" :value="seed" @change="switchSeed(($event.target as HTMLSelectElement).value)">
            <option v-for="s in log?.seeds || []" :key="s" :value="s">{{ s }}</option>
          </select>
        </template>
        <div ref="curveEl" style="height: 260px; width: 100%" />
        <div v-if="log" class="alp-tools" style="margin-top: 8px">
          <span class="alp-tag">{{ log.n_iters }} iter</span>
          <span class="alp-tag">耗时 {{ log.final.elapsed_sec }}s</span>
          <span class="alp-tag alp-tag--gold">best reward {{ num(log.final.best_reward, 3) }}</span>
          <span class="alp-tag">best IC {{ num(log.final.best_ic, 4) }}</span>
        </div>
      </SectionCard>

      <!-- 搜索质量 -->
      <SectionCard title="搜索质量" desc="唯一率 6–9% 意味着绝大多数采样只是在重复已有模板">
        <div v-if="sq" class="sq-grid">
          <div v-for="s in Object.keys(sq.seeds)" :key="s" class="sq-card">
            <div class="sq-card__head">
              <span class="alp-tag alp-tag--purple">{{ s }}</span>
              <span class="alp-faint">预算 {{ sq.seeds[s].sampled_total.toLocaleString() }}</span>
            </div>
            <div class="sq-card__rows">
              <div v-for="r in SQ_ROWS" :key="r.key" class="sq-row" :title="r.hint">
                <span class="alp-faint">{{ r.label }}</span>
                <span class="alp-num" style="font-weight: 650">{{ sqVal(r.key, (sq.seeds[s] as unknown as Record<string, number>)[r.key]) }}</span>
              </div>
            </div>
            <div class="sq-windows" :title="'逐段唯一率：' + sq.seeds[s].unique_rate_windows.map((w) => (w * 100).toFixed(0) + '%').join(' → ')">
              <span v-for="(w, i) in sq.seeds[s].unique_rate_windows" :key="i" class="sq-bar"
                    :style="{ height: Math.max(3, w * 100) + '%' }" />
            </div>
          </div>
        </div>
        <div v-if="sq?.bh_direction" class="alp-verdict alp-verdict--warn" style="margin-top: var(--sp-3)">
          <Icon name="info" :size="14" />
          <span>
            随机搜索的 71 个基础因子在测试段做 BH 多重检验：
            <b>{{ sq.bh_direction.n_significant }} / 71</b> 个显著，
            其中<b>正向仅 {{ sq.bh_direction.positive }} 个</b>、负向 {{ sq.bh_direction.negative }} 个。
            即"基础因子本身在测试段就不稳"，这限制了任何搜索算法的上限。
          </span>
        </div>
      </SectionCard>
    </div>

    <div class="alp-grid alp-grid--2">
      <!-- 配对超额 -->
      <SectionCard title="逐种子超额对照" desc="同一切分、同一基准、同一 Top-K 规则；只差搜索方式">
        <div ref="pairEl" style="height: 240px; width: 100%" />
        <table class="alp-table" style="margin-top: 8px">
          <thead>
            <tr><th>种子</th><th class="num">均值差</th><th class="num">95% CI</th><th class="num">胜率</th><th>判定</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in pairRows" :key="r.seed">
              <td><span class="alp-tag">{{ r.seed }}</span></td>
              <td class="num" :class="(r.mean_diff || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.mean_diff, 3) }}</td>
              <td class="num faint">[{{ pct(r.ci_low, 2) }}, {{ pct(r.ci_high, 2) }}]</td>
              <td class="num faint">{{ r.win_rate == null ? '—' : (r.win_rate * 100).toFixed(1) + '%' }}</td>
              <td>
                <span class="alp-tag" :class="r.significant ? 'alp-tag--neg' : ''">
                  {{ r.significant ? '显著' : '不显著' }}{{ r.gpt_better ? '（GPT 胜）' : '（随机胜）' }}
                </span>
              </td>
            </tr>
          </tbody>
          <caption>均值差 = GPT − 随机（单期超额差）；胜率 = GPT 跑赢随机的调仓期占比。</caption>
        </table>
      </SectionCard>

      <!-- 预算曲线 -->
      <SectionCard title="随机预算曲线" desc="随机搜索本身随预算上升 —— 这解释了为什么「同预算对照」必须报告">
        <div ref="budgetEl" style="height: 240px; width: 100%" />
        <table class="alp-table" style="margin-top: 8px">
          <thead><tr><th class="num">预算</th><th class="num">年化</th><th class="num">基准</th><th class="num">超额</th><th class="num">Sharpe</th></tr></thead>
          <tbody>
            <tr v-for="r in cmp?.budget_curve || []" :key="r.budget">
              <td class="num">{{ r.budget.toLocaleString() }}</td>
              <td class="num">{{ pct(r.ann) }}</td>
              <td class="num faint">{{ pct(r.bench) }}</td>
              <td class="num" :class="r.excess >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.excess) }}</td>
              <td class="num faint">{{ num(r.sharpe, 2) }}</td>
            </tr>
          </tbody>
          <caption>预算 ↑ 超额 ↑：随机搜到 50,000 条时超额转正（+4.3%），说明"搜得多"比"搜得聪明"更关键。</caption>
        </table>
      </SectionCard>
    </div>

    <!-- 分年 + ML 基线 -->
    <div class="alp-grid alp-grid--2">
      <SectionCard title="分年对照" desc="GPT 与随机在各年度的超额；任何一年为正都不代表稳定">
        <table class="alp-table">
          <thead>
            <tr><th>年份</th><th class="num">GPT 超额</th><th class="num">随机超额</th><th class="num">差</th></tr>
          </thead>
          <tbody>
            <template v-for="row in cmp?.by_year || []" :key="row.year">
              <tr v-for="(v, s) in row.seeds" :key="row.year + s">
                <td>{{ row.year }} <span class="alp-tag">{{ s }}</span></td>
                <td class="num" :class="(v.gpt.excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(v.gpt.excess) }}</td>
                <td class="num" :class="(v.random.excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(v.random.excess) }}</td>
                <td class="num">{{ pct((v.gpt.excess || 0) - (v.random.excess || 0)) }}</td>
              </tr>
            </template>
          </tbody>
        </table>
      </SectionCard>

      <SectionCard title="ML 基线对照" desc="若不搜索、直接用 71 个基础因子做机器学习组合，会怎样？">
        <table class="alp-table">
          <thead><tr><th>模型</th><th class="num">年化</th><th class="num">超额</th><th class="num">Sharpe</th></tr></thead>
          <tbody>
            <tr v-for="(v, k) in cmp?.ml_baseline || {}" :key="k">
              <td>
                <span style="font-weight: 600">{{ k }}</span>
                <div class="alp-faint">{{ v.formula }}</div>
              </td>
              <td class="num">{{ pct(v.ann) }}</td>
              <td class="num" :class="v.excess >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(v.excess) }}</td>
              <td class="num faint">{{ num(v.sharpe, 2) }}</td>
            </tr>
          </tbody>
          <caption>
            训练样本 {{ (cmp?.ml_train_n || 0).toLocaleString() }}；同期基准超额 0。
            若 ML 也跑输基准，问题就不在"搜索算法"，而在因子池与组合方式。
          </caption>
        </table>
      </SectionCard>
    </div>
  </div>
</template>

<style scoped>
.sq-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--sp-3);
}
.sq-card {
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 10px;
  background: var(--bg);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sq-card__head { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
.sq-card__rows { display: grid; gap: 3px; }
.sq-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px; }
.sq-windows {
  display: flex;
  align-items: flex-end;
  gap: 3px;
  height: 34px;
  padding-top: 4px;
  border-top: 1px dashed var(--border-soft);
}
.sq-bar {
  flex: 1;
  background: linear-gradient(to top, color-mix(in srgb, var(--accent) 70%, transparent), var(--accent));
  border-radius: 2px 2px 0 0;
  opacity: 0.75;
}
</style>
