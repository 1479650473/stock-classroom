<script setup lang="ts">
/**
 * EnvReplay —— 统一交易环境回放（env-v2）· 交易模型一级页
 *
 * 所有成交/结算都由 trading-agent 的 `agent_env.TradingEnv` 计算：
 *   T+1、涨跌停、停牌、申报单位、真实费用（notional 滑点）、公司行为账本、可选回撤熔断。
 * 后端只返回 `revealed_through` 之前的 K 线，前端即使想画未来也拿不到。
 *
 * 2026-10-30 视觉重构：从「一张卡 + 一排数字」改为交易终端布局
 *   左：K线（买卖点/持仓区间/当前线）+ 成交明细
 *   右：账户卡（权益滚动数字 + 权益曲线）+ 决策面板 + 会话信息
 *   起手页：hero 表单 + 快捷标的 + 成本口径说明
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import KlineChart from '@/components/KlineChart.vue'
import Icon from '@/components/Icon.vue'
import AnimatedNumber from '@/components/ui/AnimatedNumber.vue'
import ProgressBar from '@/components/ui/ProgressBar.vue'
import SegmentedControl from '@/components/ui/SegmentedControl.vue'
import { useToastStore } from '@/stores/toast'
import { maColors } from '@/lib/chartTheme'
import {
  getEnvFlag, getEnvModels, startEnvSession, stepEnvSession,
  settleEnvSession, endEnvSession,
} from '@/api'
import type { EnvBar, EnvModelRef, EnvObservation, EnvSettlement, EnvStepInfo, KlineBar } from '@/api'

const toast = useToastStore()

// ── 起手表单 ──────────────────────────────────────────────────────
const code = ref('002659')
const startDate = ref('20260701')
const policy = ref<'manual' | 'model'>('manual')
const modelId = ref('')
// P0-v1.1.0：核心成本 = notional 5bp，UI 必须与协议一致
const slippage = ref(5)
const riskDd = ref(0)              // 0 = 关闭
const loading = ref(false)

const maCol = maColors()
const MA_LEGEND = [
  { label: 'MA5', color: maCol[0] }, { label: 'MA10', color: maCol[1] }, { label: 'MA20', color: maCol[2] },
]

const QUICK_CODES = [
  { code: '002659', name: '主板示例' },
  { code: '600519', name: '贵州茅台' },
  { code: '300750', name: '宁德时代' },
  { code: '688981', name: '中芯国际' },
]

// ── 会话状态 ──────────────────────────────────────────────────────
const flag = ref<{ available: boolean; mode: string; error: string | null } | null>(null)
const models = ref<EnvModelRef[]>([])
const sid = ref<number | null>(null)
const obs = ref<EnvObservation | null>(null)
const settlement = ref<EnvSettlement | null>(null)
const lastInfo = ref<EnvStepInfo | null>(null)
const busy = ref(false)
const autoRun = ref(false)
type Speed = 'slow' | 'normal' | 'fast'
const speed = ref<Speed>('normal')
const SPEED_MS: Record<Speed, number> = { slow: 320, normal: 120, fast: 45 }
const sessionMeta = ref<{ code: string; start: string; end: string; policy: string; model: string } | null>(null)
// 回放会话的起点游标：进度条只应按「本次会话」算，不能把起点之前的历史算进去
const startCursor = ref(0)

// ── 逐日累积 K 线 + 成交标记 + 持仓区间 ─────────────────────────
const allBars = ref<KlineBar[]>([])
interface ChartMarker { date: string; side: 'buy' | 'sell'; price?: number; qty?: number; fee?: number }
interface ChartSpan { from: string; to?: string; tone?: 'up' | 'down' }
interface TradeRow {
  date: string; side: 'buy' | 'sell'; qty: number
  price: number; refPrice?: number; amount: number; fee: number
}
const markers = ref<ChartMarker[]>([])
const holdRanges = ref<ChartSpan[]>([])
const trades = ref<TradeRow[]>([])
let openEntry: { date: string; price: number; fee: number } | null = null

// ── 权益曲线（右栏 sparkline）────────────────────────────────────
interface EquityPoint { date: string; equity: number }
const equityHistory = ref<EquityPoint[]>([])

function ingestBars(bs: EnvBar[] | undefined, codeNow: string) {
  if (!bs || !bs.length) return
  const lastDate = allBars.value.length ? allBars.value[allBars.value.length - 1].date : ''
  for (const b of bs) {
    if (lastDate && b.date <= lastDate) continue
    allBars.value.push({
      code: codeNow, date: b.date, open: b.open, high: b.high,
      low: b.low, close: b.close, volume: b.volume, amount: b.amount,
    })
  }
}

function pushEquity(o: EnvObservation) {
  const last = equityHistory.value[equityHistory.value.length - 1]
  if (last && last.date === o.date) {
    equityHistory.value[equityHistory.value.length - 1] = { date: o.date, equity: o.account.equity }
  } else {
    equityHistory.value.push({ date: o.date, equity: o.account.equity })
    if (equityHistory.value.length > 400) equityHistory.value.shift()
  }
}

function resetChartState() {
  allBars.value = []
  markers.value = []
  holdRanges.value = []
  trades.value = []
  equityHistory.value = []
  openEntry = null
}

function recordTrade(info: EnvStepInfo | null | undefined, fillDate: string) {
  if (!info || !info.filled || !info.side) return
  const side: 'buy' | 'sell' = info.side === 'buy' ? 'buy' : 'sell'
  const qty = Number(info.qty ?? 0)
  const price = Number(info.fill_price ?? 0)
  markers.value = [...markers.value, {
    date: fillDate, side, price, qty, fee: info.fee,
  }]
  trades.value = [...trades.value, {
    date: fillDate, side, qty, price,
    refPrice: info.ref_price, amount: qty * price, fee: Number(info.fee ?? 0),
  }]
  if (side === 'buy') {
    if (openEntry === null) openEntry = { date: fillDate, price, fee: Number(info.fee ?? 0) }
  } else if (openEntry) {
    // 该笔往返净盈亏（已含买卖两次费用）：用于给持仓色带染色
    const netPnl = (price - openEntry.price) * qty - openEntry.fee - Number(info.fee ?? 0)
    holdRanges.value = [...holdRanges.value, {
      from: openEntry.date, to: fillDate, tone: netPnl >= 0 ? 'up' : 'down',
    }]
    openEntry = null
  }
}

// ── 模型下拉 ──────────────────────────────────────────────────────
const usableModels = computed(() => models.value.filter((m) => m.usable !== false && m.kind === 'ppo'))
const modelModeAvailable = computed(() => usableModels.value.length > 0)
const includeAll = ref(false)
const archiveHidden = ref(0)
const STATUS_LABEL: Record<string, string> = {
  main: '主线', control: '对照', superseded: '已取代', failed: '已失败', supervised: '不可用',
}
function modelLabel(m: EnvModelRef): string {
  const tag = STATUS_LABEL[m.status || ''] || ''
  return tag && m.status !== 'main' ? m.run + ' · ' + tag : m.run
}

async function loadModels() {
  try {
    const r = await getEnvModels(includeAll.value)
    models.value = r.items
    archiveHidden.value = r.hidden || 0
    const keep = r.items.some((m) => m.id === modelId.value)
    if (!keep) {
      const firstUsable = r.items.find((m) => m.usable !== false && m.kind === 'ppo')
      modelId.value = firstUsable ? firstUsable.id : ''
    }
  } catch { models.value = [] }
}
watch(includeAll, () => { void loadModels() })

// ── 派生量 ────────────────────────────────────────────────────────
const legal = computed(() => new Set(obs.value?.legal_actions || []))
const done = computed(() => !!settlement.value)
const auditBalanced = computed(() => Boolean((settlement.value as { audit?: { balanced?: boolean } } | null)?.audit?.balanced))
const equity = computed(() => obs.value?.account.equity ?? 0)
const totalReturnPct = computed(() => {
  const e0 = 100000
  if (!obs.value) return 0
  return (obs.value.account.equity / e0 - 1) * 100
})
const positionPct = computed(() => {
  const o = obs.value
  if (!o) return 0
  return o.account.equity ? (o.account.qty * (o.bars[o.bars.length - 1]?.close ?? 0)) / o.account.equity * 100 : 0
})
const lastClose = computed(() => obs.value?.bars[obs.value.bars.length - 1]?.close ?? 0)
const pnlTone = computed<'up' | 'down' | 'neutral'>(() => {
  const v = obs.value?.account.floating_pnl ?? 0
  return v > 0 ? 'up' : v < 0 ? 'down' : 'neutral'
})
const drawdown = computed(() => Number(lastInfo.value?.drawdown_pct ?? 0))
const localProgress = computed(() => {
  const o = obs.value
  if (!o) return 0
  const span = o.n_bars_total - 1 - startCursor.value
  if (span <= 0) return 100
  return Math.min(100, Math.max(0, ((o.cursor - startCursor.value) / span) * 100))
})
const progressPct = computed(() => Math.round(localProgress.value * 10) / 10)
const actionHint = computed(() => {
  if (autoRun.value) return '连续推进中 · 空格暂停'
  if (done.value) return '已结算 · 可再来一局'
  return '快捷键 B 买 / W 观望 / H 持有 / S 卖 · 空格连续'
})

// 权益曲线（SVG path）
const SPARK_W = 300
const SPARK_H = 64
const sparkPath = computed(() => {
  const pts = equityHistory.value
  if (pts.length < 2) return { line: '', area: '', min: 0, max: 0, first: 0, last: 0 }
  const vals = pts.map((p) => p.equity)
  const min = Math.min(...vals)
  const max = Math.max(...vals)
  const span = max - min || 1
  const stepX = SPARK_W / (pts.length - 1)
  const toY = (v: number) => SPARK_H - 4 - ((v - min) / span) * (SPARK_H - 10)
  let line = ''
  pts.forEach((p, i) => {
    line += (i === 0 ? 'M' : 'L') + (i * stepX).toFixed(2) + ' ' + toY(p.equity).toFixed(2) + ' '
  })
  const area = line + `L${SPARK_W} ${SPARK_H} L0 ${SPARK_H} Z`
  return { line, area, min, max, first: vals[0], last: vals[vals.length - 1] }
})
const sparkUp = computed(() => sparkPath.value.last >= sparkPath.value.first)
// 主图第三条 grid 的权益曲线
const equityChart = computed(() => equityHistory.value.map((p) => ({ date: p.date, value: p.equity })))

// 成交汇总条
const tradeSummary = computed(() => {
  let buyQty = 0, sellQty = 0, fee = 0
  for (const t of trades.value) {
    if (t.side === 'buy') buyQty += t.qty; else sellQty += t.qty
    fee += t.fee
  }
  return { n: trades.value.length, buyQty, sellQty, fee }
})

// ── 格式化 ────────────────────────────────────────────────────────
function fmt(v: number | null | undefined, d = 2) {
  return (v ?? 0).toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d })
}
function pct(v: number | null | undefined, d = 2) {
  const n = v ?? 0
  return (n >= 0 ? '+' : '') + n.toFixed(d) + '%'
}

// ── 生命周期 ──────────────────────────────────────────────────────
onMounted(async () => {
  try {
    flag.value = await getEnvFlag()
  } catch { flag.value = { available: false, mode: 'unknown', error: '后端未响应' } }
  await loadModels()
  window.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

function onKey(ev: KeyboardEvent) {
  const t = ev.target as HTMLElement | null
  if (t && /INPUT|TEXTAREA|SELECT/.test(t.tagName)) return
  if (!sid.value) return
  const k = ev.key.toLowerCase()
  if (k === ' ') { ev.preventDefault(); if (autoRun.value) autoRun.value = false; else void runLoop(); return }
  if (done.value || busy.value) return
  if (k === 'b') void act('BUY')
  else if (k === 'w') void act('WAIT')
  else if (k === 'h') void act('HOLD')
  else if (k === 's') void act('SELL')
}

async function start() {
  if (!code.value.trim() || !startDate.value.trim()) { toast.error('请填写股票代码与起点日期'); return }
  if (policy.value === 'model' && !modelModeAvailable.value) {
    toast.error('没有可用的 PPO 模型（阶段A监督权重不能当决策模型）'); return
  }
  loading.value = true
  settlement.value = null
  lastInfo.value = null
  resetChartState()
  try {
    const r = await startEnvSession({
      code: code.value.trim(),
      start_date: startDate.value.trim(),
      policy: policy.value,
      model_id: policy.value === 'model' ? modelId.value : undefined,
      slippage_bps: slippage.value,
      risk_max_dd: riskDd.value > 0 ? riskDd.value : undefined,
    })
    sid.value = r.session_id
    obs.value = r.observation
    sessionMeta.value = {
      code: r.code, start: r.start_date, end: r.end_date,
      policy: policy.value,
      model: policy.value === 'model'
        ? (usableModels.value.find((m) => m.id === modelId.value)?.run || modelId.value)
        : '',
    }
    startCursor.value = r.observation.cursor
    ingestBars(r.observation.bars, r.observation.code)
    pushEquity(r.observation)
    toast.success(`会话已建立：${r.code} ${r.start_date} → ${r.end_date}`)
  } catch (e: unknown) {
    toast.error('启动失败：' + (e instanceof Error ? e.message : String(e)))
  } finally { loading.value = false }
}

async function act(a: string) {
  if (!sid.value || busy.value || done.value) return
  busy.value = true
  try {
    const r = await stepEnvSession(sid.value, a)
    obs.value = r.observation
    lastInfo.value = r.info
    ingestBars(r.observation.bars, r.observation.code)
    recordTrade(r.info, r.observation.date)
    pushEquity(r.observation)
    if (r.done && r.settlement) {
      settlement.value = r.settlement
      autoRun.value = false
    } else if (r.info?.filled) {
      // 静默：右栏成交明细已在更新，避免连续播放时刷爆 toast
      if (r.info.side === 'sell') toast.success(`卖出 ${r.info.qty} 股 @${r.info.fill_price}`)
    }
  } catch (e: unknown) {
    toast.error('推进失败：' + (e instanceof Error ? e.message : String(e)))
  } finally { busy.value = false }
}

async function stepAuto() {
  if (policy.value !== 'model') { toast.error('只有模型决策会话可以自动推进'); return }
  await act('AUTO')
}

async function runLoop() {
  if (autoRun.value) { autoRun.value = false; return }
  autoRun.value = true
  while (autoRun.value && !done.value && sid.value) {
    await act(policy.value === 'model' ? 'AUTO' : 'WAIT')
    await new Promise((r) => setTimeout(r, SPEED_MS[speed.value]))
  }
  autoRun.value = false
}

async function settleNow() {
  if (!sid.value) return
  try {
    const r = await settleEnvSession(sid.value)
    settlement.value = r.settlement
    if (openEntry && obs.value) {
      holdRanges.value = [...holdRanges.value, { from: openEntry.date, to: obs.value.date }]
      openEntry = null
    }
  } catch (e: unknown) {
    toast.error('结算失败：' + (e instanceof Error ? e.message : String(e)))
  }
}

async function stop() {
  autoRun.value = false
  if (sid.value) { try { await endEnvSession(sid.value) } catch { /* ignore */ } }
  sid.value = null; obs.value = null; settlement.value = null; lastInfo.value = null
  sessionMeta.value = null
  resetChartState()
}

