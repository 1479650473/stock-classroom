/**
 * Engineering tools (P2 first slice): read-only repository access and patch
 * proposals. Applying a proposal is done by the Python host after explicit
 * approval; the engine never edits the repository directly.
 */
import { spawnSync } from 'node:child_process'
import { mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { join, relative, resolve, sep } from 'node:path'
import { randomUUID } from 'node:crypto'
import type { ToolRegistry } from './tools.ts'

const DENY_PREFIXES = ['.git', 'data', 'node_modules', 'backend/cache', 'backend/output']
const MAX_READ_BYTES = 200_000
const MAX_SEARCH_FILES = 4_000
const MAX_SEARCH_RESULTS = 40
const MAX_DIFF_CHARS = 60_000

function repoRoot(): string {
  return process.cwd()
}

function assertInside(root: string, target: string): string {
  const full = resolve(root, target)
  const rel = relative(root, full)
  if (rel.startsWith('..') || rel.includes(`..${sep}`)) throw new Error('path_outside_repository')
  const first = rel.split(/[\\/]/)[0]
  if (DENY_PREFIXES.some((prefix) => rel === prefix || rel.startsWith(`${prefix}${sep}`) || first === prefix)) {
    throw new Error('path_denied')
  }
  return full
}

function walkFiles(root: string, current: string, out: string[]): void {
  if (out.length >= MAX_SEARCH_FILES) return
  let entries: string[]
  try {
    entries = readdirSync(current)
  } catch {
    return
  }
  for (const entry of entries) {
    const full = join(current, entry)
    let stat
    try {
      stat = statSync(full)
    } catch {
      continue
    }
    if (stat.isDirectory()) {
      const rel = relative(root, full)
      const first = rel.split(/[\\/]/)[0]
      if (DENY_PREFIXES.some((p) => first === p || rel.startsWith(`${p}${sep}`))) continue
      walkFiles(root, full, out)
    } else if (stat.isFile() && stat.size <= MAX_READ_BYTES) {
      out.push(full)
    }
    if (out.length >= MAX_SEARCH_FILES) return
  }
}

export interface ChangeRecord {
  id: string
  title: string
  summary: string
  diff: string
  status: 'proposed'
  created_at: string
}

export function createChange(stateDir: string, input: { title: string; summary: string; diff: string }): ChangeRecord {
  const id = `change-${Date.now().toString(36)}-${randomUUID().slice(0, 8)}`
  const dir = join(stateDir, 'changes')
  mkdirSync(dir, { recursive: true })
  const record: ChangeRecord = {
    id,
    title: input.title.slice(0, 200),
    summary: input.summary.slice(0, 2_000),
    diff: input.diff,
    status: 'proposed',
    created_at: new Date().toISOString(),
  }
  writeFileSync(join(dir, `${id}.json`), `${JSON.stringify(record, null, 2)}\n`, 'utf8')
  return record
}

export function registerEngineeringTools(
  registry: ToolRegistry,
  options: { stateDir: string },
): void {
  const root = repoRoot()

  registry.register({
    name: 'repo_read',
    description: '读取 stock-classroom 仓库内文件（只读，禁止 .git/data/node_modules/缓存）。用于工程分析与定位。',
    parameters: {
      type: 'object',
      properties: { path: { type: 'string', description: '仓库相对路径' } },
      required: ['path'],
      additionalProperties: false,
    },
    handler(args) {
      const target = assertInside(root, String(args.path ?? ''))
      const text = readFileSync(target, 'utf8')
      if (text.length > MAX_READ_BYTES) throw new Error('file_too_large')
      return { path: relative(root, target), text }
    },
  })

  registry.register({
    name: 'repo_search',
    description: '在 stock-classroom 仓库内按字面量搜索代码（只读、跳过数据/依赖/缓存）。',
    parameters: {
      type: 'object',
      properties: {
        query: { type: 'string', description: '要搜索的字面量' },
        limit: { type: 'integer', minimum: 1, maximum: MAX_SEARCH_RESULTS },
      },
      required: ['query'],
      additionalProperties: false,
    },
    handler(args) {
      const query = String(args.query ?? '')
      if (!query.trim()) throw new Error('empty_query')
      const limit = Math.min(Math.max(Number(args.limit ?? 20), 1), MAX_SEARCH_RESULTS)
      const files: string[] = []
      walkFiles(root, root, files)
      const results: Array<{ path: string; line: number; text: string }> = []
      for (const file of files) {
        let text: string
        try {
          text = readFileSync(file, 'utf8')
        } catch {
          continue
        }
        if (!text.includes(query)) continue
        const lines = text.split('\n')
        for (let index = 0; index < lines.length; index += 1) {
          if (!lines[index].includes(query)) continue
          results.push({
            path: relative(root, file),
            line: index + 1,
            text: lines[index].trim().slice(0, 240),
          })
          if (results.length >= limit) break
        }
        if (results.length >= limit) break
      }
      return { query, count: results.length, results }
    },
  })

  registry.register({
    name: 'change_propose',
    description:
      '提交一个“代码修改提案”（unified diff），不直接改仓库。老板/主管审批后由宿主应用。用于工程部改造软件。',
    parameters: {
      type: 'object',
      properties: {
        title: { type: 'string', description: '变更标题' },
        summary: { type: 'string', description: '变更说明/影响/测试计划' },
        diff: { type: 'string', description: 'git diff 格式的 unified diff（a/ b/ 路径）' },
      },
      required: ['title', 'summary', 'diff'],
      additionalProperties: false,
    },
    handler(args) {
      const diff = String(args.diff ?? '')
      if (!diff.includes('--- ') || !diff.includes('+++ ') || !diff.includes('@@')) {
        throw new Error('invalid_unified_diff')
      }
      if (diff.length > MAX_DIFF_CHARS) throw new Error('diff_too_large')
      // 先让 git 校验补丁（hunk 行数、上下文、路径），失败直接把错误回给模型，
      // 避免生成“看起来像 diff、实际无法 apply”的提案。
      const check = spawnSync('git', ['apply', '--check', '-'], {
        cwd: process.cwd(),
        input: diff,
        encoding: 'utf-8',
        timeout: 15_000,
        windowsHide: true,
      })
      if (check.status !== 0) {
        const detail = `${check.stderr ?? ''}`.trim().split('\n').slice(0, 6).join('\n')
        throw new Error(`invalid_diff: ${detail || 'git apply --check failed'}`)
      }
      const record = createChange(options.stateDir, {
        title: String(args.title ?? ''),
        summary: String(args.summary ?? ''),
        diff,
      })
      return { change_id: record.id, status: 'proposed', title: record.title }
    },
  })
}
