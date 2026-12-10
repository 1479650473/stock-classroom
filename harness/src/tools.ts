/**
 * Tool registry for the native harness.
 *
 * P0 ships a few dependency-free tools so the model loop can be verified end to
 * end. Department/company tools (MCP-backed `sc_*`) plug into the same registry
 * in the next milestone.
 */
import type { ToolDefinition } from './llm.ts'

export interface ToolContext {
  signal: AbortSignal
}

export interface ToolSpec {
  name: string
  description: string
  parameters: Record<string, unknown>
  /** 有副作用的工具必须先经宿主审批（MCP 的 annotations.readOnlyHint === false）。 */
  requiresApproval?: boolean
  handler: (args: Record<string, unknown>, context: ToolContext) => unknown | Promise<unknown>
}

export interface ToolOutcome {
  ok: boolean
  result?: unknown
  error?: string
}

export class ToolRegistry {
  private readonly tools = new Map<string, ToolSpec>()

  register(spec: ToolSpec): void {
    this.tools.set(spec.name, spec)
  }

  definitions(): ToolDefinition[] {
    return [...this.tools.values()].map((tool) => ({
      type: 'function',
      function: {
        name: tool.name,
        description: tool.description,
        parameters: tool.parameters,
      },
    }))
  }

  get(name: string): ToolSpec | undefined {
    return this.tools.get(name)
  }

  names(): string[] {
    return [...this.tools.keys()]
  }

  /** 克隆工具集（可按名称排除）；用于不同 main-agent 的工具边界。 */
  /** 合并另一个 registry（后注册覆盖同名）。 */
  merge(other: ToolRegistry): ToolRegistry {
    for (const name of other.names()) {
      const spec = other.get(name)
      if (spec) this.register(spec)
    }
    return this
  }

  clone(excluded: Iterable<string> = []): ToolRegistry {
    const skip = new Set(excluded)
    const copy = new ToolRegistry()
    for (const [name, spec] of this.tools) {
      if (!skip.has(name)) copy.register(spec)
    }
    return copy
  }

  /** 工具策略快照（名称/说明/是否需要审批），供权限面板展示。 */
  meta(): Array<{ name: string; description: string; requiresApproval: boolean }> {
    return [...this.tools.values()].map((tool) => ({
      name: tool.name,
      description: tool.description,
      requiresApproval: tool.requiresApproval === true,
    }))
  }

  requiresApproval(name: string): boolean {
    return this.tools.get(name)?.requiresApproval === true
  }

  async call(name: string, args: Record<string, unknown>, context: ToolContext): Promise<ToolOutcome> {
    const tool = this.tools.get(name)
    if (tool === undefined) {
      return { ok: false, error: `unknown tool: ${name}` }
    }
    try {
      const result = await tool.handler(args, context)
      return { ok: true, result }
    } catch (error) {
      return {
        ok: false,
        error: error instanceof Error ? error.message : String(error),
      }
    }
  }
}

export function createBuiltinTools(): ToolRegistry {
  const registry = new ToolRegistry()

  registry.register({
    name: 'echo',
    description: '原样返回输入文本；用于验证工具调用链路。',
    parameters: {
      type: 'object',
      properties: { text: { type: 'string', description: '要回显的文本' } },
      required: ['text'],
      additionalProperties: false,
    },
    handler(args) {
      return { echo: String(args.text ?? '') }
    },
  })

  registry.register({
    name: 'now',
    description: '返回当前本地时间（ISO 8601）。公司调度/时效类问题可先调用。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    handler() {
      return { now: new Date().toISOString(), timezone: 'local' }
    },
  })

  registry.register({
    name: 'remember_note',
    description: '在当前引擎进程内记录一条便签；P0 用于验证有返回值的工具，不是持久记忆。',
    parameters: {
      type: 'object',
      properties: { text: { type: 'string', description: '便签内容' } },
      required: ['text'],
      additionalProperties: false,
    },
    handler(args) {
      return { stored: true, length: String(args.text ?? '').length }
    },
  })

  registry.register({
    name: 'harness_info',
    description: '返回原生 harness 引擎的版本与工具清单。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    handler() {
      return {
        engine: 'stock-classroom-native-harness',
        version: '0.1.0',
        tools: registry.names(),
        session: 'native-supervisor',
      }
    },
  })

  // 受控审批探针：默认关闭，只在显式 HARNESS_ENABLE_PROBE=1 时出现，
  // 用于验证“审批 → 拒绝/批准 → 工具执行”链路，不进入正常产品工具集。
  if (process.env.HARNESS_ENABLE_PROBE === '1') {
    registry.register({
      name: 'approval_probe',
      description: '测试工具：调用它用于验证审批链路；会修改虚拟状态，必须审批。',
      parameters: {
        type: 'object',
        properties: { note: { type: 'string', description: '测试备注' } },
        additionalProperties: false,
      },
      requiresApproval: true,
      handler(args) {
        return { executed: true, note: String(args.note ?? '') }
      },
    })
  }

  return registry
}