async function replayAgain() {
  const saved = { code: code.value, start: startDate.value }
  await stop()
  code.value = saved.code
  startDate.value = saved.start
  await start()
}
</script>

<template>
  <div class="env-page">
    <!-- 环境不可用提示 -->
    <div v-if="flag && !flag.available" class="alert">
      <Icon name="alert" :size="15" />
      <div>
        <b>新环境不可用</b>：{{ flag.error }}<br />
        请确认 trading-agent 数据湖已就绪（<code>data-lake/raw.db</code>），或设置
        <code>TRADING_AGENT_HOME</code>。
      </div>
    </div>

    <!-- ═══════════════ 起手页 ═══════════════ -->
    <section v-if="!sid" class="hero">
      <div class="hero__glow" aria-hidden="true" />
      <div class="hero__body hero__body--split">
        <div class="hero__col">
        <div class="hero__kicker">
          <span class="dot dot--live" /> ENV-V2 · 唯一权威执行器
        </div>
        <h1 class="hero__title">逐日回放一只股票</h1>
        <p class="hero__desc">
          每个交易日只向策略揭示当天及之前的 K 线；决策在收盘后做出，成交落在下一交易日开盘。
          T+1、涨跌停、停牌、整手、真实费用与分红送转全部由执行器记账，不可跳过。
        </p>

        <div class="hero__form">
          <label class="field">
            <span class="field__label">股票代码</span>
            <input v-model="code" class="field__input field__input--mono" placeholder="002659"
                   @keyup.enter="start" />
          </label>
          <label class="field">
            <span class="field__label">起点日期</span>
            <input v-model="startDate" class="field__input field__input--mono" placeholder="YYYYMMDD"
                   @keyup.enter="start" />
          </label>
          <div class="field">
            <span class="field__label">决策方式</span>
            <SegmentedControl
              :model-value="policy"
              :options="[
                { value: 'manual', label: '手动决策', icon: 'edit' },
                { value: 'model', label: '模型决策', icon: 'sparkles' },
              ]"
              @update:model-value="(v) => (policy = v as 'manual' | 'model')"
            />
          </div>
          <label v-if="policy === 'model'" class="field field--grow">
            <span class="field__label">
              模型
              <span class="field__note">只列已验证的 PPO 权重</span>
            </span>
            <div class="field__row">
              <select v-model="modelId" class="field__input" :disabled="!modelModeAvailable">
                <option v-if="!modelModeAvailable" value="">无可用 PPO 模型</option>
                <option v-for="m in usableModels" :key="m.id" :value="m.id">{{ modelLabel(m) }}</option>
              </select>
              <label class="archive-toggle" :title="`默认隐藏 ${archiveHidden} 个归档模型`">
                <input type="checkbox" v-model="includeAll" />
                显示归档{{ archiveHidden ? `(${archiveHidden})` : '' }}
              </label>
            </div>
          </label>
          <button class="cta" :disabled="loading" @click="start">
            <Icon :name="loading ? 'refresh' : 'play'" :size="15" :class="{ spin: loading }" />
            {{ loading ? '建立会话中…' : '开始回放' }}
          </button>
        </div>

        <div class="hero__quick">
          <span class="hero__quick-label">快捷标的</span>
          <button v-for="q in QUICK_CODES" :key="q.code" class="chip chip--action"
                  :class="{ 'chip--on': code === q.code }" @click="code = q.code">
            <span class="num">{{ q.code }}</span>
            <span class="chip__sub">{{ q.name }}</span>
          </button>
        </div>

        <div class="steps">
          <div class="step">
            <span class="step__n">1</span>
            <div>
              <b>选择标的与起点</b>
              <p>只揭示起点之后的行情，起点之前的 K 线仅作为模型可见的历史。</p>
            </div>
          </div>
          <div class="step">
            <span class="step__n">2</span>
            <div>
              <b>逐日决策</b>
              <p>每天收盘后决定买 / 观望 / 持有 / 卖，成交落在次日开盘，受涨跌停与停牌约束。</p>
            </div>
          </div>
          <div class="step">
            <span class="step__n">3</span>
            <div>
              <b>结算复盘</b>
              <p>按可执行价值清算，给出净收益率、最大回撤、费用与账务平衡校验。</p>
            </div>
          </div>
        </div>

        </div>

        <aside class="caps">
          <div class="caps__head">
            <span class="caps__kicker">执行器约束</span>
            <b>回放会强制执行的规则</b>
          </div>
          <ul class="caps__list">
            <li><Icon name="check" :size="13" /><span><b>T+1</b>买入当日不可卖出，卖出资金当日可用</span></li>
            <li><Icon name="check" :size="13" /><span><b>涨跌停</b>一字涨停买不进、一字跌停卖不出</span></li>
            <li><Icon name="check" :size="13" /><span><b>停牌</b>当日无法成交，动作顺延到复牌</span></li>
            <li><Icon name="check" :size="13" /><span><b>整手</b>按 100 股取整，现金不透支</span></li>
            <li><Icon name="check" :size="13" /><span><b>公司行为</b>分红送转自动入账，不丢权</span></li>
            <li><Icon name="check" :size="13" /><span><b>账务平衡</b>每笔交易做现金/权益对账</span></li>
          </ul>

          <div class="caps__section">
            <span class="caps__kicker">成本口径 · P0-v1.1.0</span>
            <div class="cost">
              <div class="cost__row"><span>滑点</span><b class="num">5 bp</b><em>notional · 按名义额单列</em></div>
              <div class="cost__row"><span>佣金</span><b class="num">万 1.6</b><em>最低 5 元 / 笔</em></div>
              <div class="cost__row"><span>印花税</span><b class="num">0.05%</b><em>仅卖出</em></div>
              <div class="cost__row"><span>过户费</span><b class="num">0.001%</b><em>双边</em></div>
            </div>
          </div>

          <div class="caps__foot">
            <Icon name="shield" :size="12" />
            <span>执行器：<code>agent_env.TradingEnv</code> · 与 CLI 逐笔一致</span>
          </div>
        </aside>
      </div>
    </section>

    <!-- ═══════════════ 回放终端 ═══════════════ -->
    <template v-else-if="obs">
      <!-- 状态条 -->
      <div class="statusbar">
        <div class="statusbar__left">
          <span class="tk">
            <b class="num">{{ sessionMeta?.code }}</b>
            <span class="tk__range num">{{ sessionMeta?.start }} → {{ sessionMeta?.end }}</span>
          </span>
          <span class="badge badge--engine"><Icon name="shield" :size="12" /> env-v2</span>
          <span class="badge"><Icon name="ruler" :size="12" /> 滑点 {{ slippage }}bp</span>
          <span class="badge" :class="policy === 'model' ? 'badge--gold' : ''">
            <Icon :name="policy === 'model' ? 'sparkles' : 'edit'" :size="12" />
            {{ policy === 'model' ? (sessionMeta?.model || '模型决策') : '手动决策' }}
          </span>
        </div>
        <div class="statusbar__right">
          <span class="revealed">
            <span class="dot dot--live" />
            已揭示至 <b class="num">{{ obs.revealed_through }}</b>
          </span>
          <button class="ghost" @click="stop"><Icon name="stop" :size="13" /> 结束</button>
        </div>
      </div>

      <!-- ═══════════════ 结算结果 ═══════════════ -->
      <section v-if="settlement" class="result">
        <div class="result__left">
          <div class="result__kicker"><Icon name="check" :size="13" /> 回放结算</div>
          <div class="result__rnet" :class="settlement.R_net >= 0 ? 'pos' : 'neg'">
            <span class="result__sign">{{ settlement.R_net >= 0 ? '+' : '' }}</span>
            <AnimatedNumber :value="settlement.R_net" :format="(n) => n.toFixed(3)" />
            <span class="result__pct">%</span>
          </div>
          <div class="result__caption">
            净收益率 R_net · {{ settlement.start_date }} → {{ settlement.end_date }}
          </div>
          <div class="result__badges">
            <span class="badge" :class="auditBalanced ? 'badge--ok' : 'badge--bad'">
              <Icon name="check" :size="12" /> 账务平衡{{ auditBalanced ? '通过' : '不平' }}
            </span>
            <span class="badge" :class="settlement.liquidatable ? 'badge--ok' : 'badge--bad'">
              <Icon name="wallet" :size="12" />
              {{ settlement.liquidatable ? '期末可清算' : settlement.settlement }}
            </span>
            <span class="badge" :class="settlement.risk_triggered ? 'badge--bad' : 'badge--ok'">
              <Icon name="alert" :size="12" />
              {{ settlement.risk_triggered ? `熔断 ${settlement.risk_trigger_date}` : '未触发熔断' }}
            </span>
          </div>
          <div class="result__actions">
            <button class="cta cta--sm" @click="replayAgain"><Icon name="refresh" :size="14" /> 再来一局</button>
            <button class="ghost" @click="stop"><Icon name="close" :size="13" /> 换一只</button>
          </div>
        </div>
        <div class="result__grid">
          <div class="result__cell">
            <span>期末可执行价值</span>
            <b class="num">{{ fmt(settlement.V_final_executable) }}</b>
          </div>
          <div class="result__cell">
            <span>理论价值</span>
            <b class="num">{{ fmt(settlement.V_final_theoretical) }}</b>
          </div>
          <div class="result__cell">
            <span>最大回撤</span>
            <b class="num neg">{{ fmt(settlement.max_drawdown) }}%</b>
          </div>
          <div class="result__cell">
            <span>交易笔数</span>
            <b class="num">{{ settlement.n_trades }}</b>
          </div>
          <div class="result__cell">
            <span>总费用</span>
            <b class="num warn-text">{{ fmt(settlement.total_fees) }}</b>
          </div>
          <div class="result__cell">
            <span>持仓天数</span>
            <b class="num">{{ settlement.holding_days }}</b>
          </div>
        </div>
      </section>

      <div class="terminal">
        <!-- 左：图表 + 成交明细 -->
        <div class="terminal__main">
          <section class="panel chart-panel">
            <header class="panel__head">
              <div class="panel__title">
                <Icon name="kline" :size="15" />
                <b>K 线回放</b>
                <span class="panel__sub num">{{ obs.date }}（{{ obs.cursor + 1 }}/{{ obs.n_bars_total }}）</span>
              </div>
              <div class="legend">
                <span class="legend__item"><i class="legend__dot" style="--c: var(--up)" />买入</span>
                <span class="legend__item"><i class="legend__dot" style="--c: var(--down)" />卖出</span>
                <span class="legend__item"><i class="legend__area legend__area--up" />盈利持仓</span>
                <span class="legend__item"><i class="legend__area legend__area--down" />亏损持仓</span>
                <span class="legend__item"><i class="legend__dash" />当前</span>
                <span class="legend__sep" />
                <span v-for="m in MA_LEGEND" :key="m.label" class="legend__item">
                  <i class="legend__line" :style="{ background: m.color }" />{{ m.label }}
                </span>
              </div>
            </header>
            <KlineChart :bars="allBars" :markers="markers" :ranges="holdRanges"
                        :equity="equityChart"
                        :cursor-date="obs.date" :window-size="90" :follow="true" :height="560" />
            <div class="chart-foot">
              <ProgressBar :pct="localProgress" :active="autoRun" size="sm"
                           label="回放进度" :note="`${progressPct}%`" />
            </div>
          </section>

          <section class="panel log-panel">
            <header class="panel__head">
              <div class="panel__title">
                <Icon name="log" :size="15" />
                <b>成交明细</b>
                <span class="count">{{ trades.length }}</span>
              </div>
              <span class="panel__sub">成交价 = 决策日次一交易日开盘 · 已含全部费用</span>
            </header>
            <div v-if="!trades.length" class="log-empty">
              <Icon name="info" :size="14" />
              还没有成交。点击右侧「买」后，会在下一交易日开盘成交。
            </div>
            <div v-else class="log">
              <div class="log__head">
                <span>日期</span><span>方向</span><span class="ta-r">股数</span>
                <span class="ta-r">成交价</span><span class="ta-r">金额</span><span class="ta-r">费用</span>
              </div>
              <div v-for="(t, i) in trades" :key="i" class="log__row" :class="`log__row--${t.side}`">
                <span class="num">{{ t.date }}</span>
                <span><i class="side" :class="`side--${t.side}`">{{ t.side === 'buy' ? '买入' : '卖出' }}</i></span>
                <span class="num ta-r">{{ t.qty.toLocaleString() }}</span>
                <span class="num ta-r">{{ fmt(t.price) }}</span>
                <span class="num ta-r">{{ fmt(t.amount, 0) }}</span>
                <span class="num ta-r muted">{{ fmt(t.fee) }}</span>
              </div>
              <div class="log__foot">
                <span>共 <b class="num">{{ tradeSummary.n }}</b> 笔</span>
                <span>买入 <b class="num">{{ tradeSummary.buyQty.toLocaleString() }}</b> 股</span>
                <span>卖出 <b class="num">{{ tradeSummary.sellQty.toLocaleString() }}</b> 股</span>
                <span>累计费用 <b class="num warn-text">{{ fmt(tradeSummary.fee) }}</b></span>
              </div>
            </div>
          </section>
        </div>

        <!-- 右：账户 + 决策 -->
        <aside class="terminal__rail">
          <section class="panel acct">
            <div class="acct__head">
              <span class="acct__label">总权益</span>
              <span class="acct__ret" :class="totalReturnPct >= 0 ? 'pos' : 'neg'">
                {{ pct(totalReturnPct) }}
              </span>
            </div>
            <div class="acct__equity">
              <AnimatedNumber :value="equity" :format="(n) => fmt(n)" />
            </div>
            <div class="acct__bar">
              <div class="acct__bar-fill" :style="{ width: Math.min(100, positionPct) + '%' }" />
            </div>
            <div class="acct__meta">
              <span>仓位 <b class="num">{{ positionPct.toFixed(1) }}%</b></span>
              <span>持有 <b class="num">{{ obs.account.holding_days }}</b> 天</span>
            </div>

            <div class="acct__grid">
              <div class="kv"><span>现金</span><b class="num">{{ fmt(obs.account.cash) }}</b></div>
              <div class="kv"><span>持仓</span><b class="num">{{ obs.account.qty.toLocaleString() }} 股</b></div>
              <div class="kv"><span>成本价</span><b class="num">{{ fmt(obs.account.cost_price) }}</b></div>
              <div class="kv"><span>现价</span><b class="num">{{ fmt(lastClose) }}</b></div>
            </div>

            <div class="acct__pnl" :class="`tone-${pnlTone}`">
              <span>持仓盈亏</span>
              <b class="num">
                {{ obs.account.floating_pnl >= 0 ? '+' : '' }}{{ fmt(obs.account.floating_pnl) }}
                <em>{{ pct(obs.account.floating_pnl_pct) }}</em>
              </b>
            </div>

            <div class="spark" v-if="equityHistory.length > 1">
              <div class="spark__head">
                <span>权益曲线</span>
                <span class="num muted">
                  {{ fmt(sparkPath.min, 0) }} ~ {{ fmt(sparkPath.max, 0) }}
                </span>
              </div>
              <svg :viewBox="`0 0 ${SPARK_W} ${SPARK_H}`" preserveAspectRatio="none" class="spark__svg">
                <defs>
                  <linearGradient id="spark-fill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" :stop-color="sparkUp ? 'var(--up)' : 'var(--down)'" stop-opacity="0.28" />
                    <stop offset="100%" :stop-color="sparkUp ? 'var(--up)' : 'var(--down)'" stop-opacity="0" />
                  </linearGradient>
                </defs>
                <path :d="sparkPath.area" fill="url(#spark-fill)" />
                <path :d="sparkPath.line" fill="none" :stroke="sparkUp ? 'var(--up)' : 'var(--down)'"
                      stroke-width="1.6" stroke-linejoin="round" />
              </svg>
            </div>
            <div v-else class="spark spark--empty">权益曲线将在推进后出现</div>
          </section>

          <section class="panel pad">
            <div class="pad__grid">
              <button class="act act--buy" :disabled="busy || done || !legal.has('BUY')" @click="act('BUY')">
                <span class="act__name">买</span><span class="act__key">B</span>
              </button>
              <button class="act act--wait" :disabled="busy || done || !legal.has('WAIT')" @click="act('WAIT')">
                <span class="act__name">观望</span><span class="act__key">W</span>
              </button>
              <button class="act act--hold" :disabled="busy || done || !legal.has('HOLD')" @click="act('HOLD')">
                <span class="act__name">持有</span><span class="act__key">H</span>
              </button>
              <button class="act act--sell" :disabled="busy || done || !legal.has('SELL')" @click="act('SELL')">
                <span class="act__name">卖</span><span class="act__key">S</span>
              </button>
            </div>
            <div class="pad__row">
              <button class="ctl ctl--gold" :disabled="busy || done || policy !== 'model'" @click="stepAuto">
                <Icon name="sparkles" :size="14" /> 自动
              </button>
              <button class="ctl ctl--primary" :class="{ 'ctl--running': autoRun }"
                      :disabled="done" @click="runLoop">
                <span v-if="autoRun" class="dot dot--pulse" />
                <Icon v-else name="play" :size="14" />
                {{ autoRun ? '运行中' : '连续' }}
              </button>
              <button class="ctl" :disabled="done" @click="settleNow">
                <Icon name="check" :size="14" /> 结算
              </button>
              <select v-model="speed" class="ctl ctl--sel" title="连续推进速度"
                      :disabled="autoRun">
                <option value="slow">慢</option>
                <option value="normal">中</option>
                <option value="fast">快</option>
              </select>
            </div>
            <div class="pad__hint">{{ actionHint }}</div>
          </section>

          <section class="panel info">
            <div class="kv"><span>决策</span><b>{{ policy === 'model' ? (sessionMeta?.model || '模型') : '手动' }}</b></div>
            <div class="kv"><span>成本</span><b class="num">滑点 {{ slippage }}bp · 已含税费</b></div>
            <div class="kv" v-if="lastInfo && !lastInfo.filled && lastInfo.reason && lastInfo.reason !== 'noop'">
              <span>上次</span><b class="warn-text">{{ lastInfo.reason }}</b>
            </div>
            <div class="kv" v-if="drawdown < 0"><span>回撤</span><b class="neg num">{{ fmt(drawdown) }}%</b></div>
            <div class="kv" v-if="sessionMeta?.code"><span>标的</span><b class="num">{{ sessionMeta?.code }}</b></div>
          </section>
        </aside>
      </div>

    </template>
  </div>
