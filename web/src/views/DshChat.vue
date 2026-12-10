<template>
  <div class="dsh" :class="{ 'is-embedded': embedded }">
    <aside v-if="!embedded" class="dsh-side">
      <div class="dsh-brand">
        <span class="mark">◈</span>
        <span class="brand-text">DeepSeek Harness</span>
        <span class="brand-tag">内置版</span>
      </div>

      <button class="new-chat" type="button" title="当前为单会话模式，点击聚焦输入" @click="focusComposer">
        <span>＋</span> 写消息
      </button>

      <div class="side-label">会话</div>
      <div class="session is-active">
        <span class="session-dot" />
        <span class="session-name">当前会话</span>
      </div>
      <div class="session is-muted">
        <span class="session-dot" />
        <span class="session-name">native-supervisor</span>
      </div>

      <div class="side-spacer" />
      <div class="side-foot">
        <router-link to="/company">← 返回公司版</router-link>
        <span>v0.1 · native</span>
      </div>
    </aside>

    <aside v-if="sessionsOpen" class="dsh-sessions">
      <header class="sessions-head">
        <strong>会话</strong>
        <button class="session-mini sessions-close" type="button" title="收起会话栏" @click="sessionsOpen = false">
          ‹
        </button>
      </header>
      <button class="session-new" type="button" :disabled="switchingSession" @click="newSession">
        ＋ 新对话
      </button>
      <input
        v-model="sessionQuery"
        class="session-search"
        type="search"
        placeholder="搜索会话…"
      />
      <div class="sessions-list">
        <div
          v-for="item in filteredSessions"
          :key="item.id"
          class="session-row"
          :class="{ 'is-active': item.id === currentSession }"
        >
          <template v-if="renamingId === item.id">
            <input
              v-model="renameText"
              class="session-rename-input"
              maxlength="40"
              @keydown.enter.prevent="submitRename(item)"
              @keydown.esc.prevent="renamingId = ''"
            />
            <button class="session-mini" type="button" title="保存" @click="submitRename(item)">✓</button>
          </template>
          <template v-else>
            <button class="session-item" type="button" @click="switchSession(item.id)">
              <span class="session-name">{{ sessionLabel(item.id) }}</span>
              <small>{{ item.message_count }} 条</small>
            </button>
            <button class="session-mini" type="button" title="重命名" @click="startRename(item)">✎</button>
            <button class="session-mini is-danger" type="button" title="删除" @click="removeSession(item)">×</button>
          </template>
        </div>
        <div v-if="!filteredSessions.length" class="session-empty">无匹配会话</div>
      </div>
    </aside>

    <main class="dsh-main">
      <div
        v-if="modelMenuOpen || companyMenuOpen"
        class="menu-backdrop"
        @click="modelMenuOpen = false; companyMenuOpen = false"
      />
      <header class="dsh-top">
        <div class="top-model">
          <span class="live-dot" :class="`is-${state.status}`" />
          <div class="model-switch">
            <button class="model-btn" type="button" @click="modelMenuOpen = !modelMenuOpen">
              {{ state.model || 'deepseek-flash' }} <span class="chev">⌄</span>
            </button>
            <div v-if="modelMenuOpen" class="model-menu" @click.stop>
              <button
                v-for="item in modelOptions"
                :key="item"
                type="button"
                class="model-item"
                :class="{ 'is-active': item === state.model }"
                :disabled="changingModel"
                @click="selectModel(item)"
              >
                {{ item }}
              </button>
            </div>
          </div>
          <span class="sep">/</span>
          <span class="muted">DeepSeek Harness</span>
          <span v-if="usageLabel" class="top-usage">{{ usageLabel }}</span>
          <span
            v-if="contextInfo"
            class="ctx-pill"
            :title="contextLabel"
            @click="openSettings"
          >
            <span class="ctx-bar"><i :style="{ width: `${contextPercent}%` }" /></span>
            {{ contextPercent }}%
          </span>
        </div>
        <div class="top-actions">
          <div class="session-switch company-switch">
            <button class="top-btn" type="button" @click="companyMenuOpen = !companyMenuOpen">
              公司
            </button>
            <div v-if="companyMenuOpen" class="session-menu" @click.stop>
              <router-link
                v-for="item in companyNav"
                :key="item.tab"
                class="session-item company-link"
                :to="{ path: '/company', query: { tab: item.tab } }"
                @click="companyMenuOpen = false"
              >
                {{ item.label }}
              </router-link>
            </div>
          </div>
          <div class="session-switch">
            <button
              class="top-btn session-btn"
              type="button"
              :title="sessionsOpen ? '收起会话栏' : '展开会话栏'"
              @click="sessionsOpen = !sessionsOpen"
            >
              会话
              <span class="chev">{{ sessionsOpen ? '‹' : '›' }}</span>
            </button>
          </div>
          <button class="top-btn task-btn" type="button" title="后台任务 / 子智能体" @click="openTasks">
            任务
            <span v-if="runningTasks.length" class="task-badge">{{ runningTasks.length }}</span>
          </button>
          <button class="top-btn" type="button" title="设置" @click="openSettings">⚙</button>
          <span class="top-status">{{ statusLabel }}</span>
          <button v-if="state.status === 'running'" class="top-btn" type="button" @click="interrupt">
            停止
          </button>
          <button class="top-btn" type="button" @click="refresh">刷新</button>
        </div>
      </header>

      <p v-if="error" class="dsh-error">{{ error }}</p>

      <div ref="scrollRef" class="dsh-scroll" @scroll="onScroll">
        <div class="dsh-column">
          <button
            v-if="hasOlder"
            class="older-btn"
            type="button"
            :disabled="loadingOlder"
            @click="loadOlder"
          >
            {{ loadingOlder ? '加载中…' : '加载更早消息' }}
          </button>
          <div v-if="messages.length === 0 && !streaming" class="dsh-hero">
            <h1>有什么可以帮你？</h1>
            <p>DeepSeek Harness · 公司对话（原生引擎）</p>
            <div class="hero-chips">
              <button v-for="item in suggestions" :key="item" type="button" @click="draft = item; focusComposer()">
                {{ item }}
              </button>
            </div>
          </div>

          <template v-for="turn in turns" :key="turn.key">
            <section class="turn" :class="{ 'is-collapsed': isTurnCollapsed(turn.key) }">
              <header class="turn-head">
                <span class="turn-label">回合 {{ turn.index + 1 }}</span>
                <button class="turn-toggle" type="button" @click="toggleTurn(turn.key)">
                  {{ isTurnCollapsed(turn.key) ? '展开' : '折叠' }}
                </button>
              </header>
              <div
                v-if="isTurnCollapsed(turn.key)"
                class="turn-summary"
                @click="toggleTurn(turn.key)"
              >
                {{ turn.preview || '（无摘要）' }}
              </div>
              <template v-else>
                <template v-for="group in turn.groups" :key="group.key">
                  <template v-if="group.kind === 'message'">
                    <div v-if="group.item.role === 'user'" class="msg-user">
                <div v-if="editingKey === group.item.key" class="edit-box">
                  <textarea
                    v-model="editText"
                    rows="2"
                    maxlength="8000"
                    @keydown.ctrl.enter.prevent="submitEdit(group.item)"
                    @keydown.esc.prevent="cancelEdit"
                  />
                  <div class="edit-actions">
                    <button type="button" :disabled="branching" @click="submitEdit(group.item)">
                      {{ branching ? '处理中…' : '保存并重发' }}
                    </button>
                    <button type="button" class="ghost" @click="cancelEdit">取消</button>
                  </div>
                </div>
                <template v-else>
                  <div v-if="group.item.attachments?.length" class="msg-attachments">
                    <template v-for="att in group.item.attachments" :key="att.id">
                      <img
                        v-if="att.kind === 'image'"
                        class="msg-image"
                        :src="harnessAttachmentUrl(att.id)"
                        :alt="att.name"
                      />
                      <a v-else class="msg-file" :href="harnessAttachmentUrl(att.id)" target="_blank" rel="noreferrer">
                        {{ att.name }}
                      </a>
                    </template>
                  </div>
                  <div class="user-bubble">{{ group.item.text }}</div>
                  <div class="msg-actions">
                    <button type="button" title="编辑" aria-label="编辑" :disabled="branching" @click="startEdit(group.item)">✎</button>
                  </div>
                </template>
              </div>
              <div v-else class="msg-assistant">
                <details v-if="group.item.reasoning" class="reasoning msg-reasoning">
                  <summary>思考过程</summary>
                  <div class="reasoning-body">{{ group.item.reasoning }}</div>
                </details>
                <div class="assistant-body" v-html="renderMarkdown(group.item.text)" />
                <div class="msg-meta">
                  <span v-if="messageDuration(group.item)">用时 {{ messageDuration(group.item) }}</span>
                  <span v-if="group.item.usage?.totalTokens">
                    {{ group.item.usage.inputTokens }} in / {{ group.item.usage.outputTokens }} out
                  </span>
                </div>
                <div class="msg-actions">
                  <button type="button" title="复制" aria-label="复制" @click="copy(group.item.text)">⧉</button>
                  <button
                    v-if="group.item.key === lastAssistantKey"
                    type="button"
                    title="重新生成"
                    aria-label="重新生成"
                    :disabled="branching"
                    @click="regenerate"
                  >
                    {{ branching ? '…' : '↻' }}
                  </button>
                </div>
              </div>
            </template>
            <details v-else class="tool-group" open>
              <summary>
                <span
                  class="tool-status-dot"
                  :class="group.items.some((tool) => tool.status === 'pending') ? 'is-running' : 'is-done'"
                />
                <span class="tool-glyph">⌘</span>
                工具调用
                <span class="tool-count">×{{ group.items.length }}</span>
                <span class="tool-group-state">{{
                  group.items.some((tool) => tool.status === 'pending') ? '运行中' : '完成'
                }}</span>
              </summary>
              <details
                v-for="(tool, toolIndex) in group.items"
                :key="tool.key"
                class="tool-card"
                :class="{ 'is-error': tool.isError }"
              >
                <summary>
                  <span class="tool-step">{{ toolIndex + 1 }}</span>
                  <span
                    class="tool-status-dot"
                    :class="tool.status === 'pending' ? 'is-running' : tool.isError ? 'is-error' : 'is-done'"
                  />
                  <span class="tool-name">{{ tool.name }}</span>
                  <span class="tool-args">{{ tool.arguments }}</span>
                  <span class="tool-state">{{ tool.status === 'pending' ? '运行中…' : tool.isError ? '失败' : '完成' }}</span>
                  <span v-if="tool.durationMs" class="tool-duration">{{ formatDuration(tool.durationMs) }}</span>
                </summary>
                <pre>{{ tool.output }}</pre>
              </details>
            </details>
                </template>
              </template>
            </section>
          </template>

          <div v-if="approvals.length" class="approval-stack">
            <div v-for="item in approvals" :key="item.approval_id" class="approval-card">
              <div class="approval-title"><span class="approval-dot" /> 需要确认：{{ item.name }}</div>
              <div class="approval-reason">{{ item.reason }}</div>
              <pre>{{ item.arguments }}</pre>
              <div class="approval-actions">
                <button type="button" @click="decide(item, true)">批准</button>
                <button type="button" class="ghost" @click="decide(item, false)">拒绝</button>
              </div>
            </div>
          </div>

          <details v-if="reasoning" class="reasoning" :open="Boolean(streaming)">
            <summary>思考过程</summary>
            <div class="reasoning-body">{{ reasoning }}</div>
          </details>

          <div v-if="streaming" class="msg-assistant is-streaming">
            <div class="assistant-body">{{ streamingText }}<span class="caret" /></div>
          </div>

          <div v-if="turns.length > 1" class="turn-nav">
            <button type="button" @click="jumpTurn(-1)">↑ 上一回合</button>
            <span>{{ turns.length }} 回合</span>
            <button type="button" @click="jumpTurn(1)">下一回合 ↓</button>
          </div>

          <button
            v-if="!atBottom"
            class="scroll-bottom"
            type="button"
            title="回到底部"
            @click="scrollToBottom"
          >
            ↓
          </button>
        </div>
      </div>

      <div class="dsh-composer-wrap">
        <div v-if="fileOpen" class="file-popup">
          <div class="file-popup-head">
            <span>@ 引用文件</span>
            <span v-if="fileLoading" class="muted">搜索中…</span>
          </div>
          <button
            v-for="item in fileResults"
            :key="item.path"
            type="button"
            class="file-item"
            @click="selectFile(item)"
          >
            <span class="file-path">{{ item.path }}</span>
            <small>{{ (item.size / 1024).toFixed(1) }} KB</small>
          </button>
          <div v-if="!fileLoading && !fileResults.length" class="file-empty">无匹配文件</div>
        </div>
        <div v-if="slashOpen" class="slash-hints">
          <button
            v-for="item in slashCommands"
            :key="item.cmd"
            type="button"
            class="slash-item"
            @click="runSlash(item.cmd)"
          >
            <code>{{ item.cmd }}</code>
            <span>{{ item.desc }}</span>
          </button>
        </div>
        <div v-if="fileRefs.length" class="attach-chips">
          <span v-for="path in fileRefs" :key="path" class="attach-chip is-file">
            <span class="file-ref-label">@ {{ path }}</span>
            <button type="button" title="移除引用" @click="removeFileRef(path)">×</button>
          </span>
        </div>
        <div
          v-if="attachments.some((item) => item.kind === 'image') && !canUseVision"
          class="vision-warning"
        >
          当前模型不支持图像理解，请切换到 deepseek-flash
        </div>
        <div v-if="attachments.length" class="attach-chips">
          <span v-for="item in attachments" :key="item.id" class="attach-chip">
            <img
              v-if="item.kind === 'image'"
              class="attach-thumb"
              :src="harnessAttachmentUrl(item.id)"
              :alt="item.name"
            />
            <a :href="harnessAttachmentUrl(item.id)" target="_blank" rel="noreferrer">{{ item.name }}</a>
            <button type="button" @click="removeAttachment(item.id)">×</button>
          </span>
        </div>
        <div class="dsh-composer">
          <input ref="fileInput" type="file" multiple hidden @change="onFilesPicked" />
          <textarea
            ref="inputRef"
            v-model="draft"
            rows="1"
            maxlength="8000"
            placeholder="给 DeepSeek Harness 发送消息"
            @input="onDraftInput"
            @keydown="onKeydown"
          />
          <div class="composer-bar">
            <div class="composer-left">
              <button class="attach-btn" type="button" :disabled="uploading" @click="pickFiles">
                {{ uploading ? '上传中…' : '＋ 附件' }}
              </button>
              <span class="composer-hint">Enter 发送 · Shift+Enter 换行</span>
            </div>
            <button
              class="send-btn"
              :class="{ 'is-stop': state.status === 'running' }"
              type="button"
              :disabled="state.status !== 'running' && !canSend"
              @click="state.status === 'running' ? interrupt() : send()"
            >
              {{ state.status === 'running' ? '■' : sending ? '…' : '↑' }}
            </button>
          </div>
        </div>
      </div>
    </main>

    <div v-if="settingsOpen" class="settings-mask" @click.self="settingsOpen = false">
      <aside class="settings-panel">
        <header class="settings-head">
          <strong>设置</strong>
          <button class="top-btn" type="button" @click="settingsOpen = false">关闭</button>
        </header>
        <div class="settings-body">
          <section class="settings-section">
            <h3>外观主题</h3>
            <div class="theme-grid">
              <button
                v-for="theme in THEMES"
                :key="theme.key"
                type="button"
                class="theme-card"
                :class="{ 'is-active': app.theme === theme.key }"
                @click="chooseTheme(theme.key)"
              >
                <span class="theme-swatch">
                  <i v-for="(color, index) in theme.swatch" :key="index" :style="{ background: color }" />
                </span>
                <span class="theme-label">{{ theme.label }}</span>
                <small>{{ theme.hint }}</small>
              </button>
            </div>
          </section>

          <section class="settings-section">
            <h3>界面密度 / 圆角 / 动效</h3>
            <div class="settings-row">
              <label>密度</label>
              <div class="seg">
                <button
                  v-for="item in DENSITIES"
                  :key="item.key"
                  type="button"
                  :class="{ 'is-active': app.density === item.key }"
                  @click="app.setDensity(item.key)"
                >{{ item.label }}</button>
              </div>
            </div>
            <div class="settings-row">
              <label>圆角</label>
              <div class="seg">
                <button
                  v-for="item in RADII"
                  :key="item.key"
                  type="button"
                  :class="{ 'is-active': app.radius === item.key }"
                  @click="app.setRadius(item.key)"
                >{{ item.label }}</button>
              </div>
            </div>
            <div class="settings-row">
              <label>动效</label>
              <div class="seg">
                <button
                  v-for="item in MOTIONS"
                  :key="item.key"
                  type="button"
                  :class="{ 'is-active': app.motion === item.key }"
                  @click="app.setMotion(item.key)"
                >{{ item.label }}</button>
              </div>
            </div>
            <div class="settings-row">
              <label>背景</label>
              <div class="seg">
                <button
                  v-for="item in BACKDROPS"
                  :key="item.key"
                  type="button"
                  :class="{ 'is-active': app.backdrop === item.key }"
                  @click="app.setBackdrop(item.key)"
                >{{ item.label }}</button>
              </div>
            </div>
          </section>

          <section class="settings-section">
            <h3>模型</h3>
            <div class="seg seg--wide">
              <button
                v-for="item in modelOptions"
                :key="item"
                type="button"
                :class="{ 'is-active': state.model === item }"
                :disabled="changingModel"
                @click="selectModel(item); settingsOpen = false"
              >{{ item }}</button>
            </div>
          </section>

          <section class="settings-section">
            <h3>思考强度</h3>
            <div class="seg">
              <button
                v-for="item in reasoningOptions"
                :key="item.key"
                type="button"
                :class="{ 'is-active': reasoningEffort === item.key }"
                :disabled="reasoningSaving"
                @click="chooseReasoning(item.key)"
              >
                {{ item.label }}
              </button>
            </div>
            <p class="settings-hint">当前：{{ reasoningLabel }}。透传 reasoning_effort，模型不支持时自动忽略。</p>
          </section>

          <section class="settings-section">
            <h3>会话数据</h3>
            <div class="seg">
              <button type="button" @click="exportCurrentSession">导出当前会话</button>
              <button type="button" @click="pickImport">导入会话</button>
            </div>
            <input ref="importInput" type="file" accept=".json,application/json" hidden @change="onImportPicked" />
          </section>

          <section class="settings-section">
            <h3>工具权限（{{ permissions?.preset || '—' }}）</h3>
            <div class="perm-summary">
              共 {{ permissionStats.total }} 个工具 · 只读 {{ permissionStats.readonly }} · 需审批
              {{ permissionStats.approval }}
            </div>
            <input v-model="permQuery" class="session-search" type="search" placeholder="筛选工具…" />
            <div class="perm-list">
              <div
                v-for="tool in permissionTools"
                :key="tool.name"
                class="perm-row"
                :class="{ 'needs-approval': tool.requiresApproval }"
              >
                <span class="perm-name">{{ tool.name }}</span>
                <span class="perm-badge">{{ tool.requiresApproval ? '需审批' : '只读' }}</span>
              </div>
              <div v-if="!permissionTools.length" class="session-empty">无匹配工具</div>
            </div>
          </section>

          <section class="settings-section">
            <h3>引擎 / 上下文</h3>
            <div class="ctx-meter" :title="contextLabel">
              <i :style="{ width: `${contextPercent}%` }" />
            </div>
            <p class="settings-hint">{{ contextLabel }}</p>
            <dl class="settings-kv">
              <dt>状态</dt><dd>{{ statusLabel }}</dd>
              <dt>会话</dt><dd>{{ currentSession || '—' }}</dd>
              <dt>模型</dt><dd>{{ state.model || '—' }}</dd>
              <dt>思考强度</dt><dd>{{ reasoningLabel }}</dd>
              <dt>工具数</dt><dd>{{ state.tools?.length ?? 0 }}</dd>
              <dt>消息</dt><dd>{{ stats?.stats.messages ?? state.messageCount ?? 0 }} 条（用户 {{ stats?.stats.user_messages ?? 0 }} / 助手 {{ stats?.stats.assistant_messages ?? 0 }}）</dd>
              <dt>工具调用</dt><dd>{{ stats?.stats.tool_calls ?? 0 }} 次（失败 {{ stats?.stats.tool_errors ?? 0 }}）</dd>
              <dt>会话跨度</dt><dd>{{ stats ? formatDuration(stats.stats.duration_ms) || '—' : '—' }}</dd>
              <dt>Token</dt><dd>{{ stats ? `${stats.usage.inputTokens} in / ${stats.usage.outputTokens} out` : '—' }}</dd>
              <dt>账号余额</dt><dd>{{ providerLoading ? '读取中…' : balanceLabel || '—' }}</dd>
              <dt>模型能力</dt>
              <dd>
                {{ canUseVision ? '文本 + 图像' : '纯文本' }}
                <template v-if="currentProviderModel?.context_window">
                  · 窗口 {{ currentProviderModel.context_window.toLocaleString() }}
                </template>
              </dd>
            </dl>
            <button class="top-btn" type="button" @click="refresh">刷新引擎状态</button>
            <button class="top-btn" type="button" @click="shortcutsOpen = true">键盘快捷键</button>
          </section>
        </div>
      </aside>
    </div>

    <div v-if="tasksOpen" class="settings-mask" @click.self="tasksOpen = false">
      <aside class="task-panel">
        <header class="settings-head">
          <strong>后台任务 · 子智能体</strong>
          <button class="top-btn" type="button" @click="tasksOpen = false">关闭</button>
        </header>
        <div class="task-agents">
          <button
            type="button"
            class="agent-chip"
            :class="{ 'is-active': !selectedDept }"
            @click="selectedDept = ''"
          >全部</button>
          <button
            v-for="dept in departments"
            :key="dept.id"
            type="button"
            class="agent-chip"
            :class="{ 'is-active': selectedDept === dept.id }"
            @click="selectedDept = selectedDept === dept.id ? '' : dept.id"
          >
            {{ dept.name }}
            <span v-if="deptRunning(dept.id)" class="agent-running">{{ deptRunning(dept.id) }}</span>
          </button>
        </div>
        <div class="task-body">
          <div class="task-list">
            <button
              v-for="task in visibleTasks"
              :key="task.id"
              type="button"
              class="task-row"
              :class="{ 'is-active': taskDetail?.task.id === task.id }"
              @click="openTaskDetail(task)"
            >
              <span class="task-dot" :class="`is-${task.status}`" />
              <span class="task-main">
                <span class="task-title">{{ task.title }}</span>
                <small>{{ task.department_name }} · {{ taskStatusLabel(task.status) }} · {{ formatClock(task.created_at) }}</small>
              </span>
              <span v-if="task.status === 'running'" class="task-live">运行中</span>
            </button>
            <div v-if="!tasks.length" class="session-empty">暂无后台任务</div>
          </div>
          <div v-if="taskDetail" class="task-detail">
            <div class="task-detail-head">
              <strong>{{ taskDetail.task.title }}</strong>
              <span>
                {{ taskStatusLabel(taskDetail.task.status) }} · {{ formatClock(taskDetail.task.created_at) }}
              </span>
            </div>
            <button
              v-if="taskDetail.task.status === 'running'"
              class="top-btn"
              type="button"
              @click="cancelTask(taskDetail.task)"
            >取消任务</button>
            <div v-if="taskDetailLoading" class="settings-hint">加载中…</div>
            <div class="task-events">
              <div v-for="event in taskDetail.events" :key="event.seq" class="task-event">
                <span class="task-event-type">{{ event.type }}<template v-if="event.name"> · {{ event.name }}</template></span>
                <div v-if="event.text" class="task-event-text">{{ event.text }}</div>
                <pre v-else-if="event.arguments || event.output">{{ event.arguments || event.output }}</pre>
              </div>
              <div v-if="!taskDetail.events.length" class="session-empty">暂无事件</div>
            </div>
            <div v-if="taskDetail.task.result" class="task-result">{{ taskDetail.task.result }}</div>
            <div v-if="taskDetail.task.error" class="task-error">{{ taskDetail.task.error }}</div>
          </div>
        </div>
      </aside>
    </div>

    <div v-if="shortcutsOpen" class="settings-mask" @click.self="shortcutsOpen = false">
      <div class="shortcut-panel">
        <header class="settings-head">
          <strong>键盘快捷键</strong>
          <button class="top-btn" type="button" @click="shortcutsOpen = false">关闭</button>
        </header>
        <div class="shortcut-list">
          <div v-for="item in shortcuts" :key="item.keys" class="shortcut-row">
            <kbd>{{ item.keys }}</kbd>
            <span>{{ item.desc }}</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  BACKDROPS,
  DENSITIES,
  MOTIONS,
  RADII,
  THEMES,
  type ThemeKey,
} from '@/lib/appearance'
import { useAppStore } from '@/stores/app'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import python from 'highlight.js/lib/languages/python'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import 'highlight.js/styles/github-dark.css'
import { marked } from 'marked'

