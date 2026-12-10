/**
 * Creator (P2 first slice): generate skill files as reviewable change proposals.
 *
 * Skills are plain Markdown files under `harness/skills/`. The engine loads them
 * at startup and appends a compact catalog to the supervisor prompt. Creating a
 * skill goes through the same change-proposal pipeline as engineering patches:
 * propose -> host review/approve -> apply -> engine restart reloads skills.
 */
import { existsSync, mkdirSync, readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { createChange } from './engineering.ts'
import type { ToolRegistry } from './tools.ts'

export interface Skill {
  id: string
  title: string
  content: string
}

const MAX_SKILL_CHARS = 12_000

export function skillsDir(): string {
  return join(process.cwd(), 'harness', 'skills')
}

export function loadSkills(): Skill[] {
  const dir = skillsDir()
  if (!existsSync(dir)) return []
  const skills: Skill[] = []
  for (const name of readdirSync(dir)) {
    if (!name.endsWith('.md')) continue
    try {
      const content = readFileSync(join(dir, name), 'utf8')
      if (!content.trim()) continue
      const titleLine = content.split('\n').find((line) => line.startsWith('# '))
      skills.push({
        id: name.slice(0, -3),
        title: titleLine ? titleLine.slice(2).trim() : name.slice(0, -3),
        content: content.slice(0, MAX_SKILL_CHARS),
      })
    } catch {
      // ignore unreadable skills
    }
  }
  return skills
}

export function renderSkillsPrompt(skills: readonly Skill[]): string {
  if (skills.length === 0) return ''
  const blocks = skills.slice(0, 30).map(
    (skill) =>
      `### 技能 ${skill.id}：${skill.title.slice(0, 120)}\n${skill.content.slice(0, 4_000)}`,
  )
  const body = blocks.join('\n\n').slice(0, 12_000)
  return [
    '你已加载以下公司技能；请把它们当作工作规则/步骤，相关任务必须遵守：',
    body,
    '创建新技能用 creator_propose_skill；应用后重启引擎生效。',
  ].join('\n')
}

function skillId(raw: string): string {
  const slug = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fa5-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60)
  return slug || `skill-${Date.now().toString(36)}`
}

export function registerCreatorTools(
  registry: ToolRegistry,
  options: { stateDir: string; skills: readonly Skill[] },
): void {
  registry.register({
    name: 'skill_list',
    description: '列出当前已加载的公司技能（只读）。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    handler() {
      return {
        skills: options.skills.map((skill) => ({ id: skill.id, title: skill.title })),
      }
    },
  })

  registry.register({
    name: 'skill_read',
    description: '读取一个已加载技能的完整 Markdown 内容（Creator 生成/落盘后重启生效）。',
    parameters: {
      type: 'object',
      properties: { id: { type: 'string', minLength: 1 } },
      required: ['id'],
      additionalProperties: false,
    },
    handler(args) {
      const id = String(args.id ?? '').trim()
      const skill = options.skills.find((item) => item.id === id)
      if (skill === undefined) return { error: 'skill_not_found', id }
      return { id: skill.id, title: skill.title, content: skill.content }
    },
  })

  registry.register({
    name: 'creator_propose_skill',
    description:
      'Creator：生成一个新公司技能（Markdown），作为变更提案提交；不会直接写仓库。' +
      '老板/主管批准并应用后，重启引擎即生效。',
    parameters: {
      type: 'object',
      properties: {
        name: { type: 'string', description: '技能名称（用于文件 id）' },
        title: { type: 'string', description: '技能标题' },
        description: { type: 'string', description: '技能用途说明' },
        instructions: { type: 'string', description: '技能正文（Markdown，可含步骤/规则）' },
      },
      required: ['title', 'instructions'],
      additionalProperties: false,
    },
    handler(args) {
      const id = skillId(String(args.name ?? args.title ?? ''))
      const title = String(args.title ?? '').trim().slice(0, 120)
      const description = String(args.description ?? '').trim().slice(0, 1_000)
      const instructions = String(args.instructions ?? '').trim().slice(0, MAX_SKILL_CHARS)
      if (!title || !instructions) throw new Error('title/instructions 不能为空')
      const file = `harness/skills/${id}.md`
      const content = [
        `# ${title}`,
        '',
        ...(description ? [`> ${description}`, ''] : []),
        instructions,
        '',
      ].join('\n')
      const lines = content.split('\n')
      const diff = [
        `diff --git a/${file} b/${file}`,
        'new file mode 100644',
        '--- /dev/null',
        `+++ b/${file}`,
        `@@ -0,0 +1,${lines.length} @@`,
        ...lines.map((line) => `+${line}`),
        '',
      ].join('\n')
      const change = createChange(options.stateDir, {
        title: `Creator 技能：${title}`,
        summary: `新增技能文件 ${file}；应用后重启引擎生效。`,
        diff,
      })
      return { change_id: change.id, skill_id: id, file, status: 'proposed' }
    },
  })
}
