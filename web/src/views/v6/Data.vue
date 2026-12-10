<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppPage from '@/components/ui/AppPage.vue'
import PageToolbar from '@/components/ui/PageToolbar.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import DataInventory from '@/views/datahub/DataInventory.vue'
import DataPipeline from '@/views/datahub/DataPipeline.vue'

// 数据页 = 数据资产（数据库可视化）+ 数据管道（来源/步骤/新鲜度）。
// 两个 Tab 共用 /api/datahub/* 接口（120s 缓存），切换不重复请求。
type Tab = 'db' | 'pipeline'

const route = useRoute()
const router = useRouter()

const TABS = [
  { value: 'db', label: '数据库', icon: 'database' },
  { value: 'pipeline', label: '数据管道', icon: 'pipeline' },
]

function normalize(v: unknown): Tab {
  const s = String(v || '')
  return (['db', 'pipeline'] as const).includes(s as Tab) ? (s as Tab) : 'db'
}

const tab = ref<Tab>(normalize(route.query.tab))

watch(tab, (v) => {
  if (route.query.tab !== v) router.replace({ query: { ...route.query, tab: v } })
})
watch(
  () => route.query.tab,
  (v) => {
    const n = normalize(v)
    if (n !== tab.value) tab.value = n
  },
)
</script>

<template>
  <AppPage title="数据" subtitle="数据资产总览 · 更新管道与来源">
    <SectionCard :padded="false">
      <div style="padding: 0 var(--sp-5)">
        <PageToolbar v-model="tab" :tabs="TABS" />
      </div>
      <div class="pane">
        <DataInventory v-if="tab === 'db'" />
        <DataPipeline v-else />
      </div>
    </SectionCard>
  </AppPage>
</template>

<style scoped>
.pane { padding: var(--sp-5); }
</style>