hljs.registerLanguage('bash', bash)
hljs.registerLanguage('css', css)
hljs.registerLanguage('javascript', javascript)
hljs.registerLanguage('js', javascript)
hljs.registerLanguage('json', json)
hljs.registerLanguage('python', python)
hljs.registerLanguage('py', python)
hljs.registerLanguage('sql', sql)
hljs.registerLanguage('typescript', typescript)
hljs.registerLanguage('ts', typescript)
hljs.registerLanguage('xml', xml)
hljs.registerLanguage('html', xml)
import {
  branchHarnessSession,
  cancelHarnessTask,
  deleteHarnessSession,
  exportHarnessSession,
  getHarnessMessages,
  getHarnessModel,
  getHarnessPermissions,
  getHarnessSessions,
  getHarnessState,
  getHarnessStats,
  getHarnessTaskDetail,
  getHarnessTasks,
  getProviderBalance,
  getProviderModels,
  harnessAttachmentUrl,
  importHarnessSession,
  interruptHarness,
  newHarnessSession,
  openHarnessStream,
  renameHarnessSession,
  resolveHarnessApproval,
  searchHarnessFiles,
  sendHarnessMessage,
  setHarnessModel,
  setHarnessReasoning,
  startHarness,
  switchHarnessSession,
  uploadHarnessAttachment,
  type HarnessApproval,
  type HarnessAttachment,
  type HarnessEvent,
  type HarnessDepartment,
  type HarnessFileItem,
  type HarnessMessage,
  type HarnessPermissions,
  type HarnessProviderBalance,
  type HarnessProviderModel,
  type HarnessSession,
  type HarnessState,
  type HarnessStats,
  type HarnessTask,
  type HarnessTaskDetail,
  type HarnessUsage,
} from '@/api/harness'

