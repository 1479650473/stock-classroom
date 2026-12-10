/**
 * Streaming chat-completions client for the native harness.
 *
 * P0 talks the OpenAI-compatible /chat/completions protocol (DeepSeek's primary
 * API), with a streaming SSE parser and tool-call assembly. Additional adapters
 * (Anthropic Messages, Responses) live behind the same `streamChat` shape later.
 */

export interface ToolCall {
  id: string
  name: string
  arguments: string
}

export interface Usage {
  inputTokens: number
  outputTokens: number
  totalTokens: number
  /** 命中 prompt cache 的输入 token（DeepSeek 返回 prompt_cache_hit_tokens）。 */
  cachedTokens?: number
  /** 推理 token（部分模型返回 completion_tokens_details.reasoning_tokens）。 */
  reasoningTokens?: number
}

export type LlmContentBlock =
  | { type: 'text'; text: string }
  | {
      type: 'image_url'
      image_url: { url: string; detail?: 'low' | 'high' | 'original' | 'auto' }
    }

export interface LlmMessage {
  role: 'system' | 'user' | 'assistant' | 'tool'
  content: string | LlmContentBlock[] | null
  /** 思考模式：带 tools 的请求必须把历史 reasoning_content 原样回传。 */
  reasoning_content?: string
  tool_calls?: Array<{
    id: string
    type: 'function'
    function: { name: string; arguments: string }
  }>
  tool_call_id?: string
  name?: string
}

export interface ToolDefinition {
  type: 'function'
  function: {
    name: string
    description: string
    parameters: Record<string, unknown>
  }
}

export interface CompleteChatOptions {
  baseURL: string
  apiKey: string
  model: string
  messages: LlmMessage[]
  signal: AbortSignal
  maxTokens?: number
  thinkingMode?: 'enabled' | 'disabled'
  reasoningEffort?: 'low' | 'high' | 'max'
}

