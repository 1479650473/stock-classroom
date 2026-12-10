<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  getHarnessGroup,
  getHarnessTasks,
  type HarnessGroupMember,
  type HarnessGroupState,
  type HarnessTask,
} from '@/api/harness'
import GroupChat from './GroupChat.vue'
import EmployeeWorkbench from './EmployeeWorkbench.vue'

const route = useRoute()
const router = useRouter()
const group = ref<HarnessGroupState | null>(null)
const tasks = ref<HarnessTask[]>([])
const loading = ref(true)
const error = ref('')
const selected = ref('group')
let timer: number | null = null

const employees = computed<HarnessGroupMember[]>(() =>
  (group.value?.members ?? []).filter((member) => member.role === 'employee'),
)

const selectedEmployee = computed(() =>
  employees.value.find((member) => member.id === selected.value),
)

function runningSubagents(memberId: string): number {
  return tasks.value.filter(
    (task) => task.owner_main_agent === memberId && task.status === 'running',
  ).length
}

function memberStats(memberId: string) {
  return group.value?.member_stats?.find((item) => item.member_id === memberId)
}

function isOnline(memberId: string): boolean {
  return group.value?.active_member === memberId
}

function selectConversation(key: string): void {
  selected.value = key
  const query: Record<string, string> = {}
  for (const [name, value] of Object.entries(route.query)) {
    if (name === 'chat' || value === undefined) continue
    query[name] = String(value)
  }
  if (key !== 'group') query.chat = key
  void router.replace({ path: '/company', query })
}

function syncFromQuery(): void {
  const chat = String(route.query.chat ?? '')
  selected.value = chat && employees.value.some((member) => member.id === chat) ? chat : 'group'
}

async function load(): Promise<void> {
  try {
    const [state, taskPage] = await Promise.all([getHarnessGroup(), getHarnessTasks()])
    group.value = state
    tasks.value = taskPage.tasks ?? []
    error.value = ''
    if (!loading.value) syncFromQuery()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取会话列表失败'
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  await load()
  syncFromQuery()
  timer = window.setInterval(() => {
    if (!document.hidden) void load()
  }, 5000)
})

onBeforeUnmount(() => {
  if (timer !== null) window.clearInterval(timer)
})
</script>

<template>
  <div class="cm">
    <aside class="cm-side">
      <div class="cm-side-head">
        <strong>会话</strong>
        <span>{{ employees.length + 1 }}</span>
      </div>
      <div class="cm-side-scroll">
        <div class="cm-section-label">群聊</div>
        <button
          type="button"
          class="cm-conv is-group"
          :class="{ 'is-active': selected === 'group' }"
          @click="selectConversation('group')"
        >
          <span class="cm-avatar is-group">群</span>
          <span class="cm-conv-main">
            <span class="cm-conv-name">公司群聊</span>
            <span class="cm-conv-sub">主管派活 · 审计 · 汇总</span>
          </span>
          <span v-if="group?.status === 'running'" class="cm-live-dot">·</span>
        </button>

        <div class="cm-section-label">私聊 · 员工进度</div>
        <button
          v-for="member in employees"
          :key="member.id"
          type="button"
          class="cm-conv"
          :class="{ 'is-active': selected === member.id }"
          @click="selectConversation(member.id)"
        >
          <span class="cm-avatar">{{ member.name.slice(0, 1) }}</span>
          <span class="cm-conv-main">
            <span class="cm-conv-name">{{ member.name }}</span>
            <span class="cm-conv-sub">
              {{ member.title }}
              <template v-if="runningSubagents(member.id) > 0">
                · {{ runningSubagents(member.id) }} 个子agent运行中
              </template>
              <template v-else-if="memberStats(member.id)?.total_tokens">
                · {{ memberStats(member.id)?.total_tokens }} tok
              </template>
            </span>
          </span>
          <span v-if="isOnline(member.id)" class="cm-live-dot">·</span>
        </button>
        <div v-if="!employees.length && !loading" class="cm-empty">暂无员工会话</div>
      </div>
      <div class="cm-side-foot">
        群聊只发主管；私聊直接看员工会话与子 agent。
      </div>
    </aside>

    <main class="cm-main">
      <div v-if="error" class="cm-error">{{ error }}</div>
      <GroupChat
        v-if="selected === 'group'"
        class="cm-chat"
        embedded
        :show-members="false"
        @open-employee="selectConversation"
      />
      <EmployeeWorkbench
        v-else-if="selectedEmployee"
        :key="selectedEmployee.id"
        class="cm-chat"
        embedded
        :employee-id="selectedEmployee.id"
      />
      <div v-else class="cm-placeholder">选择一个员工私聊</div>
    </main>
  </div>
</template>

<style scoped>
.cm {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
  border: 1px solid var(--border-soft, #232326);
  border-radius: 10px;
  background: var(--bg, #151517);
}
.cm-side {
  width: 238px;
  flex: none;
  display: flex;
  flex-direction: column;
  border-right: 1px solid var(--border, #2c2c2e);
  background: color-mix(in srgb, var(--bg-raised, #1a1b1c) 55%, transparent);
}
.cm-side-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding: 14px 14px 10px;
  color: var(--text, #f9fafb);
  font-size: 13px;
  font-weight: 600;
}
.cm-side-head span { color: var(--text-faint, #71717a); font-size: 10px; font-weight: 400; }
.cm-side-scroll { flex: 1 1 auto; overflow-y: auto; padding: 0 8px; }
.cm-section-label { margin: 10px 6px 5px; color: var(--text-faint, #71717a); font-size: 9.5px; letter-spacing: .04em; }
.cm-conv {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  padding: 8px 7px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-sub, #a1a1aa);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.cm-conv:hover { background: var(--bg-raised, #1a1b1c); }
.cm-conv.is-active { background: var(--bg-raised, #1a1b1c); color: var(--text, #f9fafb); }
.cm-avatar {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: 1px solid var(--border, #2c2c2e);
  border-radius: 8px;
  background: var(--bg, #151517);
  color: var(--text-sub, #a1a1aa);
  font-size: 11px;
}
.cm-avatar.is-group { color: var(--gold, #c8a96b); border-color: rgb(200 169 107 / 28%); }
.cm-conv-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.cm-conv-name { overflow: hidden; color: inherit; font-size: 11.5px; line-height: 1.3; text-overflow: ellipsis; white-space: nowrap; }
.cm-conv-sub { overflow: hidden; color: var(--text-faint, #71717a); font-size: 9px; line-height: 1.3; text-overflow: ellipsis; white-space: nowrap; }
.cm-live-dot { flex: none; color: var(--gold, #c8a96b); font-size: 18px; line-height: 1; }
.cm-side-foot { padding: 9px 12px; border-top: 1px solid var(--border-soft, #232326); color: var(--text-faint, #71717a); font-size: 9px; line-height: 1.45; }
.cm-main { flex: 1 1 auto; min-width: 0; min-height: 0; display: flex; }
.cm-chat { flex: 1 1 auto; min-width: 0; min-height: 0; }
.cm-error { position: absolute; z-index: 2; margin: 8px; padding: 5px 8px; border-radius: 6px; background: rgb(248 113 113 / 12%); color: #f87171; font-size: 10px; }
.cm-empty, .cm-placeholder { padding: 24px; color: var(--text-faint, #71717a); font-size: 11px; }
.cm-placeholder { margin: auto; }
@media (max-width: 900px) {
  .cm-side { width: 190px; }
}
</style>