defineProps<{ embedded?: boolean }>()

interface TimelineMessage {
  kind: 'message'
  key: string
  seq: number
  role: 'user' | 'assistant'
  text: string
  at?: string
  reasoning?: string
  durationMs?: number
  usage?: HarnessUsage
  attachments?: HarnessAttachment[]
}

interface TimelineTool {
  kind: 'tool'
  key: string
  callId: string
  name: string
  arguments: string
  output: string
  isError: boolean
  status: 'pending' | 'done'
  startedAt?: number
  durationMs?: number
}

type TimelineItem = TimelineMessage | TimelineTool

type TimelineGroup =
  | { kind: 'message'; key: string; item: TimelineMessage }
  | { kind: 'tools'; key: string; items: TimelineTool[] }

const app = useAppStore()
const settingsOpen = ref(false)
const shortcutsOpen = ref(false)
const companyMenuOpen = ref(false)
const companyNav = [
  { tab: 'overview', label: '总览' },
  { tab: 'research', label: '研究流水线' },
  { tab: 'trading', label: '交易台' },
  { tab: 'risk', label: '风控' },
  { tab: 'audit', label: '审计' },
  { tab: 'settings', label: '公司设置' },
]
const shortcuts = [
  { keys: 'Ctrl / ⌘ + K', desc: '聚焦输入框' },
  { keys: 'Ctrl / ⌘ + N', desc: '新建会话' },
  { keys: 'Ctrl / ⌘ + /', desc: '快捷键帮助' },
  { keys: 'Enter', desc: '发送消息' },
  { keys: 'Shift + Enter', desc: '输入换行' },
  { keys: 'Ctrl + Enter', desc: '编辑消息时保存并重发' },
  { keys: 'Esc', desc: '关闭菜单/设置，取消编辑' },
]
const permissions = ref<HarnessPermissions | null>(null)
const stats = ref<HarnessStats | null>(null)
const providerModels = ref<HarnessProviderModel[]>([])
const providerBalance = ref<HarnessProviderBalance | null>(null)
const providerLoading = ref(false)
const tasks = ref<HarnessTask[]>([])
const departments = ref<HarnessDepartment[]>([])
const selectedDept = ref('')
const tasksOpen = ref(false)
const taskDetail = ref<HarnessTaskDetail | null>(null)
const taskDetailLoading = ref(false)
const reasoningEffort = ref<'auto' | 'off' | 'low' | 'high' | 'max'>('auto')
const reasoningSaving = ref(false)
let tasksTimer: number | null = null
const permQuery = ref('')
const permissionTools = computed(() => {
  const query = permQuery.value.trim().toLowerCase()
  const tools = permissions.value?.tools ?? []
  if (!query) return tools
  return tools.filter(
    (tool) => tool.name.toLowerCase().includes(query) || tool.description.toLowerCase().includes(query),
  )
})
const permissionStats = computed(() => {
  const tools = permissions.value?.tools ?? []
  const approval = tools.filter((tool) => tool.requiresApproval).length
  return { total: tools.length, approval, readonly: tools.length - approval }
})
const state = ref<HarnessState>({ status: 'stopped' })
const messages = ref<HarnessMessage[]>([])
const timeline = ref<TimelineItem[]>([])
const editingKey = ref('')
const editText = ref('')
const branching = ref(false)
const lastAssistantKey = computed(() => {
  for (let i = timeline.value.length - 1; i >= 0; i -= 1) {
    const item = timeline.value[i]
    if (item.kind === 'message' && item.role === 'assistant' && item.seq > 0) return item.key
  }
  return ''
})
interface TurnGroup {
  key: string
  index: number
  groups: TimelineGroup[]
  preview: string
}

const collapsedTurns = ref<string[]>([])
const turns = computed<TurnGroup[]>(() => {
  const out: TurnGroup[] = []
  for (const group of timelineGroups.value) {
    const startsTurn = group.kind === 'message' && group.item.role === 'user'
    if (startsTurn || out.length === 0) {
      out.push({
        key: `turn-${group.key}`,
        index: out.length,
        groups: [],
        preview: '',
      })
    }
    const current = out[out.length - 1]
    current.groups.push(group)
    if (group.kind === 'message' && group.item.role === 'user') {
      current.preview = group.item.text.replace(/\s+/g, ' ').slice(0, 140)
    }
  }
  for (const turn of out) {
    if (turn.preview) continue
    const lastMessage = [...turn.groups]
      .reverse()
      .find((group) => group.kind === 'message')
    if (lastMessage?.kind === 'message') {
      turn.preview = lastMessage.item.text.replace(/\s+/g, ' ').slice(0, 140)
    }
  }
  return out
})

function isTurnCollapsed(key: string): boolean {
  return collapsedTurns.value.includes(key)
}

function toggleTurn(key: string): void {
  collapsedTurns.value = isTurnCollapsed(key)
    ? collapsedTurns.value.filter((item) => item !== key)
    : [...collapsedTurns.value, key]
}

function jumpTurn(delta: number): void {
  const root = scrollRef.value
  if (!root) return
  const nodes = Array.from(root.querySelectorAll<HTMLElement>('.turn'))
  if (nodes.length === 0) return
  const top = root.scrollTop
  let currentIndex = 0
  for (let i = 0; i < nodes.length; i += 1) {
    if (nodes[i].offsetTop <= top + 60) currentIndex = i
  }
  const target = Math.min(nodes.length - 1, Math.max(0, currentIndex + delta))
  nodes[target].scrollIntoView({ behavior: 'smooth', block: 'start' })
}

const timelineGroups = computed<TimelineGroup[]>(() => {
  const groups: TimelineGroup[] = []
  for (const item of timeline.value) {
    if (item.kind === 'message') {
      groups.push({ kind: 'message', key: item.key, item })
      continue
    }
    const last = groups[groups.length - 1]
    if (last?.kind === 'tools') {
      last.items.push(item)
    } else {
      groups.push({ kind: 'tools', key: `tools-${item.key}`, items: [item] })
    }
  }
  return groups
})
const streaming = ref<{ text: string } | null>(null)
const streamingText = computed(() => (streaming.value ? normalizeAnswer(streaming.value.text) : ''))
const approvals = ref<HarnessApproval[]>([])
const attachments = ref<HarnessAttachment[]>([])
const pendingAttachments = ref<HarnessAttachment[]>([])
const fileRefs = ref<string[]>([])
const fileResults = ref<HarnessFileItem[]>([])
const fileOpen = ref(false)
const fileLoading = ref(false)
let fileTimer: number | null = null
const uploading = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const importInput = ref<HTMLInputElement | null>(null)
const hasOlder = ref(false)
const loadingOlder = ref(false)
const sessions = ref<HarnessSession[]>([])
const currentSession = ref('')
const sessionsOpen = ref(false)
const switchingSession = ref(false)
const sessionQuery = ref('')
const renamingId = ref('')
const renameText = ref('')
const modelOptions = ref<string[]>([])
const modelMenuOpen = ref(false)
const changingModel = ref(false)
const reasoning = ref('')
const draft = ref('')
const error = ref('')
const sending = ref(false)
const scrollRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLTextAreaElement | null>(null)
let closeStream: (() => void) | null = null

const suggestions = ['介绍一下你能做什么', '现在几点？', '查一下公司账本状态', '读一下当前设置页代码']
const slashCommands = [
  { cmd: '/new', desc: '新建会话' },
  { cmd: '/model', desc: '切换模型' },
  { cmd: '/help', desc: '查看可用命令' },
]
const slashOpen = computed(
  () => draft.value.startsWith('/') && !draft.value.includes(' ') && draft.value.length <= 16,
)

function appendLocalAssistant(text: string): void {
  timeline.value = [
    ...timeline.value,
    { kind: 'message', key: `local-${Date.now()}`, seq: 0, role: 'assistant', text },
  ]
  void scrollToBottom()
}

function runSlash(cmd: string): void {
  draft.value = ''
  if (cmd === '/new') {
    void newSession()
  } else if (cmd === '/model') {
    modelMenuOpen.value = true
  } else if (cmd === '/help') {
    appendLocalAssistant(
      '可用命令：\\n- `/new` 新建会话\\n- `/model` 切换模型\\n- `/help` 查看命令',
    )
  }
  focusComposer()
}

