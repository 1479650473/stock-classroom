/**
 * Native harness agent loop.
 *
 * One model call may request tools; each tool result is fed back until the model
 * answers or the step budget is reached. Durable facts go to the session log;
 * transient deltas only stream to the host. The event names intentionally match
 * the DSH reference so the timeline/SSE layer can be ported incrementally.
 */
import { randomUUID } from 'node:crypto'
import type { EngineConfig } from './config.ts'
import type { EngineEvent } from './protocol.ts'
import { completeChat, streamChat, type LlmMessage, type Usage } from './llm.ts'
import { SessionStore } from './session.ts'
import { ToolRegistry } from './tools.ts'

export interface AgentSnapshot {
  status: 'idle' | 'running' | 'error'
  sessionId: string
  model: string
  lastSeq: number
  messageCount: number
  turn: number
  steps: number
  tools: string[]
  usage: Usage
  thinkingMode: 'enabled' | 'disabled'
  reasoningEffort: '' | 'low' | 'high' | 'max'
  context: { used: number; limit: number; percent: number }
}

const EMPTY_USAGE = (): Usage => ({ inputTokens: 0, outputTokens: 0, totalTokens: 0 })

export class AgentLoop {
  readonly session: SessionStore
  private readonly config: EngineConfig
  private readonly tools: ToolRegistry
  private readonly emit: (event: EngineEvent) => void
  private readonly history: LlmMessage[]
  private status: AgentSnapshot['status'] = 'idle'
  private controller: AbortController | null = null
  private turn = 0
  private usage: Usage = EMPTY_USAGE()
  private lastInputTokens = 0
  private readonly approvals = new Map<
    string,
    {
      resolve: (
        approved: boolean,
        reason?: 'approved' | 'denied' | 'timeout' | 'aborted',
      ) => void
      timer: NodeJS.Timeout
      callId: string
      name: string
      arguments: string
      reason: string
    }
  >()

  constructor(
    config: EngineConfig,
    session: SessionStore,
    tools: ToolRegistry,
    emit: (event: EngineEvent) => void,
  ) {
    this.config = config
    this.session = session
    this.tools = tools
    this.emit = emit
    this.history = [
      { role: 'system', content: config.systemPrompt },
      ...session.historyMessages().map<LlmMessage>(({ role, text, reasoning }) => ({
        role,
        content: text,
        ...(reasoning ? { reasoning_content: reasoning } : {}),
      })),
    ]
  }

  snapshot(): AgentSnapshot {
    return {
      status: this.status,
      sessionId: this.session.sessionId,
      model: this.config.model,
      lastSeq: this.session.lastSeq,
      messageCount: this.session.messageCount(),
      turn: this.turn,
      steps: 0,
      tools: this.tools.names(),
      usage: { ...this.usage },
      thinkingMode: this.config.thinkingMode,
      reasoningEffort: this.config.reasoningEffort,
      context: {
        used: this.lastInputTokens,
        limit: this.config.contextWindow,
        percent:
          this.config.contextWindow > 0
            ? Math.min(100, Math.round((this.lastInputTokens / this.config.contextWindow) * 1000) / 10)
            : 0,
      },
    }
  }

  interrupt(): boolean {
    if (this.controller === null) return false
    this.controller.abort()
    return true
  }

  /** Host answers a pending tool approval request. */
  resolveApproval(approvalId: string, approved: boolean): boolean {
    const pending = this.approvals.get(approvalId)
    if (pending === undefined) return false
    this.approvals.delete(approvalId)
    clearTimeout(pending.timer)
    pending.resolve(approved)
    return true
  }

  pendingApprovals(): Array<{
    approval_id: string
    call_id: string
    name: string
    arguments: string
    reason: string
  }> {
    return [...this.approvals.entries()].map(([approvalId, pending]) => ({
      approval_id: approvalId,
      call_id: pending.callId,
      name: pending.name,
      arguments: pending.arguments,
      reason: pending.reason,
    }))
  }

