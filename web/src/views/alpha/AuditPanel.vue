<script setup lang="ts">
/**
 * 数据审计与因子诊断：
 *   ① 面板数据质量（异常标记率、按年/按 flag/按代码）
 *   ② 因子诊断：验证段 IC 能否迁移到测试段（这是"搜索奖励是否可信"的根问题）
 *   ③ 风格中性化前后对照
 *   ④ 组合窗口实验（窗口选择本身是过拟合来源）
 */
import { computed, nextTick, onMounted, ref } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import Icon from '@/components/Icon.vue'
import { useEChart } from '@/composables/useEChart'
import { chartTokens } from '@/lib/chartTheme'
import { getAudit, getDiagnosis, getPortfolio } from '@/api/alphaGpt'
import type { AuditResp, DiagnosisResp, PortfolioResp } from '@/api/alphaGpt'

const loading = ref(true)
const error = ref('')
const audit = ref<AuditResp | null>(null)
const diag = ref<DiagnosisResp | null>(null)
const port = ref<PortfolioResp | null>(null)

const pct = (v: number | null | undefined, d = 2) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`
const num = (v: number | null | undefined, d = 3) => (v == null ? '—' : v.toFixed(d))

// ─────────── 异常按年 ───────────
const yearEl = ref<HTMLElement | null>(null)
const { draw: drawYear } = useEChart(yearEl, () => {
  const t = chartTokens()
  const rows = audit.value?.by_year || []
  return {
    animationDuration: 380,
    grid: { left: 46, right: 14, top: 16, bottom: 26 },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'shadow' },
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    xAxis: {
      type: 'category', data: rows.map((r) => r.year),
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textSub, fontSize: 10 }, axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      axisLabel: { color: t.textFaint, fontSize: 10 },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.5 } },
    },
    series: [{
      type: 'bar', barWidth: 14,
      data: rows.map((r) => r.count),
      itemStyle: { color: t.warn, borderRadius: [2, 2, 0, 0], opacity: 0.85 },
    }],
  } as Record<string, unknown>
})

// ─────────── 验证段 IC → 测试段 IC 散点 ───────────
const scatterEl = ref<HTMLElement | null>(null)
const { draw: drawScatter } = useEChart(scatterEl, () => {
  const t = chartTokens()
  const rows = diag.value?.rows || []
  const pts: [number, number, string][] = rows
    .filter((r) => r.valid_ic != null && r.test_ic != null)
    .map((r) => [r.valid_ic as number, r.test_ic as number, r.factor] as [number, number, string])
  return {
    animationDuration: 420,
    grid: { left: 56, right: 18, top: 26, bottom: 40 },
    tooltip: {
      trigger: 'item',
      formatter: (p: { value: [number, number, string] }) =>
        `${p.value[2]}<br/>验证段 IC: ${p.value[0].toFixed(4)}<br/>测试段 IC: ${p.value[1].toFixed(4)}`,
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    xAxis: {
      type: 'value', name: '验证段 IC', nameLocation: 'middle', nameGap: 24,
      nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLabel: { color: t.textFaint, fontSize: 10 },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.5 } },
      axisLine: { lineStyle: { color: t.borderSoft } },
    },
    yAxis: {
      type: 'value', name: '测试段 IC', nameLocation: 'middle', nameGap: 38,
      nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLabel: { color: t.textFaint, fontSize: 10 },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.5 } },
      axisLine: { lineStyle: { color: t.borderSoft } },
    },
    series: [
      {
        type: 'scatter',
        symbolSize: 8,
        data: pts,
        itemStyle: { color: t.accent, opacity: 0.75 },
      },
      {
        type: 'line', symbol: 'none', silent: true,
        data: [[Math.min(-0.08, ...pts.map((p) => p[0])), Math.min(-0.08, ...pts.map((p) => p[0]))],
               [Math.max(0.08, ...pts.map((p) => p[0])), Math.max(0.08, ...pts.map((p) => p[0]))]],
        lineStyle: { width: 1, type: 'dashed', color: t.textFaint, opacity: 0.6 },
        tooltip: { show: false },
      },
    ],
  } as Record<string, unknown>
})

// ─────────── 中性化前后 ───────────
const neuEl = ref<HTMLElement | null>(null)
const { draw: drawNeu } = useEChart(neuEl, () => {
  const t = chartTokens()
  const rows = (diag.value?.neutralize?.gpt_top20 || []).slice(0, 12)
  return {
    animationDuration: 380,
    grid: { left: 48, right: 14, top: 30, bottom: 44 },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'shadow' },
      valueFormatter: (v: unknown) => (v == null ? '—' : `${(Number(v) * 100).toFixed(1)}%`),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: rows.map((_, i) => `#${i + 1}`),
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textFaint, fontSize: 10 }, axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.5 } },
    },
    series: [
      {
        name: '中性化前', type: 'bar', barWidth: 9,
        data: rows.map((r) => r.raw_excess),
        itemStyle: { color: t.info, borderRadius: [2, 2, 0, 0] },
      },
      {
        name: '中性化后', type: 'bar', barWidth: 9,
        data: rows.map((r) => r.neu_excess),
        itemStyle: { color: t.warn, borderRadius: [2, 2, 0, 0], opacity: 0.85 },
      },
    ],
  } as Record<string, unknown>
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [a, d, p] = await Promise.all([getAudit(), getDiagnosis(), getPortfolio()])
    audit.value = a
    diag.value = d
    port.value = p
    loading.value = false          // 必须先落下 loading，下方 ref 才会被渲染
    await nextTick()
    drawYear(); drawScatter(); drawNeu()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
    loading.value = false
  }
}

