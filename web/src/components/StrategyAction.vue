<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import { getStrategyAction, getNewsBriefing, type StrategyAction, type NewsBriefing, type NewsBriefStock } from '@/api'

/**
 * 今日行动卡 —— 决策 + 排雷 + 硬约束合成一份可执行结论。
 *
 * ## 为什么需要它
 * 盘前只想知道三件事：**今天买什么 / 卖什么 / 为什么**。
 * 但答案散在三个文件（decision CSV、risk_check JSON、AUTO_LOG）里，
 * 还得自己套一遍硬约束（只主板、只买 PASS、单笔≤4000、可用资金够不够）。
 * 这张卡一次性算完并给出**理由链**。
 *
 * ## 三条纪律
 * 1. **不臆造**：输入缺失 → 明确说缺什么（`ready=false`），不猜结论。
 * 2. **可追溯**：每项输入带文件与时间戳。
 * 3. **不代替下单**：只回答"能不能做"，任何交易动作需人工执行。
 */
const data = ref<StrategyAction | null>(null)
const loading = ref(true)
const error = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await getStrategyAction()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '行动卡加载失败'
    data.value = null
  } finally {
    loading.value = false
  }
}
onMounted(() => {
  load()
  loadNews()
})

const buy = computed(() => data.value?.buy ?? null)
const hold = computed(() => data.value?.holding ?? null)
const cons = computed(() => data.value?.constraints ?? null)
/** 盘前闸门结果 */
const health = computed(() => data.value?.health ?? null)
/* ── 盘前舆情简报（消息面）──
 * 只做"提示"，不参与买卖判定：风险标签是规则打标、有误报，
 * 不能让机器凭关键词就决定交易。 */
const brief = ref<NewsBriefing | null>(null)
const newsLoading = ref(false)

async function loadNews() {
  newsLoading.value = true
  try {
    brief.value = await getNewsBriefing(6)
  } catch {
    brief.value = null
  } finally {
    newsLoading.value = false
  }
}

function newsTip(s: NewsBriefStock): string {
  if (s.error) return s.error
  const lines = (s.risk_items || []).slice(0, 3).map(
    (it) => `· ${(it.title || '').slice(0, 40)}  [${(it.risk_hits || []).join('/')}]`,
  )
  return [`${s.role} ${s.name || s.code}：风险 ${s.risk_count}/${s.total} 条`, ...lines].join('\n')
}

/** 总体状态：有动作 / 无动作 / 数据不全 */
const state = computed<'action' | 'idle' | 'blocked' | 'unknown'>(() => {
  if (!data.value) return 'unknown'
  if (!data.value.ready) return 'blocked'
  return data.value.actionable ? 'action' : 'idle'
})
const stateText = computed(() => ({
  action: '今日有动作',
  idle: '今日无需操作',
  blocked: '数据不全，无法判断',
  unknown: '加载中…',
}[state.value]))

/** 买入卡的状态文案 */
const buyState = computed(() => {
  if (!buy.value) return { tone: 'muted', text: '无买入候选' }
  if (buy.value.can_buy) return { tone: 'ok', text: '可买入' }
  return { tone: 'bad', text: '不可买入' }
})

const holdState = computed(() => {
  if (!hold.value) return { tone: 'muted', text: '当前空仓' }
  if (hold.value.should_sell) return { tone: 'warn', text: '触发卖出条件' }
  return { tone: 'ok', text: '继续持有' }
})

function money(v: number | null | undefined, nd = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: nd, maximumFractionDigits: nd })
}
function fmtDate(d?: string | null): string {
  if (!d || d.length !== 8) return d || '—'
  return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
}
</script>

