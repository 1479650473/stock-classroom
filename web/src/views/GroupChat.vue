<template>
  <div class="gc">
    <header class="gc-top">
      <div class="gc-title">
        <span class="gc-dot" :class="`is-${group?.status ?? 'idle'}`" />
        <strong>公司群聊</strong>
        <span class="gc-sub">{{ employees.length }} 位员工 · 默认主管接收</span>
      </div>
      <div class="gc-actions">
        <span v-if="connectionState === 'reconnecting'" class="gc-running">连接中断，自动重连…</span>
        <span v-if="approvals.length" class="gc-waiting">
          等待老板审批 {{ approvals.length }}
        </span>
        <span v-else-if="group?.status === 'running'" class="gc-running">
          {{ activeName }} 正在处理…
        </span>
        <button v-if="group?.status === 'running'" class="gc-btn" type="button" @click="stop">停止</button>
        <button
          class="gc-btn gc-autonomy-btn"
          :class="{ 'is-live': autonomy?.enabled }"
          type="button"
          :disabled="autonomyBusy"
          @click="toggleAutonomy"
        >
          {{ autonomy?.enabled ? '暂停自主' : '自主运行' }}
        </button>
        <button class="gc-btn" type="button" @click="auditOpen = true">审计</button>
        <button class="gc-btn" type="button" @click="openStats">统计</button>
        <button class="gc-btn" type="button" @click="pickReplay">回放</button>
        <button class="gc-btn" type="button" :disabled="importBusy" @click="pickImport">
          {{ importBusy ? '导入中…' : '导入' }}
        </button>
        <input ref="importInput" type="file" accept=".json,application/json" hidden @change="onImportFile" />
        <input ref="replayInput" type="file" accept=".json,application/json" hidden @change="onReplayFile" />
        <button class="gc-btn" type="button" @click="exportGroup">导出</button>
        <router-link class="gc-btn" :to="{ path: '/company', query: { tab: 'chat', mode: 'dsh' } }">
          单聊模式
        </router-link>
      </div>
    </header>

    <div v-if="autonomy?.enabled" class="gc-autonomy-bar">
      <span class="gc-autonomy-dot" />
      <span>
        自主运行中 · 每 {{ Math.round((autonomy.interval_seconds || 300) / 60) }} 分钟 ·
        今日 {{ autonomy.runs_today }}/{{ autonomy.max_runs_per_day }} 轮
        <template v-if="autonomy.recent?.length">
          · 上轮：{{ autonomy.recent[0].title }}
        </template>
      </span>
      <template v-if="autonomy.last_error">
        <span class="gc-autonomy-error">{{ autonomy.last_error }}</span>
      </template>
      <button type="button" :disabled="autonomyBusy" @click="runAutonomyNow">立即一轮</button>
      <button type="button" :disabled="autonomyBusy" @click="toggleAutonomy">暂停</button>
    </div>

    <div v-if="retentionNotice" class="gc-retention-banner">
      <span>{{ retentionNotice }}</span>
      <button type="button" @click="retentionNotice = ''">×</button>
    </div>

    <div class="gc-body">
      <aside v-if="showMembers" class="gc-side">
        <div class="gc-side-label">群成员</div>
        <button
          v-for="member in members"
          :key="member.id"
          class="gc-member"
          :class="{ 'is-active': activeMember === member.id, 'is-supervisor': member.role === 'supervisor' }"
          type="button"
          :title="memberStatsTitle(member.id)"
          @click="insertMention(member)"
        >
          <span class="gc-member-avatar">{{ member.name.slice(0, 1) }}</span>
          <span class="gc-member-main">
            <span class="gc-member-name">{{ member.name }}</span>
            <span class="gc-member-title">
              {{ member.role === 'user' ? '老板' : member.role === 'supervisor' ? '主管 · 默认接收' : '员工 main-agent' }}
              <template v-if="memberStat(member.id)?.total_tokens">
                · {{ memberStat(member.id)?.total_tokens }} tok
              </template>
            </span>
            <span
              v-if="memberAuditState(member.id)"
              class="gc-member-audit"
              :class="`is-${memberAuditState(member.id)?.status ?? 'pending'}`"
            >
              {{ auditLabel[memberAuditState(member.id)?.status ?? 'pending'] }}
              · 第 {{ memberAuditState(member.id)?.round }} 轮
            </span>
          </span>
          <span
            v-if="member.role === 'employee'"
            class="gc-member-go"
            title="打开员工独立会话工作台"
            @click.stop="openEmployeeWorkbench(member.id)"
          >↗</span>
          <span v-if="activeMember === member.id" class="gc-member-live">·</span>
        </button>
        <div class="gc-side-note">
          <strong>规则</strong>
          <p>默认消息只发给公司主管；输入 <code>@</code> 唤醒员工后，员工才会接收并在群里回复。</p>
          <p>主管会派活、审计员工回复；不合格会继续下一轮。</p>
        </div>
      </aside>

      <section class="gc-main">
        <div ref="scrollRef" class="gc-scroll" @scroll="onScroll">
          <div class="gc-column">
            <div v-if="!messages.length && !loading" class="gc-empty">
              <div class="gc-empty-title">公司群聊已就绪</div>
              <p>默认和公司主管对话；输入 <code>@</code> 可点名员工。</p>
            </div>
            <template v-for="message in messages" :key="message.id">
              <div
                v-if="['task', 'system', 'subagent', 'audit'].includes(message.kind)"
                :id="`gc-msg-${message.id}`"
                class="gc-system"
                :class="{
                  'is-subagent': message.kind === 'subagent',
                  'is-audit': message.kind === 'audit',
                  'is-audit-fail': message.kind === 'audit' && message.meta?.verdict === 'fail',
                }"
              >
                <span class="gc-system-type">{{
                  message.kind === 'task'
                    ? '派活'
                    : message.kind === 'subagent'
                      ? '子代理'
                      : message.kind === 'audit'
                        ? '审计'
                        : '系统'
                }}</span>
                <span class="gc-system-sender">{{ message.sender.name }}</span>
                <span v-if="message.meta?.round" class="gc-round">第 {{ message.meta.round }} 轮</span>
                <span v-if="message.mentions.length" class="gc-system-mentions">
                  → {{ message.mentions.map(memberName).join('、') }}
                </span>
                <span v-if="message.kind === 'subagent'" class="gc-subagent-status">
                  {{ message.meta?.status ?? '' }} · 不占群成员
                </span>
                <span
                  v-if="message.kind === 'audit'"
                  class="gc-audit-badge"
                  :class="{ 'is-fail': message.meta?.verdict === 'fail' }"
                >
                  {{ message.meta?.verdict === 'pass' ? '通过' : '退回' }}
                </span>
                <div class="gc-system-text">{{ message.text }}</div>
              </div>
              <div v-else class="gc-row" :class="`is-${message.kind}`">
                <div class="gc-avatar" :class="`is-${message.sender.id === 'user' ? 'user' : message.sender.id === 'supervisor' ? 'supervisor' : 'employee'}`">
                  {{ message.sender.name.slice(0, 1) }}
                </div>
                <div class="gc-message">
                  <div class="gc-meta">
                    <span class="gc-name">{{ message.sender.name }}</span>
                    <span v-if="message.sender.id === 'supervisor'" class="gc-badge is-supervisor">主管</span>
                    <span v-else-if="message.sender.id !== 'user'" class="gc-badge is-employee">员工</span>
                    <span v-else class="gc-badge">老板</span>
                    <span class="gc-time">{{ formatClock(message.at) }}</span>
                    <span v-if="message.final" class="gc-final-tag">最终汇报</span>
                  </div>
                  <div class="gc-bubble" :class="{ 'is-final': message.final }">
                    <div class="gc-markdown" v-html="renderMarkdown(message.text)" />
                  </div>
                  <div v-if="message.mentions.length && message.kind === 'agent'" class="gc-reply-to">
                    @{{ message.mentions.map(memberName).join(' @') }}
                  </div>
                </div>
              </div>
            </template>
            <div
              v-for="stream in streamList"
              :key="`stream-${stream.member_id}`"
              class="gc-row is-agent is-streaming"
            >
              <div class="gc-avatar" :class="stream.member_id === 'supervisor' ? 'is-supervisor' : 'is-employee'">
                {{ stream.member_name.slice(0, 1) }}
              </div>
              <div class="gc-message">
                <div class="gc-meta">
                  <span class="gc-name">{{ stream.member_name }}</span>
                  <span class="gc-badge">{{ stream.member_id === 'supervisor' ? '主管' : '员工' }}</span>
                  <span class="gc-typing">输入中…</span>
                </div>
                <div class="gc-bubble gc-streaming-bubble">
                  <span class="gc-streaming-text">{{ stream.text }}</span><span class="gc-caret" />
                </div>
              </div>
            </div>

            <div v-if="error" class="gc-error">{{ error }}</div>
            <div v-if="loading" class="gc-loading">加载群消息…</div>
          </div>
        </div>

        <div v-if="approvals.length" class="gc-approvals">
          <div v-for="item in approvals" :key="item.approval_id" class="gc-approval">
            <div class="gc-approval-head">
              需要确认：{{ item.name }}
              <span v-if="item.employee_id" class="gc-approval-owner">· {{ memberName(item.employee_id) }}</span>
            </div>
            <div class="gc-approval-reason">{{ item.reason }}</div>
            <pre>{{ item.arguments }}</pre>
            <div class="gc-approval-actions">
              <button type="button" @click="decide(item, true)">批准</button>
              <button type="button" class="ghost" @click="decide(item, false)">拒绝</button>
            </div>
          </div>
        </div>

        <div class="gc-composer-wrap">
          <div v-if="selectedMentions.length" class="gc-mention-chips">
            <span v-for="id in selectedMentions" :key="id" class="gc-mention-chip">
              @{{ memberName(id) }}
              <button type="button" @click="removeMention(id)">×</button>
            </span>
          </div>
          <div v-if="mentionOpen" class="gc-mention-popup">
            <div class="gc-mention-head">唤醒员工（也会 @ 到群里）</div>
            <button
              v-for="member in mentionCandidates"
              :key="member.id"
              type="button"
              class="gc-mention-item"
              @click="selectMention(member)"
            >
              <span>{{ member.name }}</span>
              <small>{{ member.title }}</small>
            </button>
            <div v-if="!mentionCandidates.length" class="gc-mention-empty">无匹配成员</div>
          </div>
          <div class="gc-composer">
            <textarea
              ref="inputRef"
              v-model="draft"
              rows="1"
              maxlength="8000"
              placeholder="和公司主管说… 输入 @ 唤醒员工"
              @input="onDraftInput"
              @keydown="onKeydown"
            />
            <div class="gc-composer-foot">
              <span>默认发给公司主管 · Enter 发送 · Shift+Enter 换行</span>
              <button
                class="gc-send"
                :class="{ 'is-stop': group?.status === 'running' }"
                type="button"
                :disabled="group?.status !== 'running' && !canSend"
                @click="group?.status === 'running' ? stop() : send()"
              >
                {{ group?.status === 'running' ? '■' : sending ? '…' : '↑' }}
              </button>
            </div>
          </div>
        </div>
      </section>
    </div>

    <div v-if="auditOpen" class="gc-mask" @click.self="auditOpen = false">
      <aside class="gc-audit-panel">
        <header class="gc-stats-head">
          <strong>审计历史</strong>
          <button class="gc-btn" type="button" @click="auditOpen = false">关闭</button>
        </header>
        <div class="gc-audit-body">
          <div class="gc-replay-controls">
            <input v-model="auditQuery" type="search" placeholder="搜索员工 / 审计理由…" />
            <select v-model="auditVerdict">
              <option value="">全部结果</option>
              <option value="pass">通过</option>
              <option value="fail">退回</option>
            </select>
            <select v-model="auditMember">
              <option value="">全部员工</option>
              <option v-for="member in auditMembers" :key="member.id" :value="member.id">
                {{ member.name }}
              </option>
            </select>
            <select v-model="auditTurn">
              <option value="">全部回合</option>
              <option v-for="turn in auditTurns" :key="turn" :value="String(turn)">
                第 {{ turn }} 回合
              </option>
            </select>
            <span>{{ auditFilteredRows.length }} / {{ auditRows.length }} 条</span>
          </div>
          <button
            v-for="row in auditPageRows"
            :key="row.message.id"
            type="button"
            class="gc-audit-row"
            :class="{ 'is-fail': row.verdict === 'fail' }"
            @click="focusMessage(row.message.id)"
          >
            <span class="gc-audit-verdict">{{ row.verdict === 'pass' ? '通过' : '退回' }}</span>
            <span class="gc-audit-main">
              <span class="gc-audit-title">@{{ row.employeeName }} · 第 {{ row.round }} 轮</span>
              <span class="gc-audit-reason">{{ row.reason || '（无理由）' }}</span>
            </span>
            <span class="gc-audit-time">{{ formatClock(row.message.at) }}</span>
          </button>
          <div v-if="!auditFilteredRows.length" class="gc-loading">无匹配审计记录</div>
          <div v-if="auditFilteredRows.length > AUDIT_PAGE_SIZE" class="gc-audit-pager">
            <button class="gc-btn" type="button" :disabled="auditPage <= 1" @click="auditPage -= 1">上一页</button>
            <span>{{ auditPage }} / {{ auditPageCount }}</span>
            <button class="gc-btn" type="button" :disabled="auditPage >= auditPageCount" @click="auditPage += 1">下一页</button>
          </div>
        </div>
      </aside>
    </div>

    <div v-if="replayOpen && replayArchive" class="gc-mask" @click.self="replayOpen = false">
      <aside class="gc-replay-panel">
        <header class="gc-stats-head">
          <strong>群聊回放 · {{ replayArchive.exported_at ? formatClock(replayArchive.exported_at) : '归档' }}</strong>
          <button class="gc-btn" type="button" @click="replayOpen = false">关闭</button>
        </header>
        <div class="gc-replay-body">
          <div class="gc-replay-controls">
            <input v-model="replayQuery" type="search" placeholder="搜索回放消息 / 成员…" />
            <select v-model="replayMember">
              <option value="">全部成员</option>
              <option v-for="member in replayMembers" :key="member.id" :value="member.id">
                {{ member.name }}
              </option>
            </select>
            <select v-model="replayTurn">
              <option value="">全部回合</option>
              <option v-for="turn in replayTurns" :key="turn" :value="String(turn)">
                第 {{ turn }} 回合
              </option>
            </select>
            <span>{{ replayVisibleMessages.length }} / {{ replayArchive.messages.length }} 条</span>
          </div>
          <div v-if="replayError" class="gc-error">{{ replayError }}</div>
          <div v-for="message in replayVisibleMessages" :key="message.id" class="gc-replay-row" :class="{ 'is-user': message.kind === 'user' }">
            <div class="gc-replay-meta">
              <span>{{ message.sender.name }}</span>
              <span class="gc-replay-kind">{{ replayKind(message.kind) }}</span>
              <span>{{ formatClock(message.at) }}</span>
              <span v-if="message.final" class="gc-final-tag">最终汇报</span>
            </div>
            <div class="gc-replay-text">{{ message.text }}</div>
          </div>
          <div v-if="!replayVisibleMessages.length" class="gc-loading">无匹配回放消息</div>
        </div>
      </aside>
    </div>

    <div v-if="statsOpen" class="gc-mask" @click.self="statsOpen = false">
      <aside class="gc-stats-panel">
        <header class="gc-stats-head">
          <strong>按 main-agent 统计</strong>
          <button class="gc-btn" type="button" @click="statsOpen = false">关闭</button>
        </header>
        <div class="gc-stats-body">
          <table class="gc-stats-table">
            <thead>
              <tr>
                <th>成员</th>
                <th>消息</th>
                <th>工具</th>
                <th>失败</th>
                <th>输入 tok</th>
                <th>输出 tok</th>
                <th>总 tok</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in statsRows" :key="row.member.id">
                <td>
                  <span class="gc-stats-name">{{ row.member.name }}</span>
                  <small>{{ row.member.role === 'supervisor' ? '主管' : '员工' }}</small>
                </td>
                <td>{{ row.messages }}</td>
                <td>{{ row.tool_calls }}</td>
                <td :class="{ 'is-bad': row.tool_errors > 0 }">{{ row.tool_errors }}</td>
                <td>{{ row.input_tokens }}</td>
                <td>{{ row.output_tokens }}</td>
                <td class="is-strong">{{ row.total_tokens }}</td>
              </tr>
            </tbody>
            <tfoot>
              <tr>
                <td>合计</td>
                <td>{{ statsTotals.messages }}</td>
                <td>{{ statsTotals.tool_calls }}</td>
                <td>—</td>
                <td>—</td>
                <td>—</td>
                <td>{{ statsTotals.total_tokens }}</td>
              </tr>
            </tfoot>
          </table>
          <p class="gc-stats-note">
            统计来自各 main-agent 的独立会话；subagent 任务不单独计为成员，费用计入其 owner。
          </p>
          <div class="gc-prune">
            <h4>归档清理</h4>
            <div class="gc-prune-row">
              <label>清理 <input v-model.number="pruneDays" type="number" min="1" max="3650" /> 天前</label>
              <label>保留最近 <input v-model.number="pruneKeep" type="number" min="0" max="500" /> 条</label>
              <button class="gc-btn" type="button" :disabled="pruning" @click="pruneArchive">
                {{ pruning ? '清理中…' : '清理旧消息' }}
              </button>
            </div>
            <p v-if="pruneNotice" class="gc-stats-note">{{ pruneNotice }}</p>
            <p class="gc-stats-note">清理前会先写 messages.backup-*.jsonl；seq 不回退。</p>
          </div>

          <div class="gc-prune">
            <h4>归档备份</h4>
            <div class="gc-prune-row">
              <label>最多保留 <input v-model.number="backupKeepInput" type="number" min="0" max="500" /> 个备份</label>
              <button class="gc-btn" type="button" :disabled="backupKeepSaving" @click="saveBackupKeep">
                {{ backupKeepSaving ? '保存中…' : '保存' }}
              </button>
            </div>
            <p v-if="backupKeepNotice" class="gc-stats-note">{{ backupKeepNotice }}</p>
            <div v-if="backupsLoading" class="gc-stats-note">读取备份…</div>
            <div
              v-for="backup in backups"
              :key="backup.name"
              class="gc-backup-row"
              :class="{ 'is-busy': restoringBackup === backup.name || deletingBackup === backup.name }"
            >
              <button
                type="button"
                class="gc-backup-main"
                :disabled="Boolean(restoringBackup) || Boolean(deletingBackup) || group?.status === 'running'"
                @click="restoreBackup(backup)"
              >
                <span class="gc-backup-name">{{ backup.name }}</span>
                <span class="gc-backup-meta">
                  {{ backup.message_count }} 条 · {{ formatClock(backup.modified_at) }} ·
                  {{ (backup.bytes / 1024).toFixed(1) }} KB · {{ backup.source ?? 'unknown' }}
                  <template v-if="restoringBackup === backup.name"> · 恢复中…</template>
                </span>
              </button>
              <button
                type="button"
                class="gc-backup-delete"
                :disabled="Boolean(restoringBackup) || Boolean(deletingBackup) || group?.status === 'running'"
                @click="deleteBackup(backup)"
              >
                删除
              </button>
            </div>
            <div v-if="!backupsLoading && !backups.length" class="gc-stats-note">暂无归档备份</div>
            <p v-if="backupNotice" class="gc-stats-note">{{ backupNotice }}</p>
            <p class="gc-stats-note">恢复前会先备份当前群消息（before-restore）；运行中不可恢复。</p>
          </div>

          <div class="gc-prune">
            <h4>自动 Retention</h4>
            <div class="gc-prune-row">
              <label>清理 <input v-model.number="retentionDaysInput" type="number" min="0" max="3650" /> 天前</label>
              <label>保留 <input v-model.number="retentionKeepInput" type="number" min="0" max="500" /> 条</label>
              <label>每 <input v-model.number="retentionIntervalMinInput" type="number" min="1" max="10080" /> 分钟</label>
              <button class="gc-btn" type="button" :disabled="retentionSaving" @click="saveRetention">
                {{ retentionSaving ? '保存中…' : '保存' }}
              </button>
            </div>
            <p v-if="retentionSettingNotice" class="gc-stats-note">{{ retentionSettingNotice }}</p>
            <p class="gc-stats-note">0 天表示关闭；保存后立即重排定时器并持久化到 settings.json。</p>
          </div>

          <div class="gc-prune">
            <h4>操作审计</h4>
            <div v-if="auditLogLoading" class="gc-stats-note">读取审计…</div>
            <div v-for="item in auditLog" :key="`${item.at}-${item.action}`" class="gc-op-row">
              <span class="gc-op-action">{{ auditActionLabel(item.action) }}</span>
              <span class="gc-op-detail">{{ auditItemDetail(item) }}</span>
              <span class="gc-op-time">{{ formatClock(item.at) }}</span>
            </div>
            <div v-if="!auditLogLoading && !auditLog.length" class="gc-stats-note">暂无操作审计</div>
            <p v-if="importNotice" class="gc-stats-note">{{ importNotice }}</p>
            <p class="gc-stats-note">记录 prune / restore / 备份删除 / 备份轮转 / 导入，近期 50 条。</p>
          </div>
        </div>
      </aside>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { useRouter } from 'vue-router'