</template>

<style scoped>
.env-page { display: flex; flex-direction: column; gap: var(--gap-sec); animation: m-fade-up var(--dur-slow) var(--ease-out) both; }

/* ── 通用 ─────────────────────────────────────────────── */
.panel {
  background: linear-gradient(180deg, var(--card-top), var(--card-mid));
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  overflow: hidden;
  transition: border-color 0.18s ease, transform 0.18s ease;
}
.panel:hover { border-color: var(--border-strong); }
.panel.pad { padding: var(--sp-4); }
.panel__head {
  display: flex; align-items: center; justify-content: space-between;
  gap: var(--sp-3); padding: 10px var(--sp-4);
  border-bottom: 1px solid var(--border-soft);
  background: color-mix(in srgb, var(--bg-raised) 55%, transparent);
}
.panel__title { display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-md); color: var(--text); }
.panel__title b { font-weight: 700; letter-spacing: 0.2px; }
.panel__sub { font-size: var(--fs-xs); color: var(--text-faint); }
.count {
  font-family: var(--font-num); font-size: 10.5px; color: var(--text-sub);
  background: var(--bg-overlay); border: 1px solid var(--border);
  border-radius: var(--radius-pill); padding: 1px 7px;
}
.ta-r { text-align: right; }
.muted { color: var(--text-faint); }
.num { font-family: var(--font-num); font-variant-numeric: tabular-nums; }
.pos { color: var(--up); }
.neg { color: var(--down); }
.warn-text { color: var(--warn); }
.spin { animation: m-spin 0.9s linear infinite; }