/** Non-streaming completion used for internal work (history compaction). */
export async function completeChat(options: CompleteChatOptions): Promise<string> {
  const response = await fetch(endpoint(options.baseURL), {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${options.apiKey}`,
    },
    body: JSON.stringify({
      model: options.model,
      messages: options.messages,
      stream: false,
      max_tokens: options.maxTokens ?? 500,
      ...(options.thinkingMode ? { thinking: { type: options.thinkingMode } } : {}),
      ...(options.thinkingMode !== 'disabled' && options.reasoningEffort
        ? { reasoning_effort: options.reasoningEffort }
        : {}),
    }),
    signal: options.signal,
  })
  if (!response.ok) throw new Error(`LLM_HTTP_${response.status}`)
  const body = (await response.json()) as {
    choices?: Array<{ message?: { content?: string | null } }>
  }
  return body.choices?.[0]?.message?.content?.trim() ?? ''
}

export interface StreamChatOptions {
  baseURL: string
  apiKey: string
  model: string
  messages: LlmMessage[]
  tools: ToolDefinition[]
  signal: AbortSignal
  onText?: (delta: string) => void
  onReasoning?: (delta: string) => void
  thinkingMode?: 'enabled' | 'disabled'
  reasoningEffort?: 'low' | 'high' | 'max'
}

export interface StreamChatResult {
  content: string
  reasoning: string
  toolCalls: ToolCall[]
  usage: Usage | null
}

interface ToolCallAccumulator {
  index: number
  id: string
  name: string
  arguments: string
}

function endpoint(baseURL: string): string {
  const base = baseURL.replace(/\/+$/, '')
  if (base.endsWith('/chat/completions')) return base
  if (base.endsWith('/v1')) return `${base}/chat/completions`
  return `${base}/chat/completions`
}

function asUsage(raw: unknown): Usage | null {
  if (raw === null || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  const input = Number(value.prompt_tokens ?? 0)
  const output = Number(value.completion_tokens ?? 0)
  const total = Number(value.total_tokens ?? input + output)
  if (!Number.isFinite(input) || !Number.isFinite(output) || !Number.isFinite(total)) {
    return null
  }
  const cached = Number(
    value.prompt_cache_hit_tokens ?? value.prompt_tokens_details?.cached_tokens ?? 0,
  )
  const details = value.completion_tokens_details as Record<string, unknown> | undefined
  const reasoning = Number(details?.reasoning_tokens ?? 0)
  return {
    inputTokens: input,
    outputTokens: output,
    totalTokens: total,
    ...(Number.isFinite(cached) && cached > 0 ? { cachedTokens: cached } : {}),
    ...(Number.isFinite(reasoning) && reasoning > 0 ? { reasoningTokens: reasoning } : {}),
  }
}

/**
 * One model call with streaming text/reasoning and assembled tool calls.
 * Throws `Error("LLM_HTTP_<status>")` on non-2xx without echoing the key or body.
 */
export async function streamChat(options: StreamChatOptions): Promise<StreamChatResult> {
  const body: Record<string, unknown> = {
    model: options.model,
    messages: options.messages,
    stream: true,
    stream_options: { include_usage: true },
  }
  if (options.tools.length > 0) body.tools = options.tools
  // 官方：thinking 默认 enabled；关闭时不要传 reasoning_effort。
  if (options.thinkingMode) body.thinking = { type: options.thinkingMode }
  if (options.thinkingMode !== 'disabled' && options.reasoningEffort) {
    body.reasoning_effort = options.reasoningEffort
  }

  let response: Response
  try {
    response = await fetch(endpoint(options.baseURL), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        Authorization: `Bearer ${options.apiKey}`,
      },
      body: JSON.stringify(body),
      signal: options.signal,
    })
  } catch (error) {
    if (options.signal.aborted) throw error
    throw new Error(`LLM_NETWORK_${error instanceof Error ? error.name : 'ERROR'}`)
  }
  if (!response.ok) {
    throw new Error(`LLM_HTTP_${response.status}`)
  }
  if (response.body === null) throw new Error('LLM_EMPTY_BODY')

  let content = ''
  let reasoning = ''
  let usage: Usage | null = null
  const toolCalls = new Map<number, ToolCallAccumulator>()
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  const consume = (line: string): void => {
    const text = line.trim()
    if (!text.startsWith('data:')) return
    const payload = text.slice(5).trim()
    if (!payload || payload === '[DONE]') return
    let chunk: Record<string, unknown>
    try {
      chunk = JSON.parse(payload) as Record<string, unknown>
    } catch {
      return
    }
    if (chunk.usage !== undefined) usage = asUsage(chunk.usage) ?? usage
    const choices = Array.isArray(chunk.choices) ? chunk.choices : []
    const first = choices[0]
    if (first === null || typeof first !== 'object') return
    const delta = (first as Record<string, unknown>).delta
    if (delta === null || typeof delta !== 'object') return
    const record = delta as Record<string, unknown>
    const reasoningDelta = record.reasoning_content
    if (typeof reasoningDelta === 'string' && reasoningDelta.length > 0) {
      reasoning += reasoningDelta
      options.onReasoning?.(reasoningDelta)
    }
    const textDelta = record.content
    if (typeof textDelta === 'string' && textDelta.length > 0) {
      content += textDelta
      options.onText?.(textDelta)
    }
    const calls = record.tool_calls
    if (!Array.isArray(calls)) return
    for (const rawCall of calls) {
      if (rawCall === null || typeof rawCall !== 'object') continue
      const call = rawCall as Record<string, unknown>
      const index = Number(call.index ?? 0)
      const current = toolCalls.get(index) ?? { index, id: '', name: '', arguments: '' }
      if (typeof call.id === 'string' && call.id) current.id = call.id
      const fn = call.function
      if (fn !== null && typeof fn === 'object') {
        const fnRecord = fn as Record<string, unknown>
        if (typeof fnRecord.name === 'string' && fnRecord.name) current.name = fnRecord.name
        if (typeof fnRecord.arguments === 'string') current.arguments += fnRecord.arguments
      }
      toolCalls.set(index, current)
    }
  }

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let newline = buffer.indexOf('\n')
    while (newline >= 0) {
      consume(buffer.slice(0, newline))
      buffer = buffer.slice(newline + 1)
      newline = buffer.indexOf('\n')
    }
  }
  buffer += decoder.decode()
  if (buffer) consume(buffer)

  const assembled = [...toolCalls.values()]
    .sort((a, b) => a.index - b.index)
    .filter((call) => call.name.length > 0)
    .map((call) => ({
      id: call.id || `call_${call.index}_${Date.now()}`,
      name: call.name,
      arguments: call.arguments || '{}',
    }))
  return { content, reasoning, toolCalls: assembled, usage }
}