import {
  deleteHarnessGroupBackup,
  exportHarnessGroup,
  getCompanyAutonomy,
  getHarnessGroup,
  configureHarnessGroupRetention,
  getHarnessGroupAudit,
  getHarnessGroupBackups,
  getHarnessGroupMessages,
  importHarnessGroupMessages,
  interruptHarnessGroup,
  openHarnessStream,
  pruneHarnessGroup,
  resolveHarnessApproval,
  restoreHarnessGroupBackup,
  setCompanyAutonomy,
  setHarnessGroupBackupKeep,
  sendHarnessGroupMessage,
  startHarness,
  type HarnessApproval,
  type HarnessCompanyAutonomy,
  type HarnessEvent,
  type HarnessGroupMember,
  type HarnessGroupAuditItem,
  type HarnessGroupBackup,
  type HarnessGroupMemberStats,
  type HarnessGroupMessage,
  type HarnessGroupState,
} from '@/api/harness'

const props = withDefaults(
  defineProps<{ embedded?: boolean; showMembers?: boolean }>(),
  { showMembers: true },
)
const emit = defineEmits<{ (event: 'open-employee', id: string): void }>()
const router = useRouter()

function openEmployeeWorkbench(memberId: string): void {
  if (!memberId || memberId === 'user' || memberId === 'supervisor') return
  emit('open-employee', memberId)
  if (!props.embedded) void router.push({ name: 'employee', params: { id: memberId } })
}