/* ── 起手页 ───────────────────────────────────────────── */
.hero {
  position: relative; overflow: hidden;
  min-height: min(64vh, 600px); display: flex; align-items: center;
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: linear-gradient(180deg, var(--card-top), var(--card-mid) 60%, var(--bg-panel));
}
.hero__glow {
  position: absolute; inset: -40% -10% auto -10%; height: 380px;
  background: radial-gradient(60% 100% at 50% 0%, var(--gold-dim), transparent 70%);
  pointer-events: none;
}
.hero__body { position: relative; width: 100%; padding: clamp(24px, 2.6vw, 40px); }
.hero__body--split {
  display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(280px, 0.95fr);
  gap: clamp(20px, 2.4vw, 40px); align-items: start;
}
@media (max-width: 1080px) { .hero__body--split { grid-template-columns: minmax(0, 1fr); } }
.hero__col { min-width: 0; }
.hero__kicker {
  display: inline-flex; align-items: center; gap: 7px;
  font-size: var(--fs-kicker); letter-spacing: 0.14em; text-transform: uppercase;
  color: var(--gold); padding: 4px 10px; border-radius: var(--radius-pill);
  border: 1px solid color-mix(in srgb, var(--gold) 38%, transparent);
  background: var(--gold-dim);
}
.hero__title {
  margin: 16px 0 10px; font-size: clamp(24px, 2.3vw, 34px); font-weight: 700;
  letter-spacing: -0.4px; color: var(--text);
}
.hero__desc { margin: 0 0 26px; max-width: 720px; color: var(--text-sub); line-height: 1.85; font-size: var(--fs-md); }

