<script setup lang="ts">
/**
 * 策略回放（StrategyReplay）—— 原 `views/Replay.vue`，2026-10-16 改名。
 *
 * ## 它是什么
 * 把**固定策略**（E33 家族等，来自 `getReplayStrategies`）的历史表现**逐日重放**：
 * 按策略规则在 K 线上标注买卖点、每天结算持仓盈亏与账户权益，最后给一份回合结算。
 * 数据是**同步返回**的（`getReplay(code, strategyId, 2500, …)`），图表用 K线 + 柱 + 折线。
 *
 * ## ⚠️ 别和「交易员回放」搞混（这正是本次改名的原因）
 * `views/v6/TraderReplay.vue`（原 `views/v6/Replay.vue`）是**另一个东西**：
 * 回放 **LLM 交易员**的决策过程（`thinking` / `reflection`），走 `trader_replay` 任务流，
 * 用的是 `getTraderReplays / createTraderReplay / continueTraderReplay / distillTraderReplay`。
 * 两者**契约、图表、交互都不同，不是重复实现** —— 曾经因为都叫 `Replay.vue`
 * 被误判为重复建设，故双双改名以杜绝再犯。
 *
 * 使用方：`views/v6/Strategy.vue` 的「策略回放」tab（`<StrategyReplay embedded />`）。
 */
import { computed, onMounted, onBeforeUnmount, ref, watch, nextTick } from 'vue'

