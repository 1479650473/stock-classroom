<script setup lang="ts">
/**
 * 概览：研究结论 + 流水线 + 源文档 + 数据源健康度。
 *
 * 这一页要回答的第一个问题是「这套东西现在到底能不能用」，
 * 所以最先给结论卡（带证据等级），然后才是方法与数据。
 */
import { computed } from 'vue'
import Icon from '@/components/Icon.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import type { Artifact, HealthResp, StatusResp } from '@/api/alphaGpt'

const props = defineProps<{ status: StatusResp; health: HealthResp | null }>()
const emit = defineEmits<{ navigate: [tab: string] }>()

const LEVEL_TONE: Record<string, string> = {
  frozen: 'alp-tag--purple',
  contaminated: 'alp-tag--warn',
  retracted: 'alp-tag--neg',
  bug: 'alp-tag--neg',
  open: 'alp-tag--gold',
}

// 流水线五段；to = 点击后跳转的 tab（没有对应页面的段不跳）
const PIPELINE = [
  { icon: 'database', title: '面板构建', desc: '10.26M 行日频面板 · 71 个基础因子 · 数据版本 v2_20261025', doc: 'data.py', to: 'audit' },
  { icon: 'sparkles', title: '表达式搜索', desc: 'Transformer 策略网络逐 token 生成公式，回测奖励做 REINFORCE', doc: 'train.py', to: 'elites' },
  { icon: 'ruler', title: '样本外评估', desc: '验证段定方向 → 测试段只评一次 → Top-K 组合 + 双边成本', doc: 'evaluate.py', to: 'search' },
  { icon: 'compare', title: '同预算对照', desc: '随机采样同预算搜索，配对差 + 时间区块 bootstrap', doc: 'compare.py · budget_curve.py', to: 'search' },
  { icon: 'filter', title: '因子诊断', desc: '验证段 IC → 测试段 IC 迁移、中性化、持有期与稳健性', doc: 'diagnose.py · neutralize.py', to: 'audit' },
]

const LEVEL_LABEL = computed(() => props.status.evidence_levels || {})

const primaryDocs = computed(() => props.status.docs.filter((d) => d.primary))
const otherDocs = computed(() => props.status.docs.filter((d) => !d.primary))

interface ArtifactRow { key: string; label: string; art: Artifact }

const ARTIFACT_LABELS: Record<string, string> = {
  eval_summary: '5 日评估汇总',
  eval_compare: 'GPT vs 随机对照',
  eval_budget_curve: '随机预算曲线',
  eval_horizon: '持有期实验',
  eval_horizon_robust: '持有期稳健性',
  eval_diagnosis: '因子诊断',
  eval_neutralize: '中性化',
  eval_portfolio: '组合窗口实验',
  audit_summary: '数据审计',
  h20_detail: 'H20 组合明细',
  h20_holdings: 'H20 持仓结构',
  h20_tradability: 'H20 可交易性',
  ml_baseline: 'ML 基线',
  search_analysis: '搜索质量分析',
  h20_stage1: 'H20 阶段一对照',
  h20_stage2: 'H20 阶段二对照',
}

const artifacts = computed<ArtifactRow[]>(() => {
  const h = props.health
  if (!h) return []
  const out: ArtifactRow[] = []
  for (const [k, v] of Object.entries(h.artifacts)) {
    if (k === 'elites' || k === 'train_log') continue
    if (Array.isArray(v)) continue
    out.push({ key: k, label: ARTIFACT_LABELS[k] || k, art: v as Artifact })
  }
  // 精英库与训练日志单独汇总（按种子）
  const elites = (h.artifacts.elites || {}) as Record<string, Artifact>
  const seedRows = Object.entries(elites)
  return [...out, ...seedRows.map(([seed, art]) => ({
    key: `elites:${seed}`, label: `精英库 · ${seed}`, art,
  }))]
})

const existsCount = computed(() => artifacts.value.filter((a) => a.art.exists).length)

function ageText(a: Artifact): string {
  if (!a.exists) return '缺失'
  if (a.age_hours == null) return a.mtime || ''
  if (a.age_hours < 1) return '刚刚'
  if (a.age_hours < 24) return `${Math.round(a.age_hours)} 小时前`
  return `${Math.round(a.age_hours / 24)} 天前`
}
</script>

