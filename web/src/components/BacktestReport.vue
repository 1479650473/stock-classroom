<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import EmptyGuide from '@/components/ui/EmptyGuide.vue'
import Icon from '@/components/Icon.vue'
import { useEChart, cssVar } from '@/composables/useEChart'
import { tooltipStyle } from '@/lib/chartTheme'
import { getBtReportStrategies, submitBtReport, getBtJob, getBtStockBars, type BtReport, type BtReportStrategy } from '@/api'

/**
 * 回测报告（OSkhQuant 风格）
 *
 * ## 借鉴来源
 * 开源项目 OSkhQuant 的回测报告页（`docs/images/backtest-report.png`）结构：
 *   **左侧** 20+ 指标分组（收益/风险/交易统计）
 *   **右侧** 联动多子图：收益 vs 基准 → 回撤 → 每日盈亏 → 买卖分布
 *   **底部** 交易记录 / 日收益 / 绩效分析 / 个股分析
 * 本组件按同一信息架构实现，但用 ECharts + 我们自己的口径。
 *
 * ## 必须诚实标注的限制
 * 当前引擎的净值**只在调仓日采样**（20 日一次 → 两年仅 35 点），
 * 因此曲线是"调仓日净值"而非逐日盯市。界面上明确标出 `granularity`，
 * 不让人误以为是日频曲线。日频需引擎侧返回每日持仓+现金（下一步）。
 */
const strategies = ref<BtReportStrategy[]>([])
const sel = ref('')
// 默认近 12 个月：全历史(2024起)回测耗时约 227s，首次打开体验太差
const start = ref(new Date(Date.now() - 365 * 864e5).toISOString().slice(0, 10))
const loading = ref(false)
const error = ref('')
const rep = ref<BtReport | null>(null)
const tab = ref<'trades' | 'daily' | 'metrics' | 'stocks'>('trades')

async function loadList() {
  try {
    strategies.value = await getBtReportStrategies()
    if (strategies.value.length && !sel.value) sel.value = strategies.value[0].id
  } catch (e) {
    error.value = e instanceof Error ? e.message : '策略列表加载失败'
  }
}
const progress = ref('')
let pollTimer: number | null = null
const stockBars = ref<{ date: string; open: number; high: number; low: number; close: number }[]>([])
const activeStock = ref('')

function stopPoll() { if (pollTimer != null) { clearInterval(pollTimer); pollTimer = null } }

async function run() {
  if (!sel.value) return
  stopPoll()
  loading.value = true; error.value = ''; progress.value = '提交中…'
  try {
    const j = await submitBtReport({ contract: { id: sel.value }, start: start.value })
    progress.value = '排队中…'
    // 轮询 job（回测 1–4 分钟）
    pollTimer = window.setInterval(async () => {
      try {
        const job = await getBtJob(j.job_id)
        progress.value = `${job.progress?.msg || '回测中'} ${job.progress?.pct ?? ''}%`
        if (job.status === 'succeeded' && job.result) {
          rep.value = job.result
          loading.value = false; progress.value = ''
          stopPoll()
        } else if (job.status === 'failed' || job.status === 'cancelled') {
          error.value = typeof job.error === 'string' ? job.error : '回测失败'
          loading.value = false; progress.value = ''
          stopPoll()
        }
      } catch (e) {
        error.value = e instanceof Error ? e.message : '轮询失败'
        loading.value = false; stopPoll()
      }
    }, 3000)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '提交失败'
    loading.value = false; progress.value = ''
  }
}

/* ── 导出：JSON / CSV / PNG ── */
function download(name: string, content: BlobPart, mime: string) {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([content], { type: mime }))
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 2000)
}
function exportJson() {
  if (!rep.value) return
  download(`backtest_${rep.value.meta.name}_${rep.value.meta.end || ''}.json`,
    JSON.stringify(rep.value, null, 2), 'application/json')
}
function exportCsv() {
  const t = rep.value?.trades || []
  const head = 'date,code,side,price,qty,amount,fee,pnl'
  const body = t.map((x) => [x.date, x.code, x.side, x.price, x.qty, x.amount, x.fee, x.pnl ?? ''].join(','))
  download(`trades_${rep.value?.meta.name || 'bt'}.csv`, head + '\n' + body.join('\n'), 'text/csv;charset=utf-8')
}
function exportPng() {
  const canvas = chartEl.value?.querySelector('canvas')
  if (!canvas) return
  canvas.toBlob((b) => { if (b) download(`backtest_${rep.value?.meta.name || 'bt'}.png`, b, 'image/png') })
}