const group = ref<HarnessGroupState | null>(null)
const messages = ref<HarnessGroupMessage[]>([])
const draft = ref('')
const sending = ref(false)
const loading = ref(true)
const error = ref('')
const streams = ref<Record<string, { member_id: string; member_name: string; text: string }>>({})
const approvals = ref<HarnessApproval[]>([])
const statsOpen = ref(false)
const auditOpen = ref(false)
const replayInput = ref<HTMLInputElement | null>(null)
const replayOpen = ref(false)
const replayError = ref('')
const replayArchive = ref<{
  exported_at?: string
  messages: HarnessGroupMessage[]
} | null>(null)
const replayQuery = ref('')
const replayMember = ref('')
const replayTurn = ref('')
const pruneDays = ref(30)
const pruneKeep = ref(50)
const pruning = ref(false)
const pruneNotice = ref('')
const backups = ref<HarnessGroupBackup[]>([])
const backupsLoading = ref(false)
const restoringBackup = ref('')
const deletingBackup = ref('')
const backupNotice = ref('')
const importInput = ref<HTMLInputElement | null>(null)
const importBusy = ref(false)
const importNotice = ref('')
const auditLog = ref<HarnessGroupAuditItem[]>([])
const auditLogLoading = ref(false)
const backupKeepInput = ref(20)
const backupKeepSaving = ref(false)
const backupKeepNotice = ref('')
const retentionDaysInput = ref(0)
const retentionKeepInput = ref(200)
const retentionIntervalMinInput = ref(360)
const retentionSaving = ref(false)
const retentionSettingNotice = ref('')
const connectionState = ref<'connecting' | 'connected' | 'reconnecting'>('connecting')
const retentionNotice = ref('')
const autonomy = ref<HarnessCompanyAutonomy | null>(null)
const autonomyBusy = ref(false)
let autonomyTimer: number | null = null
const selectedMentions = ref<string[]>([])
const mentionOpen = ref(false)
const mentionQuery = ref('')
const scrollRef = ref<HTMLDivElement | null>(null)
const inputRef = ref<HTMLTextAreaElement | null>(null)
let closeStream: (() => void) | null = null
let pollTimer: number | null = null
let reconnectTimer: number | null = null
let reconnectAttempt = 0
let lastSeq = 0

const members = computed(() => group.value?.members ?? [])
const employees = computed(() => members.value.filter((member) => member.role === 'employee'))
const activeMember = computed(() => group.value?.active_member ?? '')
const activeName = computed(() => {
  const member = members.value.find((item) => item.id === activeMember.value)
  return member?.name ?? '公司主管'
})
const streamList = computed(() => Object.values(streams.value))
const statsRows = computed(() => {
  const stats = group.value?.member_stats ?? []
  return members.value
    .filter((member) => member.role !== 'user')
    .map((member) => {
      const stat = stats.find((item) => item.member_id === member.id)
      return {
        member,
        messages: stat?.messages ?? 0,
        tool_calls: stat?.tool_calls ?? 0,
        tool_errors: stat?.tool_errors ?? 0,
        input_tokens: stat?.input_tokens ?? 0,
        output_tokens: stat?.output_tokens ?? 0,
        total_tokens: stat?.total_tokens ?? 0,
      }
    })
})
const statsTotals = computed(() =>
  statsRows.value.reduce(
    (acc, row) => ({
      messages: acc.messages + row.messages,
      tool_calls: acc.tool_calls + row.tool_calls,
      total_tokens: acc.total_tokens + row.total_tokens,
    }),
    { messages: 0, tool_calls: 0, total_tokens: 0 },
  ),
)
type MemberAuditState = { status: 'pending' | 'pass' | 'fail'; round: number }