<template>
  <div class="alp-grid alp-grid--2">
    <!-- 结论 -->
    <SectionCard title="研究结论" desc="按证据等级排列；每条都标注出处，可追溯到源文档">
      <template #actions>
        <span class="alp-tag alp-tag--purple">{{ status.conclusions.length }} 条</span>
      </template>
      <div class="alp-grid" style="grid-template-columns: 1fr">
        <article v-for="c in status.conclusions" :key="c.id" class="alp-concl">
          <div class="alp-concl__head">
            <span class="alp-tag" :class="LEVEL_TONE[c.level] || 'alp-tag--gold'">
              {{ LEVEL_LABEL[c.level] || c.level }}
            </span>
            <span class="alp-concl__title">{{ c.title }}</span>
          </div>
          <p class="alp-concl__detail">{{ c.detail }}</p>
          <div class="alp-concl__foot">
            <span class="alp-concl__src" :title="c.source">{{ c.source }}</span>
            <span v-if="c.metric" class="alp-tag"
                  :class="c.metric.tone === 'negative' ? 'alp-tag--neg' : c.metric.tone === 'warn' ? 'alp-tag--warn' : 'alp-tag--gold'">
              {{ c.metric.label }} · {{ c.metric.value }}
            </span>
          </div>
        </article>
      </div>
    </SectionCard>

    <div class="alp-grid" style="grid-template-columns: 1fr; align-content: start">
      <!-- 流水线 -->
      <SectionCard title="研究流水线" desc="五段式：面板 → 搜索 → 评估 → 对照 → 诊断">
        <ol class="alp-flow">
          <li v-for="(s, i) in PIPELINE" :key="s.title" class="alp-flow__item">
            <span class="alp-flow__idx">{{ String(i + 1).padStart(2, '0') }}</span>
            <span class="alp-flow__icon"><Icon :name="s.icon" :size="15" /></span>
            <div class="alp-flow__body">
              <div class="alp-flow__title">
                {{ s.title }}
                <button v-if="s.to" class="alp-flow__go" @click="emit('navigate', s.to)">
                  查看<Icon name="log" :size="10" />
                </button>
              </div>
              <div class="alp-flow__desc">{{ s.desc }}</div>
              <div class="alp-flow__doc">{{ s.doc }}</div>
            </div>
          </li>
        </ol>
      </SectionCard>

      <!-- 数据源健康度 -->
      <SectionCard title="产物新鲜度" desc="stock-ml 只读产物；缺失项不会让页面崩，只会标注">
        <template #actions>
          <span class="alp-tag" :class="existsCount === artifacts.length ? 'alp-tag--gold' : 'alp-tag--warn'">
            {{ existsCount }} / {{ artifacts.length }}
          </span>
        </template>
        <div v-if="health" class="alp-scroll" style="max-height: 300px">
          <table class="alp-table">
            <thead>
              <tr><th>产物</th><th class="num">大小</th><th class="num">更新</th></tr>
            </thead>
            <tbody>
              <tr v-for="a in artifacts" :key="a.key">
                <td>
                  <span :class="a.art.exists ? '' : 'alp-tone-warn'" style="font-size: 12px">{{ a.label }}</span>
                  <div class="alp-doc__path">{{ a.art.path }}</div>
                </td>
                <td class="num">{{ a.art.exists ? a.art.size_kb + ' KB' : '—' }}</td>
                <td class="num" :title="a.art.mtime || ''">{{ ageText(a.art) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="alp-empty">未取得数据源信息</div>
        <div v-if="health" class="alp-faint" style="margin-top: 8px">
          源目录：<span class="mono">{{ health.stock_ml_home }}</span>
        </div>
      </SectionCard>

      <!-- 文档 -->
      <SectionCard title="源文档" desc="结论的唯一出处；引用数字前先看这里的口径状态">
        <div class="alp-scroll" style="max-height: 340px">
          <div v-for="d in primaryDocs" :key="d.key" class="alp-doc">
            <div class="alp-doc__head">
              <Icon name="log" :size="12" style="color: var(--gold)" />
              <span class="alp-doc__title">{{ d.title }}</span>
              <span class="alp-tag" :class="d.status.includes('不要') ? 'alp-tag--neg' : 'alp-tag--gold'">
                {{ d.status }}
              </span>
            </div>
            <div class="alp-doc__sum">{{ d.summary }}</div>
            <div class="alp-doc__path">{{ d.path }}</div>
          </div>
          <details style="padding: 8px 12px">
            <summary class="alp-faint" style="cursor: pointer">展开其余 {{ otherDocs.length }} 篇</summary>
            <div v-for="d in otherDocs" :key="d.key" class="alp-doc">
              <div class="alp-doc__head">
                <span class="alp-doc__title">{{ d.title }}</span>
                <span class="alp-tag">{{ d.status }}</span>
              </div>
              <div class="alp-doc__sum">{{ d.summary }}</div>
              <div class="alp-doc__path">{{ d.path }}</div>
            </div>
          </details>
        </div>
      </SectionCard>
    </div>
  </div>
</template>

<style scoped>
.alp-flow { list-style: none; margin: 0; padding: 0; display: grid; gap: 2px; }
.alp-flow__item {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 9px 4px;
  border-bottom: 1px dashed var(--border-soft);
}
.alp-flow__item:last-child { border-bottom: 0; }
.alp-flow__idx {
  font-family: var(--font-num);
  font-size: 10.5px;
  color: var(--gold);
  padding-top: 3px;
  width: 18px;
  flex: none;
}
.alp-flow__icon {
  width: 24px; height: 24px;
  flex: none;
  display: grid; place-items: center;
  border-radius: 6px;
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--accent) 22%, transparent);
}
.alp-flow__title {
  font-size: var(--fs-sm);
  font-weight: 650;
  display: flex;
  align-items: center;
  gap: 8px;
}
.alp-flow__go {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 17px;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 500;
  color: var(--text-faint);
  background: transparent;
  border: 1px solid var(--border);
  cursor: pointer;
  transition: all var(--dur-fast) var(--ease);
}
.alp-flow__go:hover { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.alp-flow__desc { font-size: 11.5px; color: var(--text-sub); line-height: 1.55; }
.alp-flow__doc { font-family: var(--font-mono); font-size: 10.5px; color: var(--text-faint); margin-top: 2px; }
</style>