<template>
  <section class="act" :class="`act--${state}`">
    <header class="act__hd">
      <div class="act__title">
        <Icon name="agentops" :size="15" />
        <b>今日行动卡</b>
        <span v-if="data?.decision_date" class="act__date mono">
          决策基于 {{ fmtDate(data.decision_date) }} 收盘
        </span>
      </div>
      <div class="act__state" :class="`st st--${state}`">
        <span class="st__dot" />
        {{ stateText }}
      </div>
    </header>

    <p v-if="loading" class="act__loading faint">加载中…</p>

    <p v-else-if="error || (data && !data.ready)" class="act__err">
      <Icon name="alert" :size="14" />
      <span>{{ error || data?.reason || '数据不全' }}</span>
      <button class="ui-btn ui-btn--sm" @click="load">重试</button>
    </p>

    <template v-else-if="data">
      <!-- 盘前闸门：输入不齐备时**必须在最显眼处报警**。
           2026-10-19 实测：盘前任务 09:18 未触发，但页面照常显示"今日无需操作"，
           看起来一切正常 —— **静默用旧数据比报错更危险**。 -->
      <div v-if="health && health.ok === false" class="act__gate">
        <Icon name="alert" :size="14" />
        <div>
          <b>⚠ 输入不齐备，今日结论可能基于旧数据</b>
          <span v-if="health.reason">：{{ health.reason }}</span>
          <div class="act__gate-items">
            <span v-if="health.decision_ok === false">
              决策：最新 <b class="mono">{{ fmtDate(health.actual_decision_date) }}</b>，
              但今日应有 <b class="mono">{{ fmtDate(health.expected_decision_date) }}</b>
              （落后 {{ health.decision_lag }} 个交易日）
            </span>
            <span v-if="health.risk_ok === false">
              排雷：最新 <b class="mono">{{ fmtDate(health.risk_date) || '无记录' }}</b>，未覆盖当前决策
            </span>
          </div>
        </div>
      </div>
      <!-- 闸门通过时也给一行极简确认，让"检查过"这件事可见 -->
      <div v-else-if="health && health.ok" class="act__gate act__gate--ok">
        <Icon name="check" :size="13" />
        <span>
          输入齐备：决策 <b class="mono">{{ fmtDate(health.actual_decision_date) }}</b>
          （上一交易日收盘）· 排雷 <b class="mono">{{ fmtDate(health.risk_date) }}</b>
        </span>
      </div>

      <!-- 结论一句话 -->
      <p class="act__summary">{{ data.summary }}</p>

      <div class="act__grid">
        <!-- 买入 -->
        <div class="act__card">
          <div class="act__card-hd">
            <span class="act__k">买入</span>
            <span class="act__badge" :class="`bg--${buyState.tone}`">{{ buyState.text }}</span>
          </div>
          <template v-if="buy">
            <div class="act__row">
              <span class="mono act__code">{{ buy.code }}</span>
              <b>{{ buy.name }}</b>
              <span class="act__tag">{{ buy.board_cn }}</span>
            </div>
            <!-- 规则层约束：已持仓未卖出 → 单仓轮动不买入。必须单独说明，
                 否则会让人以为"换个标的就能买"（实际是根本不买）。 -->
            <p v-if="data && !data.buy_triggered" class="act__notrigger">
              <Icon name="info" :size="12" />
              <span>{{ data.buy_trigger_reason }}</span>
            </p>
            <dl class="act__kv">
              <div><dt>池内排名</dt><dd>{{ buy.rank != null ? Math.round(buy.rank) : '—' }}</dd></div>
              <div><dt>模型打分</dt><dd>{{ buy.pred != null ? buy.pred.toFixed(5) : '—' }}</dd></div>
              <div><dt>FF 低于中位数</dt><dd>{{ buy.ff_ok ? '✓' : '✗' }}</dd></div>
              <div><dt>排雷</dt><dd :class="buy.risk_level === 'PASS' ? 'up' : 'down'">{{ buy.risk_level || '未查' }}</dd></div>
            </dl>
            <ul v-if="buy.blockers.length" class="act__blockers">
              <li v-for="(r, i) in buy.blockers" :key="i">{{ r }}</li>
            </ul>
            <p v-if="buy.pure_model_top1 && buy.pure_model_top1 !== buy.code" class="act__hint">
              纯模型 Top1 是 {{ buy.pure_model_top1 }}（FF 不合格，故不选）
            </p>
          </template>
          <p v-else class="act__empty">当日无 <code>ff_ok</code> 标的（FF 全部高于中位数）</p>
        </div>

        <!-- 持仓 -->
        <div class="act__card">
          <div class="act__card-hd">
            <span class="act__k">持仓</span>
            <span class="act__badge" :class="`bg--${holdState.tone}`">{{ holdState.text }}</span>
          </div>
          <template v-if="hold">
            <div class="act__row">
              <span class="mono act__code">{{ hold.code }}</span>
              <b>{{ hold.name }}</b>
              <span class="act__tag">{{ hold.qty }} 股</span>
            </div>
            <dl class="act__kv">
              <div><dt>池内排名</dt><dd>{{ hold.rank != null ? Math.round(hold.rank) : '—' }} / 门槛 {{ hold.threshold }}</dd></div>
              <div><dt>在 Top20%</dt><dd :class="hold.in_top20 ? 'up' : 'down'">{{ hold.in_top20 ? '✓' : '✗' }}</dd></div>
              <div><dt>FF 低于中位数</dt><dd :class="hold.ff_ok ? 'up' : 'down'">{{ hold.ff_ok ? '✓' : '✗' }}</dd></div>
              <div><dt>排雷</dt><dd :class="hold.risk_level === 'PASS' ? 'up' : 'down'">{{ hold.risk_level || '未查' }}</dd></div>
            </dl>
            <ul v-if="hold.sell_triggers.length" class="act__blockers">
              <li v-for="(r, i) in hold.sell_triggers" :key="i">{{ r }}</li>
            </ul>
            <p v-else class="act__hint">
              两个卖出条件均未触发：①未跌出 Top20% ②FF 仍低于中位数
            </p>
          </template>
          <p v-else class="act__empty">当前空仓</p>
        </div>
      </div>

      <!-- 舆情（消息面）：排雷只查基本面，这里补消息面。
           2026-10-22 教训：持仓单日 −7.63% 之前，系统没有任何一环提示消息面风险。 -->
      <div v-if="brief" class="act__news">
        <span class="act__news-k">舆情</span>
        <span
          v-for="s in brief.stocks" :key="s.code"
          class="act__news-item"
          :class="{ 'is-bad': (s.risk_count || 0) > 0 }"
          :title="newsTip(s)"
        >
          {{ s.role }} {{ s.name || s.code }}
          <b v-if="s.error">读取失败</b>
          <template v-else>风险 <b>{{ s.risk_count }}/{{ s.total }}</b></template>
        </span>
        <span class="act__news-hint">规则打标，须核对原文</span>
        <button class="act__news-btn" :disabled="newsLoading" @click="loadNews">
          {{ newsLoading ? '查询中…' : '刷新' }}
        </button>
      </div>

      <!-- 硬约束 -->
      <div v-if="cons" class="act__cons">
        <span class="act__cons-k">硬约束</span>
        <span>可用资金 <b class="mono">{{ money(cons.cash) }}</b></span>
        <span v-if="cons.one_lot_cost != null">
          一手约 <b class="mono">{{ money(cons.one_lot_cost) }}</b>
          <b :class="cons.afford_one_lot ? 'up' : 'down'">
            {{ cons.afford_one_lot ? '（够）' : '（不够）' }}
          </b>
        </span>
        <span class="act__limit">单笔≤{{ cons.limits.max_single_order }}</span>
        <span class="act__limit">每日≤{{ cons.limits.max_buy_per_day }}买/{{ cons.limits.max_sell_per_day }}卖</span>
        <span class="act__limit">只主板</span>
        <span class="act__limit">只买 PASS</span>
      </div>

      <!-- 证据链 -->
      <footer class="act__ft">
        <span>
          证据：决策 <code class="mono">{{ data.evidence.decision.file || '—' }}</code>
          · 排雷 <code class="mono">{{ data.evidence.risk.file || '—' }}</code>
          <template v-if="data.evidence.risk.ts">（{{ data.evidence.risk.ts }}）</template>
          · 持仓 <code class="mono">{{ data.evidence.position.source || '—' }}</code>
        </span>
        <span class="act__warn">{{ data.note }}</span>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.act {
  border: 1px solid var(--hairline);
  border-radius: var(--radius-lg);
  background: var(--surface-grad);
  box-shadow: var(--elev-2);
  overflow: hidden;
  margin-bottom: var(--sp-5);
}
/* 左侧状态条：一眼判断"今天要不要动手" */
.act { border-left: 3px solid var(--text-faint); }
.act--action { border-left-color: var(--warn); }
.act--idle { border-left-color: var(--ok); }
.act--blocked { border-left-color: var(--up); }