// 嵌入模式: 隐藏页面标题, 只保留操作区(供策略页 Tab 内嵌)
withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })
import * as echarts from 'echarts/core'
import { CandlestickChart, BarChart, LineChart, CustomChart } from 'echarts/charts'
import {
  TooltipComponent, GridComponent, DataZoomComponent, MarkPointComponent, MarkAreaComponent, MarkLineComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import EmptyState from '@/components/EmptyState.vue'
import EmptyGuide from '@/components/ui/EmptyGuide.vue'
import Icon from '@/components/Icon.vue'
import { searchStock, getReplayStrategies, getReplay } from '@/api'
import type { ReplayStrategy, ReplayResult, StockRef } from '@/api'
import { cssVar } from '@/composables/useEChart'
import { chartTokens, maColors } from '@/lib/chartTheme'

echarts.use([
  CandlestickChart, BarChart, LineChart, CustomChart,
  TooltipComponent, GridComponent, DataZoomComponent, MarkPointComponent, MarkAreaComponent, MarkLineComponent,
  CanvasRenderer,
])

// ── 数据结构 ──
interface ReplayBar {
  date: string; open: number; high: number; low: number; close: number; volume: number
  ma5?: number | null; ma10?: number | null; ma20?: number | null; ma60?: number | null
}
interface ReplayDailyExt {
  i: number; date: string; close: number
  signal_buy: boolean; signal_sell: boolean; position: boolean
  qty: number; entry_price: number; entry_index: number
  cash: number; market_value: number; equity: number
  float_pnl: number; realized_pnl: number; cum_fee: number
}
interface ReplayEventExt {
  index: number; date: string; kind: 'entry' | 'exit'; price: number
  reason?: string; qty?: number; fee?: number
  gross_pnl?: number; net_pnl?: number
  entry_date?: string; entry_price?: number; hold_bars?: number
}

const strategies = ref<ReplayStrategy[]>([])
const code = ref('600036')
const codeInputEl = ref<HTMLInputElement>()
/** 空状态里的「选股票」入口：把焦点送回顶栏输入框，省得用户自己找 */
function focusCode() {
  codeInputEl.value?.focus()
  codeInputEl.value?.select()
}
const name = ref('')
const strategyId = ref('')
const loading = ref(false)
const errorMsg = ref('')

// ── 回合状态机: setup(准备, 可调设置) → trading(回合中, 设置锁定) → settled(期末结算) ──
const phase = ref<'setup' | 'trading' | 'settled'>('setup')

// 起止日期
const startDate = ref('')
const endDate = ref('')

// 交易环境参数
const initialBalance = ref(100000)
const sizingMode = ref<'percent_of_equity' | 'fixed_capital' | 'fixed_qty'>('percent_of_equity')
const sizingValue = ref(0.95)
const commissionRate = ref(0.0003)
const minCommission = ref(5)
const stampTaxRate = ref(0.0005)
const slippage = ref(0.0)
const settingsOpen = ref(false)

// 搜索
const searchResults = ref<StockRef[]>([])
const searchOpen = ref(false)
let searchTimer: ReturnType<typeof setTimeout> | null = null

// ── 回放数据 ──
const allBars = ref<ReplayBar[]>([])
const allDaily = ref<ReplayDailyExt[]>([])
const allEvents = ref<ReplayEventExt[]>([])
const allSpans = ref<number[][]>([])
const metrics = ref<ReplayResult['metrics'] | null>(null)
// 上下文K线(起始日期之前的历史段): 仅展示用于判断所处阶段, 不参与交易回放
const contextBars = ref<ReplayBar[]>([])
const contextLen = computed(() => contextBars.value.length)

// ── 播放指针(全局索引, 0-based) ──
const cursor = ref(0)

// 图表
const el = ref<HTMLDivElement>()
const chart = ref<echarts.ECharts | null>(null)
const isDark = computed(() => document.documentElement.getAttribute('data-theme') !== 'ivory')

// ── 自适应尺寸: 容器宽度决定 K线根数(每根恒定宽度不压缩) + 窄模式隐藏辅助子图 ──
const chartW = ref(0)
const chartH = ref(0)
const K_BAR = 10                      // 每根K线目标宽度(px)
const MAX_BARS = 90                   // 最宽时最多显示根数
const MIN_BARS = 12                   // 最窄时最少显示根数(保证可读性,宽时>12)
const compactMode = ref(false)        // 窄模式: 隐藏成交量/权益子图, 保K线可读

function updateChartSize() {
  if (!el.value) return
  chartW.value = el.value.clientWidth
  chartH.value = el.value.clientHeight
  compactMode.value = chartW.value < 480
}

// 窗口随宽度自适应: 数量=能容纳的根数(宽度/每根), K 线宽度恒定不压缩
// 渲染窗口严格裁剪到播放头(end=cur): 未来K线不可见, 右侧空槽(blanks)纯留白
function getWindow(): { start: number; end: number; winSize: number; blanks: number } {
  const len = allBars.value.length
  if (!len) return { start: 0, end: 0, winSize: 0, blanks: 0 }
  const cur = Math.min(cursor.value, len - 1)
  const w = chartW.value || 800
  // 可用绘图宽度 = 容器减去 yAxis 标签等 (~80px)
  const availW = Math.max(80, w - 80)
  // 按目标宽度 K_BAR 计算能放多少根, 但最少 MIN_BARS 根
  const winSize = Math.max(MIN_BARS, Math.min(MAX_BARS, Math.floor(availW / K_BAR)))
  // 播放头固定在窗口右缘: 左端留 winSize-1 根历史, 右端绝不越界到未来
  const start = Math.max(0, cur - (winSize - 1))
  const end = cur
  const blanks = Math.max(0, winSize - (end - start + 1))
  return { start, end, winSize, blanks }
}

// 播放
const playing = ref(false)
const speed = ref(1)
const SPEED_MS: Record<number, number> = { 0.25: 2400, 0.5: 1200, 1: 600, 2: 300, 4: 150, 8: 75 }

// 侧栏(交易明细)
const sideOpen = ref(true)

// ── 当前状态(供面板/状态栏) ──
// allBars 含上下文段(前 contextLen 根), 而 daily/events/spans 均为展示区相对索引,
// 统一换算: chartIdx = dispIdx + contextLen
const cursorBar = computed(() => allBars.value[cursor.value])
const cursorDaily = computed(() =>
  cursor.value >= contextLen.value ? allDaily.value[cursor.value - contextLen.value] : undefined)
const cursorEvent = computed(() =>
  allEvents.value.find((e) => e.index === cursor.value - contextLen.value))

const holdingState = computed(() => {
  const d = cursorDaily.value
  if (!d || !d.position) return null
  const bars = (cursor.value - contextLen.value - (d.entry_index >= 0 ? d.entry_index : 0)) + 1
  return { ...d, hold_bars: bars }
})

// 设置摘要(折叠时显示)
const settingsSummary = computed(() => {
  const parts: string[] = []
  parts.push(startDate.value || endDate.value
    ? `${startDate.value || '起点'} ~ ${endDate.value || '终点'}`
    : '默认近500根')
  parts.push(`${(initialBalance.value / 10000).toFixed(0)}万`)
  if (sizingMode.value === 'percent_of_equity') parts.push(`仓位${(sizingValue.value * 100).toFixed(0)}%`)
  else if (sizingMode.value === 'fixed_capital') parts.push(`固定${(sizingValue.value / 10000).toFixed(1)}万/笔`)
  else parts.push(`固定${sizingValue.value}股/笔`)
  parts.push(`佣金万${(commissionRate.value * 10000).toFixed(0)}`)
  return parts.join(' · ')
})

// 回合进度(仅展示区, 不含上下文段)
const roundProgress = computed(() => {
  const denom = allBars.value.length - contextLen.value - 1
  return denom > 0 ? Math.round(((cursor.value - contextLen.value) / denom) * 100) : 0
})

// 当前策略名(结算弹窗用)
const strategyName = computed(() =>
  strategies.value.find((x) => x.id === strategyId.value)?.name || '')

// 退出交易(按平仓时间倒序, 侧栏时间线)
const exitEvents = computed(() =>
  allEvents.value.filter((e) => e.kind === 'exit').slice().reverse())

// ── 加载 ──
async function loadStrategies() {
  try { strategies.value = await getReplayStrategies() } catch { strategies.value = [] }
}

function buildQuery() {
  return {
    code: code.value,
    strategy: strategyId.value,
    days: 2500,
    start: startDate.value || '',
    end: endDate.value || '',
    initial_balance: initialBalance.value,
    sizing_mode: sizingMode.value,
    sizing_value: sizingValue.value,
    commission_rate: commissionRate.value,
    min_commission: minCommission.value,
    stamp_tax_rate: stampTaxRate.value,
    slippage: slippage.value,
  }
}

// 设置快照: 记录最近一次加载所用设置, 检测「改了设置但未重新加载」的情况
const loadedSig = ref('')
const settingsDirty = computed(() =>
  allBars.value.length > 0 && JSON.stringify(buildQuery()) !== loadedSig.value)

async function load() {
  if (!code.value || !strategyId.value) return
  loading.value = true
  errorMsg.value = ''
  stopPlay()
  phase.value = 'setup'
  try {
    const r = await getReplay(code.value, strategyId.value, 2500, buildQuery())
    contextBars.value = r.context_bars ?? []
    allBars.value = [...contextBars.value, ...r.bars]
    allDaily.value = r.daily
    allEvents.value = r.events
    allSpans.value = r.holding_spans
    metrics.value = r.metrics
    cursor.value = contextLen.value   // 播放头定位到展示区起点(起始日期), 其左为上下文历史
    loadedSig.value = JSON.stringify(buildQuery())
    await nextTick()
    // 单一初始化路径: 首次创建图表, 重载时强制全量重建(避免 dispose+重建竞态)
    if (chart.value) {
      lastStruct = ''
      render()
    } else if (el.value) {
      initChart()
    }
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : '加载失败'
    allBars.value = []
    allDaily.value = []
    contextBars.value = []
  } finally {
    loading.value = false
  }
}

function doSearch(q: string) {
  if (searchTimer) clearTimeout(searchTimer)
  if (!q.trim()) { searchResults.value = []; searchOpen.value = false; return }
  searchTimer = setTimeout(async () => {
    try {
      searchResults.value = await searchStock(q.trim())
      searchOpen.value = searchResults.value.length > 0
    } catch { searchResults.value = [] }
  }, 250)
}

function pickStock(s: StockRef) {
  code.value = s.code
  name.value = s.name
  searchOpen.value = false
  searchResults.value = []
  if (strategyId.value) load()
}

// ── 回合控制 ──
function startRound() {
  if (phase.value === 'setup') phase.value = 'trading'
}

function newRound() {
  stopPlay()
  cursor.value = contextLen.value
  phase.value = 'setup'
  settingsOpen.value = true
  render()
}

// ═══════════════════════════════════════════════════════════
//  图表渲染 — 单一渲染管线: render() 依据当前 cursor 计算窗口后全量重绘
//  每次 cursor 变化只会触发一次 render(经 rAF 合并), 图表与数据严格同步
// ═══════════════════════════════════════════════════════════
function buildOption(): echarts.EChartsCoreOption {
  const upColor = cssVar('--up', '#E84040')
  const downColor = cssVar('--down', '#2DB757')
  const _t = chartTokens()
  const gridText = _t.textSub
  const gridLine = _t.borderSoft
  const maCol = maColors()

  const { start, end, blanks } = getWindow()
  const bars = allBars.value.slice(start, end + 1)
  const total = bars.length
  if (!total) return {}
  // 轴保留全部槽位(空串占位=右侧留白); 系列 data 只给已播放段 —
  // ⚠ candlestick(boxplot底层) data 混入 null 会抛错, 不能补位
  const dates = [...bars.map((b) => b.date), ...Array<string>(blanks).fill('')]
  const ohlc = bars.map((b) => [b.open, b.close, b.low, b.high])
  const volumes = bars.map((b) => b.volume)
  const colors = bars.map((b) => (b.close >= b.open ? upColor : downColor))
  const curLocal = cursor.value - start   // 播放头=窗口右缘

  // MA 值由后端在含预热段的完整序列上计算(播放头第一根即有值), 前端直接取用
  const maData = (n: 5 | 20) => bars.map((b) => b[`ma${n}`] ?? null)

  // 买卖点(仅当前窗口内的, 保留全部标记便于观察; 事件索引为展示区相对 → +contextLen 换算)
  const markPoints: { coord: [number, number]; value: string; symbol: string; symbolSize: number; itemStyle: { color: string } }[] = []
  for (const e of allEvents.value) {
    const ci = e.index + contextLen.value
    if (ci < start || ci > end) continue
    const local = ci - start
    if (e.kind === 'entry') {
      markPoints.push({ coord: [local, e.price], value: 'B', symbol: 'pin', symbolSize: 24, itemStyle: { color: cssVar('--up') } })
    } else {
      markPoints.push({ coord: [local, e.price], value: 'S', symbol: 'pin', symbolSize: 24, itemStyle: { color: cssVar('--down') } })
    }
  }

  // 持仓区间(裁剪到窗口; 仅显示已发生的持仓段)
  const markAreas: Array<Array<{ xAxis: number; itemStyle?: { color: string } }>> = []
  for (const [s, e] of allSpans.value) {
    const cs = s + contextLen.value
    const ce = Math.min(e, cursor.value - contextLen.value) + contextLen.value
    if (ce < start || cs > end) continue
    const ls = Math.max(cs, start)
    const le = Math.min(ce, end)
    if (le < ls) continue
    markAreas.push([
      { xAxis: ls - start, itemStyle: { color: 'rgba(45,183,87,0.13)' } },
      { xAxis: le - start },
    ])
  }

  // 上下文段底色(起始日期之前的历史, 仅展示): 与回放区区分, 播放头竖线为分界
  if (contextLen.value > 0) {
    const cs = Math.max(0, start)
    const ce = Math.min(contextLen.value - 1, end)
    if (ce >= cs) {
      markAreas.push([
        { xAxis: cs - start, itemStyle: { color: 'rgba(138,143,154,0.10)' } },
        { xAxis: ce - start },
      ])
    }
  }

  // 播放头竖线
  const markLines = [
    { xAxis: curLocal, lineStyle: { color: cssVar('--gold'), type: 'dashed' as const, width: 1 } },
  ]

  // 窄模式: 只保留 K 线主图(成交量/权益子图隐藏), K 线不横向压缩
  const compact = compactMode.value
  const grids = compact
    ? [{ left: 60, right: 20, top: 20, bottom: 40 }]
    : [
        { left: 60, right: 20, top: 20, height: '52%' },
        { left: 60, right: 20, top: '70%', height: '12%' },
        { left: 60, right: 20, top: '85%', height: '8%' },
      ]
  const xAxes = compact
    ? [{
        type: 'category', data: dates, gridIndex: 0,
        axisLine: { lineStyle: { color: gridLine } },
        axisLabel: { color: gridText, fontSize: 10 },
        splitLine: { show: false },
      }]
    : [
        {
          type: 'category', data: dates, gridIndex: 0,
          axisLine: { lineStyle: { color: gridLine } },
          axisLabel: { show: false },
          splitLine: { show: false },
        },
        {
          type: 'category', data: dates, gridIndex: 1,
          axisLine: { lineStyle: { color: gridLine } },
          axisLabel: { show: false },
          splitLine: { show: false },
        },
        {
          type: 'category', data: dates, gridIndex: 2,
          axisLine: { lineStyle: { color: gridLine } },
          axisLabel: { color: gridText, fontSize: 10 },
          splitLine: { show: false },
        },
      ]
  const yAxes = compact
    ? [{
        type: 'value', gridIndex: 0, scale: true,
        splitLine: { lineStyle: { color: gridLine, type: 'dashed' } },
        axisLabel: { color: gridText, fontSize: 10 },
      }]
    : [
        {
          type: 'value', gridIndex: 0, scale: true,
          splitLine: { lineStyle: { color: gridLine, type: 'dashed' } },
          axisLabel: { color: gridText, fontSize: 10 },
        },
        {
          type: 'value', gridIndex: 1, scale: true,
          splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false },
        },
        {
          type: 'value', gridIndex: 2, scale: true,
          splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false },
        },
      ]

  const series: unknown[] = [{
    id: 'candlestick',
    type: 'candlestick',
    xAxisIndex: 0, yAxisIndex: 0,
    data: ohlc,
    barWidth: K_BAR,
    itemStyle: { color: upColor, color0: downColor, borderColor: upColor, borderColor0: downColor },
    markArea: { silent: true, data: markAreas },
    markPoint: {
      symbol: 'pin', symbolSize: 24, data: markPoints,
      label: { show: true, color: '#fff', fontSize: 9, fontWeight: 'bold' },
      itemStyle: { borderColor: '#fff', borderWidth: 1 },
    },
    markLine: { silent: true, symbol: 'none', data: markLines },
  }]
  series.push({ name: 'MA5', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: maData(5), smooth: true, symbol: 'none', lineStyle: { width: 1, color: maCol[0] } })
  series.push({ name: 'MA20', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: maData(20), smooth: true, symbol: 'none', lineStyle: { width: 1, color: maCol[1] } })
  if (!compact) {
    series.push({
      type: 'bar',
      xAxisIndex: 1, yAxisIndex: 1,
      data: volumes.map((v, i) => ({ value: v, itemStyle: { color: colors[i] + '88' } })),
      barWidth: 6,
    })
    series.push({
      name: '权益',
      type: 'line',
      xAxisIndex: 2, yAxisIndex: 2,
      data: bars.map((_, i) => allDaily.value[start + i]?.equity ?? null),
      symbol: 'none',
      lineStyle: { width: 1.2, color: _t.accent },
      areaStyle: { color: 'rgba(91,143,249,0.12)' },
    })
  }

  return {
    animation: false,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross', lineStyle: { color: gridLine } },
      backgroundColor: _t.glass,
      extraCssText: 'backdrop-filter: blur(8px); border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,.28);',
      borderColor: _t.border,
      textStyle: { color: _t.text, fontSize: 12 },
      formatter(params: unknown) {
        if (!Array.isArray(params) || !params.length) return ''
        const p = params[0] as { dataIndex: number; data: number[]; axisValue: string }
        const b = bars[p.dataIndex]
        if (!b) return ''
        const chg = ((b.close - b.open) / b.open * 100).toFixed(2)
        const color = b.close >= b.open ? upColor : downColor
        const absIdx = start + p.dataIndex          // 图表坐标(含上下文段)
        const dispIdx = absIdx - contextLen.value   // 展示区相对
        const d = dispIdx >= 0 ? allDaily.value[dispIdx] : undefined
        const posTag = d?.position ? `<span style="color:${cssVar('--down')}">●持仓</span>` : ''
        const sig = d?.signal_buy ? ` <b style="color:${cssVar('--up')}">买入信号</b>`
          : d?.signal_sell ? ` <b style="color:${cssVar('--down')}">卖出信号</b>` : ''
        const ev = dispIdx >= 0 ? allEvents.value.find((x) => x.index === dispIdx) : undefined
        const evTag = ev ? (ev.kind === 'entry'
          ? ' <b style="color:#2DB757">▲建仓 @' + ev.price + (ev.qty ? ' ×' + ev.qty + '股' : '') + '</b>'
          : ' <b style="color:#E84040">▼平仓 @' + ev.price + (ev.reason ? ' (' + reasonCn(ev.reason) + ')' : '') + (ev.net_pnl !== undefined ? ' 净盈亏' + (ev.net_pnl >= 0 ? '+' : '') + ev.net_pnl : '') + '</b>') : ''
        return `<div style="font-size:12px">
          <div style="margin-bottom:4px;color:${gridText}">${p.axisValue}${posTag}${sig}${evTag}</div>
          <div>开 <b>${b.open}</b> 收 <b style="color:${color}">${b.close}</b></div>
          <div>低 <b>${b.low}</b> 高 <b>${b.high}</b></div>
          <div>涨跌 <b style="color:${color}">${chg}%</b></div>
        </div>`
      },
    },
    ...(compact ? {} : { axisPointer: { link: [{ xAxisIndex: [0, 1, 2] }] } }),
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    series,
  }
}