  private waitApproval(
    approvalId: string,
    signal: AbortSignal,
    meta: { callId: string; name: string; arguments: string; reason: string },
  ): Promise<{
    approved: boolean
    reason: 'approved' | 'denied' | 'timeout' | 'aborted'
  }> {
    return new Promise((resolve) => {
      let settled = false
      const finish = (
        approved: boolean,
        reason: 'approved' | 'denied' | 'timeout' | 'aborted' = approved
          ? 'approved'
          : 'denied',
      ): void => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        this.approvals.delete(approvalId)
        resolve({ approved, reason })
      }
      const timer = setTimeout(
        () => finish(false, 'timeout'),
        this.config.approvalTimeoutMs,
      )
      this.approvals.set(approvalId, { resolve: finish, timer, ...meta })
      signal.addEventListener('abort', () => finish(false, 'aborted'), { once: true })
    })
  }

  /**
   * 长会话压缩：超过阈值时把一个安全的 user 边界之前的消息总结成一条摘要，
   * 保留最近的工具调用/结果配对完整；摘要失败则退化为“已省略”提示。
   */
  private async compressHistory(signal: AbortSignal): Promise<void> {
    const after = this.config.compressAfter
    if (after <= 0 || this.history.length <= after) return
    let split = Math.max(1, this.history.length - this.config.compressKeep)
    while (split > 0 && this.history[split]?.role !== 'user') split -= 1
    if (split <= 0) return
    const removed = this.history.slice(0, split)
    const transcript = removed
      .map((message) => {
        const role = message.role
        if (role === 'tool') {
          return `[tool:${message.name ?? ''}] ${String(message.content ?? '').slice(0, 600)}`
        }
        const calls =
          message.tool_calls && message.tool_calls.length > 0
            ? ` (calls: ${message.tool_calls.map((call) => call.function.name).join(', ')})`
            : ''
        return `[${role}] ${String(message.content ?? '').slice(0, 1_200)}${calls}`
      })
      .join('\n')
      .slice(0, 30_000)
    let summary = ''
    try {
      summary = await completeChat({
        baseURL: this.config.baseURL,
        apiKey: this.config.apiKey,
        model: this.config.model,
        messages: [
          {
            role: 'system',
            content:
              '你是对话压缩器。把较早的对话总结成中文要点，保留：老板目标、已做决定、' +
              '关键数据/结论、未完成事项、工具失败原因。不要编造，不要加建议。',
          },
          { role: 'user', content: transcript },
        ],
        signal,
        maxTokens: 500,
        thinkingMode: this.config.thinkingMode,
        ...(this.config.thinkingMode === 'enabled' && this.config.reasoningEffort
          ? { reasoningEffort: this.config.reasoningEffort }
          : {}),
      })
    } catch {
      summary = ''
    }
    if (!summary.trim()) {
      summary = `较早的 ${removed.length} 条消息已自动省略（压缩调用失败）。`
    }
    this.history.splice(0, split, {
      role: 'assistant',
      content: `[历史对话摘要]\n${summary.trim()}`,
    })
    this.emit({
      type: 'compaction',
      removed: removed.length,
      kept: this.history.length,
      summary: summary.trim().slice(0, 800),
      at: new Date().toISOString(),
    })
  }

  /** Runs asynchronously; the IPC command is acknowledged before this starts. */
  async run(
    text: string,
    requestId: string,
    attachments: Array<Record<string, unknown>> = [],
    images: Array<{ media_type?: string; data?: string; filename?: string }> = [],
  ): Promise<void> {
    if (this.status === 'running') throw new Error('harness_busy')
    if (!this.config.apiKey) throw new Error('harness_missing_api_key')
    this.status = 'running'
    this.turn += 1
    const turn = this.turn
    const controller = new AbortController()
    this.controller = controller
    this.emit({ type: 'status', status: 'running', at: new Date().toISOString() })
    this.emit({ type: 'turn', action: 'start', turn, at: new Date().toISOString() })

    const user = this.session.userMessage(
      text,
      requestId,
      attachments.length > 0 ? { attachments } : {},
    )
    this.emit({
      type: 'message',
      role: 'user',
      text,
      seq: user.seq,
      at: user.at,
      ...(attachments.length > 0 ? { attachments } : {}),
    })
    const userContent: LlmMessage['content'] =
      images.length > 0
        ? [
            { type: 'text' as const, text },
            ...images.map((image) => ({
              type: 'image_url' as const,
              image_url: {
                url: `data:${image.media_type ?? 'image/png'};base64,${image.data ?? ''}`,
                detail: 'auto' as const,
              },
            })),
          ]
        : text
    this.history.push({ role: 'user', content: userContent })
    await this.compressHistory(controller.signal)
    let lastOutcome: 'committed' | 'abandoned' = 'committed'
    let steps = 0

    try {
      for (steps = 1; steps <= this.config.maxSteps; steps += 1) {
        if (controller.signal.aborted) throw new DOMException('aborted', 'AbortError')
        const stepStartedAt = Date.now()
        this.emit({
          type: 'assistant_start',
          turn,
          step: steps,
          at: new Date().toISOString(),
        })
        const result = await streamChat({
          baseURL: this.config.baseURL,
          apiKey: this.config.apiKey,
          model: this.config.model,
          messages: this.history,
          tools: this.tools.definitions(),
          signal: controller.signal,
          thinkingMode: this.config.thinkingMode,
          ...(this.config.thinkingMode === 'enabled' && this.config.reasoningEffort
            ? { reasoningEffort: this.config.reasoningEffort }
            : {}),
          onText: (delta) => {
            this.emit({
              type: 'assistant_delta',
              turn,
              step: steps,
              text: delta,
              at: new Date().toISOString(),
            })
          },
          onReasoning: (delta) => {
            this.emit({
              type: 'reasoning_delta',
              turn,
              step: steps,
              text: delta,
              at: new Date().toISOString(),
            })
          },
        })
        if (result.usage !== null) this.addUsage(result.usage)
        const stepDurationMs = Date.now() - stepStartedAt

        if (result.toolCalls.length === 0) {
          if (result.content.trim()) {
            const message = this.session.assistantMessage(result.content, {
              turn,
              step: steps,
              duration_ms: stepDurationMs,
              ...(result.reasoning ? { reasoning: result.reasoning } : {}),
              ...(result.usage !== null ? { usage: result.usage } : {}),
            })
            this.emit({
              type: 'message',
              role: 'assistant',
              text: result.content,
              seq: message.seq,
              at: message.at,
              duration_ms: stepDurationMs,
              ...(result.reasoning ? { reasoning: result.reasoning } : {}),
              ...(result.usage !== null ? { usage: result.usage } : {}),
            })
            this.emit({
              type: 'assistant_end',
              outcome: 'committed',
              seq: message.seq,
              at: new Date().toISOString(),
            })
          } else {
            this.emit({
              type: 'assistant_end',
              outcome: 'committed',
              at: new Date().toISOString(),
            })
          }
          this.history.push({
            role: 'assistant',
            content: result.content,
            ...(result.reasoning ? { reasoning_content: result.reasoning } : {}),
          })
          break
        }

        // Persist visible text (if any) before the tool calls, mirroring DSH's
        // surface message semantics; tool calls themselves are durable events.
        // Reasoning-only content is not surfaced as an empty chat bubble.
        if (result.content.trim()) {
          const message = this.session.assistantMessage(result.content, {
            turn,
            step: steps,
            duration_ms: stepDurationMs,
            ...(result.reasoning ? { reasoning: result.reasoning } : {}),
            ...(result.usage !== null ? { usage: result.usage } : {}),
          })
          this.emit({
            type: 'message',
            role: 'assistant',
            text: result.content,
            seq: message.seq,
            at: message.at,
            duration_ms: stepDurationMs,
            ...(result.reasoning ? { reasoning: result.reasoning } : {}),
            ...(result.usage !== null ? { usage: result.usage } : {}),
          })
        }
        this.history.push({
          role: 'assistant',
          content: result.content || null,
          ...(result.reasoning ? { reasoning_content: result.reasoning } : {}),
          tool_calls: result.toolCalls.map((call) => ({
            id: call.id,
            type: 'function',
            function: { name: call.name, arguments: call.arguments },
          })),
        })

        for (const call of result.toolCalls) {
          if (controller.signal.aborted) throw new DOMException('aborted', 'AbortError')
          const toolStartedAt = Date.now()
          const callEvent = this.session.toolCall(call.id, call.name, call.arguments)
          this.emit({
            type: 'tool_call',
            call_id: call.id,
            name: call.name,
            arguments: call.arguments,
            seq: callEvent.seq,
            turn,
            step: steps,
            at: callEvent.at,
          })
          if (this.tools.requiresApproval(call.name)) {
            const approvalId = randomUUID()
            const approvalReason = '该工具会修改公司账本或产生外部副作用，需要老板确认'
            this.emit({
              type: 'approval_request',
              approval_id: approvalId,
              call_id: call.id,
              name: call.name,
              arguments: call.arguments,
              reason: approvalReason,
              at: new Date().toISOString(),
            })
            const resolution = await this.waitApproval(approvalId, controller.signal, {
              callId: call.id,
              name: call.name,
              arguments: call.arguments,
              reason: approvalReason,
            })
            this.emit({
              type: 'approval_resolved',
              approval_id: approvalId,
              call_id: call.id,
              approved: resolution.approved,
              approval_reason: resolution.reason,
              at: new Date().toISOString(),
            })
            if (!resolution.approved) {
              const denial =
                resolution.reason === 'timeout'
                  ? '审批超时，工具未执行'
                  : resolution.reason === 'aborted'
                    ? '任务已中断，工具未执行'
                    : '用户拒绝执行该工具'
              const denied = JSON.stringify({ error: denial })
              const toolDurationMs = Date.now() - toolStartedAt
              const resultEvent = this.session.toolResult(call.id, call.name, denied, true, {
                duration_ms: toolDurationMs,
              })
              this.emit({
                type: 'tool_result',
                call_id: call.id,
                name: call.name,
                output: denied,
                is_error: true,
                seq: resultEvent.seq,
                at: resultEvent.at,
                duration_ms: toolDurationMs,
              })
              this.history.push({
                role: 'tool',
                tool_call_id: call.id,
                name: call.name,
                content: denied,
              })
              continue
            }
          }
          let args: Record<string, unknown> = {}
          try {
            const parsed = JSON.parse(call.arguments) as unknown
            if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
              args = parsed as Record<string, unknown>
            }
          } catch {
            // Same handling as the reference: a malformed argument object is
            // reported to the model as a tool error, not thrown out of the loop.
          }
          const outcome = await this.tools.call(call.name, args, {
            signal: controller.signal,
          })
          const output = outcome.ok
            ? JSON.stringify(outcome.result ?? null)
            : JSON.stringify({ error: outcome.error ?? 'tool failed' })
          const toolDurationMs = Date.now() - toolStartedAt
          const resultEvent = this.session.toolResult(
            call.id,
            call.name,
            output,
            !outcome.ok,
            { duration_ms: toolDurationMs },
          )
          this.emit({
            type: 'tool_result',
            call_id: call.id,
            name: call.name,
            output,
            is_error: !outcome.ok,
            seq: resultEvent.seq,
            at: resultEvent.at,
            duration_ms: toolDurationMs,
          })
          this.history.push({
            role: 'tool',
            tool_call_id: call.id,
            name: call.name,
            content: output,
          })
        }
      }
      if (steps > this.config.maxSteps) {
        this.emit({
          type: 'error',
          code: 'harness_step_limit',
          message: `达到最大工具步数 ${this.config.maxSteps}`,
          at: new Date().toISOString(),
        })
        this.emit({ type: 'assistant_end', outcome: 'abandoned', at: new Date().toISOString() })
      }
    } catch (error) {
      if (controller.signal.aborted) {
        lastOutcome = 'abandoned'
        this.emit({
          type: 'assistant_end',
          outcome: 'abandoned',
          at: new Date().toISOString(),
        })
      } else {
        const message = error instanceof Error ? error.message : 'harness_error'
        this.emit({
          type: 'error',
          code: message.startsWith('LLM_HTTP_')
            ? 'harness_llm_http'
            : message.startsWith('LLM_NETWORK_')
              ? 'harness_llm_network'
              : 'harness_error',
          message: message.startsWith('LLM_HTTP_')
            ? `模型 API 返回 ${message.slice('LLM_HTTP_'.length)}`
            : message.startsWith('LLM_NETWORK_')
              ? '模型 API 连接失败'
              : message === 'harness_missing_api_key'
                ? '原生引擎未配置模型 API Key'
                : message,
          at: new Date().toISOString(),
        })
        this.status = 'error'
      }
    } finally {
      this.controller = null
      this.emit({
        type: 'turn',
        action: 'end',
        turn,
        outcome: lastOutcome,
        at: new Date().toISOString(),
      })
      this.session.append('turn/end', { turn, outcome: lastOutcome, steps })
      if (this.status !== 'error') this.status = 'idle'
      this.emit({ type: 'status', status: this.status, at: new Date().toISOString() })
      if (this.status === 'error') this.status = 'idle'
    }
  }

  private addUsage(usage: Usage): void {
    this.usage = {
      inputTokens: this.usage.inputTokens + usage.inputTokens,
      outputTokens: this.usage.outputTokens + usage.outputTokens,
      totalTokens: this.usage.totalTokens + usage.totalTokens,
      ...(usage.cachedTokens !== undefined
        ? { cachedTokens: (this.usage.cachedTokens ?? 0) + usage.cachedTokens }
        : this.usage.cachedTokens !== undefined
          ? { cachedTokens: this.usage.cachedTokens }
          : {}),
      ...(usage.reasoningTokens !== undefined
        ? { reasoningTokens: (this.usage.reasoningTokens ?? 0) + usage.reasoningTokens }
        : this.usage.reasoningTokens !== undefined
          ? { reasoningTokens: this.usage.reasoningTokens }
          : {}),
    }
    this.lastInputTokens = usage.inputTokens
  }
}