.act__hd {
  display: flex; align-items: center; justify-content: space-between;
  gap: var(--sp-4); flex-wrap: wrap;
  padding: 12px 16px;
  border-bottom: 1px solid var(--hairline-soft);
  background: var(--sheen-top);
}
.act__title { display: flex; align-items: center; gap: 7px; font-size: var(--fs-lg); }
.act__date { font-size: var(--fs-sm); color: var(--text-sub); font-weight: 400; }

.act__state { display: inline-flex; align-items: center; gap: 7px; font-size: var(--fs-md); font-weight: 600; }
.st__dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-faint); }
.st--action { color: var(--warn); }
.st--action .st__dot { background: var(--warn); box-shadow: 0 0 0 4px color-mix(in srgb, var(--warn) 18%, transparent); }
.st--idle { color: var(--ok); }
.st--idle .st__dot { background: var(--ok); box-shadow: 0 0 0 4px color-mix(in srgb, var(--ok) 16%, transparent); }
.st--blocked { color: var(--up); }
.st--blocked .st__dot { background: var(--up); }

.act__summary {
  margin: 0; padding: 12px 16px;
  font-size: var(--fs-md); color: var(--text);
  border-bottom: 1px solid var(--hairline-soft);
  line-height: 1.6;
}

.act__grid { display: grid; grid-template-columns: 1fr 1fr; gap: 1px; background: var(--hairline-soft); }
@media (max-width: 860px) { .act__grid { grid-template-columns: 1fr; } }
.act__card { padding: 14px 16px; background: var(--bg-panel); }
.act__card-hd { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
.act__k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.act__badge { padding: 2px 9px; border-radius: var(--radius-pill); font-size: var(--fs-xs); font-weight: 600; }
.bg--ok { background: color-mix(in srgb, var(--ok) 15%, transparent); color: var(--ok); }
.bg--bad { background: color-mix(in srgb, var(--up) 15%, transparent); color: var(--up); }
.bg--warn { background: color-mix(in srgb, var(--warn) 16%, transparent); color: var(--warn); }
.bg--muted { background: var(--bg-overlay); color: var(--text-faint); }

.act__row { display: flex; align-items: baseline; gap: 8px; margin-bottom: 8px; }
.act__code { font-size: var(--fs-sm); color: var(--text-sub); }
.act__tag { font-size: var(--fs-xs); color: var(--text-faint); border: 1px solid var(--hairline-soft); border-radius: var(--radius-pill); padding: 1px 7px; }

.act__kv { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 14px; margin: 0 0 8px; }
.act__kv > div { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.act__kv dt { font-size: var(--fs-sm); color: var(--text-sub); }
.act__kv dd { margin: 0; font-size: var(--fs-sm); font-variant-numeric: tabular-nums; color: var(--text); }
.act__kv dd.up { color: var(--up); }
.act__kv dd.down { color: var(--down); }

.act__blockers { margin: 0 0 6px; padding-left: 1.1em; font-size: var(--fs-sm); color: var(--up); line-height: 1.7; }
.act__hint { margin: 6px 0 0; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.6; }
.act__notrigger {
  display: flex; align-items: flex-start; gap: 5px;
  margin: 0 0 8px; padding: 7px 9px;
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--warn) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--warn) 26%, transparent);
  font-size: var(--fs-xs); color: var(--text-sub); line-height: 1.55;
}
.act__notrigger > svg { flex: none; margin-top: 2px; color: var(--warn); }
.act__empty { margin: 6px 0; font-size: var(--fs-sm); color: var(--text-faint); }