function reasonCn(r: string): string {
  const m: Record<string, string> = {
    stop_loss: '止损', take_profit: '止盈', trailing_stop: '移动止损',
    time_limit: '时间止损', exit_signal: '策略卖出',
  }
  return m[r] || r
}

// 渲染入口: 播放拍/单步/拖动用同步渲染(确定性, 与指针严格一致);
// 尺寸/主题等低频变更经 rAF 合并到同一帧(多来源去重, 避免双重重绘卡顿)
let rafId: number | null = null
let lastStruct = ''
let reinitFails = 0   // setOption 连续失败计数: 超过上限停止重建, 防止死循环冻结页面

function render() {
  doRender()
}

function doRender() {
  if (!chart.value || !allBars.value.length) return
  // 容器未布局(宽为0)时跳过, 待 ResizeObserver 回调再画, 避免空白帧
  if (el.value && el.value.clientWidth === 0) return
  if (reinitFails > 2) return
  const struct = `${compactMode.value}|${chartW.value}`
  try {
    if (struct !== lastStruct) {
      // 结构变化(grid/x/y轴数量/窗口容量): 全量重建一次, 避免 merge 残留
      lastStruct = struct
      chart.value.setOption(buildOption(), true)
    } else {
      // 播放拍: merge 增量 — tooltip/axisPointer 保持单例不重建(避免标签堆积),
      // 且只 diff 变化的K线/标记, 更流畅
      chart.value.setOption(buildOption(), { notMerge: false })
    }
    reinitFails = 0
  } catch (e) {
    reinitFails++
    if (reinitFails <= 2) {
      console.warn('chart setOption failed, re-init', e)
      try { chart.value?.dispose() } catch { /* ignore */ }
      chart.value = null
      try { initChart() } catch (e2) { console.warn('chart re-init failed', e2) }
    } else {
      console.error('replay chart repeatedly failed, rendering stopped', e)
    }
  }
}