const atBottom = ref(true)
const usageLabel = computed(() => {
  const usage = stats.value?.usage ?? state.value.usage
  if (!usage || !usage.totalTokens) return ''
  const cached = usage.cachedTokens ? ` · cache ${usage.cachedTokens}` : ''
  const reasoning = usage.reasoningTokens ? ` · think ${usage.reasoningTokens}` : ''
  return `${usage.inputTokens} in / ${usage.outputTokens} out${cached}${reasoning}`
})
const contextInfo = computed(() => stats.value?.context ?? state.value.context ?? null)
const contextPercent = computed(() => {
  const info = contextInfo.value
  if (!info) return 0
  return Math.min(100, Math.round(info.percent))
})
const contextLabel = computed(() => {
  const info = contextInfo.value
  if (!info) return '上下文 —'
  return `上下文 ${info.used.toLocaleString()} / ${info.limit.toLocaleString()} tokens（${contextPercent.value}%）`
})
const currentProviderModel = computed(
  () => providerModels.value.find((item) => item.id === state.value.model) ?? null,
)
const balanceLabel = computed(() => {
  const info = providerBalance.value?.balance_infos?.[0]
  return info ? `${info.total_balance} ${info.currency}` : ''
})
const canUseVision = computed(() => {
  const model = currentProviderModel.value
  if (model) return model.input_modalities?.includes('image') === true
  return /^deepseek-flash/.test(state.value.model ?? '')
})
const runningTasks = computed(() =>
  tasks.value.filter((task) => task.status === 'running' || task.status === 'queued'),
)
const visibleTasks = computed(() =>
  selectedDept.value
    ? tasks.value.filter((task) => task.department === selectedDept.value)
    : tasks.value,
)
function deptRunning(departmentId: string): number {
  return tasks.value.filter(
    (task) =>
      task.department === departmentId &&
      (task.status === 'running' || task.status === 'queued'),
  ).length
}
const reasoningOptions = [
  { key: 'auto', label: '自动' },
  { key: 'low', label: '低' },
  { key: 'high', label: '高' },
  { key: 'max', label: '最大' },
  { key: 'off', label: '关闭' },
] as const
const reasoningLabel = computed(() => {
  const effort = reasoningEffort.value
  return (
    { auto: '自动（服务端默认）', low: '低', high: '高', max: '最大', off: '关闭思考' }[effort] ??
    '自动'
  )
})

const statusLabel = computed(() => {
  if (state.value.status === 'running') return '生成中'
  if (state.value.status === 'idle') return '就绪'
  if (state.value.status === 'error') return '错误'
  return state.value.runtime?.alive ? '已启动' : '未启动'
})

const canSend = computed(
  () =>
    (draft.value.trim().length > 0 || attachments.value.length > 0 || fileRefs.value.length > 0) &&
    !uploading.value &&
    !sending.value &&
    state.value.status !== 'running' &&
    state.value.runtime?.alive === true,
)

function focusComposer(): void {
  void nextTick(() => inputRef.value?.focus())
}