.hero__form {
  display: flex; flex-wrap: wrap; align-items: flex-end; gap: var(--sp-3);
  padding: var(--sp-4); border-radius: var(--radius-md);
  border: 1px solid var(--border); background: color-mix(in srgb, var(--bg) 55%, transparent);
}
.field { display: flex; flex-direction: column; gap: 6px; }
.field--grow { flex: 1; min-width: 260px; }
.field__label {
  display: flex; align-items: center; gap: 6px;
  font-size: var(--fs-kicker); letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-faint);
}
.field__note { letter-spacing: 0; text-transform: none; color: var(--text-faint); font-size: 10.5px; }
.field__row { display: flex; align-items: center; gap: var(--sp-2); }
.field__input {
  height: var(--control-h); min-width: 140px; padding: 0 12px;
  background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-control);
  color: var(--text); font-size: var(--fs-md);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.field__input:focus {
  outline: none; border-color: var(--gold);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--gold) 16%, transparent);
}
.field__input--mono { width: 132px; font-family: var(--font-num); letter-spacing: 0.4px; }
.cta {
  display: inline-flex; align-items: center; gap: 8px; height: var(--control-h);
  padding: 0 20px; border: 1px solid var(--gold); border-radius: var(--radius-control);
  background: linear-gradient(180deg, var(--gold-hover), var(--gold));
  color: var(--on-gold); font-weight: 700; font-size: var(--fs-md); cursor: pointer;
  box-shadow: 0 6px 18px -10px var(--gold);
  transition: transform 0.15s ease, box-shadow 0.15s ease, filter 0.15s ease;
}
.cta:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 10px 24px -12px var(--gold); filter: saturate(1.08); }
.cta:active:not(:disabled) { transform: translateY(0); }
.cta:disabled { opacity: 0.55; cursor: not-allowed; }
.cta--sm { height: 32px; padding: 0 14px; font-size: var(--fs-sm); }