/* ── 个股 K 线 + 买卖点（P1） ── */
const kEl = ref<HTMLElement | null>(null)
const { draw: drawK } = useEChart(kEl, (): any => {
  const bars = stockBars.value
  if (!bars.length) return {}
  const pts = (rep.value?.by_stock || []).find((b) => b.code === activeStock.value)?.points || []
  const dates = bars.map((b) => b.date)
  const gold = cssVar('--gold'), up = cssVar('--up'), down = cssVar('--down')
  return {
    animation: false,
    grid: { left: 52, right: 16, top: 28, bottom: 30 },
    tooltip: { trigger: 'axis', ...tooltipStyle() },
    xAxis: { type: 'category', data: dates, axisLabel: { color: cssVar('--text-faint'), fontSize: 10 },
      axisLine: { lineStyle: { color: cssVar('--border') } } },
    yAxis: { type: 'value', scale: true, axisLabel: { color: cssVar('--text-faint'), fontSize: 10 },
      splitLine: { lineStyle: { color: cssVar('--border-soft') } } },
    series: [{
      type: 'candlestick',
      data: bars.map((b) => [b.open, b.close, b.low, b.high]),
      itemStyle: { color: up, color0: down, borderColor: up, borderColor0: down },
      markPoint: {
        symbolSize: 34,
        label: { fontSize: 9, color: '#fff' },
        data: pts.map((p) => ({
          coord: [dates.indexOf(p.date), p.price],
          value: p.side === 'buy' ? 'B' : 'S',
          itemStyle: { color: p.side === 'buy' ? up : down },
        })),
      },
      markLine: { silent: true, symbol: 'none', lineStyle: { color: gold, type: 'dashed', width: 1 },
        data: [] },
    }],
  }
})
async function pickStock(code: string) {
  activeStock.value = code
  try {
    const d = await getBtStockBars(code, start.value || '2024-01-01',
      rep.value?.meta.end ? rep.value.meta.end.slice(0, 10).replace(/-/g, '') : '')
    stockBars.value = d.bars || []
    setTimeout(() => drawK(), 0)
  } catch { stockBars.value = [] }
}

onMounted(async () => { await loadList(); if (sel.value) await run() })

const m = computed(() => rep.value?.metrics)
const s = computed(() => rep.value?.series)

function pct(v: number | null | undefined, nd = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return (v >= 0 ? '+' : '') + (v * 100).toFixed(nd) + '%'
}
function num(v: number | null | undefined, nd = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toFixed(nd)
}
function pctCls(v: number | null | undefined) {
  if (v == null) return ''
  return v >= 0 ? 'up' : 'down'
}

/** 指标分组（对应 OSkhQuant 左侧信息栏） */
const groups = computed(() => {
  const x = m.value
  if (!x) return []
  return [
    { title: '收益', rows: [
      ['总收益率', pct(x.total_return), pctCls(x.total_return)],
      ['年化收益', pct(x.annual_return), pctCls(x.annual_return)],
      ['基准收益', pct(x.benchmark_return), pctCls(x.benchmark_return)],
      ['最终权益', num(rep.value?.meta.final_equity, 0), ''],
    ]},
    { title: '风险', rows: [
      ['最大回撤', pct(x.max_drawdown), 'down'],
      ['夏普', num(x.sharpe, 3), ''],
      ['索提诺', num(x.sortino, 3), ''],
      ['卡玛', num(x.calmar, 3), ''],
      ['年化波动', pct(x.volatility), ''],
      ['Alpha(年化)', pct(x.alpha_annual), pctCls(x.alpha_annual)],
      ['Beta', num(x.beta, 3), ''],
    ]},
    { title: '交易', rows: [
      ['胜率', x.win_rate != null ? (x.win_rate * 100).toFixed(2) + '%' : '—', ''],
      ['盈亏比', num(x.profit_factor, 2), ''],
      ['成交笔数', String(x.num_trades ?? '—'), ''],
      ['日均成交', num(x.avg_trades_per_day, 2), ''],
      ['平均换手', pct(x.turnover_avg), ''],
      ['最大连盈', (x.max_win_streak ?? '—') + ' 天', ''],
      ['最大连亏', (x.max_loss_streak ?? '—') + ' 天', ''],
      ['最大单笔盈利', num(x.max_single_win, 0), 'up'],
      ['最大单笔亏损', num(x.max_single_loss, 0), 'down'],
    ]},
  ]
})

