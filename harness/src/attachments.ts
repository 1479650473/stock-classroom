/** 附件读取工具：宿主上传的附件存放在 data/harness/attachments（id.json + id.bin）。 */
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { ToolRegistry } from './tools.ts'

const MAX_TEXT_BYTES = 20_000
const TEXT_EXTENSIONS = new Set([
  'md', 'txt', 'json', 'csv', 'log', 'py', 'ts', 'js', 'yaml', 'yml', 'html', 'xml', 'sql',
])

function loadMeta(dir: string, id: string): Record<string, unknown> | null {
  if (!id || /[/\\]/.test(id) || id.length > 64) return null
  const path = join(dir, `${id}.json`)
  if (!existsSync(path)) return null
  try {
    const parsed = JSON.parse(readFileSync(path, 'utf8')) as unknown
    return parsed !== null && typeof parsed === 'object'
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}

export function registerAttachmentTools(registry: ToolRegistry, dir: string): void {
  registry.register({
    name: 'attachment_list',
    description: '列出宿主上传的附件（名称/类型/大小/id，只读）。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    handler() {
      if (!existsSync(dir)) return { items: [] }
      const items: Array<Record<string, unknown>> = []
      for (const name of readdirSync(dir)) {
        if (!name.endsWith('.json')) continue
        const meta = loadMeta(dir, name.slice(0, -5))
        if (meta !== null) items.push(meta)
        if (items.length >= 50) break
      }
      return { items }
    },
  })

  registry.register({
    name: 'attachment_read',
    description: '按 id 读取附件内容；文本类附件返回文本，图片/二进制返回元数据。',
    parameters: {
      type: 'object',
      properties: { id: { type: 'string', minLength: 1 } },
      required: ['id'],
      additionalProperties: false,
    },
    handler(args) {
      const id = String(args.id ?? '').trim()
      const meta = loadMeta(dir, id)
      if (meta === null) return { error: 'attachment_not_found', id }
      const name = String(meta.name ?? '')
      const media = String(meta.media_type ?? '')
      const ext = name.includes('.') ? name.split('.').pop()?.toLowerCase() ?? '' : ''
      const textLike =
        media.startsWith('text/') ||
        media.includes('json') ||
        media.includes('csv') ||
        TEXT_EXTENSIONS.has(ext)
      const binPath = join(dir, `${id}.bin`)
      if (!existsSync(binPath)) return { ...meta, error: 'attachment_content_missing' }
      const buffer = readFileSync(binPath)
      if (!textLike) {
        return {
          ...meta,
          kind: meta.kind ?? 'file',
          note: '二进制附件，未内联内容；可在 UI 中查看/下载。',
        }
      }
      return {
        ...meta,
        text: buffer.subarray(0, MAX_TEXT_BYTES).toString('utf8'),
        truncated: buffer.length > MAX_TEXT_BYTES,
      }
    },
  })
}
