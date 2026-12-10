<script setup lang="ts">
/**
 * Alpha 研究台的「身份区」：一眼看清这套系统是什么、结论是什么、红线在哪。
 *
 * 这是本功能区别于站内其他页面的核心视觉：坐标纸底纹 + 双强调色 + 编号章节，
 * 但它承载的不是装饰，而是**研究纪律**（判定 / 数据版本 / 红线 / 下一步）。
 */
import { computed, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import type { ResearchStatus } from '@/api/alphaGpt'

export interface HeroStat {
  label: string
  value: string
  note?: string
  tone?: 'up' | 'down' | 'warn' | 'neutral' | 'accent'
}

const props = withDefaults(
  defineProps<{
    status: ResearchStatus
    stats: HeroStat[]
    /** 数据版本（来自 stock-ml 面板） */
    dataVersion?: string
    /** 产物最后更新时间的可读文本 */
    freshness?: string
    /** 数据源路径（hover 展示） */
    sourcePath?: string
    /** 紧凑模式：隐藏长文案与红线，只留身份/判定/关键数字（实验室页用） */
    compact?: boolean
    /** 极简模式：整页只剩一行状态条（实验室页默认，把首屏让给结论） */
    minimal?: boolean
  }>(),
  { dataVersion: '', freshness: '', sourcePath: '', compact: false, minimal: false },
)
const showRules = ref(false)
const keyStats = computed(() => {
  const pick = props.stats.filter((x) => /随机|GPT/.test(x.label))
  return (pick.length ? pick : props.stats).slice(0, 2)
})
const emit = defineEmits<{ toggle: [] }>()

const TONE: Record<string, string> = {
  up: 'alp-tone-pos',
  down: 'alp-tone-neg',
  warn: 'alp-tone-warn',
  neutral: 'alp-tone-neutral',
  accent: 'alp-tone-accent',
}
</script>

<template>
  <!-- 极简：一行状态条（不占首屏） -->
  <section v-if="minimal" class="alp-strip alp-in">
    <div class="alp-strip__left">
      <span class="alp-strip__name">{{ status.name }}</span>
      <span class="alp-pill alp-pill--frozen">
        <Icon name="layers" :size="10" />{{ status.state_label }}
      </span>
      <span class="alp-faint">{{ status.verdict }}</span>
    </div>
    <div class="alp-strip__right">
      <span v-for="s in keyStats" :key="s.label" class="alp-strip__stat">
        <span class="alp-faint">{{ s.label }}</span>
        <b :class="TONE[s.tone || 'neutral']">{{ s.value }}</b>
      </span>
      <button class="alp-hero__toggle" @click="emit('toggle')">
        <Icon name="log" :size="10" />研究基线
      </button>
    </div>
  </section>

  <section v-else class="alp-hero alp-in">
    <div class="alp-hero__top">
      <div style="min-width: 0">
        <div class="alp-kicker">Alpha Lab · Factor Search Research</div>
        <h1 class="alp-hero__title">
          {{ status.name }}
          <span class="alp-pill alp-pill--frozen">
            <Icon name="layers" :size="11" />{{ status.state_label }}
          </span>
        </h1>
        <div class="alp-hero__verdict-line">
          <span class="alp-pill alp-pill--neg">
            <Icon name="alert" :size="11" />{{ status.verdict }}
          </span>
          <span class="alp-faint">{{ status.owner }} · 自 {{ status.since }} 冻结</span>
        </div>
        <p v-if="!compact" class="alp-hero__verdict">{{ status.one_liner }}</p>
        <p v-else class="alp-hero__compact-note">
          {{ status.one_liner }}
        </p>
        <p v-if="!compact" class="alp-hero__next">
          <b style="color: var(--text-sub); font-weight: 600">下一步：</b>{{ status.next_step }}
        </p>
      </div>
      <div class="alp-hero__side">
        <span class="alp-kicker">Data</span>
        <div class="alp-num" style="font-size: 15px; font-weight: 650">{{ dataVersion || '—' }}</div>
        <div class="alp-faint" :title="sourcePath">{{ freshness || '产物时间未知' }}</div>
        <div class="alp-faint" :title="sourcePath" style="max-width: 210px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
          {{ sourcePath || '—' }}
        </div>
        <button class="alp-hero__toggle" @click="emit('toggle')">
          <Icon name="log" :size="10" />{{ compact ? '展开研究基线' : '收起' }}
        </button>
      </div>
    </div>

    <div class="alp-hero__stats">
      <div v-for="s in stats" :key="s.label" class="alp-stat">
        <span class="alp-stat__label">{{ s.label }}</span>
        <span class="alp-stat__value" :class="TONE[s.tone || 'neutral']">{{ s.value }}</span>
        <span v-if="s.note" class="alp-stat__note">{{ s.note }}</span>
      </div>
    </div>

    <div v-if="!compact && status.red_lines.length" class="alp-rules">
      <button class="alp-rules__toggle" @click="showRules = !showRules">
        <Icon name="shield" :size="12" />
        研究纪律 {{ status.red_lines.length }} 条（引用数字前必读）
        <span class="alp-rules__chev">{{ showRules ? '收起' : '展开' }}</span>
      </button>
      <div v-if="showRules" class="alp-redlines">
        <div v-for="(r, i) in status.red_lines" :key="i" class="alp-redline">
          <span class="alp-redline__mark">{{ String(i + 1).padStart(2, '0') }}</span>
          <span>{{ r }}</span>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.alp-rules { margin-top: var(--sp-3); }
.alp-rules__toggle {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 3px 8px; border-radius: 4px; border: 1px dashed var(--border);
  background: transparent; color: var(--text-sub); font-size: 11px; cursor: pointer;
}
.alp-rules__toggle:hover { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 35%, transparent); }
.alp-rules__chev { color: var(--text-faint); }
.alp-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  min-height: 34px;
  padding: 0 2px;
  border-bottom: 1px solid var(--border-soft);
}
.alp-strip__left { display: flex; align-items: center; gap: 8px; min-width: 0; }
.alp-strip__name { font-size: var(--fs-md); font-weight: 700; letter-spacing: -0.01em; }
.alp-strip__right { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.alp-strip__stat { display: inline-flex; align-items: baseline; gap: 5px; font-size: var(--fs-xs); }
.alp-strip__stat b {
  font-family: var(--font-num);
  font-variant-numeric: tabular-nums;
  font-size: var(--fs-sm);
  font-weight: 650;
}
.alp-hero__compact-note {
  margin: 8px 0 0;
  font-size: var(--fs-sm);
  color: var(--text-sub);
  max-width: 96ch;
  line-height: 1.55;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.alp-hero__toggle {
  margin-top: 4px;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 18px;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 10px;
  color: var(--text-faint);
  background: transparent;
  border: 1px solid var(--border);
  cursor: pointer;
}
.alp-hero__toggle:hover { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.alp-hero__verdict-line {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-top: 10px;
  flex-wrap: wrap;
}
.alp-hero__side {
  display: flex;
  flex-direction: column;
  gap: 2px;
  align-items: flex-end;
  text-align: right;
  flex: none;
}
</style>
