<script setup lang="ts">
/**
 * 审计清单：A1~A10 每项一行，pass/warn/fail 三色 + 折叠的证据。
 *
 * 设计意图：审计是"能不能引用"的开关，不是打分表 —— 所以每行都必须
 * 直接说清「查了什么 / 结果 / 意味着什么」，不允许只给一个 ✔。
 */
import Icon from '@/components/Icon.vue'
import type { AuditCheck } from '@/api/alphaLab'

defineProps<{ checks: AuditCheck[]; verdict?: string }>()

const LEVEL_TEXT: Record<string, string> = {
  pass: '通过', warn: '提示', fail: '不通过', info: '信息',
}
const ICON: Record<string, string> = {
  pass: 'check', warn: 'alert', fail: 'close', info: 'info',
}
function evidenceText(ev: Record<string, unknown> | undefined): string {
  if (!ev || !Object.keys(ev).length) return ''
  try {
    return JSON.stringify(ev, null, 1).slice(0, 1200)
  } catch {
    return ''
  }
}
</script>

<template>
  <div class="audit">
    <div v-for="c in checks" :key="c.id" class="audit__row" :class="`audit__row--${c.level}`">
      <div class="audit__head">
        <span class="audit__id">{{ c.id }}</span>
        <span class="audit__badge" :class="`audit__badge--${c.level}`">
          <Icon :name="ICON[c.level] || 'dot'" :size="11" />{{ LEVEL_TEXT[c.level] || c.level }}
        </span>
        <span class="audit__name">{{ c.name }}</span>
        <span v-if="c.weight === 'advisory'" class="audit__adv">提示项（不影响判定）</span>
      </div>
      <div class="audit__detail">{{ c.detail }}</div>
      <details v-if="evidenceText(c.evidence)" class="audit__ev">
        <summary>证据</summary>
        <pre>{{ evidenceText(c.evidence) }}</pre>
      </details>
    </div>
  </div>
</template>

<style scoped>
.audit { display: flex; flex-direction: column; gap: 6px; }
.audit__row {
  border: 1px solid var(--border-soft);
  border-left-width: 2px;
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  background: var(--bg);
}
.audit__row--pass { border-left-color: var(--ok); }
.audit__row--warn { border-left-color: var(--warn); background: color-mix(in srgb, var(--warn) 6%, var(--bg)); }
.audit__row--fail { border-left-color: var(--up); background: color-mix(in srgb, var(--up) 7%, var(--bg)); }
.audit__row--info { border-left-color: var(--border-strong); }
.audit__head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.audit__id {
  font-family: var(--font-num);
  font-size: 10.5px;
  color: var(--text-faint);
  min-width: 24px;
}
.audit__badge {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 18px;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 10.5px;
  font-weight: 600;
  border: 1px solid transparent;
}
.audit__badge--pass { color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); border-color: color-mix(in srgb, var(--ok) 28%, transparent); }
.audit__badge--warn { color: var(--warn); background: color-mix(in srgb, var(--warn) 12%, transparent); border-color: color-mix(in srgb, var(--warn) 30%, transparent); }
.audit__badge--fail { color: var(--up); background: color-mix(in srgb, var(--up) 12%, transparent); border-color: color-mix(in srgb, var(--up) 30%, transparent); }
.audit__badge--info { color: var(--text-sub); background: var(--bg-raised); border-color: var(--border); }
.audit__name { font-size: var(--fs-sm); font-weight: 650; }
.audit__adv { font-size: 10px; color: var(--text-faint); border: 1px dashed var(--border); border-radius: 3px; padding: 0 4px; }
.audit__detail { margin-top: 4px; font-size: 11.5px; color: var(--text-sub); line-height: 1.6; }
.audit__ev { margin-top: 6px; }
.audit__ev summary { font-size: 10.5px; color: var(--text-faint); cursor: pointer; }
.audit__ev pre {
  margin: 6px 0 0;
  padding: 8px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--text-sub);
  background: var(--bg-panel);
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  max-height: 220px;
  overflow: auto;
  white-space: pre-wrap;
}
</style>