/* 舆情条：消息面提示（不参与买卖判定） */
.act__news {
  display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap;
  padding: 9px 16px; border-top: 1px solid var(--hairline-soft);
  font-size: var(--fs-sm); color: var(--text-sub);
}
.act__news-k {
  font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker);
  text-transform: uppercase; color: var(--text-faint);
}
.act__news-item {
  display: inline-flex; align-items: baseline; gap: 4px;
  padding: 2px 9px; border-radius: var(--radius-pill);
  background: var(--bg-raised); border: 1px solid var(--hairline-soft);
  font-variant-numeric: tabular-nums;
}
.act__news-item.is-bad {
  border-color: color-mix(in srgb, var(--warn) 38%, transparent);
  background: color-mix(in srgb, var(--warn) 8%, transparent);
  color: var(--warn);
}
.act__news-hint { font-size: var(--fs-xs); color: var(--text-faint); }
.act__news-btn {
  margin-left: auto; padding: 2px 9px; font-size: var(--fs-xs);
  background: transparent; color: var(--text-faint);
  border: 1px solid var(--hairline-soft); border-radius: var(--radius-sm);
  cursor: pointer;
}
.act__news-btn:hover:not(:disabled) { color: var(--gold); border-color: var(--gold); }
.act__news-btn:disabled { opacity: .5; cursor: default; }
.act__cons {
  display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
  padding: 9px 16px; font-size: var(--fs-sm); color: var(--text-sub);
  border-top: 1px solid var(--hairline-soft);
  background: var(--bg-overlay);
}
.act__cons-k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.act__limit { color: var(--text-faint); font-size: var(--fs-xs); }
.act__limit::before { content: '·'; margin-right: 6px; opacity: .6; }