// 多来源(RO/主题/侧栏开合)合并到同一帧, 每帧最多画一次
function scheduleRender() {
  if (rafId !== null) return
  rafId = requestAnimationFrame(() => {
    rafId = null
    render()
  })
}

function initChart() {
  if (!el.value) return
  if (chart.value) { chart.value.dispose(); chart.value = null }
  updateChartSize()
  chart.value = echarts.init(el.value, undefined, { renderer: 'canvas' })
  doRender()
  if (ro && el.value) ro.observe(el.value)
}

// ═══════════════════════════════════════════════════════════
//  播放控制 — 一根一根: 每拍【推进1根 + 渲染】, 渲染完成后调度下一拍
//  不使用自转时间轴(rAF/interval), 保证渲染与指针严格一致, 绝不跳帧
// ═══════════════════════════════════════════════════════════
let stepTimer: ReturnType<typeof setTimeout> | null = null

async function togglePlay() {
  if (!allBars.value.length || phase.value === 'settled') return
  // 设置已变更未加载: 播放前自动应用(按设置日期/参数重新回放)
  if (phase.value === 'setup' && settingsDirty.value) {
    await load()
    if (!allBars.value.length) return
  }
  startRound()
  playing.value = !playing.value
  if (playing.value) {
    if (cursor.value >= allBars.value.length - 1) cursor.value = contextLen.value
    render()
    scheduleStep()
  } else {
    stopPlay()
  }
}

// 单拍: 推进 cursor(1根) → 同步渲染 → 调度下一拍(播放与渲染严格同步, 一根一根)
function scheduleStep() {
  if (!playing.value) return
  const interval = SPEED_MS[speed.value] ?? 600
  stepTimer = setTimeout(() => {
    stepTimer = null
    if (!playing.value) return
    if (cursor.value >= allBars.value.length - 1) {
      stopPlay()      // 停在末尾自动暂停, 不弹结算; 由用户点「✓ 结算」触发
      return
    }
    cursor.value++
    render()
    scheduleStep()
  }, interval)
}

function stopPlay() {
  playing.value = false
  if (stepTimer) { clearTimeout(stepTimer); stepTimer = null }
}

function restartTimer() {
  const wasPlaying = playing.value
  stopPlay()
  if (wasPlaying) {
    playing.value = true
    scheduleStep()
  }
}

async function stepFwd() {
  if (phase.value === 'setup' && settingsDirty.value) {
    await load()
    if (!allBars.value.length) return
  }
  startRound()
  if (cursor.value < allBars.value.length - 1) {
    cursor.value++
    render()
  } else {
    settle()      // 已到末尾: 用户显式确认 → 弹结算
  }
}

function settle() {
  stopPlay()
  phase.value = 'settled'
  render()
}

function stepBack() {
  startRound()
  if (cursor.value > contextLen.value) {   // 只回退到展示区起点, 不进入上下文段
    cursor.value--
    render()
  }
}

function onSliderInput(ev: Event) {
  startRound()
  if (playing.value) stopPlay()   // 拖动即暂停: 避免进度与播放节奏冲突
  const v = Number((ev.target as HTMLInputElement).value)
  cursor.value = Math.max(contextLen.value, v)
  render()
}

watch(speed, () => { if (playing.value) restartTimer() })
watch(cursor, () => { /* 状态栏/账户面板已由响应式驱动; 图表由 render() 显式调用 */ })

// 买入方式切换重置合理默认值
watch(sizingMode, (m) => {
  if (phase.value !== 'setup') return
  if (m === 'percent_of_equity') sizingValue.value = 0.95
  else if (m === 'fixed_capital') sizingValue.value = 50000
  else sizingValue.value = 1000
})

function fmtPct(v: number) { return (v >= 0 ? '+' : '') + (v * 100).toFixed(2) + '%' }
function fmtMoney(v: number) { return v.toLocaleString('zh-CN', { maximumFractionDigits: 0 }) }

// 主题响应 + resize(尺寸变化时更新窗口参数并重绘; 回调经 rAF 合并, 避免 resize+render 双重重绘)
const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(() => {
  updateChartSize()
  chart.value?.resize()
  scheduleRender()
}) : null
let mo: MutationObserver | null = null

onMounted(() => {
  loadStrategies()
  mo = new MutationObserver(() => { if (chart.value) scheduleRender() })
  mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})

onBeforeUnmount(() => {
  stopPlay()
  if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null }
  ro?.disconnect()
  mo?.disconnect()
  chart.value?.dispose()
})

// 侧栏开合时图表尺寸自适应 + 重绘
watch(sideOpen, async () => {
  await nextTick()
  updateChartSize()
  chart.value?.resize()
  scheduleRender()
})

watch(strategyId, (v) => {
  if (v && code.value) load()
})
</script>

