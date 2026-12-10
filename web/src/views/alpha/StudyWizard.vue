<script setup lang="ts">
/**
 * 预注册向导：把"我要试一个想法"变成一份**冻结的、可审计的**研究规格。
 *
 * 表单刻意不暴露所有参数（只给常用的），但每一栏都写清"改了会影响什么"；
 * 判定门（A1~A10）不开放修改 —— 这是防止"事后调门槛"的关键。
 */
import { computed, reactive, watch } from 'vue'
import Drawer from '@/components/ui/Drawer.vue'
import Icon from '@/components/Icon.vue'
import type { LabMeta } from '@/api/alphaLab'

const props = defineProps<{ open: boolean; meta: LabMeta | null; busy?: boolean }>()
const emit = defineEmits<{
  'update:open': [v: boolean]
  draft: [spec: Record<string, unknown>]
  quickstart: [spec: Record<string, unknown>]
}>()

interface Form {
  engine: 'ga_numpy' | 'factor_gpt'
  extMode: 'archive' | 'train'
  extArchive: string
  extIters: number
  extHorizon: number
  title: string
  hypothesis: string
  codes: number
  minAmountWan: number
  start: string
  end: string
  trainRatio: number
  embargo: number
  pop: number
  gens: number
  maxNodes: number
  top: number
  hold: number
  topk: number
  seedsText: string
  exploratory: boolean
}

const form = reactive<Form>({
  engine: 'ga_numpy',
  extMode: 'archive',
  extArchive: '',
  extIters: 100,
  extHorizon: 5,
  title: '',
  hypothesis: '',
  codes: 160,
  minAmountWan: 5000,
  start: '2021-07-01',
  end: '2025-06-30',
  trainRatio: 0.8,
  embargo: 10,
  pop: 32,
  gens: 8,
  maxNodes: 10,
  top: 5,
  hold: 5,
  topk: 20,
  seedsText: '7, 2026, 3407',
  exploratory: false,
})

// 用后端默认值初始化（保持默认规格单一来源）
watch(
  () => props.open,
  (v) => {
    if (!v || !props.meta) return
    const d = props.meta.default_spec as Record<string, unknown>
    const u = (d.universe || {}) as Record<string, number | string>
    const w = (d.window || {}) as Record<string, number | string>
    const s = (d.search || {}) as Record<string, number>
    const e = (d.evaluation || {}) as Record<string, number>
    const fg = (props.meta.engines || []).find((e) => e.id === 'factor_gpt')
    form.extArchive = String(fg?.archives?.[fg.archives.length - 1]?.path || '')
    form.extMode = 'archive'
    form.engine = (d.engine as 'ga_numpy' | 'factor_gpt') || 'ga_numpy'
    form.title = String(d.title || '')
    form.hypothesis = String(d.hypothesis || '')
    form.codes = Number(u.codes || 160)
    form.minAmountWan = Number(u.min_amount || 5e7) / 1e4
    form.start = String(w.start || '2021-07-01')
    form.end = String(w.end || '2025-06-30')
    form.trainRatio = Number(w.train_ratio || 0.8)
    form.embargo = Number(w.embargo_days || 10)
    form.pop = Number(s.pop || 32)
    form.gens = Number(s.gens || 8)
    form.maxNodes = Number(s.max_nodes || 10)
    form.top = Number(s.top || 5)
    form.hold = Number(e.hold || 5)
    form.topk = Number(e.topk || 20)
    form.seedsText = (Array.isArray(d.seeds) ? (d.seeds as number[]) : [7, 2026, 3407]).join(', ')
  },
)

const fgEngine = computed(() => (props.meta?.engines || []).find((e) => e.id === 'factor_gpt'))
const isExternal = computed(() => form.engine === 'factor_gpt')

const seeds = computed(() =>
  form.seedsText.split(/[,，\s]+/).map((x) => Number(x)).filter((x) => Number.isFinite(x)),
)