.act__ft {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 8px 16px; font-size: var(--fs-xs); color: var(--text-faint);
  border-top: 1px solid var(--hairline-soft);
}
.act__ft code { font-size: var(--fs-xs); }
.act__warn { color: var(--text-faint); }
.act__err { display: flex; align-items: center; gap: 8px; margin: 0; padding: 14px 16px; color: var(--up); font-size: var(--fs-sm); }

/* 盘前闸门：不齐备 = 红条（必须显眼）；齐备 = 淡绿一行（确认"检查过"） */
.act__gate {
  display: flex; align-items: flex-start; gap: 7px;
  padding: 11px 16px;
  background: color-mix(in srgb, var(--up) 11%, transparent);
  border-bottom: 1px solid color-mix(in srgb, var(--up) 32%, transparent);
  font-size: var(--fs-sm); color: var(--up); line-height: 1.65;
}
.act__gate > svg { flex: none; margin-top: 2px; }
.act__gate-items { display: flex; flex-direction: column; gap: 3px; margin-top: 4px; color: var(--text-sub); }
.act__gate--ok {
  background: color-mix(in srgb, var(--ok) 7%, transparent);
  border-bottom: 1px solid var(--hairline-soft);
  color: var(--text-sub);
  font-size: var(--fs-xs); align-items: center;
}
.act__gate--ok > svg { color: var(--ok); margin-top: 0; }
</style>