<template>
  <div class="rp">
    <!-- ═══ 顶部：起手 / 状态 ═══ -->
    <section class="rp-hero">
      <div class="rp-hero__main">
        <span class="rp-kicker">
          <Icon name="play" :size="12" /> 策略回放 · 固定策略
        </span>
        <div class="rp-form">
          <label class="rp-field">
            <span class="rp-field__label">股票代码</span>
            <input v-model="code" ref="codeInputEl" class="rp-input rp-input--mono" placeholder="600036"
                   :disabled="phase !== 'setup'"
                   @keyup.enter="pickStock({ code: code, name: '', status: '' } as StockRef)"
                   @input="doSearch(code)" />
          </label>
          <label class="rp-field rp-field--grow">
            <span class="rp-field__label">策略</span>
            <select v-model="strategyId" class="rp-input" :disabled="phase !== 'setup'">
              <option value="">选择策略…</option>
              <optgroup v-if="strategies.some(s => s.kind === 'family')" label="5策略家族">
                <option v-for="s in strategies.filter(x => x.kind === 'family')" :key="s.id" :value="s.id">{{ s.name }}</option>
              </optgroup>
              <optgroup v-if="strategies.some(s => s.kind === 'single')" label="LLM 生成策略">
                <option v-for="s in strategies.filter(x => x.kind === 'single')" :key="s.id" :value="s.id">{{ s.name }}</option>
              </optgroup>
            </select>
          </label>
          <button class="rp-cta" @click="load" :disabled="loading || !strategyId || phase !== 'setup'">
            <Icon :name="loading ? 'refresh' : 'play'" :size="14" :class="{ spin: loading }" />
            {{ loading ? '加载中…' : '开始回放' }}
          </button>
        </div>

        <div class="rp-chips">
          <span v-if="name" class="rp-badge"><Icon name="market" :size="12" /> {{ name }}</span>
          <span class="rp-badge"><Icon name="ruler" :size="12" /> {{ settingsSummary }}</span>
          <span v-if="phase === 'trading'" class="rp-badge rp-badge--ok"><span class="dot dot--live" /> 回合进行中</span>
          <span v-else-if="phase === 'settled'" class="rp-badge rp-badge--gold"><Icon name="check" :size="12" /> 回合已结算</span>
          <span v-if="settingsDirty" class="rp-badge rp-badge--warn">
            <Icon name="alert" :size="12" /> 设置已变更 · 播放时自动应用
          </span>
          <button class="rp-ghost" @click="settingsOpen = !settingsOpen">
            <Icon :name="settingsOpen ? 'minus' : 'settings'" :size="13" />
            {{ settingsOpen ? '收起设置' : '回放设置' }}
          </button>
        </div>
      </div>

      <!-- 参数（可折叠） -->
      <div v-if="settingsOpen" class="rp-params" :class="{ locked: phase !== 'setup' }">
        <fieldset :disabled="phase !== 'setup'" class="rp-fieldset">
          <div class="rp-params__grid">
            <div class="rp-param"><label>起始日期</label><input v-model="startDate" type="date" class="rp-input" /></div>
            <div class="rp-param"><label>结束日期</label><input v-model="endDate" type="date" class="rp-input" /></div>
            <div class="rp-param"><label>账户总金额(元)</label><input v-model.number="initialBalance" type="number" min="10000" step="10000" class="rp-input rp-input--mono" /></div>
            <div class="rp-param">
              <label>买入方式</label>
              <select v-model="sizingMode" class="rp-input">
                <option value="percent_of_equity">总资产百分比</option>
                <option value="fixed_capital">固定金额</option>
                <option value="fixed_qty">固定股数</option>
              </select>
            </div>
            <div class="rp-param">
              <label>{{ sizingMode === 'fixed_qty' ? '股数(股)' : sizingMode === 'fixed_capital' ? '金额(元)' : '仓位比例(0~1)' }}</label>
              <input v-model.number="sizingValue" type="number"
                     :min="sizingMode === 'percent_of_equity' ? 0.01 : 100"
                     :step="sizingMode === 'percent_of_equity' ? 0.05 : sizingMode === 'fixed_qty' ? 100 : 10000"
                     class="rp-input rp-input--mono" />
            </div>
            <div class="rp-param"><label>佣金率</label><input v-model.number="commissionRate" type="number" min="0" step="0.0001" class="rp-input rp-input--mono" /></div>
            <div class="rp-param"><label>最低佣金(元)</label><input v-model.number="minCommission" type="number" min="0" step="1" class="rp-input rp-input--mono" /></div>
            <div class="rp-param"><label>印花税率(卖出)</label><input v-model.number="stampTaxRate" type="number" min="0" step="0.0001" class="rp-input rp-input--mono" /></div>
            <div class="rp-param"><label>滑点</label><input v-model.number="slippage" type="number" min="0" step="0.001" class="rp-input rp-input--mono" /></div>
          </div>
          <div class="rp-params__foot">
            <span class="rp-note">
              <Icon name="info" :size="12" />
              起始日期前的历史 K 线作为上下文一并显示（左侧浅色区），不参与交易回放
            </span>
            <button class="rp-btn rp-btn--gold" @click="load" :disabled="loading || !strategyId">
              <Icon name="check" :size="13" /> 应用设置并重新回放
            </button>
          </div>
        </fieldset>
      </div>
    </section>

    <!-- 搜索下拉 -->
    <div v-if="searchOpen && searchResults.length" class="rp-search">
      <div v-for="s in searchResults" :key="s.code" class="rp-search__item" @click="pickStock(s)">
        <span class="num">{{ s.code }}</span>
        <span class="rp-search__name">{{ s.name }}</span>
        <span class="muted">{{ s.status }}</span>
      </div>
    </div>

    <EmptyState v-if="errorMsg && !allBars.length" :message="errorMsg" />

    <EmptyGuide
      v-if="!allBars.length && !errorMsg"
      icon="play"
      title="还没有回放结果"
      desc="按顺序完成三步：① 在顶栏选一只股票 ② 选一个策略 ③ 点「开始回放」。回放会逐日播放买卖点、持仓盈亏与账户权益，并在回合结束时给出结算。"
    >
      <template #action>
        <div class="rp-guide-actions">
          <button class="rp-cta rp-cta--sm" @click="focusCode">去选股票</button>
          <button class="rp-ghost" @click="settingsOpen = true">回放设置</button>
        </div>
      </template>
    </EmptyGuide>

    <template v-if="allBars.length">
      <div class="rp-grid">
        <!-- ═══ 左：播放器 + 指标 ═══ -->
        <div class="rp-main">
          <section class="rp-panel">
            <header class="rp-panel__head">
              <div class="rp-title">
                <Icon name="kline" :size="15" />
                <b>K 线播放</b>
                <span class="rp-sub num">{{ cursorBar?.date }}</span>
              </div>
              <div class="rp-legend">
                <span class="rp-legend__item"><i class="rp-dot rp-dot--buy" />建仓</span>
                <span class="rp-legend__item"><i class="rp-dot rp-dot--sell" />平仓</span>
                <span class="rp-legend__item"><i class="rp-band" />持仓区间</span>
                <span class="rp-legend__item"><i class="rp-dash" />播放头</span>
              </div>
            </header>

            <div class="rp-ctl">
              <button class="rp-btn rp-btn--icon" @click="stepBack" title="上一根" :disabled="phase === 'settled'">
                <Icon name="chevron-left" :size="14" />
              </button>
              <button class="rp-btn rp-btn--gold" @click="togglePlay" :disabled="phase === 'settled'">
                <Icon :name="playing && phase !== 'settled' ? 'stop' : 'play'" :size="14" />
                {{ phase === 'settled' ? '已结束' : playing ? '暂停' : '播放' }}
              </button>
              <button class="rp-btn rp-btn--icon" @click="stepFwd"
                      :title="phase === 'trading' && cursor >= allBars.length - 1 ? '结算本轮' : '下一根'"
                      :disabled="phase === 'settled'">
                <template v-if="phase === 'trading' && cursor >= allBars.length - 1">
                  <Icon name="check" :size="14" /> 结算
                </template>
                <Icon v-else name="chevron-right" :size="14" />
              </button>
              <select v-model="speed" class="rp-input rp-speed" title="播放速度">
                <option :value="0.25">0.25x</option>
                <option :value="0.5">0.5x</option>
                <option :value="1">1x</option>
                <option :value="2">2x</option>
                <option :value="4">4x</option>
                <option :value="8">8x</option>
              </select>
              <input type="range" class="rp-slider" :min="contextLen" :max="allBars.length - 1"
                     :value="cursor" @input="onSliderInput" />
              <span class="rp-progress num">{{ cursor + 1 - contextLen }}/{{ allBars.length - contextLen }}</span>
              <span class="rp-progress-pct">{{ roundProgress }}%</span>
            </div>

            <div class="rp-status">
              <span class="rp-status__date num">{{ cursorBar?.date }}</span>
              <span v-if="cursorDaily?.position" class="rp-badge rp-badge--hold">● 持仓中 {{ cursorDaily?.qty }}股</span>
              <span v-else class="rp-badge">○ 空仓</span>
              <span v-if="cursorDaily?.signal_buy" class="rp-badge rp-badge--up">买入信号</span>
              <span v-if="cursorDaily?.signal_sell" class="rp-badge rp-badge--down">卖出信号</span>
              <span v-if="cursorEvent" class="rp-badge" :class="cursorEvent.kind === 'entry' ? 'rp-badge--up' : 'rp-badge--down'">
                {{ cursorEvent.kind === 'entry'
                  ? `▲ 建仓 @${cursorEvent.price} ×${cursorEvent.qty}股`
                  : `▼ 平仓 @${cursorEvent.price} ${cursorEvent.reason ? '(' + reasonCn(cursorEvent.reason) + ')' : ''} ${cursorEvent.net_pnl !== undefined ? '净盈亏 ' + (cursorEvent.net_pnl >= 0 ? '+' : '') + cursorEvent.net_pnl : ''}` }}
              </span>
            </div>

            <div class="rp-chart">
              <div ref="el" class="chart"></div>
            </div>
          </section>

          <!-- 账户指标 -->
          <div class="rp-metrics">
            <div class="rp-metric">
              <span class="rp-metric__k">总资产(权益)</span>
              <b class="rp-metric__v num">{{ cursorDaily ? fmtMoney(cursorDaily.equity) : '—' }}</b>
              <span class="rp-metric__s">期初 {{ metrics ? fmtMoney(metrics.initial_balance) : '—' }}</span>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">现金</span>
              <b class="rp-metric__v num">{{ cursorDaily ? fmtMoney(cursorDaily.cash) : '—' }}</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">持仓市值</span>
              <b class="rp-metric__v num">{{ cursorDaily ? fmtMoney(cursorDaily.market_value) : '—' }}</b>
              <span class="rp-metric__s">{{ holdingState ? `成本 ${holdingState.entry_price} · 持有${holdingState.hold_bars}根` : '无持仓' }}</span>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">浮动盈亏</span>
              <b class="rp-metric__v num" :class="(cursorDaily?.float_pnl ?? 0) >= 0 ? 'up' : 'down'">
                {{ cursorDaily ? (cursorDaily.float_pnl >= 0 ? '+' : '') + fmtMoney(cursorDaily.float_pnl) : '—' }}
              </b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">已实现盈亏</span>
              <b class="rp-metric__v num" :class="(cursorDaily?.realized_pnl ?? 0) >= 0 ? 'up' : 'down'">
                {{ cursorDaily ? (cursorDaily.realized_pnl >= 0 ? '+' : '') + fmtMoney(cursorDaily.realized_pnl) : '—' }}
              </b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">累计费用</span>
              <b class="rp-metric__v num muted">{{ cursorDaily ? fmtMoney(cursorDaily.cum_fee) : '—' }}</b>
            </div>
          </div>

          <!-- 回合指标 -->
          <div v-if="metrics" class="rp-metrics rp-metrics--six">
            <div class="rp-metric rp-metric--accent">
              <span class="rp-metric__k">区间总收益</span>
              <b class="rp-metric__v" :class="metrics.total_return >= 0 ? 'up' : 'down'">{{ fmtPct(metrics.total_return) }}</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">交易次数</span>
              <b class="rp-metric__v num">{{ metrics.num_trades }}</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">胜率</span>
              <b class="rp-metric__v num">{{ (metrics.win_rate * 100).toFixed(1) }}%</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">盈亏比</span>
              <b class="rp-metric__v num">{{ metrics.profit_factor }}</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">最大回撤</span>
              <b class="rp-metric__v num down">{{ (metrics.max_drawdown * 100).toFixed(1) }}%</b>
            </div>
            <div class="rp-metric">
              <span class="rp-metric__k">期末权益</span>
              <b class="rp-metric__v num">{{ fmtMoney(metrics.final_equity) }}</b>
            </div>
          </div>
        </div>

        <!-- ═══ 右：交易明细 ═══ -->
        <aside class="rp-side" :class="{ open: sideOpen }">
          <button class="rp-side__toggle" @click="sideOpen = !sideOpen">
            <span>{{ sideOpen ? '交易明细' : '交易明细' }}</span>
            <span class="rp-side__meta">
              <span class="num">{{ exitEvents.length }}</span> 笔
              <Icon :name="sideOpen ? 'chevron-right' : 'chevron-left'" :size="13" />
            </span>
          </button>
          <div v-if="sideOpen" class="rp-side__body">
            <div v-if="!exitEvents.length" class="rp-side__empty">
              <Icon name="info" :size="13" /> 暂无交易
            </div>
            <div v-for="(e, i) in exitEvents" :key="i" class="rp-trade"
                 :class="{ 'rp-trade--done': e.index + contextLen <= cursor }">
              <div class="rp-trade__head">
                <span class="rp-trade__idx num">#{{ exitEvents.length - i }}</span>
                <span class="rp-trade__dates num">{{ e.entry_date }} → {{ e.date }}</span>
                <span class="rp-trade__pnl num" :class="(e.net_pnl || 0) >= 0 ? 'up' : 'down'">
                  {{ (e.net_pnl || 0) >= 0 ? '+' : '' }}{{ e.net_pnl?.toFixed(0) }}
                </span>
              </div>
              <div class="rp-trade__body">
                <span class="num">{{ e.entry_price }} → {{ e.price }}</span>
                <span class="rp-badge rp-badge--mini" :class="e.reason === 'exit_signal' ? 'rp-badge--down' : 'rp-badge--hold'">{{ reasonCn(e.reason || '') }}</span>
                <span class="muted tiny">持有{{ e.hold_bars }}根</span>
              </div>
              <div class="rp-trade__meta muted tiny">毛{{ e.gross_pnl?.toFixed(0) }} · 费用{{ e.fee?.toFixed(2) }}</div>
            </div>
          </div>
        </aside>
      </div>
    </template>

    <!-- ═══ 结算弹窗 ═══ -->
    <div v-if="phase === 'settled' && metrics" class="rp-overlay">
      <div class="rp-modal">
        <header class="rp-modal__head">
          <div>
            <span class="rp-kicker"><Icon name="check" :size="12" /> 回合结算</span>
            <div class="rp-modal__title">{{ name }} · {{ strategyName }}</div>
          </div>
          <span class="rp-modal__range num">{{ allBars[contextLen]?.date }} ~ {{ allBars[allBars.length - 1]?.date }} · {{ allBars.length - contextLen }} 根K线</span>
        </header>

        <div class="rp-modal__hero">
          <div class="rp-modal__rnet" :class="metrics.total_return >= 0 ? 'up' : 'down'">
            {{ fmtPct(metrics.total_return) }}
          </div>
          <div class="rp-modal__hero-sub">区间总收益</div>
        </div>

        <div class="rp-modal__grid">
          <div class="rp-cell"><span>期初资金</span><b class="num">{{ fmtMoney(metrics.initial_balance) }}</b></div>
          <div class="rp-cell"><span>期末权益</span><b class="num" :class="metrics.final_equity >= metrics.initial_balance ? 'up' : 'down'">{{ fmtMoney(metrics.final_equity) }}</b></div>
          <div class="rp-cell"><span>交易次数</span><b class="num">{{ metrics.num_trades }}</b></div>
          <div class="rp-cell"><span>胜率</span><b class="num">{{ (metrics.win_rate * 100).toFixed(1) }}%</b></div>
          <div class="rp-cell"><span>盈亏比</span><b class="num">{{ metrics.profit_factor }}</b></div>
          <div class="rp-cell"><span>最大回撤</span><b class="num down">{{ (metrics.max_drawdown * 100).toFixed(1) }}%</b></div>
          <div class="rp-cell"><span>累计费用</span><b class="num muted">{{ fmtMoney(metrics.cum_fee) }}</b></div>
          <div class="rp-cell"><span>已实现盈亏</span><b class="num" :class="metrics.realized_pnl >= 0 ? 'up' : 'down'">{{ metrics.realized_pnl >= 0 ? '+' : '' }}{{ fmtMoney(metrics.realized_pnl) }}</b></div>
        </div>

        <footer class="rp-modal__actions">
          <button class="rp-btn" @click="phase = 'trading'"><Icon name="chevron-left" :size="13" /> 返回查看图表</button>
          <button class="rp-cta rp-cta--sm" @click="newRound"><Icon name="refresh" :size="14" /> 开始新回合</button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* ══ 容器 ═════════════════════════════════════════════ */