onMounted(load)

const auditStats = computed(() => {
  const a = audit.value
  if (!a) return []
  return [
    { label: '面板行数', value: (a.n_rows || 0).toLocaleString(), note: '日频 × 股票' },
    { label: '股票数', value: (a.n_codes || 0).toLocaleString(), note: '含退市' },
    { label: '异常标记', value: (a.n_anomalies || 0).toLocaleString(), note: '只标记不剔除' },
    { label: '异常率', value: ((a.anomaly_rate || 0) * 100).toFixed(3) + '%', note: '低于 0.1% 属正常' },
    { label: '标签异常', value: String(a.n_label_anomalies ?? '—'), note: '|y| > 2' },
  ]
})

const neuSummary = computed(() => diag.value?.neutralize?.gpt_summary || null)
const singleSummary = computed(() => diag.value?.neutralize?.single_summary || null)
const styles = computed(() => diag.value?.neutralize?.style_names || [])
</script>

<template>
  <div v-if="loading" style="padding: var(--sp-5)"><LoadingBlock :rows="8" /></div>
  <div v-else-if="error" class="alp-empty">
    <Icon name="alert" :size="22" /><div>{{ error }}</div>
    <button class="ui-btn ui-btn--sm" @click="load">重试</button>
  </div>

  <div v-else class="alp-grid" style="grid-template-columns: 1fr">
    <!-- 审计摘要 -->
    <section class="alp-panel">
      <div class="alp-panel__head">
        <div>
          <div class="alp-sec__title">数据审计</div>
          <div class="alp-sec__desc">{{ audit?.caveat }}</div>
        </div>
        <span class="alp-tag alp-tag--gold">{{ audit?.artifact.mtime }}</span>
      </div>
      <div class="alp-panel__body">
        <div class="alp-grid alp-grid--4" style="gap: var(--sp-3)">
          <div v-for="s in auditStats" :key="s.label" class="alp-stat">
            <span class="alp-stat__label">{{ s.label }}</span>
            <span class="alp-stat__value" style="font-size: 19px">{{ s.value }}</span>
            <span class="alp-stat__note">{{ s.note }}</span>
          </div>
        </div>
      </div>
    </section>

    <div class="alp-grid alp-grid--2">
      <SectionCard title="异常按年度" desc="2017 年的一次性标签最多（首个交易日标记），属预期">
        <div ref="yearEl" style="height: 230px; width: 100%" />
      </SectionCard>

      <SectionCard title="异常类型与高频代码" desc="jump=价格跳变；level_shift=水平位移；first_day=首个交易日">
        <div class="alp-grid alp-grid--2" style="gap: var(--sp-4)">
          <table class="alp-table">
            <thead><tr><th>类型</th><th class="num">数量</th></tr></thead>
            <tbody>
              <tr v-for="f in audit?.by_flag || []" :key="f.flag">
                <td><span class="alp-tag">{{ f.flag }}</span></td>
                <td class="num">{{ f.count.toLocaleString() }}</td>
              </tr>
            </tbody>
          </table>
          <table class="alp-table">
            <thead><tr><th>代码</th><th class="num">异常数</th></tr></thead>
            <tbody>
              <tr v-for="c in (audit?.top_codes || []).slice(0, 8)" :key="c.code">
                <td class="mono">{{ c.code }}</td>
                <td class="num">{{ c.count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="alp-faint" style="margin-top: 8px">
          高频异常集中在北交所（920/920 段）小票 —— 流动性与首日定价问题，不是数据源 bug。
        </div>
      </SectionCard>
    </div>

    <!-- 因子诊断 -->
    <div class="alp-verdict alp-verdict--warn">
      <Icon name="alert" :size="16" />
      <span>
        <b>一个关键事实：验证段 IC 能预测测试段 IC，但验证段 reward 不能预测测试段超额。</b>
        Spearman ρ（验证 IC → 测试 IC）=
        <span class="alp-num">{{ num(diag?.spearman_valid_test_ic, 3) }}</span>；
        ρ（验证 reward → 测试超额）=
        <span class="alp-num">{{ num(diag?.spearman_valid_reward_test_excess, 3) }}</span>。
        也就是说："因子排序能力"跨期是稳定的（约 0.94），但"我们把哪些因子选出来"这一步
        没有把排序能力转换成收益 —— 问题出在<b>评估与组合</b>，不在因子本身。
      </span>
    </div>

    <div class="alp-grid alp-grid--2">
      <SectionCard title="验证段 IC → 测试段 IC" desc="71 个基础因子；虚线为 y=x">
        <div ref="scatterEl" style="height: 280px; width: 100%" />
      </SectionCard>

      <SectionCard title="风格中性化" desc="剥离市值/波动/换手/动量四类风格后的超额">
        <div ref="neuEl" style="height: 200px; width: 100%" />
        <table class="alp-table" style="margin-top: 8px">
          <thead><tr><th>口径</th><th class="num">中性化前</th><th class="num">中性化后</th></tr></thead>
          <tbody>
            <tr v-if="neuSummary">
              <td>GPT Top20 均超额</td>
              <td class="num" :class="(neuSummary.raw_mean_excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                {{ pct(neuSummary.raw_mean_excess) }}
              </td>
              <td class="num" :class="(neuSummary.neu_mean_excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                {{ pct(neuSummary.neu_mean_excess) }}
              </td>
            </tr>
            <tr v-if="singleSummary">
              <td>71 因子均超额</td>
              <td class="num" :class="(singleSummary.raw_mean_excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                {{ pct(singleSummary.raw_mean_excess) }}
              </td>
              <td class="num" :class="(singleSummary.neu_mean_excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                {{ pct(singleSummary.neu_mean_excess) }}
              </td>
            </tr>
          </tbody>
          <caption>风格暴露：{{ styles.join(' / ') }}。中性化后更差 → 之前的"收益"部分来自风格暴露而非选股。</caption>
        </table>
      </SectionCard>
    </div>

    <!-- 组合窗口 -->
    <SectionCard title="组合窗口实验" desc="71 因子 × 回看窗口 → 组合；「2024 最优」在 2025–26 是否持续？">
      <template #actions>
        <span class="alp-tag">{{ port?.n_factors }} 个因子</span>
      </template>
      <table class="alp-table">
        <thead>
          <tr>
            <th>组合</th><th class="num">窗口</th>
            <th class="num">2024 年化</th><th class="num">2024 超额</th>
            <th class="num">25–26 年化</th><th class="num">25–26 超额</th>
            <th class="num">超额衰减</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in port?.rows || []" :key="i">
            <td>
              <span class="mono" style="font-size: 11.5px">{{ r.name }}</span>
              <span v-if="i === 0" class="alp-tag alp-tag--gold" style="margin-left: 6px">2024 最优</span>
            </td>
            <td class="num">{{ r.window }}</td>
            <td class="num">{{ pct(r.ann_2024) }}</td>
            <td class="num" :class="(r.excess_2024 || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.excess_2024) }}</td>
            <td class="num">{{ pct(r.ann_2526) }}</td>
            <td class="num" :class="(r.excess_2526 || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.excess_2526) }}</td>
            <td class="num faint">{{ pct(((r.excess_2024 || 0) - (r.excess_2526 || 0))) }}</td>
          </tr>
        </tbody>
        <caption>{{ port?.caveat }}</caption>
      </table>
    </SectionCard>
  </div>
</template>