function autoGrow(): void {
  const el = inputRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 200)}px`
}

function onDraftInput(): void {
  autoGrow()
  const match = /@([^\s@]*)$/.exec(draft.value)
  if (!match) {
    fileOpen.value = false
    fileResults.value = []
    return
  }
  const query = match[1].trim()
  if (!query) {
    fileOpen.value = false
    fileResults.value = []
    return
  }
  fileOpen.value = true
  if (fileTimer !== null) window.clearTimeout(fileTimer)
  fileLoading.value = true
  fileTimer = window.setTimeout(() => {
    void (async () => {
      try {
        const page = await searchHarnessFiles(query)
        fileResults.value = page.items
      } catch {
        fileResults.value = []
      } finally {
        fileLoading.value = false
      }
    })()
  }, 180)
}

function selectFile(item: HarnessFileItem): void {
  if (!fileRefs.value.includes(item.path)) {
    fileRefs.value = [...fileRefs.value, item.path]
  }
  draft.value = draft.value.replace(/@[^\s@]*$/, '').trimEnd()
  fileOpen.value = false
  fileResults.value = []
  focusComposer()
}

function removeFileRef(path: string): void {
  fileRefs.value = fileRefs.value.filter((item) => item !== path)
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const el = scrollRef.value
  if (el) {
    el.scrollTop = el.scrollHeight
    atBottom.value = true
  }
}

function onScroll(): void {
  const el = scrollRef.value
  if (!el) return
  atBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 80
}

function onEvent(event: HarnessEvent): void {
  switch (event.type) {
    case 'state':
      state.value = { ...state.value, ...event.state }
      if (event.state.sessionId) currentSession.value = event.state.sessionId
      break
    case 'status':
      state.value = { ...state.value, status: event.status }
      if (event.status === 'idle') {
        sending.value = false
        streaming.value = null
        void getHarnessState()
          .then((next) => {
            state.value = { ...state.value, usage: next.usage, context: next.context }
          })
          .catch(() => {})
        void loadStats()
        void loadTasks()
      }
      break
    case 'assistant_start':
      streaming.value = { text: '' }
      reasoning.value = ''
      break
    case 'assistant_delta':
      streaming.value = { text: (streaming.value?.text ?? '') + event.text }
      void scrollToBottom()
      break
    case 'reasoning_delta':
      reasoning.value += event.text
      void scrollToBottom()
      break
    case 'message':
      if (event.role === 'assistant' && !event.text.trim()) {
        streaming.value = null
        break
      }
      const incomingAttachments =
        event.role === 'user'
          ? event.attachments?.length
            ? event.attachments
            : pendingAttachments.value.length > 0
              ? [...pendingAttachments.value]
              : undefined
          : undefined
      if (incomingAttachments) pendingAttachments.value = []
      if (!messages.value.some((item) => item.seq === event.seq)) {
        messages.value = [
          ...messages.value,
          {
            seq: event.seq,
            role: event.role,
            text: event.text,
            at: event.at,
            ...(event.reasoning ? { reasoning: event.reasoning } : {}),
            ...(event.duration_ms ? { durationMs: event.duration_ms } : {}),
            ...(event.usage ? { usage: event.usage } : {}),
            ...(incomingAttachments ? { attachments: incomingAttachments } : {}),
          },
        ].sort((a, b) => a.seq - b.seq)
      }
      if (!timeline.value.some((item) => item.key === `m-${event.seq}`)) {
        timeline.value = [
          ...timeline.value,
          {
            kind: 'message',
            key: `m-${event.seq}`,
            seq: event.seq,
            role: event.role,
            text: event.text,
            at: event.at,
            ...(event.reasoning ? { reasoning: event.reasoning } : {}),
            ...(event.duration_ms ? { durationMs: event.duration_ms } : {}),
            ...(event.usage ? { usage: event.usage } : {}),
            ...(incomingAttachments ? { attachments: incomingAttachments } : {}),
          },
        ]
      }
      if (event.role === 'assistant') streaming.value = null
      void scrollToBottom()
      break
    case 'tool_call':
      if (!timeline.value.some((item) => item.key === `t-${event.call_id}`)) {
        timeline.value = [
          ...timeline.value,
          {
            kind: 'tool',
            key: `t-${event.call_id}`,
            callId: event.call_id,
            name: event.name,
            arguments: event.arguments,
            output: '',
            isError: false,
            status: 'pending',
            startedAt: Date.now(),
          },
        ]
      }
      void scrollToBottom()
      break
    case 'tool_result':
      timeline.value = timeline.value.map((item) =>
        item.kind === 'tool' && item.callId === event.call_id
          ? {
              ...item,
              output: event.output,
              isError: event.is_error,
              status: 'done',
              durationMs:
                event.duration_ms ??
                (item.startedAt ? Date.now() - item.startedAt : undefined),
            }
          : item,
      )
      void scrollToBottom()
      break
    case 'approval_request':
      if (!approvals.value.some((item) => item.approval_id === event.approval_id)) {
        approvals.value = [
          ...approvals.value,
          {
            approval_id: event.approval_id,
            call_id: event.call_id,
            name: event.name,
            arguments: event.arguments,
            reason: event.reason,
            at: event.at,
          },
        ]
      }
      break
    case 'approval_resolved':
      approvals.value = approvals.value.filter((item) => item.approval_id !== event.approval_id)
      break
    case 'assistant_end':
      streaming.value = null
      break
    case 'error':
      error.value = event.message
      sending.value = false
      break
    default:
      break
  }
}

function openStream(): void {
  closeStream?.()
  closeStream = openHarnessStream({
    onEvent,
    onError(message) {
      error.value = message
    },
  })
}

async function loadMessages(): Promise<void> {
  const page = await getHarnessMessages(0, 200)
  messages.value = page.items
  timeline.value = page.items.map((item) => ({
    kind: 'message',
    key: `m-${item.seq}`,
    seq: item.seq,
    role: item.role,
    text: item.text,
    at: item.at,
    ...(item.reasoning ? { reasoning: item.reasoning } : {}),
    ...(item.durationMs ? { durationMs: item.durationMs } : {}),
    ...(item.usage ? { usage: item.usage } : {}),
    ...(item.attachments?.length ? { attachments: item.attachments } : {}),
  }))
  hasOlder.value = (page.message_count || 0) > page.items.length
  void scrollToBottom()
}

async function loadModelInfo(): Promise<void> {
  const info = await getHarnessModel()
  modelOptions.value = info.options
  state.value = { ...state.value, model: info.model }
}

async function selectModel(model: string): Promise<void> {
  modelMenuOpen.value = false
  if (model === state.value.model || changingModel.value) return
  changingModel.value = true
  error.value = ''
  try {
    const info = await setHarnessModel(model)
    modelOptions.value = info.options
    state.value = { ...state.value, model: info.model }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '切换模型失败'
  } finally {
    changingModel.value = false
  }
}

function chooseTheme(key: ThemeKey): void {
  app.setTheme(key)
}

async function openSettings(): Promise<void> {
  settingsOpen.value = true
  void loadProvider()
  try {
    const [perms, nextStats] = await Promise.all([getHarnessPermissions(), getHarnessStats()])
    permissions.value = perms
    stats.value = nextStats
    reasoningEffort.value =
      nextStats.thinking === 'disabled' ? 'off' : nextStats.reasoning_effort || 'auto'
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取设置失败'
  }
}

function formatDuration(ms: number | undefined): string {
  if (!ms || ms <= 0) return ''
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  const minutes = Math.floor(ms / 60_000)
  return `${minutes}m ${Math.round((ms % 60_000) / 1000)}s`
}

function messageDuration(item: TimelineMessage): string {
  if (item.durationMs) return formatDuration(item.durationMs)
  if (!item.at) return ''
  const index = timeline.value.findIndex((entry) => entry.key === item.key)
  if (index <= 0) return ''
  const end = Date.parse(item.at)
  if (!Number.isFinite(end)) return ''
  for (let i = index - 1; i >= 0; i -= 1) {
    const previous = timeline.value[i]
    if (previous.kind !== 'message' || previous.role !== 'user' || !previous.at) continue
    const start = Date.parse(previous.at)
    if (!Number.isFinite(start)) return ''
    return formatDuration(Math.max(0, end - start))
  }
  return ''
}

function formatClock(iso: string | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function taskStatusLabel(status: HarnessTask['status']): string {
  return (
    {
      queued: '排队中',
      running: '运行中',
      done: '已完成',
      failed: '失败',
      cancelled: '已取消',
    }[status] ?? status
  )
}

async function loadProvider(): Promise<void> {
  providerLoading.value = true
  try {
    const [models, balance] = await Promise.all([getProviderModels(), getProviderBalance()])
    providerModels.value = models.data ?? []
    if (providerModels.value.length > 0) {
      modelOptions.value = providerModels.value.map((item) => item.id)
    }
    providerBalance.value = balance
  } catch {
    // 网络/密钥不可用时静默回退到本地模型选项
  } finally {
    providerLoading.value = false
  }
}

async function loadStats(): Promise<void> {
  try {
    stats.value = await getHarnessStats()
    reasoningEffort.value =
      stats.value.thinking === 'disabled'
        ? 'off'
        : stats.value.reasoning_effort || 'auto'
  } catch {
    // 引擎未启动时静默
  }
}

async function loadTasks(): Promise<void> {
  try {
    const page = await getHarnessTasks()
    tasks.value = page.tasks ?? []
    departments.value = page.departments ?? []
  } catch {
    // ignore
  }
}

async function openTasks(): Promise<void> {
  tasksOpen.value = true
  taskDetail.value = null
  await loadTasks()
}

async function openTaskDetail(task: HarnessTask): Promise<void> {
  taskDetailLoading.value = true
  try {
    taskDetail.value = await getHarnessTaskDetail(task.id)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '读取任务失败'
  } finally {
    taskDetailLoading.value = false
  }
}

async function cancelTask(task: HarnessTask): Promise<void> {
  try {
    await cancelHarnessTask(task.id)
    await loadTasks()
    if (taskDetail.value?.task.id === task.id) {
      taskDetail.value = await getHarnessTaskDetail(task.id)
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '取消任务失败'
  }
}

async function chooseReasoning(effort: 'auto' | 'off' | 'low' | 'high' | 'max'): Promise<void> {
  reasoningSaving.value = true
  try {
    await setHarnessReasoning(effort)
    reasoningEffort.value = effort
    state.value = {
      ...state.value,
      thinkingMode: effort === 'off' ? 'disabled' : 'enabled',
      reasoningEffort: effort === 'auto' || effort === 'off' ? '' : effort,
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '切换思考强度失败'
  } finally {
    reasoningSaving.value = false
  }
}

async function exportCurrentSession(): Promise<void> {
  try {
    const data = await exportHarnessSession(currentSession.value || 'native-supervisor')
    const fileName = `${data.session.name || data.session.id}.harness-session.json`
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = fileName
    anchor.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '导出失败'
  }
}

function pickImport(): void {
  importInput.value?.click()
}

async function onImportPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  try {
    const parsed = JSON.parse(await file.text()) as {
      events?: unknown
      session?: { name?: string }
    }
    const events = Array.isArray(parsed.events) ? parsed.events : []
    if (!events.length) throw new Error('文件里没有会话事件')
    const name = (parsed.session?.name || file.name.replace(/\.[^.]+$/, '')).slice(0, 40)
    const imported = await importHarnessSession(
      name,
      events as Array<Record<string, unknown>>,
    )
    const page = await switchHarnessSession(imported.session_id)
    sessions.value = page.sessions
    currentSession.value = page.current
    resetConversationView()
    await loadMessages()
    settingsOpen.value = false
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '导入会话失败'
  }
}

async function loadSessions(): Promise<void> {
  const page = await getHarnessSessions()
  sessions.value = page.sessions
  currentSession.value = page.current
}

function resetConversationView(): void {
  messages.value = []
  timeline.value = []
  approvals.value = []
  streaming.value = null
  reasoning.value = ''
  hasOlder.value = false
}

async function newSession(): Promise<void> {
  if (switchingSession.value) return
  switchingSession.value = true
  error.value = ''
  try {
    const page = await newHarnessSession()
    sessions.value = page.sessions
    currentSession.value = page.current
    resetConversationView()
    sessionsOpen.value = false
    await loadMessages()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '新建会话失败'
  } finally {
    switchingSession.value = false
  }
}

async function branchAndSend(beforeSeq: number, text: string): Promise<void> {
  const prompt = text.trim()
  if (!prompt || branching.value) return
  branching.value = true
  error.value = ''
  try {
    const page = await branchHarnessSession(beforeSeq)
    sessions.value = page.sessions
    currentSession.value = page.current
    resetConversationView()
    await loadMessages()
    void loadStats()
    sending.value = true
    if (!closeStream) openStream()
    await sendHarnessMessage(prompt)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '分支会话失败'
    sending.value = false
  } finally {
    branching.value = false
  }
}

function startEdit(item: TimelineMessage): void {
  editingKey.value = item.key
  editText.value = item.text
  void nextTick(() => {
    const el = document.querySelector<HTMLTextAreaElement>('.edit-box textarea')
    el?.focus()
  })
}

function cancelEdit(): void {
  editingKey.value = ''
  editText.value = ''
}

async function submitEdit(item: TimelineMessage): Promise<void> {
  const text = editText.value.trim()
  if (!text) return
  cancelEdit()
  await branchAndSend(item.seq, text)
}

async function regenerate(): Promise<void> {
  const assistant = lastAssistantKey.value
  if (!assistant) return
  const index = timeline.value.findIndex((item) => item.key === assistant)
  if (index < 0) return
  for (let i = index - 1; i >= 0; i -= 1) {
    const item = timeline.value[i]
    if (item.kind === 'message' && item.role === 'user' && item.seq > 0) {
      await branchAndSend(item.seq, item.text)
      return
    }
  }
}

async function switchSession(sessionId: string): Promise<void> {
  if (switchingSession.value || sessionId === currentSession.value) {
    sessionsOpen.value = false
    return
  }
  switchingSession.value = true
  error.value = ''
  try {
    const page = await switchHarnessSession(sessionId)
    sessions.value = page.sessions
    currentSession.value = page.current
    resetConversationView()
    sessionsOpen.value = false
    await loadMessages()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '切换会话失败'
  } finally {
    switchingSession.value = false
  }
}

const filteredSessions = computed(() => {
  const query = sessionQuery.value.trim().toLowerCase()
  if (!query) return sessions.value
  return sessions.value.filter(
    (item) => item.id.toLowerCase().includes(query) || (item.name ?? '').toLowerCase().includes(query),
  )
})

function sessionLabel(id: string): string {
  if (!id) return '当前会话'
  const meta = sessions.value.find((item) => item.id === id)
  if (meta?.name) return meta.name
  if (id === 'native-supervisor') return '主会话'
  return id.replace(/^native-/, '').slice(0, 14)
}

function startRename(item: HarnessSession): void {
  renamingId.value = item.id
  renameText.value = item.name || ''
  void nextTick(() => {
    const el = document.querySelector<HTMLInputElement>('.session-rename-input')
    el?.focus()
  })
}

async function submitRename(item: HarnessSession): Promise<void> {
  const name = renameText.value.trim()
  if (!name) return
  try {
    const page = await renameHarnessSession(item.id, name)
    sessions.value = page.sessions
    renamingId.value = ''
    renameText.value = ''
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '重命名失败'
  }
}

async function removeSession(item: HarnessSession): Promise<void> {
  if (!window.confirm(`删除会话「${sessionLabel(item.id)}」？`)) return
  try {
    const page = await deleteHarnessSession(item.id)
    sessions.value = page.sessions
    if (page.current === item.id) {
      currentSession.value = page.current
      resetConversationView()
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '删除失败'
  }
}

async function loadOlder(): Promise<void> {
  const oldest = messages.value[0]?.seq
  if (oldest === undefined || loadingOlder.value) return
  loadingOlder.value = true
  try {
    const page = await getHarnessMessages(0, 100, oldest)
    messages.value = [...page.items, ...messages.value]
    timeline.value = [
      ...page.items.map((item) => ({
        kind: 'message' as const,
        key: `m-${item.seq}`,
        seq: item.seq,
        role: item.role,
        text: item.text,
        at: item.at,
        ...(item.reasoning ? { reasoning: item.reasoning } : {}),
        ...(item.durationMs ? { durationMs: item.durationMs } : {}),
        ...(item.usage ? { usage: item.usage } : {}),
        ...(item.attachments?.length ? { attachments: item.attachments } : {}),
      })),
      ...timeline.value,
    ]
    hasOlder.value = page.items.length === 100
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '加载更早消息失败'
  } finally {
    loadingOlder.value = false
  }
}

function pickFiles(): void {
  fileInput.value?.click()
}

async function onFilesPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (files.length === 0) return
  uploading.value = true
  try {
    for (const file of files.slice(0, 8)) {
      attachments.value = [...attachments.value, await uploadHarnessAttachment(file)]
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '附件上传失败'
  } finally {
    uploading.value = false
  }
}

function removeAttachment(attachmentId: string): void {
  attachments.value = attachments.value.filter((item) => item.id !== attachmentId)
}

/** 极简 markdown：代码块/行内代码/加粗/标题/换行；先转义再替换，避免注入。 */
marked.setOptions({ gfm: true, breaks: true })

/** marked 渲染 + DOMPurify 清洗；保证 v-html 不执行模型输出里的脚本。 */
/**
 * 回答标准化 / 格式兼容：
 * - 去 ANSI 转义、零宽字符、统一换行；
 * - 连续空行折叠；
 * - 纯 JSON / HTML 输出自动包成代码块，避免被 Markdown 吃掉格式；
 * - 兼容模型返回字面量 \n（当整段没有任何真实换行时）。
 */
function normalizeAnswer(text: string): string {
  let value = String(text ?? '')
  value = value.replace(/\u001b\[[0-9;]*[A-Za-z]/g, '')
  value = value.replace(/[\u200b-\u200d\u2060\ufeff]/g, '')
  value = value.replace(/\r\n?/g, '\n')
  if (!value.includes('\n') && (value.match(/\\n/g)?.length ?? 0) >= 3) {
    value = value.replace(/\\n/g, '\n').replace(/\\t/g, '\t')
  }
  value = value.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim()
  const trimmed = value.trim()
  if (
    (trimmed.startsWith('{') && trimmed.endsWith('}')) ||
    (trimmed.startsWith('[') && trimmed.endsWith(']'))
  ) {
    try {
      JSON.parse(trimmed)
      return `\`\`\`json\n${trimmed}\n\`\`\``
    } catch {
      // 不是合法 JSON，按普通文本渲染
    }
  }
  if (/^<!doctype html/i.test(trimmed) || /^<html[\s>]/i.test(trimmed)) {
    return `\`\`\`html\n${trimmed}\n\`\`\``
  }
  return value
}

function renderMarkdown(text: string): string {
  try {
    const html = marked.parse(normalizeAnswer(text), { async: false }) as string
    return DOMPurify.sanitize(html, { ADD_ATTR: ['target'] })
  } catch {
    return DOMPurify.sanitize(text)
  }
}

/** 渲染后增强代码块：语法高亮 + 复制按钮（DOMPurify 之后做，避免改 HTML 结构）。 */
function enhanceCodeBlocks(): void {
  const root = scrollRef.value
  if (!root) return
  root.querySelectorAll('.assistant-body pre').forEach((pre) => {
    const element = pre as HTMLElement
    const code = element.querySelector('code')
    if (!code) return
    if (!code.dataset.highlighted) {
      try {
        hljs.highlightElement(code)
      } catch {
        // 不支持的语法保持纯文本
      }
    }
    if (!element.querySelector('.md-code-lang')) {
      const language = /language-([\w-]+)/.exec(code.className)?.[1] ?? 'text'
      const label = document.createElement('span')
      label.className = 'md-code-lang'
      label.textContent = language
      element.appendChild(label)
    }
    if (!element.querySelector('.md-code-copy')) {
      element.classList.add('has-copy')
      const button = document.createElement('button')
      button.type = 'button'
      button.className = 'md-code-copy'
      button.textContent = '复制'
      button.addEventListener('click', () => {
        void navigator.clipboard.writeText(code.textContent ?? '')
        button.textContent = '已复制'
        window.setTimeout(() => {
          button.textContent = '复制'
        }, 1200)
      })
      element.appendChild(button)
    }
  })
}

watch(timelineGroups, () => void nextTick(enhanceCodeBlocks), { deep: true })
watch(streaming, () => void nextTick(enhanceCodeBlocks))

async function copy(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // ignore clipboard failure
  }
}