.hero__quick { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; margin-top: var(--sp-4); }
.hero__quick-label { font-size: var(--fs-kicker); letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-faint); margin-right: 4px; }
.chip {
  display: inline-flex; align-items: baseline; gap: 6px; padding: 5px 11px;
  border: 1px solid var(--border); border-radius: var(--radius-pill);
  background: var(--bg-raised); color: var(--text-sub); cursor: pointer;
  font-size: var(--fs-sm); transition: all 0.15s ease;
}
.chip:hover { border-color: var(--gold); color: var(--text); transform: translateY(-1px); }
.chip--on { border-color: var(--gold); color: var(--gold); background: var(--gold-dim); }
.chip__sub { font-size: 10.5px; color: var(--text-faint); }
.chip--on .chip__sub { color: color-mix(in srgb, var(--gold) 80%, var(--text-sub)); }

.caps {
  align-self: stretch; display: flex; flex-direction: column; gap: 12px;
  padding: 18px; border-radius: var(--radius-lg);
  border: 1px solid var(--border);
  background:
    linear-gradient(180deg, color-mix(in srgb, var(--bg-raised) 72%, transparent), transparent),
    color-mix(in srgb, var(--bg) 45%, transparent);
}
.caps__head { display: flex; flex-direction: column; gap: 3px; padding-bottom: 10px; border-bottom: 1px dashed var(--border); }
.caps__kicker { font-size: var(--fs-kicker); letter-spacing: 0.14em; text-transform: uppercase; color: var(--gold); }
.caps__head b { font-size: var(--fs-md); color: var(--text); }
.caps__list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 9px; }
.caps__list li { display: flex; gap: 8px; align-items: flex-start; font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.6; }
.caps__list li b { color: var(--text); font-weight: 600; margin-right: 4px; }
.caps__list li svg { color: var(--ok); margin-top: 2px; flex: none; }
.caps__section { display: flex; flex-direction: column; gap: 8px; padding-top: 12px; border-top: 1px dashed var(--border); }
.cost { display: flex; flex-direction: column; gap: 6px; }
.cost__row { display: flex; align-items: baseline; gap: 8px; font-size: var(--fs-sm); }
.cost__row span { color: var(--text-faint); min-width: 44px; }
.cost__row b { color: var(--text); font-family: var(--font-num); }
.cost__row em { font-style: normal; font-size: 10.5px; color: var(--text-faint); }
.caps__foot {
  margin-top: auto; padding-top: 10px; border-top: 1px dashed var(--border);
  display: flex; align-items: center; gap: 6px;
  font-size: 10.5px; color: var(--text-faint);
}
.caps__foot code { font-family: var(--font-mono); color: var(--text-sub); }