.rp { display: flex; flex-direction: column; gap: var(--gap-sec); animation: m-fade-up var(--dur-slow) var(--ease-out) both; }
.num { font-family: var(--font-num); font-variant-numeric: tabular-nums; }
.muted { color: var(--text-faint); }
.tiny { font-size: 10.5px; }
.up { color: var(--up); }
.down { color: var(--down); }
.spin { animation: m-spin 0.9s linear infinite; }
.dot { width: 6px; height: 6px; border-radius: 50%; background: var(--ok); display: inline-block; }
.dot--live { box-shadow: 0 0 0 0 color-mix(in srgb, var(--ok) 55%, transparent); animation: m-pulse 2s infinite; }

/* ══ 顶部起手 / 状态 ══════════════════════════════════ */
.rp-hero {
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: linear-gradient(180deg, var(--card-top), var(--card-mid) 70%, var(--bg-panel));
  overflow: hidden;
}
.rp-hero__main { padding: var(--sp-4) var(--sp-5) var(--sp-3); }
.rp-kicker {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: var(--fs-kicker); letter-spacing: 0.12em; text-transform: uppercase;
  color: var(--gold); padding: 3px 9px; border-radius: var(--radius-pill);
  border: 1px solid color-mix(in srgb, var(--gold) 34%, transparent); background: var(--gold-dim);
}
.rp-form { display: flex; align-items: flex-end; gap: var(--sp-3); flex-wrap: wrap; margin-top: var(--sp-3); }
.rp-field { display: flex; flex-direction: column; gap: 5px; }
.rp-field--grow { flex: 1; min-width: 240px; }
.rp-field__label { font-size: var(--fs-kicker); letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-faint); }
.rp-input {
  height: var(--control-h); padding: 0 12px; min-width: 120px;
  background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-control);
  color: var(--text); font-size: var(--fs-md);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.rp-input:focus { outline: none; border-color: var(--gold); box-shadow: 0 0 0 3px color-mix(in srgb, var(--gold) 15%, transparent); }