async function ensureStarted(): Promise<void> {
  state.value = await getHarnessState()
  if (state.value.runtime?.alive !== true) {
    await startHarness()
    state.value = await getHarnessState()
  }
}

async function refresh(): Promise<void> {
  error.value = ''
  try {
    await ensureStarted()
    await loadMessages()
    await loadSessions()
    await loadModelInfo()
    openStream()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '连接引擎失败'
  }
}

async function send(): Promise<void> {
  const text = draft.value.trim()
  if (text.startsWith('/')) {
    const cmd = text.split(/\s+/)[0]
    if (slashCommands.some((item) => item.cmd === cmd)) {
      runSlash(cmd)
      return
    }
  }
  if (!canSend.value) return
  sending.value = true
  reasoning.value = ''
  error.value = ''
  pendingAttachments.value = [...attachments.value]
  try {
    if (!closeStream) openStream()
    await sendHarnessMessage(
      text,
      attachments.value.map((item) => item.id),
      fileRefs.value,
    )
    draft.value = ''
    attachments.value = []
    fileRefs.value = []
    void nextTick(autoGrow)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '发送失败'
    sending.value = false
    pendingAttachments.value = []
  }
}

async function interrupt(): Promise<void> {
  try {
    await interruptHarness()
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '停止失败'
  }
}

async function decide(approval: HarnessApproval, approved: boolean): Promise<void> {
  try {
    await resolveHarnessApproval(approval.approval_id, approved)
    approvals.value = approvals.value.filter((item) => item.approval_id !== approval.approval_id)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '审批失败'
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
  }
}

function onGlobalKeydown(event: KeyboardEvent): void {
  const mod = event.ctrlKey || event.metaKey
  const key = event.key.toLowerCase()
  if (mod && key === 'k') {
    event.preventDefault()
    focusComposer()
    return
  }
  if (mod && key === 'n') {
    event.preventDefault()
    void newSession()
    return
  }
  if (mod && event.key === '/') {
    event.preventDefault()
    shortcutsOpen.value = !shortcutsOpen.value
    return
  }
  if (event.key === 'Escape') {
    settingsOpen.value = false
    sessionsOpen.value = false
    modelMenuOpen.value = false
    companyMenuOpen.value = false
    fileOpen.value = false
    shortcutsOpen.value = false
    if (editingKey.value) cancelEdit()
  }
}

onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown)
  void refresh()
  void loadStats()
  void loadTasks()
  void loadProvider()
  tasksTimer = window.setInterval(() => {
    if (!document.hidden) {
      void loadTasks()
      if (state.value.status === 'running') void loadStats()
    }
  }, 15_000)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKeydown)
  if (tasksTimer !== null) window.clearInterval(tasksTimer)
  if (fileTimer !== null) window.clearTimeout(fileTimer)
  closeStream?.()
  closeStream = null
})
</script>

<style scoped>
.dsh {
  --dsh-bg: #171717;
  --dsh-panel: #111111;
  --dsh-elev: #212121;
  --dsh-border: #2c2c2c;
  --dsh-text: #ececec;
  --dsh-dim: #9b9b9b;
  --dsh-faint: #6f6f6f;
  position: relative;
  display: flex;
  height: 100vh;
  overflow: hidden;
  background: var(--dsh-bg);
  color: var(--dsh-text);
  font-family: 'Segoe UI Variable', 'Segoe UI', -apple-system, BlinkMacSystemFont, system-ui, sans-serif;
  font-feature-settings: 'tnum' 1;
  -webkit-font-smoothing: antialiased;
}

