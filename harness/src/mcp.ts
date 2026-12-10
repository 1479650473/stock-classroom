/**
 * Minimal MCP (Model Context Protocol) stdio client for the native harness.
 *
 * The stock-classroom company tools are served by `backend.mcp_server` over
 * newline-delimited JSON-RPC. This client performs the standard handshake,
 * discovers tools and calls them, so the engine talks to company capabilities
 * through MCP instead of ad-hoc HTTP endpoints.
 */
import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { createInterface } from 'node:readline'

export interface McpTool {
  name: string
  description: string
  inputSchema: Record<string, unknown>
  readOnly: boolean
}

export interface McpCallResult {
  text: string
  parsed: unknown
  isError: boolean
}

interface Pending {
  resolve: (value: Record<string, unknown>) => void
  reject: (error: Error) => void
  timer: NodeJS.Timeout
}

export interface McpClientOptions {
  command?: string[]
  env?: NodeJS.ProcessEnv
  cwd?: string
  requestTimeoutMs?: number
}

export class McpClient {
  private readonly command: string[]
  private readonly options: McpClientOptions
  private child: ChildProcessWithoutNullStreams | null = null
  private readonly pending = new Map<number, Pending>()
  private nextId = 0
  private tools: McpTool[] = []
  private initialized = false
  private starting: Promise<McpTool[]> | null = null

  constructor(options: McpClientOptions = {}) {
    const python = process.env.HARNESS_PYTHON || 'python'
    this.command =
      options.command ??
      (process.env.HARNESS_MCP_COMMAND
        ? process.env.HARNESS_MCP_COMMAND.split(/\s+/).filter(Boolean)
        : [python, '-m', 'backend.mcp_server'])
    this.options = options
  }

  get toolList(): readonly McpTool[] {
    return this.tools
  }

  get ready(): boolean {
    return this.initialized
  }

  /** 启动或复用 MCP 连接；进程退出后下一次调用会自动重建。 */
  async start(): Promise<McpTool[]> {
    if (this.initialized) return this.tools
    if (this.starting !== null) return this.starting
    this.starting = this.startInternal().finally(() => {
      this.starting = null
    })
    return this.starting
  }

  private async startInternal(): Promise<McpTool[]> {
    this.child?.kill()
    this.child = null
    const child = spawn(this.command[0], this.command.slice(1), {
      cwd: this.options.cwd ?? process.cwd(),
      env: { ...process.env, ...(this.options.env ?? {}) },
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    })
    this.child = child
    child.stderr.on('data', (chunk: Buffer) => {
      const text = chunk.toString('utf8').trim()
      if (text) process.stderr.write(`[mcp] ${text}\n`)
    })
    child.on('exit', (code) => {
      this.initialized = false
      if (this.child === child) this.child = null
      for (const pending of this.pending.values()) {
        clearTimeout(pending.timer)
        pending.reject(new Error(`mcp_exited_${code ?? 'unknown'}`))
      }
      this.pending.clear()
    })
    const rl = createInterface({ input: child.stdout, crlfDelay: Infinity })
    rl.on('line', (line) => this.handleLine(line))

    const init = await this.request('initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'stock-classroom-native-harness', version: '0.1.0' },
    })
    if (!init || typeof init !== 'object') throw new Error('mcp_initialize_failed')
    this.notify('notifications/initialized', {})
    const list = (await this.request('tools/list', {})) as {
      tools?: Array<Record<string, unknown>>
    }
    this.tools = (list.tools ?? [])
      .filter(
        (tool): tool is Record<string, unknown> =>
          tool !== null && typeof tool === 'object' && typeof tool.name === 'string',
      )
      .map((tool) => {
        const annotations =
          tool.annotations !== null && typeof tool.annotations === 'object'
            ? (tool.annotations as Record<string, unknown>)
            : {}
        const inputSchema =
          tool.inputSchema !== null && typeof tool.inputSchema === 'object'
            ? (tool.inputSchema as Record<string, unknown>)
            : { type: 'object', properties: {} }
        return {
          name: String(tool.name),
          description: typeof tool.description === 'string' ? tool.description : '',
          inputSchema,
          readOnly: annotations.readOnlyHint !== false,
        }
      })
    this.initialized = true
    return this.tools
  }

  async callTool(
    name: string,
    args: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<McpCallResult> {
    if (!this.initialized) await this.start()
    const response = await this.request(
      'tools/call',
      { name, arguments: args },
      signal,
    )
    const error = response.error
    if (error !== undefined && error !== null) {
      const record = error as Record<string, unknown>
      return {
        text: typeof record.message === 'string' ? record.message : 'MCP 工具调用失败',
        parsed: error,
        isError: true,
      }
    }
    const content = Array.isArray(response.content) ? response.content : []
    const text = content
      .map((item) =>
        item !== null && typeof item === 'object' && typeof (item as Record<string, unknown>).text === 'string'
          ? String((item as Record<string, unknown>).text)
          : '',
      )
      .filter(Boolean)
      .join('\n')
    let parsed: unknown = text
    try {
      parsed = JSON.parse(text)
    } catch {
      // Tool output is normally JSON, but keep raw text when it is not.
    }
    return { text, parsed, isError: response.isError === true }
  }

  close(): void {
    if (this.child !== null) {
      try {
        this.child.stdin.end()
      } catch {
        // ignore
      }
      try {
        this.child.kill()
      } catch {
        // ignore
      }
      this.child = null
    }
    this.initialized = false
  }

  private notify(method: string, params: Record<string, unknown>): void {
    this.write({ jsonrpc: '2.0', method, params })
  }

  private request(
    method: string,
    params: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<Record<string, unknown>> {
    if (signal?.aborted) return Promise.reject(new Error('mcp_aborted'))
    const id = ++this.nextId
    const timeout = this.options.requestTimeoutMs ?? 30_000
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`mcp_timeout_${method}`))
      }, timeout)
      signal?.addEventListener(
        'abort',
        () => {
          if (!this.pending.has(id)) return
          this.pending.delete(id)
          clearTimeout(timer)
          reject(new Error('mcp_aborted'))
        },
        { once: true },
      )
      this.pending.set(id, { resolve, reject, timer })
      this.write({ jsonrpc: '2.0', id, method, params })
    })
  }

  private write(record: Record<string, unknown>): void {
    const child = this.child
    if (child === null) throw new Error('mcp_not_started')
    child.stdin.write(`${JSON.stringify(record)}\n`)
  }

  private handleLine(line: string): void {
    const text = line.trim()
    if (!text) return
    let record: Record<string, unknown>
    try {
      record = JSON.parse(text) as Record<string, unknown>
    } catch {
      return
    }
    const id = record.id
    if (typeof id !== 'number') return
    const pending = this.pending.get(id)
    if (pending === undefined) return
    this.pending.delete(id)
    clearTimeout(pending.timer)
    if (record.error !== undefined) {
      pending.resolve({ error: record.error })
      return
    }
    const result = record.result
    pending.resolve(
      result !== null && typeof result === 'object'
        ? (result as Record<string, unknown>)
        : {},
    )
  }
}