function memberAuditState(memberId: string): MemberAuditState | null {
  let taskSeq = 0
  let taskRound = 1
  let audit: HarnessGroupMessage | undefined
  for (const message of messages.value) {
    if (message.kind === 'task' && message.mentions.includes(memberId)) {
      taskSeq = message.seq
      taskRound = typeof message.meta?.round === 'number' ? message.meta.round : 1
      audit = undefined
    } else if (
      message.kind === 'audit' &&
      (message.meta?.employee === memberId || message.mentions.includes(memberId))
    ) {
      audit = message
    }
  }
  if (!taskSeq) return null
  if (!audit || audit.seq < taskSeq) return { status: 'pending', round: taskRound }
  return {
    status: audit.meta?.verdict === 'pass' ? 'pass' : 'fail',
    round: typeof audit.meta?.round === 'number' ? audit.meta.round : taskRound,
  }
}

const replayMembers = computed(() => {
  const seen = new Map<string, string>()
  for (const message of replayArchive.value?.messages ?? []) {
    if (!seen.has(message.sender.id)) seen.set(message.sender.id, message.sender.name)
  }
  return [...seen.entries()].map(([id, name]) => ({ id, name }))
})

const replayTurns = computed(() => {
  const turns = new Set<number>()
  for (const message of replayArchive.value?.messages ?? []) {
    if (typeof message.turn === 'number') turns.add(message.turn)
  }
  return [...turns].sort((a, b) => a - b)
})

const replayVisibleMessages = computed(() => {
  const query = replayQuery.value.trim().toLowerCase()
  return (replayArchive.value?.messages ?? []).filter((message) => {
    if (replayMember.value && message.sender.id !== replayMember.value) return false
    if (replayTurn.value && message.turn !== Number(replayTurn.value)) return false
    if (!query) return true
    return (
      message.text.toLowerCase().includes(query) ||
      message.sender.name.toLowerCase().includes(query)
    )
  })
})

const auditRows = computed(() =>
  [...messages.value]
    .filter((message) => message.kind === 'audit')
    .sort((a, b) => b.seq - a.seq)
    .map((message) => {
      const employeeId =
        typeof message.meta?.employee === 'string'
          ? message.meta.employee
          : message.mentions[0] ?? ''
      return {
        message,
        employeeId,
        employeeName: memberName(employeeId),
        round: typeof message.meta?.round === 'number' ? message.meta.round : 0,
        verdict: message.meta?.verdict === 'pass' ? 'pass' : ('fail' as const),
        reason:
          typeof message.meta?.reason === 'string'
            ? message.meta.reason
            : message.text.replace(/^审计[^\n]*\n?/, ''),
      }
    }),
)

const auditQuery = ref('')
const auditVerdict = ref('')
const auditMember = ref('')
const auditTurn = ref('')
const auditPage = ref(1)
const AUDIT_PAGE_SIZE = 20
const auditMembers = computed(() => {
  const seen = new Map<string, string>()
  for (const row of auditRows.value) {
    if (row.employeeId) seen.set(row.employeeId, row.employeeName)
  }
  return [...seen.entries()].map(([id, name]) => ({ id, name }))
})
const auditFilteredRows = computed(() => {
  const query = auditQuery.value.trim().toLowerCase()
  return auditRows.value.filter((row) => {
    if (auditVerdict.value && row.verdict !== auditVerdict.value) return false
    if (auditMember.value && row.employeeId !== auditMember.value) return false
    if (auditTurn.value && row.message.turn !== Number(auditTurn.value)) return false
    if (!query) return true
    return (
      row.employeeName.toLowerCase().includes(query) ||
      row.reason.toLowerCase().includes(query)
    )
  })
})
const auditTurns = computed(() => {
  const turns = new Set<number>()
  for (const row of auditRows.value) turns.add(row.message.turn)
  return [...turns].sort((a, b) => b - a)
})
const auditPageCount = computed(() =>
  Math.max(1, Math.ceil(auditFilteredRows.value.length / AUDIT_PAGE_SIZE)),
)
const auditPageRows = computed(() =>
  auditFilteredRows.value.slice(
    (auditPage.value - 1) * AUDIT_PAGE_SIZE,
    auditPage.value * AUDIT_PAGE_SIZE,
  ),
)
watch([auditQuery, auditVerdict, auditMember, auditTurn], () => {
  auditPage.value = 1
})

