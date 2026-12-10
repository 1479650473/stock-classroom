<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import EmptyGuide from '@/components/ui/EmptyGuide.vue'
import Icon from '@/components/Icon.vue'
import { getNewsStock, getNewsSearch, getNewsHealth, type NewsItem, type NewsHealth } from '@/api'

/**
 * 舆情雷达 —— 消息面监控（DeepSeek Search API）
 *
 * ## 为什么做这个（真实教训）
 * 2026-10-22：持仓 002659 单日 **−7.63%**（教育板块 −3~4%、创业板 −4.4% 的系统性下跌）。
 * 复盘发现：系统的「排雷」只查**基本面**（盈利/负债/ST/立案），**消息面完全空白** ——
 * 减持、业绩预告、问询函、质押爆仓这类消息能让个股单日大跌，却没有任何一环会报警。
 *
 * ## 打标方式必须说清（防止被当成"AI 判断"）
 * 风险标签是**规则打标**：命中「立案/减持/亏损/退市/问询/质押/诉讼…」等词才标 ⚠，
 * 并且**把命中的词原样显示出来**（`risk_hits`），保证每条结论可追溯到具体词。
 * ⚠ **规则打标会有误报**（例如"无重大利空"这类句子也可能命中词），
 * 所以界面明确写：**标签仅供参考，必须点开原文核对**。
 *
 * ## 计费
 * DeepSeek Search 按成功请求计费（5 元/千次），后端做了 30 分钟缓存。
 * 因此界面不自动轮询，改为**手动触发**，避免刷页面烧钱。
 */
const health = ref<NewsHealth | null>(null)
const loading = ref(false)
const error = ref('')
const q = ref('')
const mode = ref<'stock' | 'search'>('stock')
const items = ref<NewsItem[]>([])
const riskCount = ref(0)
const total = ref(0)
const cached = ref(false)
const activeStock = ref('')
const errors = ref<string[]>([])

/** 快捷标的：持仓 + 当前候选（真实数据由父页面传入或后端补） */
const QUICK = [
  { code: '002659', name: '凯文教育', tag: '持仓' },
]

async function loadHealth() {
  try { health.value = await getNewsHealth() } catch { health.value = null }
}

async function runStock(code: string, name: string) {
  loading.value = true
  error.value = ''
  mode.value = 'stock'
  activeStock.value = `${code} ${name}`
  try {
    const d = await getNewsStock(code, name, 10)
    items.value = d.items || []
    riskCount.value = d.risk_count || 0
    total.value = d.total || 0
    errors.value = d.errors || []
    cached.value = false
  } catch (e) {
    error.value = e instanceof Error ? e.message : '舆情加载失败'
    items.value = []
  } finally {
    loading.value = false
  }
}

async function runSearch() {
  const term = q.value.trim()
  if (!term) return
  loading.value = true
  error.value = ''
  mode.value = 'search'
  activeStock.value = term
  try {
    const d = await getNewsSearch(term, 12)
    items.value = d.items || []
    riskCount.value = items.value.filter((x) => x.is_risk).length
    total.value = d.total || 0
    cached.value = !!d.cached
    errors.value = []
  } catch (e) {
    error.value = e instanceof Error ? e.message : '搜索失败'
    items.value = []
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  await loadHealth()
  if (health.value?.configured) await runStock(QUICK[0].code, QUICK[0].name)
})

const riskRatio = computed(() => (total.value ? Math.round((riskCount.value / total.value) * 100) : 0))

function fmtDate(d: string | null) {
  if (!d) return ''
  return d.slice(0, 10)
}
</script>

<template>
  <SectionCard
    title="舆情雷达"
    :desc="health?.configured ? '消息面监控 · DeepSeek 搜索 · 后端缓存 30 分钟（按次计费，不自动轮询）' : '未配置 API Key'"
  >
    <template #actions>
      <button class="ui-btn ui-btn--sm" :disabled="loading" @click="health?.configured && runStock(QUICK[0].code, QUICK[0].name)">
        <Icon name="refresh" :size="13" /> 刷新持仓舆情
      </button>
    </template>

    <!-- 未配置 Key 的明确提示（不静默失败） -->
    <EmptyGuide
      v-if="health && !health.configured"
      icon="alert"
      title="未配置 DeepSeek API Key"
      desc="设置环境变量 DEEPSEEK_API_KEY，或把 key 写入 shared_workspace/tools/.ds_search_key"
    />

    <template v-else>
      <!-- 搜索行 -->
      <div class="nr__bar">
        <input
          v-model="q"
          class="nr__input"
          placeholder="搜索任意舆情，如「凯文教育 减持」或「教育板块 政策」"
          @keyup.enter="runSearch"
        />
        <button class="ui-btn ui-btn--sm" :disabled="loading || !q.trim()" @click="runSearch">
          <Icon name="search" :size="13" /> 搜索
        </button>
      </div>

      <!-- 快捷标的 -->
      <div class="nr__quick">
        <span class="nr__quick-k">快捷</span>
        <button
          v-for="s in QUICK" :key="s.code"
          class="nr__chip" :class="{ 'is-on': mode === 'stock' && activeStock.startsWith(s.code) }"
          :disabled="loading"
          @click="runStock(s.code, s.name)"
        >
          {{ s.name }} <small>{{ s.code }} · {{ s.tag }}</small>
        </button>
      </div>

      <LoadingBlock v-if="loading" :rows="3" />

      <template v-else-if="error">
        <p class="nr__err"><Icon name="alert" :size="13" /> {{ error }}</p>
        <p v-for="(e, i) in errors" :key="i" class="nr__err">{{ e }}</p>
      </template>

      <template v-else-if="items.length">
        <!-- 汇总 -->
        <div class="nr__sum">
          <span class="nr__sum-k">{{ activeStock }}</span>
          <span>共 <b>{{ total }}</b> 条</span>
          <span class="nr__risk" :class="{ 'is-bad': riskCount > 0 }">
            ⚠ 命中风险词 <b>{{ riskCount }}</b> 条（{{ riskRatio }}%）
          </span>
          <span v-if="cached" class="nr__cached">缓存</span>
        </div>

        <ul class="nr__list">
          <li v-for="(it, i) in items" :key="i" class="nr__item" :class="{ 'is-risk': it.is_risk }">
            <div class="nr__hd">
              <span v-if="it.is_risk" class="nr__badge">⚠ 风险</span>
              <a :href="it.url || undefined" target="_blank" rel="noopener" class="nr__title">{{ it.title || '（无标题）' }}</a>
            </div>
            <p v-if="it.snippet" class="nr__snippet">{{ it.snippet }}</p>
            <div class="nr__meta">
              <span v-if="it.date">{{ fmtDate(it.date) }}</span>
              <span v-if="it.site_name">{{ it.site_name }}</span>
              <span v-if="it.authority != null && it.authority >= 3" class="nr__auth">权威</span>
              <span v-if="it.risk_hits.length" class="nr__hits">
                命中：<code v-for="h in it.risk_hits" :key="h">{{ h }}</code>
              </span>
            </div>
          </li>
        </ul>

        <!-- 必须声明打标性质，避免被当成结论 -->
        <p class="nr__foot">
          <Icon name="info" :size="12" />
          <span>
            风险标签是 <b>规则打标</b>（命中「立案/减持/亏损/退市/问询/质押/诉讼…」等词），
            <b>会有误报</b>（如"无重大利空"也可能命中），<b>必须点开原文核对</b>，不构成结论。
          </span>
        </p>
      </template>

      <EmptyGuide
        v-else-if="activeStock"
        icon="search" title="没有搜到相关舆情"
        desc="换个关键词试试；也可能是搜索服务暂时不可用"
      />
      <p v-else class="nr__hint">点上方「快捷」或输入关键词开始查询</p>
    </template>
  </SectionCard>