const spec = computed<Record<string, unknown>>(() => ({
  engine: form.engine,
  ...(isExternal.value
    ? {
        external: {
          mode: form.extMode,
          archive: form.extMode === 'archive' ? form.extArchive : '',
          iters: Number(form.extIters),
          batch: 192,
          horizon: Number(form.extHorizon),
          device: 'auto',
          timeout_sec: 7200,
        },
      }
    : {}),
  title: form.title.trim(),
  hypothesis: form.hypothesis.trim(),
  universe: {
    codes: Number(form.codes),
    min_amount: Number(form.minAmountWan) * 1e4,
    exclude_st: true,
    include_bj: false,
    as_of: form.start,
  },
  window: {
    start: form.start,
    end: form.end,
    train_ratio: Number(form.trainRatio),
    embargo_days: Number(form.embargo),
  },
  search: {
    pop: Number(form.pop),
    gens: Number(form.gens),
    max_nodes: Number(form.maxNodes),
    top: Number(form.top),
  },
  evaluation: {
    topk: Number(form.topk),
    hold: Number(form.hold),
    cost_one_way_bp: 5.0,
    sensitivity_bp: [2.0, 5.0, 8.0],
  },
  seeds: seeds.value,
  decision: {
    require_beats_random: true,
    min_positive_seed_ratio: 0.66,
    min_oos_days: 120,
    canary_ic_drop_ratio: 0.5,
    max_evaluations_per_day: 12.0,
  },
  exploratory: form.exploratory,
  notes: '',
}))

const estEvals = computed(() =>
  isExternal.value
    ? Number(form.extIters) * 192 * Math.max(1, seeds.value.length) * 2
    : Number(form.pop) * Number(form.gens) * Math.max(1, seeds.value.length) * 2,
)
const problems = computed(() => {
  const out: string[] = []
  if (form.title.trim().length < 6) out.push('标题太短（≥6 字）')
  if (form.hypothesis.trim().length < 20) out.push('假设太短（≥20 字，且必须可被推翻）')
  if (seeds.value.length < 3 && !form.exploratory) out.push('非探索性研究至少 3 个种子')
  if (form.end >= '2026-01-01') out.push('窗口终点不得进入预留盲测（2026-01-01 起）')
  if (isExternal.value) {
    if (form.extMode === 'archive' && !form.extArchive) out.push('请选择 stock-ml 的 restart 档案目录')
    if (form.extMode === 'train' && !fgEngine.value?.trainable) out.push('本机无法训练 Factor-GPT（需要 CUDA GPU）；可改用「档案复读」模式')
    if (Number(form.extHorizon) > Number(form.embargo)) out.push('隔离天数必须 ≥ 外部引擎标签期（horizon）')
  } else if (estEvals.value > 12000) out.push(`预算过大：预计 ${estEvals.value} 次求值 > 12000`)
  return out
})
function close() {
  emit('update:open', false)
}
</script>