.rp-input--mono { font-family: var(--font-num); letter-spacing: 0.4px; width: 140px; }
.rp-input:disabled { opacity: 0.55; cursor: not-allowed; }
.rp-cta {
  display: inline-flex; align-items: center; gap: 7px; height: var(--control-h); padding: 0 18px;
  border: 1px solid var(--gold); border-radius: var(--radius-control);
  background: linear-gradient(180deg, var(--gold-hover), var(--gold));
  color: var(--on-gold); font-weight: 700; font-size: var(--fs-md); cursor: pointer;
  box-shadow: 0 6px 18px -10px var(--gold);
  transition: transform 0.15s ease, box-shadow 0.15s ease, filter 0.15s ease;
}
.rp-cta:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 10px 24px -12px var(--gold); filter: saturate(1.06); }
.rp-cta:disabled { opacity: 0.55; cursor: not-allowed; }
.rp-cta--sm { height: 32px; padding: 0 14px; font-size: var(--fs-sm); }

.rp-chips { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; margin-top: var(--sp-3); }
.rp-badge {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 3px 9px; border: 1px solid var(--border); border-radius: var(--radius-pill);
  font-size: var(--fs-xs); color: var(--text-sub); background: var(--bg-raised);
}
.rp-badge--gold { border-color: color-mix(in srgb, var(--gold) 42%, transparent); color: var(--gold); background: var(--gold-dim); }
.rp-badge--ok { border-color: color-mix(in srgb, var(--ok) 38%, transparent); color: var(--ok); background: color-mix(in srgb, var(--ok) 10%, transparent); }
.rp-badge--warn { border-color: color-mix(in srgb, var(--warn) 40%, transparent); color: var(--warn); background: color-mix(in srgb, var(--warn) 10%, transparent); }
.rp-badge--up { border-color: color-mix(in srgb, var(--up) 38%, transparent); color: var(--up); background: color-mix(in srgb, var(--up) 10%, transparent); }
.rp-badge--down { border-color: color-mix(in srgb, var(--down) 38%, transparent); color: var(--down); background: color-mix(in srgb, var(--down) 10%, transparent); }
.rp-badge--hold { border-color: color-mix(in srgb, var(--accent) 38%, transparent); color: var(--accent); background: var(--accent-dim); }
.rp-badge--mini { padding: 1px 6px; font-size: 10px; }
.rp-ghost {
  display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 11px;
  border: 1px solid var(--border); border-radius: var(--radius-control);
  background: transparent; color: var(--text-sub); font-size: var(--fs-sm); cursor: pointer;
  transition: all 0.15s ease;
}
.rp-ghost:hover { border-color: var(--gold); color: var(--gold); }

.rp-params { border-top: 1px dashed var(--border); padding: var(--sp-4) var(--sp-5); background: color-mix(in srgb, var(--bg) 35%, transparent); }
.rp-params.locked { opacity: 0.75; }
.rp-fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.rp-params__grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-3); }
.rp-param { display: flex; flex-direction: column; gap: 4px; }
.rp-param label { font-size: var(--fs-kicker); letter-spacing: 0.08em; text-transform: uppercase; color: var(--text-faint); }
.rp-param .rp-input { width: 100%; min-width: 0; }
.rp-params__foot { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap; margin-top: var(--sp-3); }
.rp-note { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-xs); color: var(--text-faint); }

/* ══ 搜索下拉 ════════════════════════════════════════ */
.rp-search {
  position: relative; z-index: 30; margin-top: -6px;
  border: 1px solid var(--border); border-radius: var(--radius-md);
  background: var(--bg-panel); overflow: hidden; max-height: 220px; overflow-y: auto;
  box-shadow: 0 12px 28px -16px rgba(0, 0, 0, 0.5);
}
.rp-search__item {
  display: flex; align-items: center; gap: var(--sp-3);
  padding: 8px var(--sp-4); cursor: pointer; font-size: var(--fs-sm); color: var(--text-sub);
}
.rp-search__item:hover { background: var(--bg-hover); color: var(--text); }
.rp-search__name { color: var(--text); }

/* ══ 主区布局 ════════════════════════════════════════ */
.rp-grid { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: var(--gap-sec); align-items: start; }
@media (max-width: 1180px) { .rp-grid { grid-template-columns: minmax(0, 1fr); } }
.rp-main { display: flex; flex-direction: column; gap: var(--gap-sec); min-width: 0; }

