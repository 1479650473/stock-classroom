<script setup lang="ts">
/**
 * 持有期与组合：两个子视图
 *   ① 持有期实验：5/10/20 日不重叠调仓、信号衰减、成本敏感性、稳健性与 bootstrap
 *   ② H20 组合：基础因子等权打分、20 日持有、逐期明细、持仓结构、可交易性
 *
 * 口径纪律（这一屏最容易吹牛，所以把"不能说什么"写在最上面）：
 *   · 20 日 +7.12% 是**不重叠调仓**口径的真实结果，但 31 期、bootstrap CI 跨 0 → 只是线索
 *   · 「每日错开建仓」实现的年化口径有 bug（把 20 日收益当每日收益复利），数值不可引用
 *   · H20 组合另有前视 bug，修复前任何数字都不能当结论
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import SegmentedControl from '@/components/ui/SegmentedControl.vue'
import Icon from '@/components/Icon.vue'
import { useEChart } from '@/composables/useEChart'
import { chartTokens } from '@/lib/chartTheme'
import { getH20, getHorizon } from '@/api/alphaGpt'
import type { H20Resp, HorizonResp } from '@/api/alphaGpt'

const loading = ref(true)
const error = ref('')
const sub = ref<'horizon' | 'h20'>('horizon')
const hz = ref<HorizonResp | null>(null)
const h20 = ref<H20Resp | null>(null)

const pct = (v: number | null | undefined, d = 2) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`
const num = (v: number | null | undefined, d = 3) => (v == null ? '—' : v.toFixed(d))

// ─────────── 成本敏感性 ───────────
const costEl = ref<HTMLElement | null>(null)
const { draw: drawCost } = useEChart(costEl, () => {
  const t = chartTokens()
  const rows = hz.value?.cost || []
  const holds = ['y5', 'y10', 'y20']
  const colors: Record<string, string> = { y5: t.accent, y10: t.gold, y20: t.info }
  const labels: Record<string, string> = { y5: '5 日', y10: '10 日', y20: '20 日' }
  const costs = Array.from(new Set(rows.map((r) => r.cost))).sort((a, b) => (a || 0) - (b || 0))
  return {
    animationDuration: 380,
    grid: { left: 50, right: 18, top: 32, bottom: 30 },
    tooltip: {
      trigger: 'axis',
      valueFormatter: (v: unknown) => (v == null ? '—' : `${(Number(v) * 100).toFixed(2)}%`),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: costs.map((c) => `${((c || 0) * 100).toFixed(1)}%`),
      name: '双边成本', nameLocation: 'middle', nameGap: 22,
      nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textSub, fontSize: 10 }, axisTick: { show: false },
    },
    yAxis: {
      type: 'value', name: '净超额',
      nameTextStyle: { color: t.textFaint, fontSize: 10 },
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.55 } },
    },
    series: holds.map((h) => ({
      name: labels[h],
      type: 'line',
      smooth: true,
      symbolSize: 6,
      data: costs.map((c) => {
        const row = rows.find((r) => r.key === `${h}_${c}`)
        return row?.excess_net ?? null
      }),
      lineStyle: { width: 2, color: colors[h] },
      itemStyle: { color: colors[h] },
    })),
  } as Record<string, unknown>
})

// ─────────── H20 净值 ───────────
const navEl = ref<HTMLElement | null>(null)
const { draw: drawNav } = useEChart(navEl, () => {
  const t = chartTokens()
  const d = h20.value
  const dates = (d?.periods || []).map((p) => String(p.date))
  return {
    animationDuration: 380,
    grid: { left: 52, right: 18, top: 30, bottom: 28 },
    tooltip: {
      trigger: 'axis',
      valueFormatter: (v: unknown) => (v == null ? '—' : Number(v).toFixed(4)),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: dates, boundaryGap: false,
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: string) => v.slice(2) },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value', scale: true,
      axisLabel: { color: t.textFaint, fontSize: 10 },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.55 } },
    },
    series: [
      {
        name: 'H20 组合（净）', type: 'line', smooth: true, showSymbol: false,
        data: d?.nav || [], lineStyle: { width: 2, color: t.gold }, itemStyle: { color: t.gold },
        areaStyle: { color: t.gold, opacity: 0.09 },
      },
      {
        name: '基准', type: 'line', smooth: true, showSymbol: false,
        data: d?.bench_nav || [], lineStyle: { width: 1.2, type: 'dashed', color: t.textFaint },
        itemStyle: { color: t.textFaint },
      },
    ],
  } as Record<string, unknown>
})

// ─────────── H20 逐期收益 ───────────
const barEl = ref<HTMLElement | null>(null)
const { draw: drawBars } = useEChart(barEl, () => {
  const t = chartTokens()
  const ps = h20.value?.periods || []
  return {
    animationDuration: 380,
    grid: { left: 48, right: 14, top: 26, bottom: 28 },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'shadow' },
      valueFormatter: (v: unknown) => (v == null ? '—' : `${(Number(v) * 100).toFixed(2)}%`),
      backgroundColor: 'color-mix(in srgb, var(--bg-overlay) 94%, transparent)',
      borderColor: t.border, borderWidth: 1, textStyle: { color: t.text, fontSize: 11, fontFamily: t.fontNum },
    },
    legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8, textStyle: { color: t.textSub, fontSize: 11 } },
    xAxis: {
      type: 'category', data: ps.map((p) => String(p.date).slice(4)),
      axisLine: { lineStyle: { color: t.borderSoft } },
      axisLabel: { color: t.textFaint, fontSize: 9, interval: 4 }, axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      axisLabel: { color: t.textFaint, fontSize: 10, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
      splitLine: { lineStyle: { color: t.borderSoft, opacity: 0.5 } },
    },
    series: [
      {
        name: '组合净收益', type: 'bar', barWidth: 10,
        data: ps.map((p) => p.ret_net),
        itemStyle: {
          color: (p: { value: number }) => (p.value >= 0 ? t.up : t.down),
          borderRadius: [2, 2, 0, 0],
        },
      },
      {
        name: '基准', type: 'line', symbol: 'none',
        data: ps.map((p) => p.bench),
        lineStyle: { width: 1, color: t.textFaint, type: 'dashed' },
      },
    ],
  } as Record<string, unknown>
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [a, b] = await Promise.all([getHorizon(), getH20()])
    hz.value = a
    h20.value = b
    loading.value = false          // 必须先落下 loading，下方 ref 才会被渲染
    await nextTick()
    drawCost(); drawNav(); drawBars()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
    loading.value = false
  }
}

onMounted(load)
watch(sub, async () => {
  await nextTick()
  if (sub.value === 'horizon') drawCost()
  else { drawNav(); drawBars() }
})

// ─────────── 派生 ───────────
const HZ = ['y5', 'y10', 'y20'] as const
const HZ_LABEL: Record<string, string> = { y5: '5 日', y10: '10 日', y20: '20 日' }

const btRows = computed(() =>
  HZ.map((h) => ({ h, ...(hz.value?.backtest[h] || {}) })).filter((r) => r.ann_net != null),
)

const bootRows = computed(() =>
  HZ.map((h) => ({ h, ...(hz.value?.bootstrap[h] || {}) })).filter((r) => r.ci_low != null),
)

const robustRows = computed(() => {
  const rob = hz.value?.robustness || {}
  const buckets = ['all', 'y2024', 'y2025', 'y2026', 'unseen', 'ex_extreme'] as const
  return buckets.map((b) => ({
    bucket: b,
    label: ({
      all: '全段', y2024: '2024', y2025: '2025', y2026: '2026',
      unseen: '股票外', ex_extreme: '剔除极端',
    } as Record<string, string>)[b],
    y5: (rob.y5 as Record<string, { excess?: number }> | undefined)?.[b]?.excess ?? null,
    y10: (rob.y10 as Record<string, { excess?: number }> | undefined)?.[b]?.excess ?? null,
    y20: (rob.y20 as Record<string, { excess?: number }> | undefined)?.[b]?.excess ?? null,
    n5: (rob.y5 as Record<string, { n?: number }> | undefined)?.[b]?.n ?? null,
    n10: (rob.y10 as Record<string, { n?: number }> | undefined)?.[b]?.n ?? null,
    n20: (rob.y20 as Record<string, { n?: number }> | undefined)?.[b]?.n ?? null,
  }))
})

const staggerRows = computed(() =>
  HZ.map((h) => ({ h, ...(hz.value?.stagger[h] || {}) })).filter((r) => r.ann_gross != null),
)

const h20Metrics = computed(() => {
  const m = h20.value?.metrics
  if (!m) return []
  return [
    { k: '年化', v: pct(m.ann), tone: (m.ann || 0) >= 0 ? 'up' : 'down' },
    { k: '基准', v: pct(m.bench) },
    { k: '超额', v: pct(m.excess), tone: (m.excess || 0) >= 0 ? 'up' : 'down' },
    { k: 'Sharpe', v: num(m.sharpe, 2) },
    { k: '调仓期数', v: String(m.n ?? '—') },
    { k: '持有期', v: `${h20.value?.config.hold ?? '—'} 日` },
    { k: '成本', v: `${((h20.value?.config.cost ?? 0) * 100).toFixed(1)}%` },
    { k: '因子数', v: String(h20.value?.config.top_k_factors ?? '—') },
  ]
})

const holdRows = computed(() => (h20.value?.holdings.periods || []).slice(-8).reverse())

const tradRows = computed(() => {
  const t = h20.value?.tradability
  if (!t?.raw || !t?.tradable) return []
  return [
    { k: '原始', ...t.raw },
    { k: '可交易（过滤涨跌停/停牌）', ...t.tradable },
  ]
})

const y20 = computed(() => hz.value?.backtest.y20)
const y20Boot = computed(() => hz.value?.bootstrap.y20)
</script>

<template>
  <div v-if="loading" style="padding: var(--sp-5)"><LoadingBlock :rows="8" /></div>
  <div v-else-if="error" class="alp-empty">
    <Icon name="alert" :size="22" /><div>{{ error }}</div>
    <button class="ui-btn ui-btn--sm" @click="load">重试</button>
  </div>

  <div v-else class="alp-grid" style="grid-template-columns: 1fr">
    <div class="alp-tools">
      <SegmentedControl
        v-model="sub"
        :options="[{ value: 'horizon', label: '持有期实验', icon: 'trending' }, { value: 'h20', label: 'H20 组合', icon: 'layers' }]"
      />
    </div>

    <!-- ① 持有期 -->
    <template v-if="sub === 'horizon'">
      <div class="alp-verdict alp-verdict--warn">
        <Icon name="alert" :size="16" />
        <span>
          <b>20 日持有期的正超额是「线索」，不是「结论」。</b>
          不重叠调仓口径下净超额
          <span class="alp-num">{{ pct(y20?.excess_net) }}</span>
          （{{ y20?.n }} 期、双边成本 0.6%），
          但时间区块 bootstrap 的 95% CI 为
          <span class="alp-num">[{{ pct(y20Boot?.ci_low, 2) }}, {{ pct(y20Boot?.ci_high, 2) }}]</span>
          —— 跨过 0，<b>不显著</b>；2026 年只有 {{ (hz?.robustness.y20 as Record<string, { n?: number }>)?.y2026?.n ?? '—' }} 期。
          另外「每日错开建仓」那套实现给出反向结果，但它的年化把 h 日收益当每日复利，
          <b>数值不可引用</b>（见下方「错位实验」）。
        </span>
      </div>

      <div class="alp-grid alp-grid--2">
        <SectionCard title="三档持有期回测" desc="不重叠调仓：每 hold 天调一次仓，区间不重复计数">
          <table class="alp-table">
            <thead>
              <tr><th>持有期</th><th class="num">净年化</th><th class="num">基准</th><th class="num">净超额</th><th class="num">Sharpe</th><th class="num">回撤</th><th class="num">期数</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in btRows" :key="r.h">
                <td><span class="alp-tag alp-tag--gold">{{ HZ_LABEL[r.h] }}</span></td>
                <td class="num">{{ pct(r.ann_net) }}</td>
                <td class="num faint">{{ pct(r.bench) }}</td>
                <td class="num" :class="(r.excess_net || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.excess_net) }}</td>
                <td class="num faint">{{ num(r.sharpe, 2) }}</td>
                <td class="num faint">{{ pct(r.mdd) }}</td>
                <td class="num faint">{{ r.n }}</td>
              </tr>
            </tbody>
            <caption>只有 20 日为正；期数随持有期变长而减少，20 日只剩 31 期 —— 样本极少。</caption>
          </table>
          <div class="alp-tools" style="margin-top: 8px">
            <span class="alp-faint">换手（单边）：</span>
            <span v-for="r in btRows" :key="r.h" class="alp-tag">{{ HZ_LABEL[r.h] }} {{ pct(r.turnover, 0) }}</span>
          </div>
        </SectionCard>

        <SectionCard title="bootstrap 显著性" desc="时间区块 bootstrap 2000 次，看超额均值是否稳在 0 一侧">
          <table class="alp-table">
            <thead><tr><th>持有期</th><th class="num">均值</th><th class="num">95% CI</th><th>判定</th></tr></thead>
            <tbody>
              <tr v-for="r in bootRows" :key="r.h">
                <td><span class="alp-tag alp-tag--gold">{{ HZ_LABEL[r.h] }}</span></td>
                <td class="num">{{ pct(r.mean, 2) }}</td>
                <td class="num faint">[{{ pct(r.ci_low, 2) }}, {{ pct(r.ci_high, 2) }}]</td>
                <td>
                  <span class="alp-tag" :class="r.significant ? (r.mean != null && r.mean > 0 ? 'alp-tag--gold' : 'alp-tag--neg') : ''">
                    {{ r.significant ? '显著' : '跨 0 · 不显著' }}
                  </span>
                </td>
              </tr>
            </tbody>
            <caption>三档全部跨 0。这个结论比任何点估计都重要。</caption>
          </table>
          <div v-if="hz?.horizon_ic_rank_corr" class="alp-tools" style="margin-top: 8px">
            <span class="alp-faint">期限 IC 排序相关性：</span>
            <span v-for="(v, k) in hz.horizon_ic_rank_corr" :key="k" class="alp-tag">{{ k }} · {{ num(v, 3) }}</span>
          </div>
        </SectionCard>
      </div>

      <div class="alp-grid alp-grid--2">
        <SectionCard title="信号衰减" desc="同一批因子在 5/10/20 日标签下的 IC 与 ICIR（含方向）">
          <table class="alp-table">
            <thead><tr><th>持有期</th><th class="num">IC 均值</th><th class="num">ICIR</th><th class="num">|IC|>0.02</th><th>最强因子</th></tr></thead>
            <tbody>
              <tr v-for="h in HZ" :key="h">
                <td><span class="alp-tag alp-tag--gold">{{ HZ_LABEL[h] }}</span></td>
                <td class="num" :class="((hz?.signal_decay[h]?.ic_mean || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg')">
                  {{ num(hz?.signal_decay[h]?.ic_mean, 4) }}
                </td>
                <td class="num">{{ num(hz?.signal_decay[h]?.icir_mean, 3) }}</td>
                <td class="num faint">{{ hz?.signal_decay[h]?.n_abs_ic_gt_002 }} / 71</td>
                <td style="font-size: 11.5px">
                  <span class="mono">{{ hz?.signal_decay[h]?.top_factors?.[0]?.factor }}</span>
                  <span class="alp-faint"> ({{ num(hz?.signal_decay[h]?.top_factors?.[0]?.ic, 4) }})</span>
                </td>
              </tr>
            </tbody>
            <caption>IC 均值不随持有期变好 —— 信号不是"慢慢发酵"型。</caption>
          </table>
        </SectionCard>

        <SectionCard title="成本敏感性" desc="双边 0.2% / 0.4% / 0.6% / 0.8% 下的净超额">
          <div ref="costEl" style="height: 244px; width: 100%" />
          <div class="alp-faint" style="margin-top: 6px">
            20 日在 0.8% 成本下仍有正超额，但斜率陡 —— 成本再高一档就归零。
          </div>
        </SectionCard>
      </div>

      <div class="alp-grid alp-grid--2">
        <SectionCard title="稳健性" desc="分年度 / 股票外 / 剔除极端值；括号内为期数">
          <table class="alp-table">
            <thead><tr><th>切片</th><th class="num">5 日</th><th class="num">10 日</th><th class="num">20 日</th></tr></thead>
            <tbody>
              <tr v-for="r in robustRows" :key="r.bucket">
                <td>{{ r.label }}</td>
                <td class="num" :class="(r.y5 || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                  {{ pct(r.y5) }} <span class="alp-faint">({{ r.n5 }})</span>
                </td>
                <td class="num" :class="(r.y10 || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                  {{ pct(r.y10) }} <span class="alp-faint">({{ r.n10 }})</span>
                </td>
                <td class="num" :class="(r.y20 || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                  {{ pct(r.y20) }} <span class="alp-faint">({{ r.n20 }})</span>
                </td>
              </tr>
            </tbody>
            <caption>没有一列全为正：2025 年 5/10 日都显著转负；"股票外"口径也回落。</caption>
          </table>
        </SectionCard>

        <SectionCard title="错位实验（口径异常，仅作旁证）" desc="每日建 1/hold 仓位的实现 —— 年化数值不可引用">
          <div class="alp-verdict alp-verdict--neg" style="margin-bottom: 10px">
            <Icon name="alert" :size="14" />
            <span>
              {{ hz?.stagger_note?.reason }}
            </span>
          </div>
          <table class="alp-table">
            <thead><tr><th>持有期</th><th class="num">组合"年化"</th><th class="num">基准"年化"</th><th class="num">毛超额"年化"</th><th>方向</th></tr></thead>
            <tbody>
              <tr v-for="r in staggerRows" :key="r.h">
                <td><span class="alp-tag">{{ HZ_LABEL[r.h] }}</span></td>
                <td class="num faint">{{ num(r.ann_gross, 1) }}×</td>
                <td class="num faint">{{ num(r.bench, 1) }}×</td>
                <td class="num" :class="(r.excess_gross || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">
                  {{ num(r.excess_gross, 1) }}×
                </td>
                <td>
                  <span class="alp-tag" :class="(r.excess_gross || 0) < 0 ? 'alp-tag--neg' : 'alp-tag--gold'">
                    {{ (r.excess_gross || 0) < 0 ? '组合落后基准' : '组合领先基准' }}
                  </span>
                </td>
              </tr>
            </tbody>
            <caption>
              "年化"列的数量级（几十倍）本身就说明复利口径错了。方向（组合落后基准）与
              不重叠口径的正超额相反，提示信号脆弱 —— 但仅此而已，不能引用具体数值。
            </caption>
          </table>
        </SectionCard>
      </div>
    </template>

    <!-- ② H20 -->
    <template v-else>
      <div
        class="alp-verdict"
        :class="h20?.lookahead_bug?.present ? 'alp-verdict--neg' : 'alp-verdict--pos'"
      >
        <Icon :name="h20?.lookahead_bug?.present ? 'alert' : 'check'" :size="16" />
        <span v-if="h20?.lookahead_bug?.present">
          <b>现场检测：前视 bug 仍然存在（未修复）。</b>
          位置
          <span class="mono" style="font-size: 11px">
            {{ h20.lookahead_bug.artifact.path }}:{{ h20.lookahead_bug.line_no }}
          </span>
          ——
          <span class="mono" style="font-size: 11px">{{ h20.lookahead_bug.line }}</span>。
          调仓日 t 用了 t 之后 20 日才观测得到的 IC 来算因子权重，因此下方
          <span class="alp-num">{{ pct(h20.metrics.excess) }}</span>
          净超额<b>不可作为结论引用</b>。修复应为
          <span class="mono" style="font-size: 11px">{{ h20.lookahead_bug.expected_fix }}</span>。
        </span>
        <span v-else-if="h20?.lookahead_bug?.present === false">
          <b>现场检测：前视 bug 已修复</b>
          （产物 config：`lookahead_fixed={{ h20.lookahead_bug.config?.lookahead_fixed }}`、
          `ic_lag={{ h20.lookahead_bug.config?.ic_lag }}`、scope=`{{ h20.lookahead_bug.config?.ic_scope }}`）。
          <template v-if="h20.fix_delta">
            修复前后的差值就是前视制造的假超额：
            <span class="alp-num alp-tone-pos">{{ pct(h20.fix_delta.excess_before) }}</span>
            →
            <span class="alp-num alp-tone-neg">{{ pct(h20.fix_delta.excess_after) }}</span>，
            即 <b>{{ pct(h20.fix_delta.lookahead_contribution) }}</b> 来自 bug。
            修复后的真实结论是：<b>H20 组合没有正超额</b>。
          </template>
        </span>
        <span v-else>
          <b>无法现场检测前视 bug：</b>{{ h20?.lookahead_bug?.hint || '找不到实现文件' }}。
          在确认修复前，H20 的数字按"不可引用"处理。
        </span>
      </div>

      <SectionCard v-if="h20?.fix_delta" title="修复前后对照" desc="同一套代码、同一段数据，只把 IC 历史按持有期滞后">
        <table class="alp-table">
          <thead>
            <tr><th>口径</th><th class="num">年化</th><th class="num">基准</th><th class="num">净超额</th><th class="num">Sharpe</th></tr>
          </thead>
          <tbody>
            <tr>
              <td>
                修复前（含前视）
                <div class="alp-faint mono">ic_lag=0 · 来源 {{ h20.metrics_before_fix?.source?.split('/').pop() }}</div>
              </td>
              <td class="num">{{ pct(h20.metrics_before_fix?.metrics.ann) }}</td>
              <td class="num faint">{{ pct(h20.metrics_before_fix?.metrics.bench) }}</td>
              <td class="num alp-tone-pos">{{ pct(h20.metrics_before_fix?.metrics.excess) }}</td>
              <td class="num faint">{{ num(h20.metrics_before_fix?.metrics.sharpe, 2) }}</td>
            </tr>
            <tr>
              <td>
                修复后（当前）
                <div class="alp-faint mono">ic_lag={{ h20.config.ic_lag }} · scope={{ h20.config.ic_scope }}</div>
              </td>
              <td class="num">{{ pct(h20.metrics.ann) }}</td>
              <td class="num faint">{{ pct(h20.metrics.bench) }}</td>
              <td class="num alp-tone-neg">{{ pct(h20.metrics.excess) }}</td>
              <td class="num faint">{{ num(h20.metrics.sharpe, 2) }}</td>
            </tr>
            <tr>
              <td><b>差值（前视贡献）</b></td>
              <td class="num">—</td>
              <td class="num">—</td>
              <td class="num alp-tone-warn" colspan="1">{{ pct(h20.fix_delta.lookahead_contribution) }}</td>
              <td class="num faint">
                {{ num((h20.metrics_before_fix?.metrics.sharpe || 0) - (h20.metrics.sharpe || 0), 2) }}
              </td>
            </tr>
          </tbody>
          <caption>
            注意：两行不是"同样长的时间段"——修复后历史不足的调仓点会被跳过（{{ h20.metrics.n }} 期 vs
            {{ h20.metrics_before_fix?.metrics.n }} 期），基准也随日期变化，所以差值只能当作量级参考，不是严格配对。
          </caption>
        </table>
      </SectionCard>

      <div class="alp-grid alp-grid--2">
        <SectionCard title="H20 组合净值" desc="基础因子等权打分 → 取多头 10% → 20 日持有">
          <div ref="navEl" style="height: 248px; width: 100%" />
          <div class="alp-tools" style="margin-top: 8px">
            <span v-for="m in h20Metrics" :key="m.k" class="alp-tag" :class="m.tone === 'up' ? 'alp-tag--gold' : ''">
              {{ m.k }} <b class="alp-num" style="margin-left: 4px">{{ m.v }}</b>
            </span>
          </div>
        </SectionCard>

        <SectionCard title="逐期收益" desc="每 20 个交易日调仓一次；红=正收益 / 绿=负收益（A 股约定）">
          <div ref="barEl" style="height: 248px; width: 100%" />
          <div v-if="tradRows.length" class="alp-tools" style="margin-top: 8px">
            <span class="alp-faint">容量中位</span>
            <span class="alp-tag alp-tag--gold">{{ num(h20?.tradability.capacity_median_yi, 2) }} 亿</span>
            <span class="alp-faint">最小</span>
            <span class="alp-tag">{{ num(h20?.tradability.capacity_min_yi, 2) }} 亿</span>
            <span class="alp-faint">涨停占比</span>
            <span class="alp-tag">{{ pct(h20?.tradability.limit_up_ratio, 3) }}</span>
          </div>
        </SectionCard>
      </div>

      <div class="alp-grid alp-grid--2">
        <SectionCard title="可交易性" desc="加入涨跌停/停牌过滤后，收益与换手的变化">
          <table class="alp-table">
            <thead><tr><th>口径</th><th class="num">年化</th><th class="num">超额</th><th class="num">Sharpe</th><th class="num">期数</th></tr></thead>
            <tbody>
              <tr v-for="r in tradRows" :key="r.k">
                <td>{{ r.k }}</td>
                <td class="num">{{ pct(r.ann) }}</td>
                <td class="num" :class="(r.excess || 0) >= 0 ? 'alp-tone-pos' : 'alp-tone-neg'">{{ pct(r.excess) }}</td>
                <td class="num faint">{{ num(r.sharpe, 2) }}</td>
                <td class="num faint">{{ r.n }}</td>
              </tr>
            </tbody>
            <caption>
              换手 {{ pct(h20?.tradability.turnover_raw, 0) }} → {{ pct(h20?.tradability.turnover_tradable, 0) }}；
              过滤后略降。该结论同样受前视 bug 影响。
            </caption>
          </table>
        </SectionCard>

        <SectionCard title="持仓结构" desc="最近 8 期：行业集中度、市值中位、行业分布">
          <div class="alp-scroll" style="max-height: 250px">
            <table class="alp-table">
              <thead><tr><th>调仓日</th><th class="num">持股数</th><th class="num">行业 HHI</th><th class="num">市值中位(亿)</th><th>最大行业</th></tr></thead>
              <tbody>
                <tr v-for="p in holdRows" :key="p.date">
                  <td class="mono" style="font-size: 11px">{{ p.date }}</td>
                  <td class="num">{{ p.n }}</td>
                  <td class="num">{{ num(p.hhi_industry, 3) }}</td>
                  <td class="num">{{ num(p.mv_median_yi, 1) }}</td>
                  <td style="font-size: 11px">
                    {{ p.max_industry }}
                    <span class="alp-faint">({{ pct(p.max_industry_share) }})</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="alp-tools" style="margin-top: 8px">
            <span class="alp-faint">常驻持仓：</span>
            <span v-for="t in (h20?.holdings.top_held || []).slice(0, 8)" :key="t.code" class="alp-tag">
              {{ t.code }} <span class="alp-faint" style="margin-left: 3px">{{ t.periods }}期</span>
            </span>
          </div>
        </SectionCard>
      </div>
    </template>
  </div>
</template>