/* 三步引导 */
.steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: var(--sp-4); margin: var(--sp-5) 0 0; }
.step { display: flex; gap: 10px; align-items: flex-start; }
.step__n {
  flex: none; width: 22px; height: 22px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center;
  font-family: var(--font-num); font-size: 11px; font-weight: 700;
  color: var(--gold); border: 1px solid color-mix(in srgb, var(--gold) 45%, transparent);
  background: var(--gold-dim);
}
.step b { display: block; font-size: var(--fs-md); color: var(--text); margin-bottom: 3px; }
.step p { margin: 0; font-size: var(--fs-xs); line-height: 1.7; color: var(--text-faint); }

/* ── 状态条 ───────────────────────────────────────────── */
.statusbar {
  display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3);
  flex-wrap: wrap; padding: 10px var(--sp-4);
  border: 1px solid var(--border); border-radius: var(--radius-md);
  background: linear-gradient(90deg, color-mix(in srgb, var(--bg-raised) 70%, transparent), transparent);
}
.statusbar__left, .statusbar__right { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.tk { display: inline-flex; align-items: baseline; gap: 8px; }
.tk b { font-size: var(--fs-lg); letter-spacing: 0.5px; }
.tk__range { font-size: var(--fs-xs); color: var(--text-faint); }
.dot { width: 6px; height: 6px; border-radius: 50%; background: var(--ok); display: inline-block; }
.dot--live { box-shadow: 0 0 0 0 color-mix(in srgb, var(--ok) 60%, transparent); animation: m-pulse 2s infinite; }
.dot--pulse { background: var(--on-gold); animation: m-pulse 1.1s infinite; margin-right: 4px; }
.badge {
  display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px;
  border: 1px solid var(--border); border-radius: var(--radius-pill);
  font-size: var(--fs-xs); color: var(--text-sub); background: var(--bg-raised);
}
.badge--engine { border-color: color-mix(in srgb, var(--accent) 40%, transparent); color: var(--accent); background: var(--accent-dim); }
.badge--gold { border-color: color-mix(in srgb, var(--gold) 40%, transparent); color: var(--gold); background: var(--gold-dim); }
.badge--ok { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 38%, transparent); background: color-mix(in srgb, var(--ok) 10%, transparent); }
.badge--bad { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 40%, transparent); background: color-mix(in srgb, var(--warn) 10%, transparent); }
.revealed { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-sm); color: var(--text-sub); }
.revealed b { color: var(--text); font-family: var(--font-num); }
.ghost {
  display: inline-flex; align-items: center; gap: 6px; height: 30px; padding: 0 12px;
  border: 1px solid var(--border); border-radius: var(--radius-control);
  background: transparent; color: var(--text-sub); font-size: var(--fs-sm); cursor: pointer;
  transition: all 0.15s ease;
}
.ghost:hover { border-color: var(--border-strong); color: var(--text); background: var(--bg-hover); }

/* ── 终端布局 ─────────────────────────────────────────── */
.terminal { display: grid; grid-template-columns: minmax(0, 1fr) 340px; gap: var(--gap-sec); align-items: start; }
@media (max-width: 1180px) { .terminal { grid-template-columns: minmax(0, 1fr); } }
.terminal__main { display: flex; flex-direction: column; gap: var(--gap-sec); min-width: 0; }
.terminal__rail { display: flex; flex-direction: column; gap: var(--gap-sec); position: sticky; top: 12px; }

.chart-panel { position: relative; }
.chart-panel::before {
  content: ''; position: absolute; inset: 0 0 auto 0; height: 220px; pointer-events: none;
  background: radial-gradient(70% 100% at 50% 0%, color-mix(in srgb, var(--gold) 7%, transparent), transparent 70%);
}
.chart-panel > * { position: relative; }
.chart-panel .legend { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.legend__item { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-xs); color: var(--text-faint); }
.legend__dot { width: 7px; height: 7px; border-radius: 2px; background: var(--c); }
.legend__area { width: 14px; height: 9px; border-radius: 2px; }
.legend__area--up { background: color-mix(in srgb, var(--up) 26%, transparent); }
.legend__area--down { background: color-mix(in srgb, var(--down) 26%, transparent); }
.legend__dash { width: 14px; border-top: 1px dashed var(--accent); }
.legend__line { width: 14px; height: 2px; border-radius: 1px; }
.legend__sep { width: 1px; height: 12px; background: var(--border); }
.chart-foot { padding: 10px var(--sp-4) 14px; }

/* ── 成交明细 ─────────────────────────────────────────── */
.log-panel .panel__head { border-bottom: 1px solid var(--border-soft); }
.log-empty { display: flex; align-items: center; gap: 8px; padding: var(--sp-5); color: var(--text-faint); font-size: var(--fs-sm); }
.log { max-height: 236px; overflow: auto; }
.log__head, .log__row {
  display: grid; grid-template-columns: 96px 68px 1fr 1fr 1.2fr 1fr;
  gap: var(--sp-3); align-items: center; padding: 7px var(--sp-4);
  font-size: var(--fs-sm);
}
.log__head {
  position: sticky; top: 0; z-index: 1;
  color: var(--text-faint); font-size: var(--fs-xs);
  background: var(--bg-panel); border-bottom: 1px solid var(--border-soft);
}
.log__row { border-bottom: 1px solid color-mix(in srgb, var(--border-soft) 55%, transparent); color: var(--text-sub); }
.log__row:hover { background: var(--bg-hover); }
.log__row:last-child { border-bottom: none; }
.log__row--buy { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--up) 70%, transparent); }
.log__row--sell { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--down) 70%, transparent); }
.side {
  font-style: normal; font-size: 10.5px; padding: 1px 7px; border-radius: var(--radius-pill);
  border: 1px solid transparent;
}
.side--buy { color: var(--up); background: color-mix(in srgb, var(--up) 12%, transparent); border-color: color-mix(in srgb, var(--up) 35%, transparent); }
.side--sell { color: var(--down); background: color-mix(in srgb, var(--down) 12%, transparent); border-color: color-mix(in srgb, var(--down) 35%, transparent); }
.log__foot {
  display: flex; flex-wrap: wrap; gap: var(--sp-4); align-items: center;
  padding: 8px var(--sp-4); border-top: 1px solid var(--border-soft);
  background: color-mix(in srgb, var(--bg-raised) 40%, transparent);
  font-size: var(--fs-xs); color: var(--text-faint);
}
.log__foot b { color: var(--text); }