.dsh-side {
  width: 260px;
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px 10px 10px;
  background: var(--dsh-panel);
  border-right: 1px solid var(--dsh-border);
}
.dsh-brand { display: flex; align-items: baseline; gap: 7px; padding: 2px 8px 12px; }
.mark { color: #fff; font-size: 15px; }
.brand-text { font-size: 14px; font-weight: 650; letter-spacing: -0.01em; }
.brand-tag { color: var(--dsh-faint); font-size: 10.5px; }
.new-chat {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 9px 10px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: #1b1b1b;
  color: var(--dsh-text);
  font: inherit;
  font-size: 12.5px;
  cursor: pointer;
}
.new-chat:hover { background: #242424; }
.side-label { padding: 14px 8px 4px; color: var(--dsh-faint); font-size: 11px; }
.session { display: flex; align-items: center; gap: 8px; padding: 7px 9px; border-radius: 8px; color: var(--dsh-dim); font-size: 12.5px; }
.session.is-active { background: #1e1e1e; color: var(--dsh-text); }
.session.is-muted { opacity: 0.55; }
.session-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex: none; }
.session-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.side-spacer { flex: 1 1 auto; }
.side-foot { display: flex; flex-direction: column; gap: 4px; padding: 8px; color: var(--dsh-faint); font-size: 11px; }
.side-foot a { color: var(--dsh-dim); text-decoration: none; }
.side-foot a:hover { color: var(--dsh-text); }

.dsh-sessions {
  width: 258px;
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px 9px;
  background: var(--dsh-panel);
  border-right: 1px solid var(--dsh-border);
}
.sessions-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 5px 8px;
  color: var(--dsh-dim);
  font-size: 12px;
}
.sessions-close { opacity: 1; }
.sessions-list { flex: 1 1 auto; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }

.dsh-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
.dsh-top {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  height: 52px;
  padding: 0 18px;
  border-bottom: 1px solid var(--dsh-border);
}
.top-model { display: flex; align-items: center; gap: 7px; font-size: 12.5px; color: var(--dsh-dim); }
.top-model strong { color: var(--dsh-text); font-weight: 600; }
.live-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--dsh-faint); }
.live-dot.is-idle { background: #4ade80; }
.live-dot.is-running { background: #e5b567; }
.live-dot.is-error { background: #f87171; }
.sep { color: #444; }
.muted { color: var(--dsh-faint); }
.top-actions { display: flex; align-items: center; gap: 8px; }
.top-usage { margin-left: 8px; color: var(--dsh-faint); font-size: 10.5px; }
.ctx-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: 8px;
  padding: 2px 6px;
  border: 1px solid var(--dsh-border);
  border-radius: 999px;
  color: var(--dsh-faint);
  font-size: 10px;
  cursor: pointer;
}
.ctx-pill:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }
.ctx-bar { position: relative; width: 30px; height: 3px; overflow: hidden; border-radius: 999px; background: rgb(255 255 255 / 10%); }
.ctx-bar i { display: block; height: 100%; background: #e5b567; border-radius: 999px; }
.task-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 14px;
  height: 14px;
  margin-left: 4px;
  padding: 0 3px;
  border-radius: 999px;
  background: #e5b567;
  color: #151517;
  font-size: 9px;
  font-weight: 600;
}
.top-status { color: var(--dsh-faint); font-size: 11.5px; }
.top-btn {
  padding: 4px 10px;
  border: 1px solid var(--dsh-border);
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 11.5px;
  cursor: pointer;
}
.top-btn:hover { color: var(--dsh-text); background: #222; }
.menu-backdrop { position: fixed; inset: 0; z-index: 40; background: transparent; }
.model-switch { position: relative; z-index: 50; }
.model-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 6px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-text);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}
.model-btn:hover { background: rgb(255 255 255 / 7%); }
.model-menu {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  z-index: 60;
  min-width: 190px;
  padding: 5px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: var(--dsh-elev);
  box-shadow: 0 16px 40px rgb(0 0 0 / 40%);
}
.model-item {
  display: block;
  width: 100%;
  padding: 7px 9px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.model-item:hover { background: rgb(255 255 255 / 6%); color: var(--dsh-text); }
.model-item.is-active { background: rgb(255 255 255 / 9%); color: var(--dsh-text); }
.model-item:disabled { opacity: 0.5; cursor: default; }
.reasoning {
  border: 1px dashed var(--dsh-border);
  border-radius: 9px;
  background: rgb(255 255 255 / 2%);
  padding: 6px 10px;
}
.reasoning > summary { color: var(--dsh-faint); font-size: 11.5px; cursor: pointer; list-style: none; }
.reasoning > summary::-webkit-details-marker { display: none; }
.reasoning-body {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--dsh-border);
  color: var(--dsh-dim);
  font-size: 12px;
  line-height: 1.7;
  white-space: pre-wrap;
  word-break: break-word;
}
.session-switch { position: relative; z-index: 50; }
.session-btn { display: inline-flex; align-items: center; gap: 5px; max-width: 190px; }
.chev { color: var(--dsh-faint); font-size: 10px; }
.session-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 60;
  width: 288px;
  max-height: 380px;
  overflow-y: auto;
  padding: 5px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: var(--dsh-elev);
  box-shadow: 0 16px 40px rgb(0 0 0 / 40%);
}
.session-search {
  width: 100%;
  margin: 3px 0 5px;
  padding: 6px 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-text);
  font: inherit;
  font-size: 11.5px;
}
.session-search:focus { outline: none; border-color: var(--dsh-dim); }
.session-row {
  display: flex;
  align-items: center;
  gap: 2px;
  border-radius: 7px;
}
.session-row:hover { background: rgb(255 255 255 / 5%); }
.session-row.is-active { background: rgb(255 255 255 / 9%); }
.session-row .session-item { flex: 1 1 auto; min-width: 0; }
.session-row.is-active .session-item { color: var(--dsh-text); }
.session-mini {
  flex: none;
  width: 22px;
  height: 22px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--dsh-faint);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  opacity: 0;
}
.session-row:hover .session-mini { opacity: 1; }
.session-mini:hover { background: rgb(255 255 255 / 8%); color: var(--dsh-text); }
.session-mini.is-danger:hover { color: #f87171; }
.session-rename-input {
  flex: 1 1 auto;
  min-width: 0;
  margin: 2px 3px;
  padding: 5px 7px;
  border: 1px solid var(--gold);
  border-radius: 6px;
  background: var(--dsh-bg);
  color: var(--dsh-text);
  font: inherit;
  font-size: 12px;
}
.session-rename-input:focus { outline: none; }
.session-new {
  width: 100%;
  padding: 8px 9px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-text);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.session-new:hover { background: rgb(255 255 255 / 6%); }
.session-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 7px 9px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.company-link { display: flex; text-decoration: none; }
.session-item:hover { background: rgb(255 255 255 / 6%); color: var(--dsh-text); }
.session-item.is-active { background: rgb(255 255 255 / 9%); color: var(--dsh-text); }
.session-item small { flex: none; color: var(--dsh-faint); font-size: 10.5px; }
.session-empty { padding: 8px 9px; color: var(--dsh-faint); font-size: 11.5px; }
.dsh-error { margin: 0; padding: 7px 18px; border-bottom: 1px solid #422; background: #2a1717; color: #f0a3a3; font-size: 12px; }

.dsh-scroll { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 24px 20px 8px; scrollbar-width: thin; scrollbar-color: #3a3a3a transparent; }
.dsh-column { width: 100%; max-width: 748px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
.turn { display: flex; flex-direction: column; gap: 16px; }
.turn-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 18px;
  opacity: 0;
  transition: opacity 120ms ease;
}
.turn:hover .turn-head,
.turn.is-collapsed .turn-head { opacity: 1; }
.turn-label { color: var(--dsh-faint); font-size: 10.5px; letter-spacing: 0.03em; }
.turn-toggle {
  padding: 0 6px;
  border: 1px solid var(--dsh-border);
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-faint);
  font: inherit;
  font-size: 10px;
  cursor: pointer;
}
.turn-toggle:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }
.turn-summary {
  padding: 8px 12px;
  border: 1px dashed var(--dsh-border);
  border-radius: 9px;
  background: rgb(255 255 255 / 2%);
  color: var(--dsh-dim);
  font-size: 12px;
  line-height: 1.6;
  cursor: pointer;
}
.turn-summary:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }
.turn-nav {
  position: sticky;
  bottom: 8px;
  align-self: center;
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  padding: 4px 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 999px;
  background: color-mix(in srgb, var(--dsh-bg) 82%, transparent);
  backdrop-filter: blur(8px);
  color: var(--dsh-faint);
  font-size: 10.5px;
}
.turn-nav button {
  border: 0;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 10.5px;
  cursor: pointer;
  padding: 2px 4px;
}
.turn-nav button:hover { color: var(--dsh-text); }
.dsh-hero { padding: 12vh 0 20px; text-align: center; }
.dsh-hero h1 { margin: 0 0 8px; font-size: 24px; font-weight: 600; letter-spacing: -0.02em; }
.dsh-hero p { margin: 0 0 20px; color: var(--dsh-faint); font-size: 13px; }
.hero-chips { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; }
.hero-chips button { padding: 8px 12px; border: 1px solid var(--dsh-border); border-radius: 10px; background: #1c1c1c; color: var(--dsh-dim); font: inherit; font-size: 12px; cursor: pointer; }
.hero-chips button:hover { color: var(--dsh-text); border-color: #444; }

.msg-user { display: flex; justify-content: flex-end; }
.user-bubble { max-width: 72%; padding: 10px 16px; border-radius: 18px; background: #2f2f2f; color: var(--dsh-text); font-size: 14px; line-height: 1.65; white-space: pre-wrap; word-break: break-word; }
.msg-assistant { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; }
.assistant-body { width: 100%; color: var(--dsh-text); font-size: 14px; line-height: 1.68; white-space: normal; word-break: break-word; }
.msg-assistant .msg-meta {
  display: flex;
  gap: 10px;
  margin-top: 2px;
  color: var(--dsh-faint);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}
.msg-reasoning { width: 100%; margin-bottom: 2px; }
.msg-attachments { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 4px; justify-content: flex-end; }
.msg-image {
  max-width: 220px;
  max-height: 160px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  object-fit: cover;
}
.msg-file {
  padding: 4px 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 7px;
  color: var(--dsh-dim);
  font-size: 11px;
  text-decoration: none;
}
.msg-file:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }
.assistant-body :deep(img) { max-width: 100%; border-radius: 8px; }
.msg-assistant.is-streaming .assistant-body { color: var(--dsh-text); white-space: pre-wrap; }
.caret { display: inline-block; width: 7px; height: 1.05em; margin-left: 2px; border-radius: 1px; background: var(--dsh-dim); vertical-align: -0.12em; animation: dsh-caret 1s steps(2, start) infinite; }
@keyframes dsh-caret { 50% { opacity: 0; } }

.tool-status-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: var(--dsh-faint);
}
.tool-status-dot.is-done { background: #4ade80; }
.tool-status-dot.is-error { background: #f87171; }
.tool-status-dot.is-running { background: #e5b567; animation: dsh-pulse 1.2s ease-in-out infinite; }
@keyframes dsh-pulse { 50% { opacity: 0.35; } }
.tool-duration { color: var(--dsh-faint); font-size: 10px; font-variant-numeric: tabular-nums; }
.tool-step {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 15px;
  height: 15px;
  flex: none;
  border-radius: 4px;
  background: rgb(255 255 255 / 6%);
  color: var(--dsh-faint);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 9px;
}
.tool-group {
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: #1b1b1b;
  overflow: hidden;
}
.tool-group > summary {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 7px 10px;
  color: var(--dsh-dim);
  font-size: 11.5px;
  cursor: pointer;
  list-style: none;
}
.tool-group > summary::-webkit-details-marker { display: none; }
.tool-count { color: var(--dsh-faint); }
.tool-group-state { margin-left: auto; color: var(--dsh-faint); }
.tool-group .tool-card { border: 0; border-top: 1px solid var(--dsh-border); border-radius: 0; background: transparent; }
.tool-card { border: 1px solid var(--dsh-border); border-radius: 10px; background: #1b1b1b; }
.tool-card > summary { display: flex; align-items: center; gap: 8px; padding: 7px 10px; cursor: pointer; list-style: none; font-size: 11.5px; }
.tool-card > summary::-webkit-details-marker { display: none; }
.tool-glyph { color: var(--dsh-faint); }
.tool-name { color: var(--dsh-text); font-weight: 550; }
.tool-args { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dsh-faint); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 10.5px; }
.tool-state { margin-left: auto; color: var(--dsh-faint); }
.tool-card.is-error .tool-state { color: #f87171; }
.tool-card pre { margin: 0; padding: 8px 10px 10px; border-top: 1px solid var(--dsh-border); max-height: 220px; overflow: auto; color: var(--dsh-dim); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 10.5px; white-space: pre-wrap; word-break: break-word; }

.approval-stack { display: flex; flex-direction: column; gap: 8px; }
.approval-card { border: 1px solid #4a3a1f; border-radius: 10px; background: #221c12; padding: 10px 12px; }
.approval-title { display: flex; align-items: center; gap: 6px; color: #e5b567; font-size: 12px; font-weight: 600; }
.approval-dot { width: 6px; height: 6px; border-radius: 50%; background: #e5b567; box-shadow: 0 0 0 3px rgb(229 181 103 / 12%); }
.approval-reason { margin-top: 3px; color: var(--dsh-dim); font-size: 11.5px; }
.approval-card pre { margin: 7px 0; max-height: 100px; overflow: auto; padding: 6px 8px; border-radius: 6px; background: #17140e; color: var(--dsh-dim); font-size: 10.5px; white-space: pre-wrap; }
.approval-actions { display: flex; gap: 6px; }
.approval-actions button { padding: 4px 12px; border: 1px solid #5a4720; border-radius: 6px; background: #3a2e15; color: #f0d08a; font: inherit; font-size: 11.5px; cursor: pointer; }
.approval-actions button.ghost { background: transparent; color: var(--dsh-dim); border-color: var(--dsh-border); }

.dsh-composer-wrap { flex: none; padding: 10px 20px 22px; }
.dsh-composer { width: 100%; max-width: 764px; margin: 0 auto; padding: 10px 12px 8px; border: 1px solid var(--dsh-border); border-radius: 18px; background: var(--dsh-elev); box-shadow: 0 10px 30px rgb(0 0 0 / 28%); }
.dsh-composer textarea { display: block; width: 100%; min-height: 26px; max-height: 200px; resize: none; border: 0; outline: 0; background: transparent; color: var(--dsh-text); font: inherit; font-size: 14px; line-height: 1.6; }
.dsh-composer textarea::placeholder { color: var(--dsh-faint); }
.composer-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 6px; }
.composer-hint { color: var(--dsh-faint); font-size: 10.5px; }
.send-btn { width: 30px; height: 30px; border: 0; border-radius: 50%; background: #f2f2f2; color: #111; font: inherit; font-size: 15px; font-weight: 600; cursor: pointer; }
.send-btn:disabled { opacity: 0.35; cursor: default; }
.send-btn.is-stop { background: #f9fafb; color: #151517; font-size: 12px; }
.scroll-bottom {
  position: sticky;
  bottom: 10px;
  align-self: flex-end;
  width: 30px;
  height: 30px;
  border: 1px solid var(--dsh-border);
  border-radius: 50%;
  background: var(--dsh-elev);
  color: var(--dsh-dim);
  font: inherit;
  font-size: 14px;
  cursor: pointer;
  box-shadow: 0 6px 18px rgb(0 0 0 / 30%);
}
.scroll-bottom:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }

/* 嵌入公司对话：跟随软件主题变量，保留 DSH 的排版骨架。 */
.dsh.is-embedded {
  --dsh-bg: var(--bg);
  --dsh-panel: var(--bg-panel);
  --dsh-elev: var(--bg-raised);
  --dsh-border: var(--border);
  --dsh-text: var(--text);
  --dsh-dim: var(--text-sub);
  --dsh-faint: var(--text-faint);
  height: 100%;
  background: transparent;
}
.dsh.is-embedded .dsh-main { height: 100%; }
.dsh.is-embedded .dsh-top {
  height: 40px;
  border-bottom-color: var(--border-soft);
}
.dsh.is-embedded .dsh-scroll { padding-top: 16px; }
.dsh.is-embedded .user-bubble {
  background: var(--bg-raised);
  border: 0;
}
.dsh.is-embedded .dsh-composer {
  background: var(--bg-raised);
  border-color: var(--border);
  box-shadow: 0 12px 32px rgb(0 0 0 / 18%);
}
.dsh.is-embedded .send-btn { background: var(--gold); color: var(--on-gold); }
.dsh.is-embedded .hero-chips button { background: var(--bg-raised); border-color: var(--border); }

.older-btn {
  align-self: center;
  padding: 4px 12px;
  border: 1px dashed var(--dsh-border);
  border-radius: 999px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
}
.older-btn:hover:not(:disabled) { color: var(--dsh-text); border-color: var(--dsh-dim); }
.msg-assistant { position: relative; }
.msg-actions {
  display: flex;
  gap: 8px;
  margin-top: 3px;
  opacity: 0;
  transition: opacity 120ms ease;
}
.msg-assistant:hover .msg-actions,
.msg-user:hover .msg-actions { opacity: 1; }
.msg-user .msg-actions { align-self: flex-end; }
.msg-actions button {
  border: 0;
  background: transparent;
  color: var(--dsh-faint);
  font: inherit;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  padding: 0;
}
.msg-actions button:hover { color: var(--dsh-text); }
.msg-actions button:disabled { opacity: 0.5; cursor: default; }
.edit-box {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
  width: min(72%, 620px);
}
.edit-box textarea {
  width: 100%;
  min-height: 60px;
  resize: vertical;
  padding: 9px 12px;
  border: 1px solid var(--dsh-border);
  border-radius: 12px;
  background: var(--dsh-elev);
  color: var(--dsh-text);
  font: inherit;
  font-size: 13.5px;
  line-height: 1.6;
}
.edit-box textarea:focus { outline: none; border-color: var(--gold); }
.edit-actions { display: flex; gap: 6px; }
.edit-actions button {
  padding: 4px 10px;
  border: 1px solid var(--dsh-border);
  border-radius: 7px;
  background: var(--gold);
  color: var(--on-gold);
  font: inherit;
  font-size: 11.5px;
  cursor: pointer;
}
.edit-actions button.ghost { background: transparent; color: var(--dsh-dim); }
.edit-actions button:disabled { opacity: 0.5; cursor: default; }

.assistant-body :deep(h1),
.assistant-body :deep(h2),
.assistant-body :deep(h3) {
  margin: 10px 0 6px;
  font-size: 15px;
  font-weight: 650;
  line-height: 1.4;
}
.assistant-body :deep(h3) { font-size: 14px; }
.assistant-body :deep(strong) { font-weight: 650; color: var(--dsh-text); }
.assistant-body :deep(code) {
  padding: 1px 5px;
  border-radius: 5px;
  background: var(--bg-overlay);
  color: var(--dsh-text);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 0.9em;
}
.assistant-body :deep(pre) {
  margin: 8px 0;
  padding: 10px 12px;
  overflow-x: auto;
  border: 1px solid var(--dsh-border);
  border-radius: 9px;
  background: #141414;
}
.assistant-body :deep(pre code) {
  padding: 0;
  background: transparent;
  color: #d8d8d8;
  font-size: 11.5px;
  line-height: 1.6;
  white-space: pre;
}
.assistant-body :deep(pre.has-copy) { position: relative; padding-top: 30px; }
.assistant-body :deep(.md-code-lang) {
  position: absolute;
  top: 7px;
  left: 10px;
  color: var(--dsh-faint);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 10px;
  letter-spacing: 0.03em;
}
.assistant-body :deep(.md-code-copy) {
  position: absolute;
  top: 6px;
  right: 8px;
  padding: 1px 7px;
  border: 1px solid var(--dsh-border);
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 10.5px;
  cursor: pointer;
}
.assistant-body :deep(.md-code-copy:hover) { color: var(--dsh-text); border-color: var(--dsh-dim); }
.assistant-body :deep(.hljs) { background: transparent; padding: 0; }
.assistant-body :deep(ul),
.assistant-body :deep(ol) {
  margin: 6px 0;
  padding-left: 20px;
}
.assistant-body :deep(li) { margin: 2px 0; }
.assistant-body :deep(blockquote) {
  margin: 8px 0;
  padding: 4px 12px;
  border-left: 2px solid var(--dsh-border);
  color: var(--dsh-dim);
}
.assistant-body :deep(a) { color: #8ab4f8; text-decoration: none; }
.assistant-body :deep(a:hover) { text-decoration: underline; }
.assistant-body :deep(table) {
  display: block;
  width: max-content;
  max-width: 100%;
  overflow-x: auto;
  margin: 8px 0;
  border-collapse: collapse;
  font-size: 12.5px;
}
.assistant-body :deep(th),
.assistant-body :deep(td) {
  padding: 5px 10px;
  border: 1px solid var(--dsh-border);
  text-align: left;
}
.assistant-body :deep(th) { background: rgb(255 255 255 / 4%); font-weight: 600; }
.assistant-body :deep(hr) {
  margin: 12px 0;
  border: 0;
  border-top: 1px solid var(--dsh-border);
}

.file-popup {
  width: 100%;
  max-width: 760px;
  max-height: 260px;
  overflow-y: auto;
  margin: 0 auto 6px;
  padding: 5px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: var(--dsh-elev);
  box-shadow: 0 10px 28px rgb(0 0 0 / 28%);
}
.file-popup-head {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px;
  color: var(--dsh-faint);
  font-size: 11px;
}
.file-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 11.5px;
  text-align: left;
  cursor: pointer;
}
.file-item:hover { background: rgb(255 255 255 / 6%); color: var(--dsh-text); }
.file-path { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
.file-item small { flex: none; color: var(--dsh-faint); font-size: 10px; }
.file-empty { padding: 8px; color: var(--dsh-faint); font-size: 11.5px; }
.attach-chip.is-file { max-width: 360px; }
.file-ref-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dsh-text); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 10.5px; }
.slash-hints {
  width: 100%;
  max-width: 760px;
  margin: 0 auto 6px;
  padding: 5px;
  border: 1px solid var(--dsh-border);
  border-radius: 10px;
  background: var(--dsh-elev);
  box-shadow: 0 10px 28px rgb(0 0 0 / 25%);
}
.slash-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.slash-item:hover { background: rgb(255 255 255 / 6%); color: var(--dsh-text); }
.slash-item code { color: var(--dsh-text); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11.5px; }
.vision-warning {
  max-width: 760px;
  margin: 0 auto 6px;
  padding: 5px 10px;
  border: 1px solid rgb(229 181 103 / 35%);
  border-radius: 8px;
  background: rgb(229 181 103 / 8%);
  color: #e5b567;
  font-size: 11px;
}
.attach-chips { display: flex; flex-wrap: wrap; gap: 5px; max-width: 760px; margin: 0 auto 6px; }
.attach-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 260px;
  padding: 2px 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 999px;
  background: var(--dsh-elev);
  font-size: 11px;
}
.attach-chip a { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dsh-dim); text-decoration: none; }
.attach-thumb { width: 22px; height: 22px; flex: none; border-radius: 5px; object-fit: cover; }
.attach-chip button { border: 0; background: transparent; color: var(--dsh-faint); font: inherit; cursor: pointer; padding: 0; }
.attach-chip button:hover { color: #f87171; }
.composer-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.attach-btn {
  padding: 2px 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
}
.attach-btn:hover:not(:disabled) { color: var(--dsh-text); border-color: var(--dsh-dim); }
.attach-btn:disabled { opacity: 0.5; cursor: default; }

.settings-mask {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  justify-content: flex-end;
  background: rgb(0 0 0 / 42%);
}
.settings-panel {
  display: flex;
  flex-direction: column;
  width: min(560px, 94vw);
  height: 100%;
  background: var(--dsh-bg);
  border-left: 1px solid var(--dsh-border);
  box-shadow: -20px 0 50px rgb(0 0 0 / 35%);
}
.shortcut-panel {
  position: fixed;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  width: min(520px, 92vw);
  max-height: 80vh;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--dsh-border);
  border-radius: 12px;
  background: var(--dsh-bg);
  box-shadow: 0 24px 70px rgb(0 0 0 / 45%);
}
.shortcut-list { padding: 8px 10px 14px; overflow-y: auto; }
.shortcut-row { display: flex; align-items: center; gap: 12px; padding: 7px 8px; border-bottom: 1px solid var(--dsh-border); font-size: 12px; color: var(--dsh-dim); }
.shortcut-row:last-child { border-bottom: 0; }
.shortcut-row kbd {
  flex: none;
  min-width: 160px;
  padding: 3px 7px;
  border: 1px solid var(--dsh-border);
  border-radius: 6px;
  background: var(--dsh-elev);
  color: var(--dsh-text);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 10.5px;
}
.settings-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px;
  border-bottom: 1px solid var(--dsh-border);
  font-size: 14px;
}
.settings-body { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 14px 16px 30px; }
.settings-section { margin-bottom: 22px; }
.settings-section h3 { margin: 0 0 10px; color: var(--dsh-dim); font-size: 11.5px; font-weight: 600; letter-spacing: 0.03em; }
.theme-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.theme-card {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px;
  border: 1px solid var(--dsh-border);
  border-radius: 9px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.theme-card:hover { border-color: var(--dsh-dim); }
.theme-card.is-active { border-color: var(--gold); background: rgb(255 255 255 / 5%); }
.theme-swatch { display: flex; height: 18px; overflow: hidden; border-radius: 5px; }
.theme-swatch i { flex: 1 1 auto; }
.theme-label { margin-top: 2px; color: var(--dsh-text); font-size: 12px; }
.theme-card small { color: var(--dsh-faint); font-size: 10.5px; line-height: 1.4; }
.settings-row { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.settings-row label { width: 60px; flex: none; color: var(--dsh-faint); font-size: 11.5px; }
.seg { display: flex; flex-wrap: wrap; gap: 4px; }
.seg--wide { width: 100%; }
.seg button {
  padding: 4px 10px;
  border: 1px solid var(--dsh-border);
  border-radius: 7px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 11.5px;
  cursor: pointer;
}
.seg button:hover { color: var(--dsh-text); border-color: var(--dsh-dim); }
.seg button.is-active { background: rgb(255 255 255 / 8%); border-color: var(--dsh-dim); color: var(--dsh-text); }
.seg button:disabled { opacity: 0.5; cursor: default; }
.perm-summary { margin-bottom: 6px; color: var(--dsh-faint); font-size: 11.5px; }
.perm-list { max-height: 220px; overflow-y: auto; border: 1px solid var(--dsh-border); border-radius: 8px; }
.perm-row { display: flex; align-items: center; gap: 8px; padding: 5px 8px; border-bottom: 1px solid var(--dsh-border); font-size: 11.5px; }
.perm-row:last-child { border-bottom: 0; }
.perm-name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dsh-dim); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
.perm-row.needs-approval .perm-name { color: var(--dsh-text); }
.perm-badge { flex: none; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--dsh-border); color: var(--dsh-faint); font-size: 10px; }
.perm-row.needs-approval .perm-badge { color: #e5b567; border-color: rgb(229 181 103 / 40%); }
.settings-kv { display: grid; grid-template-columns: 72px 1fr; gap: 6px 10px; margin: 0 0 10px; font-size: 12px; }
.settings-kv dt { color: var(--dsh-faint); }
.settings-kv dd { margin: 0; color: var(--dsh-text); word-break: break-all; }
.settings-hint { margin: 6px 0 8px; color: var(--dsh-faint); font-size: 10.5px; line-height: 1.5; }
.ctx-meter { height: 5px; overflow: hidden; border-radius: 999px; background: rgb(255 255 255 / 8%); }
.ctx-meter i { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, #8a7a52, #e5b567); transition: width 200ms ease; }
.task-panel {
  display: flex;
  flex-direction: column;
  width: min(720px, 96vw);
  height: 100%;
  margin-left: auto;
  background: var(--dsh-bg);
  border-left: 1px solid var(--dsh-border);
  box-shadow: -20px 0 50px rgb(0 0 0 / 35%);
}
.task-agents {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--dsh-border);
}
.agent-chip {
  padding: 3px 9px;
  border: 1px solid var(--dsh-border);
  border-radius: 999px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  font-size: 10.5px;
  cursor: pointer;
}
.agent-chip:hover { border-color: var(--dsh-dim); color: var(--dsh-text); }
.agent-chip.is-active { background: rgb(255 255 255 / 9%); color: var(--dsh-text); border-color: var(--dsh-dim); }
.agent-running {
  margin-left: 3px;
  padding: 0 4px;
  border-radius: 999px;
  background: #e5b567;
  color: #151517;
  font-size: 9px;
  font-weight: 600;
}
.task-body { flex: 1 1 auto; min-height: 0; display: flex; }
.task-list { width: 300px; flex: none; overflow-y: auto; border-right: 1px solid var(--dsh-border); padding: 8px; }
.task-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
  padding: 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsh-dim);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.task-row:hover { background: rgb(255 255 255 / 5%); }
.task-row.is-active { background: rgb(255 255 255 / 9%); }
.task-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.task-title { overflow: hidden; color: var(--dsh-text); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.task-row small { color: var(--dsh-faint); font-size: 10px; }
.task-dot { width: 6px; height: 6px; flex: none; margin-top: 5px; border-radius: 50%; background: var(--dsh-faint); }
.task-dot.is-running { background: #e5b567; animation: dsh-pulse 1.2s ease-in-out infinite; }
.task-dot.is-done { background: #4ade80; }
.task-dot.is-failed { background: #f87171; }
.task-dot.is-cancelled { background: var(--dsh-faint); }
.task-live { flex: none; color: #e5b567; font-size: 9.5px; }
.task-detail { flex: 1 1 auto; min-width: 0; overflow-y: auto; padding: 12px 14px; }
.task-detail-head { display: flex; flex-direction: column; gap: 3px; margin-bottom: 8px; }
.task-detail-head strong { font-size: 13px; color: var(--dsh-text); }
.task-detail-head span { color: var(--dsh-faint); font-size: 10.5px; }
.task-events { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.task-event { padding: 7px 9px; border: 1px solid var(--dsh-border); border-radius: 8px; background: rgb(255 255 255 / 2%); }
.task-event-type { color: var(--dsh-faint); font-size: 10px; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
.task-event-text { margin-top: 4px; color: var(--dsh-dim); font-size: 11.5px; white-space: pre-wrap; }
.task-event pre { margin: 4px 0 0; max-height: 180px; overflow: auto; color: var(--dsh-dim); font-size: 10px; white-space: pre-wrap; }
.task-result { margin-top: 10px; padding: 8px 10px; border: 1px solid rgb(74 222 128 / 20%); border-radius: 8px; color: var(--dsh-dim); font-size: 11.5px; white-space: pre-wrap; }
.task-error { margin-top: 10px; padding: 8px 10px; border: 1px solid rgb(248 113 113 / 25%); border-radius: 8px; color: #f0a3a3; font-size: 11.5px; white-space: pre-wrap; }

@media (max-width: 860px) {
  .dsh-side { display: none; }
  .dsh-sessions {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    z-index: 80;
    box-shadow: 14px 0 34px rgb(0 0 0 / 35%);
  }
  .dsh-scroll { padding: 18px 14px 6px; }
  .dsh-composer-wrap { padding: 8px 12px 16px; }
  .user-bubble { max-width: 88%; }
}
</style>