</template>

<style scoped>
.nr__bar { display: flex; gap: var(--sp-2); margin-bottom: var(--sp-3); }
.nr__input {
  flex: 1; height: 32px; padding: 0 11px;
  background: var(--bg-raised); color: var(--text);
  border: 1px solid var(--hairline); border-radius: var(--radius-md);
  font-size: var(--fs-sm);
}
.nr__input:focus { outline: none; border-color: var(--gold); }

.nr__quick { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; margin-bottom: var(--sp-4); }
.nr__quick-k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.nr__chip {
  padding: 4px 10px; border-radius: var(--radius-pill);
  background: var(--bg-raised); border: 1px solid var(--hairline-soft);
  color: var(--text-sub); font-size: var(--fs-sm); cursor: pointer;
  transition: all .15s ease;
}
.nr__chip:hover { border-color: var(--gold); color: var(--text); }
.nr__chip.is-on { border-color: var(--gold); color: var(--gold); background: color-mix(in srgb, var(--gold) 10%, transparent); }
.nr__chip small { color: var(--text-faint); margin-left: 4px; }

.nr__sum { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; margin-bottom: var(--sp-3); font-size: var(--fs-sm); color: var(--text-sub); }
.nr__sum-k { font-weight: 600; color: var(--text); }
.nr__risk.is-bad { color: var(--warn); font-weight: 600; }
.nr__cached { font-size: var(--fs-xs); color: var(--text-faint); border: 1px solid var(--hairline-soft); padding: 0 6px; border-radius: var(--radius-sm); }

.nr__list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: var(--sp-2); }
.nr__item {
  padding: 10px 12px; border-radius: var(--radius-md);
  background: var(--bg-raised); border: 1px solid var(--hairline-soft);
  border-left: 2px solid transparent;
}
.nr__item.is-risk { border-left-color: var(--warn); background: color-mix(in srgb, var(--warn) 5%, var(--bg-raised)); }
.nr__hd { display: flex; align-items: baseline; gap: 7px; }
.nr__badge {
  flex: none; font-size: 10px; font-weight: 700; color: var(--warn);
  border: 1px solid color-mix(in srgb, var(--warn) 40%, transparent);
  background: color-mix(in srgb, var(--warn) 12%, transparent);
  padding: 0 5px; border-radius: var(--radius-sm);
}
.nr__title { color: var(--text); font-size: var(--fs-sm); font-weight: 600; text-decoration: none; line-height: 1.5; }
.nr__title:hover { color: var(--gold); text-decoration: underline; }
.nr__snippet { margin: 5px 0 0; font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.6; }
.nr__meta { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; margin-top: 6px; font-size: var(--fs-xs); color: var(--text-faint); }
.nr__auth { color: var(--ok); }
.nr__hits code {
  margin-left: 4px; padding: 0 4px; border-radius: 3px;
  background: color-mix(in srgb, var(--warn) 12%, transparent);
  color: var(--warn); font-size: 10px;
}

.nr__err { display: flex; align-items: center; gap: 6px; margin: 6px 0; font-size: var(--fs-sm); color: var(--warn); }
.nr__hint { margin: var(--sp-4) 0 0; font-size: var(--fs-sm); color: var(--text-faint); }
.nr__foot {
  display: flex; align-items: flex-start; gap: 6px;
  margin: var(--sp-4) 0 0; padding: 9px 12px;
  border-radius: var(--radius-md); background: var(--bg-overlay);
  border: 1px solid var(--hairline-soft);
  font-size: var(--fs-xs); color: var(--text-sub); line-height: 1.65;
}
.nr__foot > svg { flex: none; margin-top: 2px; color: var(--text-faint); }
</style>