/* ── 主图：收益 vs 基准 + 回撤 + 每日盈亏（三个联动子图，共享 x 轴）── */
const chartEl = ref<HTMLElement | null>(null)
const { draw } = useEChart(chartEl, () => {
  const x = s.value
  if (!x || !x.dates.length) return {}
  const dates = x.dates.map((d: string) => d.slice(4, 6) + '-' + d.slice(6, 8))
  const nav = x.nav
  const base = nav[0] || 1
  const navN = nav.map((v: number) => +(v / base).toFixed(4))
  const benchN = (x.bench || []).length ? x.bench.map((v: number) => +(v / x.bench[0]).toFixed(4)) : []
  const dd = (x.drawdown || []).map((v: number) => +(v * 100).toFixed(2))
  const pnl = x.daily_pnl || []
  const gold = cssVar('--gold'), up = cssVar('--up'), down = cssVar('--down')
  const series: any[] = [
    { name: '策略', type: 'line', data: navN, xAxisIndex: 0, yAxisIndex: 0,
      smooth: true, symbol: 'none', lineStyle: { width: 2, color: gold }, itemStyle: { color: gold } },
    ...(benchN.length ? [{ name: '基准', type: 'line', data: benchN, xAxisIndex: 0, yAxisIndex: 0,
      smooth: true, symbol: 'none', lineStyle: { width: 1.5, color: cssVar('--text-faint'), type: 'dashed' },
      itemStyle: { color: cssVar('--text-faint') } }] : []),
    { name: '回撤', type: 'line', data: dd, xAxisIndex: 1, yAxisIndex: 1,
      smooth: true, symbol: 'none', lineStyle: { width: 1, color: down },
      areaStyle: { color: 'rgba(214,92,92,0.22)' }, itemStyle: { color: down } },
    { name: '日盈亏', type: 'bar', data: pnl, xAxisIndex: 2, yAxisIndex: 2,
      itemStyle: { color: (p: any) => (p.value >= 0 ? up : down) }, barMaxWidth: 6 },
  ]
  return {
    animation: false,
    grid: [
      { left: 56, right: 18, top: 26, height: '38%' },
      { left: 56, right: 18, top: '50%', height: '17%' },
      { left: 56, right: 18, top: '72%', height: '20%' },
    ],
    legend: { top: 0, right: 8, textStyle: { color: cssVar('--text-faint'), fontSize: 11 } },
    tooltip: { trigger: 'axis', ...tooltipStyle(), axisPointer: { link: [{ xAxisIndex: 'all' }] } },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    xAxis: [0, 1, 2].map((i) => ({
      type: 'category', gridIndex: i, data: dates, boundaryGap: false,
      axisLabel: { show: i === 2, color: cssVar('--text-faint'), fontSize: 10 },
      axisLine: { lineStyle: { color: cssVar('--border') } },
      axisTick: { show: false },
    })),
    yAxis: [0, 1, 2].map((i) => ({
      type: 'value', gridIndex: i, scale: i === 0,
      axisLabel: { color: cssVar('--text-faint'), fontSize: 10,
        formatter: i === 1 ? '{value}%' : i === 2 ? '{value}' : '{value}' },
      splitLine: { lineStyle: { color: cssVar('--border-soft') } },
    })),
    series,
  }
})
watch(() => rep.value, () => draw(), { flush: 'post' })

const curTrades = computed(() => (rep.value?.trades || []).slice().reverse())
const dailyRows = computed(() => {
  const x = s.value
  if (!x) return []
  return x.dates.map((d, i) => ({ date: d, nav: x.nav[i], pnl: x.daily_pnl?.[i] ?? 0, dd: x.drawdown?.[i] ?? 0 })).reverse()
})
</script>

