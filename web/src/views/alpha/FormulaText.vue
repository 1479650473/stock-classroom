<script setup lang="ts">
/**
 * 公式渲染器：把因子表达式按 token 语法着色。
 *
 * 约定（与 stock-ml factor_gpt 的 DSL 一致）：
 *   · 全大写的标识符 = 算子/函数（CSZ / STD5 / MAX2 / DECAY20 …）→ 强调色
 *   · 小写标识符     = 原始特征（turnover_ma5 / vwap_gap / ret20 …）→ 正文色
 *   · 数字           = 常数参数 → 金色
 *   · 括号与逗号     = 结构符号 → 弱化
 *
 * 为什么要单独做：400 个精英因子全是这种嵌套表达式，
 * 纯文本看起来是一堵墙；着色后"算子怎么堆、用了哪些特征"一眼能读。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    formula: string
    /** 字号档位 */
    size?: 'sm' | 'md' | 'lg'
    /** 是否作为可点区块（配合 @click） */
    boxed?: boolean
    /** 也用于详情页：逐 token 展示（含 token id） */
    limit?: number
  }>(),
  { size: 'md', boxed: false, limit: 0 },
)

interface Tok {
  t: string
  k: 'op' | 'feat' | 'num' | 'paren' | 'space'
}

const tokens = computed<Tok[]>(() => {
  const src = props.formula || ''
  const out: Tok[] = []
  // 交替：标识符 | 数字 | 结构符号 | 空白
  const re = /([A-Za-z_][A-Za-z0-9_]*)|(\d+(?:\.\d+)?)|([(),])|(\s+)/g
  let m: RegExpExecArray | null
  let last = 0
  while ((m = re.exec(src)) !== null) {
    if (m.index > last) out.push({ t: src.slice(last, m.index), k: 'feat' })
    if (m[1] !== undefined) {
      const isOp = /^[A-Z][A-Z0-9_]*$/.test(m[1])
      out.push({ t: m[1], k: isOp ? 'op' : 'feat' })
    } else if (m[2] !== undefined) out.push({ t: m[2], k: 'num' })
    else if (m[3] !== undefined) out.push({ t: m[3], k: 'paren' })
    else out.push({ t: m[4], k: 'space' })
    last = re.lastIndex
  }
  if (last < src.length) out.push({ t: src.slice(last), k: 'feat' })
  return props.limit > 0 ? out.slice(0, props.limit) : out
})

/** 纯文本兜底（复制到剪贴板、无障碍朗读用） */
const plain = computed(() => props.formula || '')
</script>

<template>
  <span
    class="alp-formula"
    :class="[size === 'sm' ? 'alp-formula--sm' : size === 'lg' ? 'alp-formula--lg' : '']"
    :title="plain"
  >
    <template v-for="(tk, i) in tokens" :key="i">
      <span v-if="tk.k === 'op'" class="alp-formula__op">{{ tk.t }}</span>
      <span v-else-if="tk.k === 'num'" class="alp-formula__num">{{ tk.t }}</span>
      <span v-else-if="tk.k === 'paren'" class="alp-formula__paren">{{ tk.t }}</span>
      <span v-else>{{ tk.t }}</span>
    </template>
  </span>
</template>
