/** Deterministic group acceptance against the real local MCP server. */
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { loadConfig } from './src/config.ts'
import { GroupOrchestrator, GroupStore } from './src/group.ts'
import { McpClient } from './src/mcp.ts'
import { ToolRegistry } from './src/tools.ts'

const stateDir = mkdtempSync(join(tmpdir(), 'research-group-'))
const mcp = new McpClient()
try {
  const spec = (await mcp.start()).find(tool => tool.name === 'research_query')
  assert.equal(spec?.readOnly, true)
  const query = async (args, context = {}) => {
    const result = await mcp.callTool(spec.name, args, context.signal)
    if (result.isError) throw new Error(result.text)
    return result.parsed
  }
  const claim = await query({ action: 'claim', id: 'CLAIM-INFRA-001' })
  assert.equal(claim.status, 'conditional')
  const invalid = await query({ action: 'claim', id: 'CLAIM-L1-015' })
  assert.equal(invalid.citation_block, null)
  assert.equal((await query({ action: 'exp', id: 'EXP-322' })).citable, false)
  assert.equal((await query({ action: 'impact', id: 'COMP-BACKTEST-CORE' })).coverage.complete, false)
  assert.ok((await query({ action: 'next' })).tasks.length)
  await assert.rejects(query({ action: 'claim', id: '--apply' }))
  await assert.rejects(query({ action: 'set-status', id: claim.id }))
  await assert.rejects(query({ action: 'audit', text: '无登记结论\n额外业绩断言' }))
  await assert.rejects(query({ action: 'audit', text: '- [CLAIM-L1-015] [invalid] 原结果' }))

  const tools = new ToolRegistry()
  tools.register({ name: spec.name, description: spec.description, parameters: spec.inputSchema, handler: query })
  const config = loadConfig(['--state-dir', stateDir])
  config.groupRetentionDays = 0
  const store = new GroupStore(stateDir)
  const events = []
  const group = new GroupOrchestrator(config, store, tools, tools, event => events.push(event))
  let reply = '没有 CLAIM-ID 的科研断言'
  let prompts = 0
  group.runAgentWithTimeout = async (_agent, prompt) => {
    assert.match(prompt, /科研计划恢复卡/)
    assert.match(prompt, /RESEARCH_CONTEXT|研究上下文|科研上下文/)
    prompts++
    group.employees.get('research').lastReply = reply
  }
  const args = { employee: 'research', instruction: '核对注册表' }
  const audit = { employee: 'research', verdict: 'pass', reason: '定点测试' }
  assert.equal((await group.employeeTask(args)).status, 'empty')
  await assert.rejects(group.auditEmployee(audit), /引用审计未通过/)
  reply = claim.citation_block.split('\n')[0]
  assert.equal((await group.employeeTask(args)).status, 'empty')
  reply = claim.citation_block
  assert.equal((await group.employeeTask(args)).status, 'done')
  await group.auditEmployee(audit)
  await assert.rejects(group.finalAnswer({ text: '不带引用的总结' }), /引用审计未通过/)
  assert.equal((await group.finalAnswer({ text: reply })).submitted, true)
  assert.equal(await group.promptEmployeeDirect('research', '恢复研究'), reply)
  assert.equal(prompts, 4)
  assert.equal(events.filter(event => event.type === 'group_message' && event.message.kind === 'final').length, 1)
  const employeeStub = group.runAgentWithTimeout
  group.runAgentWithTimeout = async (agent, prompt) => {
    if (agent !== group.supervisorAgent) return employeeStub(agent, prompt)
    await group.auditEmployee(audit)
    await group.finalAnswer({ text: reply })
  }
  reply = '群聊直接 @ 时仍须引用'
  await group.submitUser('恢复研究', ['research'])
  assert.equal(events.filter(event => event.type === 'group_message' && event.message.kind === 'final').length, 1)
  reply = claim.citation_block
  await group.submitUser('恢复研究', ['research'])
  assert.equal(events.filter(event => event.type === 'group_message' && event.message.kind === 'final').length, 2)
  await group.supervisorTools.call('research_query', { action: 'claim', id: claim.id }, { signal: AbortSignal.timeout(15000) })
  await assert.rejects(group.finalAnswer({ text: '省略引用的主管结论' }), /引用审计未通过/)
  process.stdout.write('research_query MCP, group citation gate and both startup routes passed\n')
} finally {
  mcp.close()
  rmSync(stateDir, { recursive: true, force: true })
}