function focusMessage(id: string): void {
  auditOpen.value = false
  void nextTick(() => {
    document.getElementById(`gc-msg-${id}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
}

const auditLabel: Record<MemberAuditState['status'], string> = {
  pending: '待审计',
  pass: '审计通过',
  fail: '退回',
}

const mentionCandidates = computed(() => {
  const query = mentionQuery.value.trim()
  return employees.value.filter((member) => !query || member.name.includes(query) || member.id.includes(query))
})
const canSend = computed(() => draft.value.trim().length > 0 && group.value?.status !== 'running')

function memberName(id: string): string {
  return members.value.find((member) => member.id === id)?.name ?? id
}

function memberStat(id: string): HarnessGroupMemberStats | undefined {
  return group.value?.member_stats?.find((item) => item.member_id === id)
}

function memberStatsTitle(id: string): string {
  const stat = memberStat(id)
  if (!stat) return memberName(id)
  return `${memberName(id)}：${stat.messages} 条消息 · ${stat.tool_calls} 次工具调用（失败 ${stat.tool_errors}）· ${stat.total_tokens} tokens`
}

function formatClock(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

function renderMarkdown(text: string): string {
  try {
    const html = marked.parse(text, { async: false }) as string
    return DOMPurify.sanitize(html, { ADD_ATTR: ['target'] })
  } catch {
    return DOMPurify.sanitize(text)
  }
}

function upsertMessage(message: HarnessGroupMessage): void {
  const index = messages.value.findIndex((item) => item.seq === message.seq)
  if (index >= 0) {
    messages.value[index] = message
  } else {
    messages.value = [...messages.value, message].sort((a, b) => a.seq - b.seq)
  }
  lastSeq = Math.max(lastSeq, message.seq)
}

function applyState(state: HarnessGroupState): void {
  group.value = state
  if (typeof state.backup_keep === 'number') backupKeepInput.value = state.backup_keep
  if (state.retention) {
    retentionDaysInput.value = state.retention.days
    retentionKeepInput.value = state.retention.keep_last
    retentionIntervalMinInput.value = Math.max(1, Math.round(state.retention.interval_ms / 60000))
  } else {
    retentionDaysInput.value = 0
  }
}

async function loadGroup(): Promise<void> {
  try {
    applyState(await getHarnessGroup())
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取群状态失败'
  }
}

async function loadMessages(): Promise<void> {
  try {
    const page = await getHarnessGroupMessages(0, 300)
    const map = new Map<number, HarnessGroupMessage>()
    for (const item of page.items) map.set(item.seq, item)
    messages.value = [...map.values()].sort((a, b) => a.seq - b.seq)
    lastSeq = messages.value.length ? messages.value[messages.value.length - 1].seq : 0
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取群消息失败'
  } finally {
    loading.value = false
  }
}

async function poll(): Promise<void> {
  try {
    applyState(await getHarnessGroup())
    const page = await getHarnessGroupMessages(lastSeq, 100)
    for (const item of page.items) upsertMessage(item)
    if (connectionState.value === 'reconnecting') {
      connectionState.value = 'connected'
      if (error.value.includes('连接') || error.value.includes('重连')) error.value = ''
    }
    // 后端重启/代理短暂断开时可能留下解析或网络错误；轮询成功即视为恢复。
    if (
      error.value.includes('无法连接后端服务') ||
      error.value.includes('Unexpected end of JSON input') ||
      error.value.includes('服务返回异常')
    ) {
      error.value = ''
    }
    if (!loading.value) void scrollToBottom()
  } catch {
    connectionState.value = 'reconnecting'
    error.value = '群聊连接异常，正在自动重连并轮询补偿'
  }
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const el = scrollRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function onScroll(): void {
  // 保留给后续“回到底部”按钮；当前不强制打断用户滚动
}

function onDraftInput(): void {
  const match = /@([^\s@]*)$/.exec(draft.value)
  if (!match) {
    mentionOpen.value = false
    return
  }
  mentionQuery.value = match[1]
  mentionOpen.value = true
}

function insertMention(member: HarnessGroupMember): void {
  if (member.role !== 'employee') return
  draft.value = `${draft.value.trimEnd()} @${member.name} `
  if (!selectedMentions.value.includes(member.id)) {
    selectedMentions.value = [...selectedMentions.value, member.id]
  }
  mentionOpen.value = false
  focusComposer()
}

function selectMention(member: HarnessGroupMember): void {
  const replaced = draft.value.replace(/@([^\s@]*)$/, `@${member.name} `)
  draft.value = replaced.endsWith(' ') ? replaced : `${replaced} `
  if (!selectedMentions.value.includes(member.id)) {
    selectedMentions.value = [...selectedMentions.value, member.id]
  }
  mentionOpen.value = false
  mentionQuery.value = ''
  focusComposer()
}

function removeMention(id: string): void {
  selectedMentions.value = selectedMentions.value.filter((item) => item !== id)
}

function focusComposer(): void {
  void nextTick(() => inputRef.value?.focus())
}

function autoGrow(): void {
  const el = inputRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 180)}px`
}

function resolveMentions(): string[] {
  const ids = new Set(selectedMentions.value)
  for (const member of employees.value) {
    if (draft.value.includes(`@${member.name}`)) ids.add(member.id)
  }
  return [...ids]
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
  }
  if (event.key === 'Escape') mentionOpen.value = false
}

async function send(): Promise<void> {
  const text = draft.value.trim()
  if (!text || sending.value || group.value?.status === 'running') return
  sending.value = true
  error.value = ''
  try {
    const mentions = resolveMentions()
    await sendHarnessGroupMessage(text, mentions)
    draft.value = ''
    selectedMentions.value = []
    mentionOpen.value = false
    if (inputRef.value) inputRef.value.style.height = 'auto'
    void poll()
  } catch (exc) {
    const message = exc instanceof Error ? exc.message : '发送失败'
    error.value = message.includes('群聊正在处理')
      ? '另一个标签页/窗口正在处理上一条消息，请稍后再发送'
      : message
  } finally {
    sending.value = false
  }
}

async function exportGroup(): Promise<void> {
  try {
    const data = await exportHarnessGroup()
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `company-group-chat-${new Date().toISOString().slice(0, 10)}.json`
    anchor.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '导出群聊失败'
  }
}

async function loadBackups(): Promise<void> {
  backupsLoading.value = true
  try {
    const page = await getHarnessGroupBackups()
    backups.value = page.items ?? []
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取归档备份失败'
  } finally {
    backupsLoading.value = false
  }
}

async function loadAuditLog(): Promise<void> {
  auditLogLoading.value = true
  try {
    const page = await getHarnessGroupAudit(50)
    auditLog.value = page.items ?? []
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取操作审计失败'
  } finally {
    auditLogLoading.value = false
  }
}

async function openStats(): Promise<void> {
  statsOpen.value = true
  void loadBackups()
  void loadAuditLog()
}

async function loadAutonomy(): Promise<void> {
  try {
    autonomy.value = await getCompanyAutonomy()
  } catch {
    // 自主运行是可选能力，读不到不影响群聊
  }
}

async function toggleAutonomy(): Promise<void> {
  autonomyBusy.value = true
  try {
    autonomy.value = await setCompanyAutonomy(autonomy.value?.enabled ? 'stop' : 'start')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '切换自主运行失败'
  } finally {
    autonomyBusy.value = false
  }
}

async function runAutonomyNow(): Promise<void> {
  autonomyBusy.value = true
  try {
    autonomy.value = await setCompanyAutonomy('run_now')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '触发自主任务失败'
  } finally {
    autonomyBusy.value = false
  }
}

async function saveRetention(): Promise<void> {
  retentionSaving.value = true
  retentionSettingNotice.value = ''
  try {
    const days = Math.max(0, Math.min(3650, Math.floor(Number(retentionDaysInput.value) || 0)))
    const keepLast = Math.max(0, Math.min(500, Math.floor(Number(retentionKeepInput.value) || 0)))
    const minutes = Math.max(1, Math.floor(Number(retentionIntervalMinInput.value) || 1))
    const result = await configureHarnessGroupRetention(days, keepLast, minutes * 60_000)
    retentionDaysInput.value = result.days
    retentionKeepInput.value = result.keep_last
    retentionIntervalMinInput.value = Math.round(result.interval_ms / 60_000)
    retentionSettingNotice.value = result.days
      ? `已保存：${result.days} 天前清理，保留最近 ${result.keep_last} 条，每 ${retentionIntervalMinInput.value} 分钟检查`
      : '已关闭自动 Retention'
    await Promise.all([loadGroup(), loadAuditLog()])
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '保存 Retention 配置失败'
  } finally {
    retentionSaving.value = false
  }
}

async function saveBackupKeep(): Promise<void> {
  backupKeepSaving.value = true
  backupKeepNotice.value = ''
  try {
    const keep = Math.max(0, Math.min(500, Math.floor(Number(backupKeepInput.value) || 0)))
    const result = await setHarnessGroupBackupKeep(keep)
    backupKeepInput.value = result.backup_keep
    backupKeepNotice.value = `已保存：最多保留 ${result.backup_keep} 个备份`
    await Promise.all([loadGroup(), loadBackups(), loadAuditLog()])
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '保存备份保留数量失败'
  } finally {
    backupKeepSaving.value = false
  }
}

function pickImport(): void {
  importInput.value?.click()
}

async function onImportFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  importNotice.value = ''
  try {
    const parsed = JSON.parse(await file.text()) as {
      format?: string
      messages?: Array<Record<string, unknown>>
    }
    if (parsed.format !== 'stock-classroom-group-chat/v1' || !Array.isArray(parsed.messages)) {
      throw new Error('不是有效的公司群聊归档文件')
    }
    if (
      !window.confirm(
        `导入 ${parsed.messages.length} 条消息到当前群聊？这是追加导入，不会覆盖现有消息。`,
      )
    ) {
      return
    }
    importBusy.value = true
    const result = await importHarnessGroupMessages(parsed.messages)
    importNotice.value = `已导入 ${result.imported} 条，跳过 ${result.skipped} 条，去重 ${result.duplicates ?? 0} 条`
    await Promise.all([loadMessages(), loadGroup(), loadAuditLog()])
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '导入归档失败'
  } finally {
    importBusy.value = false
  }
}

function auditItemDetail(item: HarnessGroupAuditItem): string {
  const parts: string[] = []
  if (typeof item.removed === 'number') parts.push(`删除 ${item.removed}`)
  if (typeof item.remaining === 'number') parts.push(`剩余 ${item.remaining}`)
  if (typeof item.restored === 'number') parts.push(`恢复 ${item.restored}`)
  if (typeof item.imported === 'number') parts.push(`导入 ${item.imported}`)
  if (typeof item.skipped === 'number' && item.skipped > 0) parts.push(`跳过 ${item.skipped}`)
  if (typeof item.backup === 'string' && item.backup) parts.push(item.backup)
  if (typeof item.safety_backup === 'string' && item.safety_backup) parts.push(`安全备份 ${item.safety_backup}`)
  return parts.join(' · ')
}

function auditActionLabel(action: string): string {
  return (
    {
      prune: '归档清理',
      restore: '备份恢复',
      backup_delete: '备份删除',
      backup_retention: '备份轮转',
      import: '归档导入',
    }[action] ?? action
  )
}

async function restoreBackup(backup: HarnessGroupBackup): Promise<void> {
  if (
    !window.confirm(
      `恢复归档 ${backup.name}（${backup.message_count} 条）？\n当前群消息会先写 before-restore 备份。`,
    )
  ) {
    return
  }
  restoringBackup.value = backup.name
  backupNotice.value = ''
  try {
    const result = await restoreHarnessGroupBackup(backup.name)
    backupNotice.value = `已恢复 ${result.restored} 条；当前消息安全备份 ${result.safety_backup}`
    await Promise.all([loadMessages(), loadGroup(), loadBackups()])
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '恢复归档失败'
  } finally {
    restoringBackup.value = ''
  }
}

async function deleteBackup(backup: HarnessGroupBackup): Promise<void> {
  if (!window.confirm(`删除归档备份 ${backup.name}？不可恢复。`)) return
  deletingBackup.value = backup.name
  backupNotice.value = ''
  try {
    await deleteHarnessGroupBackup(backup.name)
    backupNotice.value = `已删除备份 ${backup.name}`
    await loadBackups()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '删除备份失败'
  } finally {
    deletingBackup.value = ''
  }
}

async function pruneArchive(): Promise<void> {
  const days = Math.max(1, Math.floor(Number(pruneDays.value) || 30))
  const keep = Math.max(0, Math.min(500, Math.floor(Number(pruneKeep.value) || 0)))
  if (!window.confirm(`清理 ${days} 天前的群消息（保留最近 ${keep} 条）？会先写备份文件。`)) {
    return
  }
  pruning.value = true
  pruneNotice.value = ''
  try {
    const before = new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString()
    const result = await pruneHarnessGroup(before, keep)
    pruneNotice.value = `已清理 ${result.removed} 条，剩余 ${result.remaining} 条；备份 ${result.backup || '—'}`
    await loadMessages()
    await loadGroup()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '清理归档失败'
  } finally {
    pruning.value = false
  }
}

function pickReplay(): void {
  replayInput.value?.click()
}

async function onReplayFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  replayError.value = ''
  try {
    const parsed = JSON.parse(await file.text()) as {
      format?: string
      exported_at?: string
      messages?: HarnessGroupMessage[]
    }
    if (parsed.format !== 'stock-classroom-group-chat/v1' || !Array.isArray(parsed.messages)) {
      throw new Error('不是有效的公司群聊归档文件')
    }
    replayArchive.value = {
      exported_at: parsed.exported_at,
      messages: [...parsed.messages].sort((a, b) => a.seq - b.seq),
    }
    replayQuery.value = ''
    replayMember.value = ''
    replayTurn.value = ''
    replayOpen.value = true
  } catch (exc) {
    const message = exc instanceof Error ? exc.message : '读取回放文件失败'
    replayError.value = message
    error.value = message
  }
}