.rp-panel {
  border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden;
  background: linear-gradient(180deg, var(--card-top), var(--card-mid));
}
.rp-panel__head {
  display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3);
  padding: 10px var(--sp-4); border-bottom: 1px solid var(--border-soft);
  background: color-mix(in srgb, var(--bg-raised) 55%, transparent);
}
.rp-title { display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-md); color: var(--text); }
.rp-title b { font-weight: 700; }
.rp-sub { font-size: var(--fs-xs); color: var(--text-faint); }
.rp-legend { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.rp-legend__item { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-xs); color: var(--text-faint); }
.rp-dot { width: 7px; height: 7px; border-radius: 2px; }
.rp-dot--buy { background: var(--up); }
.rp-dot--sell { background: var(--down); }
.rp-band { width: 14px; height: 9px; border-radius: 2px; background: color-mix(in srgb, var(--gold) 26%, transparent); }
.rp-dash { width: 14px; border-top: 1px dashed var(--accent); }

.rp-ctl { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; padding: 10px var(--sp-4) 4px; }
.rp-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 5px;
  height: 30px; padding: 0 12px; border-radius: var(--radius-control);
  border: 1px solid var(--border); background: var(--bg-raised); color: var(--text-sub);
  font-size: var(--fs-sm); font-weight: 600; cursor: pointer; transition: all 0.15s ease;
}
.rp-btn:hover:not(:disabled) { border-color: var(--border-strong); color: var(--text); }
.rp-btn:disabled { opacity: 0.4; cursor: not-allowed; }
.rp-btn--icon { width: 30px; padding: 0; }
.rp-btn--gold {
  border-color: var(--gold); background: linear-gradient(180deg, var(--gold-hover), var(--gold));
  color: var(--on-gold);
}
.rp-speed { height: 30px; width: 74px; padding: 0 8px; font-size: var(--fs-sm); }
.rp-slider {
  flex: 1; min-width: 140px; height: 3px; appearance: none; border-radius: 2px;
  background: var(--bg-overlay); outline: none; cursor: pointer;
}
.rp-slider::-webkit-slider-thumb {
  appearance: none; width: 12px; height: 12px; border-radius: 50%;
  background: var(--gold); border: 2px solid var(--bg); cursor: pointer;
}
.rp-progress { font-size: var(--fs-xs); color: var(--text-sub); }
.rp-progress-pct { font-size: var(--fs-xs); color: var(--text-faint); min-width: 38px; text-align: right; }

.rp-status { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; padding: 0 var(--sp-4) 10px; }
.rp-status__date { font-size: var(--fs-sm); color: var(--text); font-weight: 600; }

.rp-chart { padding: 0 var(--sp-2) var(--sp-2); }
.chart { width: 100%; height: 560px; }

/* ══ 指标块 ══════════════════════════════════════════ */
.rp-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-3); }
.rp-metric {
  display: flex; flex-direction: column; gap: 2px; padding: 10px 12px;
  border: 1px solid var(--border); border-radius: var(--radius-sm);
  background: linear-gradient(180deg, var(--card-top), var(--card-mid));
}
.rp-metric--accent { border-color: color-mix(in srgb, var(--gold) 30%, var(--border)); background: linear-gradient(180deg, var(--gold-dim), transparent); }
.rp-metric__k { font-size: var(--fs-kicker); letter-spacing: 0.08em; text-transform: uppercase; color: var(--text-faint); }
.rp-metric__v { font-size: var(--fs-lg); font-weight: 700; color: var(--text); letter-spacing: -0.2px; }
.rp-metric__s { font-size: 10.5px; color: var(--text-faint); }

/* ══ 右侧明细 ════════════════════════════════════════ */
.rp-side {
  border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden;
  background: linear-gradient(180deg, var(--card-top), var(--card-mid));
  position: sticky; top: 12px; max-height: calc(100vh - 120px); display: flex; flex-direction: column;
}
.rp-side__toggle {
  display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2);
  width: 100%; padding: 10px var(--sp-4); cursor: pointer;
  background: color-mix(in srgb, var(--bg-raised) 55%, transparent);
  border: 0; border-bottom: 1px solid var(--border-soft);
  color: var(--text); font-size: var(--fs-md); font-weight: 700;
}
.rp-side__meta { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-xs); color: var(--text-faint); font-weight: 400; }
.rp-side__body { overflow-y: auto; padding: var(--sp-2) 0; }
.rp-side__empty { display: flex; align-items: center; gap: 6px; padding: var(--sp-4); color: var(--text-faint); font-size: var(--fs-sm); }
.rp-trade { padding: 8px var(--sp-4); border-bottom: 1px solid color-mix(in srgb, var(--border-soft) 55%, transparent); }
.rp-trade:last-child { border-bottom: none; }
.rp-trade:hover { background: var(--bg-hover); }
.rp-trade--done { opacity: 1; }
.rp-trade:not(.rp-trade--done) { opacity: 0.42; }
.rp-trade__head { display: flex; align-items: baseline; gap: var(--sp-2); }
.rp-trade__idx { font-size: 10.5px; color: var(--text-faint); }
.rp-trade__dates { flex: 1; font-size: 10.5px; color: var(--text-faint); }
.rp-trade__pnl { font-size: var(--fs-sm); font-weight: 700; }
.rp-trade__body { display: flex; align-items: center; gap: var(--sp-2); margin-top: 3px; font-size: var(--fs-sm); color: var(--text-sub); flex-wrap: wrap; }
.rp-trade__meta { margin-top: 2px; }

/* ══ 结算弹窗 ════════════════════════════════════════ */
.rp-overlay {
  position: fixed; inset: 0; z-index: 100; display: flex; align-items: center; justify-content: center;
  background: color-mix(in srgb, #000 55%, transparent); backdrop-filter: blur(3px);
  padding: var(--sp-5);
}
.rp-modal {
  width: min(720px, 100%); max-height: 90vh; overflow-y: auto;
  border: 1px solid color-mix(in srgb, var(--gold) 28%, var(--border));
  border-radius: var(--radius-lg); padding: var(--sp-5);
  background:
    radial-gradient(70% 100% at 0% 0%, var(--gold-dim), transparent 60%),
    linear-gradient(180deg, var(--card-top), var(--card-mid));
  animation: m-scale-in var(--dur-slow) var(--ease-out) both;
}
.rp-modal__head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap; }
.rp-modal__title { margin-top: 6px; font-size: var(--fs-lg); font-weight: 700; color: var(--text); }
.rp-modal__range { font-size: var(--fs-xs); color: var(--text-faint); }
.rp-modal__hero { margin: var(--sp-4) 0 var(--sp-3); }
.rp-modal__rnet { font-family: var(--font-num); font-size: clamp(34px, 4vw, 46px); font-weight: 700; letter-spacing: -1px; }
.rp-modal__hero-sub { font-size: var(--fs-xs); color: var(--text-faint); }
.rp-modal__grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-2); margin: var(--sp-3) 0 var(--sp-4); }
.rp-cell {
  display: flex; flex-direction: column; gap: 2px; padding: 9px 11px;
  border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--bg) 40%, transparent);
}
.rp-cell span { font-size: var(--fs-xs); color: var(--text-faint); }
.rp-cell b { font-size: var(--fs-md); color: var(--text); }
.rp-modal__actions { display: flex; gap: var(--sp-2); justify-content: flex-end; }

.rp-guide-actions { display: flex; gap: var(--sp-2); }
</style>
