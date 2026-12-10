/**
 * PTC (programmatic tool calling) first slice.
 *
 * The model writes one async JavaScript snippet. It runs inside a `node:vm`
 * context with a `tools` object exposing **read-only** engine tools. No
 * process/require/fs/network globals are provided; execution is time-boxed and
 * output is size-limited. The host still sees the call as an approval-gated
 * tool, so a person can refuse side effects even though only read tools are
 * exposed in this milestone.
 */
import vm from 'node:vm'
import type { ToolRegistry } from './tools.ts'

const TIMEOUT_MS = 15_000
const MAX_CODE_CHARS = 20_000
const MAX_OUTPUT_CHARS = 20_000

export interface RunCodeResult {
  result: unknown
  text: string
}

export async function runCode(
  code: string,
  registry: ToolRegistry,
  availableTools: readonly string[],
): Promise<RunCodeResult> {
  if (typeof code !== 'string' || !code.trim()) throw new Error('empty_code')
  if (code.length > MAX_CODE_CHARS) throw new Error('code_too_large')

  const tools: Record<string, (args?: Record<string, unknown>) => Promise<unknown>> = {}
  for (const name of availableTools) {
    tools[name] = async (args: Record<string, unknown> = {}) => {
      const outcome = await registry.call(name, args, {
        signal: AbortSignal.timeout(TIMEOUT_MS),
      })
      if (!outcome.ok) throw new Error(outcome.error ?? 'tool_failed')
      return outcome.result
    }
  }

  const sandbox = {
    tools,
    console: { log() {} },
    JSON,
    Math,
    Date,
    Object,
    Array,
    String,
    Number,
    Boolean,
    Promise,
  }
  const script = new vm.Script(
    `(async () => {
      'use strict';
      ${code}
    })()`,
    { filename: 'ptc-run-code.js' },
  )
  const value = await script.runInNewContext(sandbox, { timeout: TIMEOUT_MS })
  const resolved = await value
  let text: string
  try {
    text = JSON.stringify(resolved)
  } catch {
    text = String(resolved)
  }
  if (text.length > MAX_OUTPUT_CHARS) text = `${text.slice(0, MAX_OUTPUT_CHARS)}…`
  return { result: resolved, text }
}