<template>
  <SectionCard
    title="回测报告"
    desc="借鉴 OSkhQuant 报告布局 · 左侧指标 / 右侧联动图（收益vs基准·回撤·日盈亏）/ 底部明细"
  >
    <template #actions>
      <select v-model="sel" class="sel" @change="run">
        <option v-for="x in strategies" :key="x.id" :value="x.id">{{ x.id }}</option>
      </select>
      <input v-model="start" class="sel sel--w" placeholder="开始日期" />
      <button v-if="rep" class="ui-btn ui-btn--sm" @click="exportJson">JSON</button>
      <button v-if="rep" class="ui-btn ui-btn--sm" @click="exportCsv">CSV</button>
      <button v-if="rep" class="ui-btn ui-btn--sm" @click="exportPng">PNG</button>
      <button class="ui-btn ui-btn--sm" :disabled="loading" @click="run">
        <Icon name="refresh" :size="13" /> {{ loading ? '回测中…' : '运行' }}
      </button>
    </template>

    <LoadingBlock v-if="loading && !rep" :rows="6" />
    <p v-if="progress" class="bt__prog">{{ progress }}（回测约 1–4 分钟，请稍候）</p>
    <EmptyGuide v-else-if="error" icon="alert" title="回测失败" :desc="error">
      <template #action><button class="ui-btn" @click="run">重试</button></template>
    </EmptyGuide>

    <template v-else-if="rep">
      <!-- 报告头 -->
      <div class="bt__head">
        <b>{{ rep.meta.name }}</b>
        <span>{{ rep.meta.start?.slice(0, 10) }} ~ {{ rep.meta.end?.slice(0, 10) }}</span>
        <span>初始 {{ num(rep.meta.initial_balance, 0) }}</span>
        <span>最终 <b class="mono">{{ num(rep.meta.final_equity, 0) }}</b></span>
        <span class="bt__gran" :class="{ 'is-warn': rep.series.granularity !== 'daily' }">
          采样：{{ rep.series.granularity === 'daily' ? '日频' : `调仓日（${rep.series.dates.length} 点）` }}
        </span>
      </div>

      <div class="bt__main">
        <!-- 左：指标分组 -->
        <div class="bt__side">
          <div v-for="g in groups" :key="g.title" class="bt__grp">
            <div class="bt__grp-t">{{ g.title }}</div>
            <div v-for="r in g.rows" :key="r[0] as string" class="bt__row">
              <span class="bt__k">{{ r[0] }}</span>
              <b :class="r[2] as string">{{ r[1] }}</b>
            </div>
          </div>
        </div>
        <!-- 右：联动多子图 -->
        <div ref="chartEl" class="bt__chart" />
      </div>

      <!-- 底部标签页 -->
      <div class="bt__tabs">
        <button v-for="t in [['trades','交易记录'],['daily','日收益'],['metrics','绩效分析'],['stocks','个股分析']]"
                :key="t[0]" class="bt__tab" :class="{ 'is-on': tab === t[0] }" @click="tab = t[0] as any">
          {{ t[1] }}
        </button>
      </div>

      <div class="bt__pane">
        <table v-if="tab === 'trades'" class="bt__tbl">
          <thead><tr><th>日期</th><th>代码</th><th>方向</th><th>价格</th><th>数量</th><th>金额</th><th>费用</th><th>盈亏</th></tr></thead>
          <tbody>
            <tr v-for="(t, i) in curTrades.slice(0, 200)" :key="i">
              <td class="mono">{{ (t.date || '').slice(0, 8) || '—' }}</td>
              <td class="mono">{{ t.code }}</td>
              <td :class="t.side === 'buy' ? 'up' : 'down'">{{ t.side === 'buy' ? '买入' : '卖出' }}</td>
              <td class="mono">{{ t.price }}</td>
              <td class="mono">{{ t.qty }}</td>
              <td class="mono">{{ num(t.amount, 0) }}</td>
              <td class="mono">{{ num(t.fee, 2) }}</td>
              <td class="mono" :class="(t.pnl || 0) >= 0 ? 'up' : 'down'">{{ t.pnl != null ? num(t.pnl, 0) : '—' }}</td>
            </tr>
          </tbody>
        </table>

        <table v-else-if="tab === 'daily'" class="bt__tbl">
          <thead><tr><th>日期</th><th>净值</th><th>日盈亏</th><th>回撤</th></tr></thead>
          <tbody>
            <tr v-for="(r, i) in dailyRows.slice(0, 300)" :key="i">
              <td class="mono">{{ r.date.slice(0, 8) }}</td>
              <td class="mono">{{ num(r.nav, 2) }}</td>
              <td class="mono" :class="r.pnl >= 0 ? 'up' : 'down'">{{ num(r.pnl, 2) }}</td>
              <td class="mono down">{{ pct(r.dd) }}</td>
            </tr>
          </tbody>
        </table>

        <table v-else-if="tab === 'metrics'" class="bt__tbl">
          <thead><tr><th>分组</th><th>指标</th><th>数值</th></tr></thead>
          <tbody>
            <tr v-for="g in groups" :key="g.title">
              <template v-for="(r, i) in g.rows" :key="g.title + r[0]">
                <td>{{ i === 0 ? g.title : '' }}</td><td>{{ r[0] }}</td><td class="mono" :class="(r[2] as string)">{{ r[1] }}</td>
              </template>
            </tr>
          </tbody>
        </table>

        <table v-else class="bt__tbl">
          <thead><tr><th>代码</th><th>成交次数</th><th>买</th><th>卖</th><th>成交额</th><th>累计盈亏</th></tr></thead>
          <tbody>
            <tr v-for="b in (rep.by_stock || []).slice(0, 100)" :key="b.code" class="bt__rowclick" @click="pickStock(b.code)">
              <td class="mono">{{ b.code }}</td><td class="mono">{{ b.trades }}</td>
              <td class="mono up">{{ b.buy }}</td><td class="mono down">{{ b.sell }}</td>
              <td class="mono">{{ num(b.amount, 0) }}</td>
              <td class="mono" :class="b.pnl >= 0 ? 'up' : 'down'">{{ num(b.pnl, 0) }}</td>
            </tr>
          </tbody>
        </table>
        <div v-if="tab === 'stocks' && activeStock" class="bt__kline">
          <div class="bt__kline-hd">K 线 + 买卖点：<b>{{ activeStock }}</b>（B=买 / S=卖）</div>
          <div ref="kEl" class="bt__kchart" />
        </div>
      </div>

      <p class="bt__note"><Icon name="info" :size="12" /><span>{{ rep.note }}</span></p>
    </template>
  </SectionCard>