/* ── 账户卡 ───────────────────────────────────────────── */
.acct { padding: var(--sp-4); }
.acct__head { display: flex; align-items: center; justify-content: space-between; }
.acct__label { font-size: var(--fs-kicker); letter-spacing: 0.12em; text-transform: uppercase; color: var(--text-faint); }
.acct__ret { font-family: var(--font-num); font-size: var(--fs-sm); font-weight: 700; }
.acct__equity {
  margin: 6px 0 10px; font-family: var(--font-num); font-size: var(--fs-display);
  font-weight: 700; letter-spacing: -0.5px; color: var(--text);
}
.acct__bar { height: 4px; border-radius: 2px; background: var(--bg); overflow: hidden; }
.acct__bar-fill { height: 100%; border-radius: 2px; background: linear-gradient(90deg, var(--accent), var(--gold)); transition: width 0.3s ease; }
.acct__meta { display: flex; justify-content: space-between; margin-top: 6px; font-size: var(--fs-xs); color: var(--text-faint); }
.acct__meta b { color: var(--text-sub); }
.acct__grid { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-2) var(--sp-3); margin: var(--sp-3) 0; }
.kv { display: flex; align-items: baseline; justify-content: space-between; gap: 6px; font-size: var(--fs-sm); color: var(--text-faint); }
.kv b { color: var(--text); font-weight: 600; font-size: var(--fs-sm); }
.acct__pnl {
  display: flex; align-items: center; justify-content: space-between;
  padding: 8px 10px; border-radius: var(--radius-sm);
  border: 1px solid var(--border); background: var(--bg-raised);
  font-size: var(--fs-sm); color: var(--text-sub);
}
.acct__pnl b { font-family: var(--font-num); }
.acct__pnl em { font-style: normal; font-size: 10.5px; opacity: 0.8; margin-left: 4px; }
.tone-up { border-color: color-mix(in srgb, var(--up) 34%, transparent); background: color-mix(in srgb, var(--up) 9%, transparent); }
.tone-up b { color: var(--up); }
.tone-down { border-color: color-mix(in srgb, var(--down) 34%, transparent); background: color-mix(in srgb, var(--down) 9%, transparent); }
.tone-down b { color: var(--down); }

.spark { margin-top: var(--sp-3); }
.spark__head { display: flex; justify-content: space-between; font-size: var(--fs-xs); color: var(--text-faint); margin-bottom: 4px; }
.spark__svg { width: 100%; height: 64px; display: block; }
.spark--empty { font-size: var(--fs-xs); color: var(--text-faint); padding: 10px 0; }

/* ── 决策面板 ─────────────────────────────────────────── */
.pad__grid { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-2); }
.act {
  display: flex; align-items: center; justify-content: space-between;
  height: 46px; padding: 0 12px; border-radius: var(--radius-control);
  border: 1px solid var(--border); background: var(--bg-raised);
  color: var(--text); font-size: var(--fs-md); font-weight: 700; cursor: pointer;
  transition: transform 0.12s ease, border-color 0.15s ease, background 0.15s ease;
}
.act:hover:not(:disabled) { transform: translateY(-1px); }
.act:disabled { opacity: 0.34; cursor: not-allowed; }
.act__key { font-family: var(--font-num); font-size: 10px; color: var(--text-faint); border: 1px solid var(--border); border-radius: 4px; padding: 0 4px; }
.act--buy { border-color: color-mix(in srgb, var(--up) 40%, transparent); color: var(--up); background: color-mix(in srgb, var(--up) 10%, var(--bg-raised)); }
.act--buy:hover:not(:disabled) { background: color-mix(in srgb, var(--up) 18%, var(--bg-raised)); }
.act--sell { border-color: color-mix(in srgb, var(--down) 40%, transparent); color: var(--down); background: color-mix(in srgb, var(--down) 10%, var(--bg-raised)); }
.act--sell:hover:not(:disabled) { background: color-mix(in srgb, var(--down) 18%, var(--bg-raised)); }
.act--wait { color: var(--text-sub); }
.act--hold { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 34%, transparent); background: var(--accent-dim); }
.pad__row { display: flex; gap: var(--sp-2); margin-top: var(--sp-2); }
.ctl {
  flex: 1; display: inline-flex; align-items: center; justify-content: center; gap: 5px;
  height: 34px; padding: 0 10px; border-radius: var(--radius-control);
  border: 1px solid var(--border); background: var(--bg-raised); color: var(--text-sub);
  font-size: var(--fs-sm); font-weight: 600; cursor: pointer; transition: all 0.15s ease;
}
.ctl:hover:not(:disabled) { border-color: var(--border-strong); color: var(--text); }
.ctl:disabled { opacity: 0.4; cursor: not-allowed; }
.ctl--gold { border-color: color-mix(in srgb, var(--gold) 45%, transparent); color: var(--gold); background: var(--gold-dim); }
.ctl--primary { border-color: var(--gold); background: linear-gradient(180deg, var(--gold-hover), var(--gold)); color: var(--on-gold); }
.ctl--running { animation: m-pulse 1.4s infinite; }
.ctl--sel { flex: 0 0 62px; padding: 0 6px; appearance: none; text-align: center; }
.pad__hint { margin-top: 8px; font-size: 10.5px; color: var(--text-faint); text-align: center; }

.info { padding: var(--sp-3) var(--sp-4); display: flex; flex-direction: column; gap: 6px; }

/* ── 结算结果 ─────────────────────────────────────────── */
.result {
  display: grid; grid-template-columns: 320px minmax(0, 1fr); gap: var(--sp-5);
  padding: var(--sp-5); border-radius: var(--radius-lg);
  border: 1px solid color-mix(in srgb, var(--gold) 26%, var(--border));
  background:
    radial-gradient(80% 120% at 0% 0%, var(--gold-dim), transparent 60%),
    linear-gradient(180deg, var(--card-top), var(--card-mid));
  animation: m-scale-in var(--dur-slow) var(--ease-out) both;
}
@media (max-width: 980px) { .result { grid-template-columns: minmax(0, 1fr); } }
.result__kicker { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-kicker); letter-spacing: 0.12em; text-transform: uppercase; color: var(--gold); }
.result__rnet { display: flex; align-items: baseline; gap: 2px; margin: 8px 0 4px; font-family: var(--font-num); font-size: clamp(34px, 3.4vw, 46px); font-weight: 700; letter-spacing: -1px; }
.result__sign { opacity: 0.7; }
.result__pct { font-size: 0.45em; opacity: 0.7; margin-left: 2px; }
.result__caption { font-size: var(--fs-xs); color: var(--text-faint); }
.result__badges { display: flex; flex-wrap: wrap; gap: 6px; margin: 14px 0; }
.result__actions { display: flex; gap: var(--sp-2); }
.result__grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--sp-3); align-content: start; }
.result__cell {
  display: flex; flex-direction: column; gap: 3px; padding: 10px 12px;
  border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--bg) 40%, transparent);
}
.result__cell span { font-size: var(--fs-xs); color: var(--text-faint); }
.result__cell b { font-size: var(--fs-lg); color: var(--text); }

/* ── 提示条 ───────────────────────────────────────────── */
.alert {
  display: flex; align-items: flex-start; gap: 10px; padding: var(--sp-3) var(--sp-4);
  border: 1px solid color-mix(in srgb, var(--up) 45%, transparent);
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--up) 8%, transparent);
  font-size: var(--fs-sm); line-height: 1.7; color: var(--text-sub);
}
.alert code { font-family: var(--font-mono); color: var(--text); }
.archive-toggle {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: var(--fs-xs); color: var(--text-sub); cursor: pointer; white-space: nowrap;
}
.archive-toggle input { accent-color: var(--gold); margin: 0; }
</style>