<template>
  <Drawer :open="open" title="预注册一个新课题" desc="冻结后规格不可修改；数据或代码变化会导致运行被拒绝" :width="640"
          @update:open="emit('update:open', $event)" @close="close">
    <div class="wiz">
      <div class="wiz__hint">
        <Icon name="alert" :size="14" />
        写下<b>可被推翻</b>的假设：如果结果为负，说明什么不成立。这比参数调优重要得多。
      </div>

      <div class="wiz__engines">
        <button type="button" class="wiz__engine" :class="{ 'wiz__engine--on': form.engine === 'ga_numpy' }"
                @click="form.engine = 'ga_numpy'">
          <b>内置 CPU 遗传搜索</b>
          <span class="alp-faint">39 特征 × 18 算子 · 10 秒~4 分钟 · 随软件即用</span>
        </button>
        <button type="button" class="wiz__engine wiz__engine--ext"
                :class="{ 'wiz__engine--on': form.engine === 'factor_gpt' }"
                @click="form.engine = 'factor_gpt'">
          <b>Factor-GPT（stock-ml）</b>
          <span class="alp-faint">
            {{ fgEngine?.trainable ? '训练可用' : '训练不可用（需 GPU）' }}
            · {{ fgEngine?.can_archive ? '可复读 GPU 档案' : '无可用档案' }}
          </span>
        </button>
      </div>

      <div v-if="isExternal" class="wiz__external">
        <div class="wiz__grid">
          <label class="wiz__field">
            <span class="wiz__label">模式</span>
            <select v-model="form.extMode" class="ui-input ui-input--sm">
              <option value="archive">档案复读（读取 stock-ml 既有 GPU 结果）</option>
              <option value="train">真实训练（需 CUDA GPU）</option>
            </select>
          </label>
          <label v-if="form.extMode === 'train'" class="wiz__field">
            <span class="wiz__label">训练 iters（× batch 192 = 预算）</span>
            <input v-model.number="form.extIters" type="number" class="ui-input ui-input--sm" />
          </label>
          <label class="wiz__field">
            <span class="wiz__label">标签期 horizon（日）</span>
            <input v-model.number="form.extHorizon" type="number" class="ui-input ui-input--sm" />
          </label>
        </div>
        <label v-if="form.extMode === 'archive'" class="wiz__field">
          <span class="wiz__label">restart 档案目录</span>
          <select v-model="form.extArchive" class="ui-input ui-input--sm">
            <option v-for="a in fgEngine?.archives || []" :key="a.path" :value="a.path">
              {{ a.name }} · {{ a.mtime }}
            </option>
          </select>
        </label>
        <div class="wiz__hint" style="margin-top: 6px">
          <Icon name="info" :size="14" />
          外部引擎的 A3 成本敏感性 / A6 因果检查无法独立验证 → 判定上限为 weak；这是纪律，不是缺陷。
        </div>
      </div>

      <label class="wiz__field">
        <span class="wiz__label">标题</span>
        <input v-model="form.title" class="ui-input ui-input--sm" placeholder="例如：GA 增量能否跨种子复现" />
      </label>

      <label class="wiz__field">
        <span class="wiz__label">可证伪假设 <em>*</em></span>
        <textarea v-model="form.hypothesis" class="ui-input wiz__area" rows="4"
                  placeholder="例如：在 3 个固定种子上，GA−随机 的样本外超额配对差必须同号且极差 ≤5pp；否则说明之前的 +4pp 只是种子噪声，应关闭该方向。" />
      </label>

      <div class="wiz__grid">
        <label class="wiz__field">
          <span class="wiz__label">股票池数量</span>
          <input v-model.number="form.codes" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">最小成交额（万元）</span>
          <input v-model.number="form.minAmountWan" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">窗口起点</span>
          <input v-model="form.start" type="date" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">窗口终点（≤2025-12-31）</span>
          <input v-model="form.end" type="date" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">训练占比</span>
          <input v-model.number="form.trainRatio" type="number" step="0.05" min="0.6" max="0.9" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">隔离天数（≥持有期）</span>
          <input v-model.number="form.embargo" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">GA 种群 pop</span>
          <input v-model.number="form.pop" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">GA 代数 gens</span>
          <input v-model.number="form.gens" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">持有期（日）</span>
          <input v-model.number="form.hold" type="number" class="ui-input ui-input--sm" />
        </label>
        <label class="wiz__field">
          <span class="wiz__label">组合持股数 topk</span>
          <input v-model.number="form.topk" type="number" class="ui-input ui-input--sm" />
        </label>
      </div>

      <label class="wiz__field">
        <span class="wiz__label">种子（逗号分隔，非探索性 ≥3 个）</span>
        <input v-model="form.seedsText" class="ui-input ui-input--sm" />
      </label>

      <label class="wiz__check">
        <input v-model="form.exploratory" type="checkbox" />
        <span>探索性研究（允许少种子；但审计判定永远不会是 pass）</span>
      </label>

      <div class="wiz__preview">
        <div class="wiz__preview-row"><span>预计求值</span><b>{{ estEvals }} 次（GA + 同预算随机）</b></div>
        <div class="wiz__preview-row"><span>成本档位</span><b>2 / 5 / 8 bp（单边）</b></div>
        <div class="wiz__preview-row"><span>预留盲测</span><b>{{ meta?.reserved_holdout.start }} ~ {{ meta?.reserved_holdout.end }}（不触碰）</b></div>
        <div class="wiz__preview-row"><span>判定门</span><b>A1~A10 固定，不可修改</b></div>
      </div>

      <div v-if="problems.length" class="wiz__problems">
        <div v-for="p in problems" :key="p">· {{ p }}</div>
      </div>

      <div class="wiz__actions">
        <button class="ui-btn ui-btn--sm" @click="close">取消</button>
        <button class="ui-btn ui-btn--sm" :disabled="busy || problems.length > 0" @click="emit('draft', spec)">
          保存草稿
        </button>
        <button class="ui-btn ui-btn--sm ui-btn--primary" :disabled="busy || problems.length > 0"
                @click="emit('quickstart', spec)">
          <Icon name="play" :size="13" />冻结并开跑
        </button>
      </div>
    </div>
  </Drawer>