function replayKind(kind: HarnessGroupMessage['kind']): string {
  return (
    {
      user: '老板',
      agent: '员工/主管',
      task: '派活',
      audit: '审计',
      system: '系统',
      subagent: '子代理',
      final: '最终汇报',
    }[kind] ?? kind
  )
}

async function stop(): Promise<void> {
  try {
    await interruptHarnessGroup()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '停止失败'
  }
}

async function decide(item: HarnessApproval, approved: boolean): Promise<void> {
  try {
    await resolveHarnessApproval(item.approval_id, approved)
    approvals.value = approvals.value.filter((entry) => entry.approval_id !== item.approval_id)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '审批失败'
  }
}

function onEvent(event: HarnessEvent): void {
  switch (event.type) {
    case 'group_message':
      upsertMessage(event.message)
      delete streams.value[event.message.sender.id]
      void scrollToBottom()
      break
    case 'group_delta':
      streams.value = {
        ...streams.value,
        [event.member_id]: {
          member_id: event.member_id,
          member_name: event.member_name,
          text: event.text,
        },
      }
      void scrollToBottom()
      break
    case 'group_stream_end':
      delete streams.value[event.member_id]
      break
    case 'group_status':
      applyState({
        ...(group.value ?? { members: [], last_message_seq: lastSeq, turn: 0 }),
        status: event.status,
        turn: event.turn,
        active_member: event.active_member ?? '',
      })
      if (event.status === 'idle') streams.value = {}
      break
    case 'group_turn':
      void poll()
      break
    case 'group_error':
      error.value = event.message
      break
    case 'group_retention':
      retentionNotice.value = `自动归档清理 ${event.removed} 条，剩余 ${event.remaining} 条；备份 ${event.backup}`
      void Promise.all([loadMessages(), loadGroup()])
      break
    case 'approval_request':
      if (!approvals.value.some((item) => item.approval_id === event.approval_id)) {
        approvals.value = [...approvals.value, {
          approval_id: event.approval_id,
          call_id: event.call_id,
          name: event.name,
          arguments: event.arguments,
          reason: event.reason,
          at: event.at,
          ...(event.employee_id ? { employee_id: event.employee_id } : {}),
          ...(event.member_id ? { member_id: event.member_id } : {}),
        }]
      }
      break
    case 'approval_resolved':
      approvals.value = approvals.value.filter((item) => item.approval_id !== event.approval_id)
      break
    default:
      break
  }
}

function scheduleReconnect(): void {
  if (reconnectTimer !== null) return
  const delay = Math.min(30_000, 2_000 * 2 ** Math.min(reconnectAttempt, 4))
  reconnectAttempt += 1
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    connectStream()
  }, delay)
}

function connectStream(): void {
  closeStream?.()
  closeStream = openHarnessStream({
    onOpen: () => {
      connectionState.value = 'connected'
      reconnectAttempt = 0
      error.value = ''
      void poll()
    },
    onEvent,
    onError: () => {
      connectionState.value = 'reconnecting'
      error.value = '群聊事件流断开，正在自动重连并轮询补偿'
      closeStream?.()
      closeStream = null
      scheduleReconnect()
    },
  })
}

onMounted(async () => {
  try {
    await startHarness()
  } catch {
    // 已启动时忽略
  }
  await Promise.all([loadGroup(), loadMessages()])
  void loadAutonomy()
  void scrollToBottom()
  connectStream()
  pollTimer = window.setInterval(() => {
    if (!document.hidden) void poll()
  }, 6000)
  autonomyTimer = window.setInterval(() => {
    if (!document.hidden) void loadAutonomy()
  }, 10_000)
})

onBeforeUnmount(() => {
  closeStream?.()
  closeStream = null
  if (pollTimer !== null) window.clearInterval(pollTimer)
  if (autonomyTimer !== null) window.clearInterval(autonomyTimer)
  if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
})
</script>

