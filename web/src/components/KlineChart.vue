<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount, shallowRef } from 'vue'
import * as echarts from 'echarts/core'
import { CandlestickChart, BarChart, LineChart, ScatterChart } from 'echarts/charts'
import {
  TooltipComponent,
  GridComponent,
  DataZoomComponent,
  MarkAreaComponent,
  MarkLineComponent,
  MarkPointComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { KlineBar } from '@/api'
import { chartTokens, maColors } from '@/lib/chartTheme'
import { cssVar } from '@/composables/useEChart'

echarts.use([
  CandlestickChart, BarChart, LineChart, ScatterChart,
  TooltipComponent, GridComponent, DataZoomComponent,
  MarkAreaComponent, MarkLineComponent, MarkPointComponent,
  CanvasRenderer,
])

interface TradeMarker {
  /** 成交日（YYYYMMDD）；必须能在 bars 的日期里找到才画 */
  date: string
  side: 'buy' | 'sell'
  price?: number
  qty?: number
  fee?: number
}

interface HoldRange {
  /** 持仓起始日（含） */
  from: string
  /** 持仓结束日（含）；为空表示仍持有到最新一根 */
  to?: string
  /** 该笔往返结果：盈利 up(红) / 亏损 down(绿) / 未知不染色 */
  tone?: 'up' | 'down'
}

interface EquityPoint {
  date: string
  value: number
}

const props = withDefaults(defineProps<{
  bars: KlineBar[]
  /** 买卖点标记 */
  markers?: TradeMarker[]
  /** 持仓区间（实心色带，按盈亏染色） */
  ranges?: HoldRange[]
  /** 显示最近多少根；0=不强制跟随（保持用户缩放） */
  windowSize?: number
  /** 当前光标日期，画一条竖线 */
  cursorDate?: string
  /** 是否跟随最新日期滚动 */
  follow?: boolean
  /** 图表高度（px） */
  height?: number
  /** 权益曲线（可选，画在第三条 grid） */
  equity?: EquityPoint[]
}>(), {
  markers: () => [],
  ranges: () => [],
  windowSize: 90,
  cursorDate: '',
  follow: true,
  height: 480,
  equity: () => [],
})

const el = ref<HTMLDivElement>()
const chart = shallowRef<echarts.ECharts>()

function getTheme() {
  return document.documentElement.getAttribute('data-theme') || 'graphite'
}

function buildOption(bars: KlineBar[]): echarts.EChartsCoreOption {
  const isDark = getTheme() !== 'ivory'
  const upColor = cssVar('--up', '#E84040')
  const downColor = cssVar('--down', '#2DB757')
  const _t = chartTokens()
  const gridText = _t.textSub
  const gridLine = _t.borderSoft
  const maCol = maColors()
  const accent = cssVar('--accent', '#7aa2f7')

  const dates = bars.map((b) => b.date)
  const ohlc = bars.map((b) => [b.open, b.close, b.low, b.high])
  const volumes = bars.map((b) => b.volume)
  const colors = bars.map((b) => (b.close >= b.open ? upColor : downColor))
  const idx = new Map(dates.map((d, i) => [d, i]))
  const lastIdx = Math.max(bars.length - 1, 0)

  const ma = (n: number) =>
    bars.map((_, i) => {
      if (i < n - 1) return null
      let sum = 0
      for (let j = i - n + 1; j <= i; j++) sum += bars[j].close
      return +(sum / n).toFixed(2)
    })

  // ── 买卖点：散点（三角形/倒三角），B/S 标签 ──
  const buyPts: Array<{ value: [string, number] }> = []
  const sellPts: Array<{ value: [string, number] }> = []
  for (const m of props.markers || []) {
    if (!idx.has(m.date)) continue
    const bar = bars[idx.get(m.date)!]
    const px = m.price ?? bar.close
    if (m.side === 'buy') buyPts.push({ value: [m.date, px] })
    else sellPts.push({ value: [m.date, px] })
  }

  // ── 持仓区间：实心色带（盈利红 / 亏损绿 / 未知金），比虚线框更易读 ──
  const holdAreas: Array<Array<{ xAxis: string; itemStyle?: { color: string } }>> = []
  for (const r of props.ranges || []) {
    if (!idx.has(r.from)) continue
    const toDate = r.to && idx.has(r.to) ? r.to : dates[lastIdx]
    const tint = r.tone === 'up'
      ? (isDark ? 'rgba(229,72,77,0.18)' : 'rgba(229,72,77,0.14)')
      : r.tone === 'down'
        ? (isDark ? 'rgba(63,185,80,0.18)' : 'rgba(63,185,80,0.14)')
        : (isDark ? 'rgba(212,165,116,0.16)' : 'rgba(190,140,40,0.13)')
    holdAreas.push([{ xAxis: r.from, itemStyle: { color: tint } }, { xAxis: toDate }])
  }

  // ── 权益曲线（对齐到 K 线日期；缺失记 null）──
  const hasEquity = (props.equity || []).length > 1
  const equityMap = new Map((props.equity || []).map((p) => [p.date, p.value]))
  const equityData = hasEquity ? dates.map((d) => equityMap.get(d) ?? null) : []

  // ── 跟随：按绝对索引设定可视窗口 ──
  const xAll = hasEquity ? [0, 1, 2] : [0, 1]
  const zoom =
    props.follow && props.windowSize > 0 && bars.length > props.windowSize
      ? [{ type: 'inside' as const, xAxisIndex: xAll,
           startValue: bars.length - props.windowSize, endValue: lastIdx }]
      : [{ type: 'inside' as const, xAxisIndex: xAll, start: 60, end: 100 }]

  const series: any[] = [
    {
      type: 'candlestick',
      xAxisIndex: 0, yAxisIndex: 0,
      data: ohlc,
      itemStyle: {
        color: upColor,
        color0: downColor,
        borderColor: upColor,
        borderColor0: downColor,
      },
      markArea: {
        silent: true,
        label: { show: false },
        data: holdAreas,
      },
      markLine: {
        symbol: 'none',
        silent: true,
        label: { formatter: '', show: false },
        lineStyle: { color: accent, type: 'dashed', width: 1, opacity: 0.85 },
        data: props.cursorDate && idx.has(props.cursorDate) ? [{ xAxis: props.cursorDate }] : [],
      },
    },
    { name: 'MA5', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: ma(5), smooth: true, symbol: 'none', lineStyle: { width: 1, color: maCol[0], opacity: 0.9 } },
    { name: 'MA10', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: ma(10), smooth: true, symbol: 'none', lineStyle: { width: 1, color: maCol[1], opacity: 0.9 } },
    { name: 'MA20', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: ma(20), smooth: true, symbol: 'none', lineStyle: { width: 1, color: maCol[2], opacity: 0.9 } },
    {
      name: '买入',
      type: 'scatter', xAxisIndex: 0, yAxisIndex: 0,
      data: buyPts,
      symbol: 'pin', symbolSize: 22, symbolOffset: [0, -8],
      itemStyle: {
        color: upColor, borderColor: isDark ? 'rgba(255,255,255,0.9)' : '#fff', borderWidth: 1,
      },
      label: {
        show: true, formatter: 'B', position: 'inside', color: '#fff',
        fontSize: 9, fontWeight: 700, offset: [0, 5],
      },
      z: 20,
    },
    {
      name: '卖出',
      type: 'scatter', xAxisIndex: 0, yAxisIndex: 0,
      data: sellPts,
      symbol: 'pin', symbolRotate: 180, symbolSize: 22, symbolOffset: [0, 8],
      itemStyle: {
        color: downColor, borderColor: isDark ? 'rgba(255,255,255,0.9)' : '#fff', borderWidth: 1,
      },
      label: {
        show: true, formatter: 'S', position: 'inside', color: '#fff',
        fontSize: 9, fontWeight: 700, offset: [0, -5],
      },
      z: 20,
    },
    {
      type: 'bar',
      xAxisIndex: 1, yAxisIndex: 1,
      data: volumes.map((v, i) => ({ value: v, itemStyle: { color: colors[i] + '66' } })),
      barMaxWidth: 6,
    },
  ]

  // 权益曲线（可选第三条 grid）
  if (hasEquity) {
    series.push({
      name: '权益',
      type: 'line',
      xAxisIndex: 2, yAxisIndex: 2,
      data: equityData,
      symbol: 'none',
      connectNulls: true,
      lineStyle: { width: 1.4, color: accent },
      areaStyle: { color: isDark ? 'rgba(122,162,247,0.14)' : 'rgba(91,143,249,0.12)' },
    })
  }

  const grids = hasEquity
    ? [
        { left: 60, right: 20, top: 16, height: '50%' },
        { left: 60, right: 20, top: '70%', height: '10%' },
        { left: 60, right: 20, top: '84%', height: '10%' },
      ]
    : [
        { left: 60, right: 20, top: 16, height: '58%' },
        { left: 60, right: 20, top: '76%', height: '14%' },
      ]
  const xAxisDef = (gridIndex: number, showLabel: boolean) => ({
    type: 'category' as const, data: dates, gridIndex, boundaryGap: true,
    axisLine: { lineStyle: { color: gridLine, opacity: 0.6 } },
    axisTick: { show: false },
    axisLabel: showLabel ? { color: gridText, fontSize: 10, margin: 8 } : { show: false },
    splitLine: { show: false },
  })
  const xAxis = hasEquity
    ? [xAxisDef(0, false), xAxisDef(1, false), xAxisDef(2, true)]
    : [xAxisDef(0, false), xAxisDef(1, true)]
  const yAxisDef = (gridIndex: number, showLabel: boolean) => ({
    type: 'value' as const, gridIndex, scale: true,
    splitNumber: showLabel ? 5 : 2,
    axisLabel: showLabel ? { color: gridText, fontSize: 10, margin: 10 } : { show: false },
    splitLine: showLabel
      ? { lineStyle: { color: gridLine, type: 'dashed' as const, opacity: 0.55 } }
      : { show: false },
  })
  const yAxis = hasEquity
    ? [yAxisDef(0, true), yAxisDef(1, false), yAxisDef(2, false)]
    : [yAxisDef(0, true), yAxisDef(1, false)]

  return {
    backgroundColor: 'transparent',
    // 动态效果：数据更新时做短动画（数据量不大时才开，避免长历史卡顿）
    animation: bars.length <= 400,
    animationDuration: 260,
    animationDurationUpdate: 180,
    animationEasing: 'cubicOut',
    animationEasingUpdate: 'cubicOut',
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross', lineStyle: { color: gridLine } },
      backgroundColor: _t.glass,
      extraCssText: 'backdrop-filter: blur(8px); border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,.28);',
      borderColor: _t.border,
      textStyle: { color: _t.text, fontSize: 12 },
      formatter(params: unknown) {
        if (!Array.isArray(params) || !params.length) return ''
        const p = params[0] as { data: number[]; axisValue: string }
        const [o, c, l, h] = p.data
        const chg = o ? ((c - o) / o * 100).toFixed(2) : '0.00'
        const color = c >= o ? upColor : downColor
        const d = p.axisValue
        const trades = (props.markers || []).filter((m) => m.date === d)
        const tradeLine = trades.length
          ? trades.map((m) => {
              const side = m.side === 'buy' ? '买入' : '卖出'
              const col = m.side === 'buy' ? upColor : downColor
              return `<div style="margin-top:2px;color:${col}">${side} ${m.qty ?? ''} 股 @${m.price ?? ''}${m.fee ? ` · 费 ${m.fee}` : ''}</div>`
            }).join('')
          : ''
        const inHold = (props.ranges || []).some((r) => d >= r.from && d <= (r.to || d))
        const holdLine = inHold
          ? `<div style="margin-top:2px;color:${accent}">● 持仓中</div>`
          : ''
        const eq = equityMap.get(d)
        const eqLine = eq === undefined || eq === null
          ? ''
          : `<div style="margin-top:2px;color:${accent}">权益 <b>${Number(eq).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}</b></div>`
        return `<div style="font-size:12px">
          <div style="margin-bottom:4px;color:${gridText}">${p.axisValue}</div>
          <div>开 <b>${o}</b> 收 <b style="color:${color}">${c}</b></div>
          <div>低 <b>${l}</b> 高 <b>${h}</b></div>
          <div>涨跌 <b style="color:${color}">${chg}%</b></div>
          ${tradeLine}${holdLine}${eqLine}
        </div>`
      },
    },
    axisPointer: { link: [{ xAxisIndex: hasEquity ? [0, 1, 2] : [0, 1] }] },
    grid: grids,
    xAxis,
    yAxis,
    dataZoom: zoom,
    series,
  }
}

function render(notMerge = false) {
  if (!chart.value || !props.bars.length) return
  chart.value.setOption(buildOption(props.bars), notMerge)
}

function init() {
  if (!el.value) return
  chart.value = echarts.init(el.value, undefined, { renderer: 'canvas' })
  if (props.bars.length) render(true)
}

watch(
  () => [props.bars, props.markers, props.ranges, props.cursorDate, props.equity],
  () => render(false),
  { deep: false },
)

const ro = typeof ResizeObserver !== 'undefined'
  ? new ResizeObserver(() => chart.value?.resize())
  : null
let mo: MutationObserver | null = null

onMounted(() => {
  init()
  if (ro && el.value) ro.observe(el.value)
  mo = new MutationObserver(() => render(true))
  mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})

onBeforeUnmount(() => {
  ro?.disconnect()
  mo?.disconnect()
  chart.value?.dispose()
})
</script>

<template>
  <div ref="el" class="kline-chart" :style="{ height: height + 'px' }"></div>
</template>

<style scoped>
.kline-chart {
  width: 100%;
  min-height: 320px;
  animation: m-fade-in var(--dur-slow) var(--ease-out) both;
}
</style>