</template>

<style scoped>
.wiz { display: flex; flex-direction: column; gap: var(--sp-3); }
.wiz__hint {
  display: flex; gap: 8px; align-items: flex-start;
  padding: 8px 10px; border-radius: var(--radius-sm);
  font-size: 11.5px; line-height: 1.6; color: var(--text-sub);
  background: color-mix(in srgb, var(--warn) 7%, transparent);
  border: 1px dashed color-mix(in srgb, var(--warn) 30%, transparent);
}
.wiz__field { display: flex; flex-direction: column; gap: 4px; }
.wiz__label { font-size: 11px; color: var(--text-sub); }
.wiz__label em { color: var(--up); font-style: normal; }
.wiz__area { font-size: 12px; line-height: 1.6; resize: vertical; }
.wiz__engines { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.wiz__engine {
  text-align: left;
  display: flex; flex-direction: column; gap: 2px;
  padding: 8px 10px; border-radius: var(--radius-sm);
  border: 1px solid var(--border); background: var(--bg);
  color: var(--text); cursor: pointer;
}
.wiz__engine b { font-size: var(--fs-sm); }
.wiz__engine span { line-height: 1.4; }
.wiz__engine--on { border-color: color-mix(in srgb, var(--gold) 55%, transparent); background: color-mix(in srgb, var(--gold) 8%, var(--bg)); }
.wiz__engine--ext.wiz__engine--on { border-color: color-mix(in srgb, var(--purple) 55%, transparent); background: color-mix(in srgb, var(--purple) 8%, var(--bg)); }
.wiz__external {
  border: 1px dashed color-mix(in srgb, var(--purple) 30%, transparent);
  border-radius: var(--radius-sm); padding: 10px;
  display: flex; flex-direction: column; gap: var(--sp-2);
  background: color-mix(in srgb, var(--purple) 4%, transparent);
}
.wiz__grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-3); }
.wiz__check { display: flex; gap: 8px; align-items: center; font-size: 11.5px; color: var(--text-sub); }
.wiz__preview {
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  background: var(--bg);
  display: grid;
  gap: 3px;
}
.wiz__preview-row { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--text-sub); }
.wiz__preview-row b { color: var(--text); font-weight: 600; }
.wiz__problems {
  font-size: 11.5px; color: var(--up); line-height: 1.6;
  border: 1px dashed color-mix(in srgb, var(--up) 30%, transparent);
  border-radius: var(--radius-sm); padding: 8px 10px;
}
.wiz__actions { display: flex; justify-content: flex-end; gap: 8px; padding-top: 4px; }
</style>