<style scoped>
.gc {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg);
  color: var(--text);
}
.gc-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--border-soft);
  flex: none;
}
.gc-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.gc-title strong { font-size: 13px; color: var(--text); }
.gc-sub { color: var(--text-faint); font-size: 10.5px; }
.gc-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--text-faint); }
.gc-dot.is-running { background: #e5b567; animation: gc-pulse 1.2s infinite; }
.gc-actions { display: flex; align-items: center; gap: 8px; }
.gc-running { color: #e5b567; font-size: 10.5px; }
.gc-waiting { padding: 2px 7px; border: 1px solid color-mix(in srgb, #e5b567 40%, transparent); border-radius: 999px; color: #e5b567; font-size: 10px; background: rgb(229 181 103 / 8%); }
.gc-btn {
  padding: 3px 10px;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: transparent;
  color: var(--text-sub);
  font: inherit;
  font-size: 11px;
  text-decoration: none;
  cursor: pointer;
}
.gc-btn:hover { color: var(--text); border-color: var(--text-faint); }
.gc-autonomy-btn.is-live { color: var(--gold); border-color: rgb(200 169 107 / 40%); background: rgb(200 169 107 / 8%); }
.gc-autonomy-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 14px;
  border-bottom: 1px solid rgb(74 222 128 / 18%);
  background: rgb(74 222 128 / 5%);
  color: var(--text-sub);
  font-size: 10px;
}
.gc-autonomy-dot { width: 6px; height: 6px; border-radius: 50%; background: #4ade80; box-shadow: 0 0 0 3px rgb(74 222 128 / 12%); }
.gc-autonomy-error { overflow: hidden; max-width: 360px; color: #f87171; text-overflow: ellipsis; white-space: nowrap; }
.gc-autonomy-bar button { margin-left: 4px; padding: 2px 7px; border: 1px solid var(--border); border-radius: 5px; background: transparent; color: var(--text-faint); font: inherit; font-size: 9.5px; cursor: pointer; }
.gc-autonomy-bar button:last-child { margin-left: auto; }
.gc-autonomy-bar button:hover:not(:disabled) { color: var(--text); border-color: var(--text-faint); }
.gc-autonomy-bar button:disabled { opacity: .45; cursor: default; }
.gc-retention-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 6px 14px;
  border-bottom: 1px solid rgb(229 181 103 / 25%);
  background: rgb(229 181 103 / 8%);
  color: #e5b567;
  font-size: 10.5px;
}
.gc-retention-banner button { border: 0; background: transparent; color: inherit; font: inherit; cursor: pointer; }
.gc-body { flex: 1 1 auto; min-height: 0; display: flex; }
.gc-side {
  width: 218px;
  flex: none;
  overflow-y: auto;
  padding: 10px 9px;
  border-right: 1px solid var(--border-soft);
  background: var(--bg-panel);
}
.gc-side-label { padding: 2px 6px 8px; color: var(--text-faint); font-size: 10.5px; }
.gc-member {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 6px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-sub);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.gc-member:hover { background: var(--bg-raised); color: var(--text); }
.gc-member.is-active { background: var(--bg-raised); color: var(--text); }
.gc-member.is-supervisor .gc-member-name { color: var(--gold); }
.gc-member-avatar {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  flex: none;
  border-radius: 7px;
  background: var(--bg-raised);
  color: var(--text-sub);
  font-size: 11px;
}
.gc-member.is-supervisor .gc-member-avatar { color: var(--gold); }
.gc-member-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.gc-member-name { overflow: hidden; color: var(--text); font-size: 11.5px; text-overflow: ellipsis; white-space: nowrap; }
.gc-member-title { overflow: hidden; color: var(--text-faint); font-size: 9.5px; text-overflow: ellipsis; white-space: nowrap; }
.gc-member-go {
  flex: none;
  padding: 1px 4px;
  border-radius: 5px;
  color: var(--text-faint);
  font-size: 11px;
  opacity: 0.35;
  cursor: pointer;
}
.gc-member:hover .gc-member-go { opacity: 1; }
.gc-member-go:hover { color: var(--gold); background: var(--bg); }
.gc-member-live { color: #e5b567; font-size: 16px; line-height: 1; }
.gc-member-audit { margin-top: 1px; font-size: 8.5px; color: var(--text-faint); }
.gc-member-audit.is-pending { color: #e5b567; }
.gc-member-audit.is-pass { color: #4ade80; }
.gc-member-audit.is-fail { color: #f87171; }
.gc-side-note { margin-top: 14px; padding: 8px; border: 1px solid var(--border-soft); border-radius: 8px; color: var(--text-faint); font-size: 10px; line-height: 1.6; }
.gc-side-note strong { color: var(--text-sub); font-size: 10.5px; }
.gc-side-note p { margin: 4px 0 0; }
.gc-side-note code { color: var(--gold); font-family: var(--font-mono); }
.gc-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
.gc-scroll { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 20px 18px 8px; }
.gc-column { width: 100%; max-width: 820px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
.gc-empty { padding: 16vh 0 20px; text-align: center; color: var(--text-faint); }
.gc-empty-title { margin-bottom: 8px; color: var(--text); font-size: 15px; }
.gc-empty p { font-size: 12px; }
.gc-empty code { color: var(--gold); }
.gc-row { display: flex; gap: 10px; align-items: flex-start; }
.gc-row.is-user { flex-direction: row-reverse; }
.gc-avatar {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  flex: none;
  border-radius: 8px;
  background: var(--bg-raised);
  color: var(--text-sub);
  font-size: 11px;
}
.gc-avatar.is-supervisor { color: var(--gold); }
.gc-avatar.is-user { background: var(--gold); color: var(--on-gold); }
.gc-message { max-width: 76%; display: flex; flex-direction: column; gap: 4px; }
.gc-row.is-user .gc-message { align-items: flex-end; }
.gc-meta { display: flex; align-items: center; gap: 6px; color: var(--text-faint); font-size: 10px; }
.gc-name { color: var(--text-sub); font-size: 11px; }
.gc-badge { padding: 1px 5px; border: 1px solid var(--border-soft); border-radius: 999px; font-size: 9px; }
.gc-badge.is-supervisor { border-color: color-mix(in srgb, var(--gold) 40%, transparent); color: var(--gold); }
.gc-badge.is-employee { color: var(--text-sub); }
.gc-final-tag { padding: 1px 6px; border-radius: 999px; background: color-mix(in srgb, var(--gold) 12%, transparent); color: var(--gold); font-size: 9px; }
.gc-bubble {
  padding: 9px 13px;
  border: 1px solid var(--border-soft);
  border-radius: 14px;
  background: var(--bg-raised);
  color: var(--text);
  font-size: 13.5px;
  line-height: 1.68;
  word-break: break-word;
}
.gc-bubble.is-final { border-color: color-mix(in srgb, var(--gold) 35%, transparent); }
.gc-row.is-user .gc-bubble { background: var(--gold); color: var(--on-gold); border: 0; }
.gc-streaming-bubble { border-style: dashed; color: var(--text-sub); }
.gc-streaming-text { white-space: pre-wrap; word-break: break-word; }
.gc-caret { display: inline-block; width: 6px; height: 1em; margin-left: 2px; border-radius: 1px; background: var(--text-sub); vertical-align: -0.1em; animation: gc-caret 1s steps(2, start) infinite; }
.gc-typing { color: #e5b567; font-size: 9.5px; }
@keyframes gc-caret { 50% { opacity: 0; } }
.gc-markdown :deep(p) { margin: 0 0 0.6em; }
.gc-markdown :deep(p:last-child) { margin-bottom: 0; }
.gc-markdown :deep(pre) { margin: 6px 0; padding: 8px 10px; border-radius: 8px; background: var(--bg); overflow-x: auto; font-size: 11px; }
.gc-markdown :deep(code) { font-family: var(--font-mono); font-size: 0.9em; }
.gc-markdown :deep(a) { color: var(--info); }
.gc-markdown :deep(ul), .gc-markdown :deep(ol) { margin: 4px 0; padding-left: 1.4em; }
.gc-markdown :deep(img) { max-width: 100%; border-radius: 8px; }
.gc-reply-to { color: var(--text-faint); font-size: 9.5px; }
.gc-system {
  width: 100%;
  padding: 7px 10px;
  border: 1px dashed var(--border);
  border-radius: 9px;
  background: color-mix(in srgb, var(--bg-raised) 55%, transparent);
  color: var(--text-sub);
  font-size: 11px;
}
.gc-system.is-subagent { border-style: solid; border-color: color-mix(in srgb, var(--info) 25%, transparent); }
.gc-system.is-audit { border-style: solid; border-color: color-mix(in srgb, #4ade80 25%, transparent); }
.gc-system.is-audit-fail { border-color: color-mix(in srgb, #f87171 35%, transparent); }
.gc-audit-badge { margin-left: 6px; padding: 1px 6px; border-radius: 999px; background: color-mix(in srgb, #4ade80 16%, transparent); color: #4ade80; font-size: 9px; }
.gc-audit-badge.is-fail { background: color-mix(in srgb, #f87171 16%, transparent); color: #f87171; }
.gc-system-type { padding: 1px 6px; margin-right: 6px; border-radius: 4px; background: var(--bg-raised); color: var(--gold); font-size: 9.5px; }
.gc-subagent-status { margin-left: 6px; color: var(--text-faint); font-size: 9.5px; }
.gc-round { margin-left: 6px; color: var(--text-faint); font-size: 9.5px; }
.gc-system-sender { color: var(--text); }
.gc-system-mentions { margin-left: 4px; color: var(--gold); }
.gc-system-text { margin: 5px 0 0; color: var(--text-sub); font-family: var(--font-mono); font-size: 10.5px; white-space: pre-wrap; word-break: break-word; }
.gc-error { padding: 6px 10px; border: 1px solid rgb(248 113 113 / 30%); border-radius: 8px; color: #f0a3a3; font-size: 11px; }
.gc-loading { padding: 20px; color: var(--text-faint); font-size: 11px; text-align: center; }
.gc-approvals { padding: 0 18px 6px; }
.gc-approval { margin: 0 auto 6px; max-width: 820px; padding: 8px 10px; border: 1px solid rgb(229 181 103 / 35%); border-radius: 9px; background: rgb(229 181 103 / 8%); font-size: 11.5px; }
.gc-approval-head { color: #e5b567; font-weight: 600; }
.gc-approval-owner { color: var(--text-sub); font-weight: 400; font-size: 10px; }
.gc-approval-reason { margin-top: 3px; color: var(--text-sub); }
.gc-approval pre { max-height: 90px; overflow: auto; margin: 5px 0; color: var(--text-faint); font-size: 10px; }
.gc-approval-actions { display: flex; gap: 6px; }
.gc-approval-actions button { padding: 3px 9px; border: 1px solid var(--border); border-radius: 6px; background: transparent; color: var(--text-sub); font: inherit; font-size: 10.5px; cursor: pointer; }
.gc-approval-actions button.ghost { color: var(--text-faint); }
.gc-composer-wrap { flex: none; padding: 8px 18px 16px; }
.gc-composer {
  width: 100%;
  max-width: 820px;
  margin: 0 auto;
  padding: 9px 12px 8px;
  border: 1px solid var(--border);
  border-radius: 16px;
  background: var(--bg-raised);
}
.gc-composer textarea {
  width: 100%;
  min-height: 24px;
  max-height: 180px;
  resize: none;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: 13.5px;
  line-height: 1.6;
}
.gc-composer textarea::placeholder { color: var(--text-faint); }
.gc-composer-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--text-faint); font-size: 9.5px; }
.gc-send {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 8px;
  background: var(--gold);
  color: var(--on-gold);
  font-size: 13px;
  cursor: pointer;
}
.gc-send:disabled { opacity: 0.35; cursor: default; }
.gc-send.is-stop { background: #f9fafb; color: #151517; }
.gc-mention-chips { max-width: 820px; margin: 0 auto 6px; display: flex; flex-wrap: wrap; gap: 5px; }
.gc-mention-chip { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border: 1px solid color-mix(in srgb, var(--gold) 35%, transparent); border-radius: 999px; color: var(--gold); font-size: 10.5px; }
.gc-mention-chip button { border: 0; background: transparent; color: var(--text-faint); font: inherit; cursor: pointer; padding: 0; }
.gc-mention-popup { width: 100%; max-width: 820px; max-height: 260px; overflow-y: auto; margin: 0 auto 6px; padding: 5px; border: 1px solid var(--border); border-radius: 10px; background: var(--bg-panel); box-shadow: 0 12px 30px rgb(0 0 0 / 30%); }
.gc-mention-head { padding: 5px 8px; color: var(--text-faint); font-size: 10px; }
.gc-mention-item { display: flex; align-items: center; gap: 8px; width: 100%; padding: 6px 8px; border: 0; border-radius: 6px; background: transparent; color: var(--text-sub); font: inherit; font-size: 11.5px; text-align: left; cursor: pointer; }
.gc-mention-item:hover { background: var(--bg-raised); color: var(--text); }
.gc-mention-item small { color: var(--text-faint); font-size: 9.5px; }
.gc-mention-empty { padding: 8px; color: var(--text-faint); font-size: 11px; }
.gc-mask {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  justify-content: flex-end;
  background: rgb(0 0 0 / 40%);
}
.gc-stats-panel {
  width: min(760px, 96vw);
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--bg);
  border-left: 1px solid var(--border);
  box-shadow: -20px 0 50px rgb(0 0 0 / 35%);
}
.gc-audit-panel {
  width: min(560px, 94vw);
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--bg);
  border-left: 1px solid var(--border);
  box-shadow: -20px 0 50px rgb(0 0 0 / 35%);
}
.gc-audit-body { flex: 1 1 auto; overflow-y: auto; padding: 10px 12px; }
.gc-audit-row {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  width: 100%;
  margin-bottom: 6px;
  padding: 8px 9px;
  border: 1px solid color-mix(in srgb, #4ade80 22%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, #4ade80 5%, transparent);
  color: var(--text-sub);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.gc-audit-row:hover { background: color-mix(in srgb, #4ade80 9%, transparent); }
.gc-audit-row.is-fail { border-color: color-mix(in srgb, #f87171 26%, transparent); background: color-mix(in srgb, #f87171 5%, transparent); }
.gc-audit-row.is-fail:hover { background: color-mix(in srgb, #f87171 9%, transparent); }
.gc-audit-verdict { flex: none; padding: 1px 6px; border-radius: 999px; background: rgb(74 222 128 / 12%); color: #4ade80; font-size: 9.5px; }
.gc-audit-row.is-fail .gc-audit-verdict { background: rgb(248 113 113 / 12%); color: #f87171; }
.gc-audit-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.gc-audit-title { color: var(--text); font-size: 11.5px; }
.gc-audit-reason { overflow: hidden; color: var(--text-faint); font-size: 10.5px; line-height: 1.45; text-overflow: ellipsis; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.gc-audit-time { flex: none; color: var(--text-faint); font-size: 9.5px; }
.gc-audit-pager { display: flex; align-items: center; justify-content: center; gap: 10px; margin-top: 10px; color: var(--text-faint); font-size: 10px; }
.gc-replay-panel {
  width: min(760px, 96vw);
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--bg);
  border-left: 1px solid var(--border);
  box-shadow: -20px 0 50px rgb(0 0 0 / 35%);
}
.gc-replay-body { flex: 1 1 auto; overflow-y: auto; padding: 14px 16px; }
.gc-replay-controls { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }
.gc-replay-controls input, .gc-replay-controls select {
  padding: 5px 8px;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--bg-raised);
  color: var(--text);
  font: inherit;
  font-size: 11px;
}
.gc-replay-controls input { flex: 1 1 auto; min-width: 0; }
.gc-replay-controls input:focus, .gc-replay-controls select:focus { outline: none; border-color: var(--text-faint); }
.gc-replay-controls span { flex: none; color: var(--text-faint); font-size: 9.5px; }
.gc-replay-row { max-width: 82%; margin-bottom: 12px; padding: 8px 11px; border: 1px solid var(--border-soft); border-radius: 10px; background: var(--bg-raised); }
.gc-replay-row.is-user { margin-left: auto; border-color: color-mix(in srgb, var(--gold) 35%, transparent); }
.gc-replay-meta { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; color: var(--text-faint); font-size: 9.5px; }
.gc-replay-meta span:first-child { color: var(--text-sub); font-size: 11px; }
.gc-replay-kind { padding: 1px 5px; border: 1px solid var(--border-soft); border-radius: 999px; }
.gc-replay-text { margin-top: 4px; color: var(--text-sub); font-size: 12px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.gc-stats-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px;
  border-bottom: 1px solid var(--border-soft);
  font-size: 13px;
}
.gc-stats-body { flex: 1 1 auto; overflow-y: auto; padding: 14px 16px; }
.gc-stats-table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
.gc-stats-table th {
  padding: 7px 8px;
  border-bottom: 1px solid var(--border);
  color: var(--text-faint);
  font-weight: 500;
  text-align: right;
  white-space: nowrap;
}
.gc-stats-table th:first-child, .gc-stats-table td:first-child { text-align: left; }
.gc-stats-table td { padding: 7px 8px; border-bottom: 1px solid var(--border-soft); color: var(--text-sub); text-align: right; font-variant-numeric: tabular-nums; }
.gc-stats-table td.is-strong { color: var(--text); font-weight: 600; }
.gc-stats-table td.is-bad { color: #f87171; }
.gc-stats-name { display: block; color: var(--text); font-size: 12px; }
.gc-stats-table small { color: var(--text-faint); font-size: 9.5px; }
.gc-stats-table tfoot td { color: var(--text); font-weight: 600; border-top: 1px solid var(--border); }
.gc-stats-note { margin: 12px 0 0; color: var(--text-faint); font-size: 10px; line-height: 1.5; }
.gc-prune { margin-top: 22px; padding-top: 14px; border-top: 1px solid var(--border-soft); }
.gc-prune h4 { margin: 0 0 8px; color: var(--text-sub); font-size: 11.5px; font-weight: 600; }
.gc-prune-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; color: var(--text-faint); font-size: 10.5px; }
.gc-prune-row input {
  width: 58px;
  margin-left: 3px;
  padding: 4px 6px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--bg-raised);
  color: var(--text);
  font: inherit;
  font-size: 10.5px;
}
.gc-prune-row input:focus { outline: none; border-color: var(--text-faint); }
.gc-backup-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  margin-bottom: 5px;
  padding: 5px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 7px;
}
.gc-backup-row.is-busy { opacity: 0.65; }
.gc-backup-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 2px;
  border: 0;
  background: transparent;
  color: var(--text-sub);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.gc-backup-main:hover:not(:disabled) .gc-backup-name { color: var(--gold); }
.gc-backup-main:disabled { cursor: default; }
.gc-backup-delete {
  flex: none;
  padding: 2px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 5px;
  background: transparent;
  color: var(--text-faint);
  font: inherit;
  font-size: 9.5px;
  cursor: pointer;
}
.gc-backup-delete:hover:not(:disabled) { color: #f87171; border-color: rgb(248 113 113 / 35%); }
.gc-backup-delete:disabled { opacity: 0.5; cursor: default; }
.gc-backup-name { overflow: hidden; color: var(--text); font-size: 10.5px; font-family: var(--font-mono); text-overflow: ellipsis; white-space: nowrap; }
.gc-backup-meta { color: var(--text-faint); font-size: 9.5px; }
.gc-op-row { display: flex; align-items: baseline; gap: 7px; padding: 4px 0; border-bottom: 1px solid var(--border-soft); font-size: 10px; }
.gc-op-row:last-child { border-bottom: 0; }
.gc-op-action { flex: none; color: var(--text); }
.gc-op-detail { flex: 1 1 auto; min-width: 0; overflow: hidden; color: var(--text-faint); text-overflow: ellipsis; white-space: nowrap; }
.gc-op-time { flex: none; color: var(--text-faint); font-size: 9px; }
@keyframes gc-pulse { 50% { opacity: 0.35; } }
@media (max-width: 900px) {
  .gc-side { display: none; }
  .gc-scroll { padding: 16px 12px 6px; }
  .gc-composer-wrap { padding: 8px 12px 12px; }
  .gc-message { max-width: 88%; }
}
</style>