</template>

<style scoped>
.sel {
  height: 26px; padding: 0 6px; font-size: var(--fs-sm); background: var(--bg-raised);
  color: var(--text); border: 1px solid var(--hairline); border-radius: var(--radius-sm);
}
.sel--w { width: 108px; }
.bt__head { display: flex; align-items: baseline; gap: var(--sp-3); flex-wrap: wrap; font-size: var(--fs-sm); color: var(--text-sub); margin-bottom: var(--sp-3); }
.bt__head b { color: var(--text); }
.bt__gran { font-size: var(--fs-xs); padding: 1px 8px; border-radius: var(--radius-pill); background: color-mix(in srgb, var(--ok) 12%, transparent); color: var(--ok); }
.bt__gran.is-warn { background: color-mix(in srgb, var(--warn) 12%, transparent); color: var(--warn); }

.bt__main { display: grid; grid-template-columns: 232px 1fr; gap: var(--sp-4); align-items: start; }
.bt__side { display: flex; flex-direction: column; gap: var(--sp-3); }
.bt__grp { border: 1px solid var(--hairline-soft); border-radius: var(--radius-md); overflow: hidden; background: var(--bg-raised); }
.bt__grp-t { padding: 6px 10px; font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); background: var(--bg-overlay); border-bottom: 1px solid var(--hairline-soft); }
.bt__row { display: flex; justify-content: space-between; gap: 8px; padding: 4px 10px; font-size: var(--fs-sm); }
.bt__row + .bt__row { border-top: 1px solid color-mix(in srgb, var(--hairline-soft) 50%, transparent); }
.bt__k { color: var(--text-sub); }
.bt__row b { font-variant-numeric: tabular-nums; color: var(--text); }
.bt__row b.up { color: var(--up); }
.bt__row b.down { color: var(--down); }
.bt__chart { height: 380px; min-width: 0; }

.bt__tabs { display: flex; gap: 2px; margin-top: var(--sp-5); border-bottom: 1px solid var(--hairline); }
.bt__tab { padding: 6px 14px; font-size: var(--fs-sm); color: var(--text-sub); background: transparent; border: 0; border-bottom: 2px solid transparent; cursor: pointer; }
.bt__tab.is-on { color: var(--gold); border-bottom-color: var(--gold); font-weight: 600; }
.bt__pane { max-height: 560px; overflow: auto; }
.bt__tbl { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.bt__tbl th { position: sticky; top: 0; padding: 6px 10px; text-align: left; font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); background: var(--bg-overlay); border-bottom: 1px solid var(--hairline); }
.bt__tbl td { padding: 5px 10px; border-bottom: 1px solid var(--hairline-soft); font-variant-numeric: tabular-nums; }
.bt__tbl td.up { color: var(--up); }
.bt__tbl td.down { color: var(--down); }
.bt__prog { margin: 8px 0 0; font-size: var(--fs-sm); color: var(--gold); }
.bt__rowclick { cursor: pointer; }
.bt__rowclick:hover { background: var(--bg-overlay); }
.bt__kline { margin-top: var(--sp-4); border-top: 1px solid var(--hairline-soft); padding-top: var(--sp-3); }
.bt__kline-hd { font-size: var(--fs-sm); color: var(--text-sub); margin-bottom: 6px; }
.bt__kchart { height: 300px; }
.bt__note { display: flex; align-items: flex-start; gap: 6px; margin: var(--sp-3) 0 0; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.6; }
.bt__note > svg { flex: none; margin-top: 2px; }
</style>
