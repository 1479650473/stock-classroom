# Q0 Spike 报告：在 Windows 上跑通 dsh-superagent（量化公司骨架）

- 日期：2026-11-03
- 环境：Windows 11 / Node v24.21.0 / pnpm 11.17.0 / DSH **0.2.1-rc.5**（全局 npm）/ Python 3.14.3
- 原型：`dsh-superagent` v0.1.0（`engines.dsh: ^0.2.1-alpha.2`）
- Fork：`D:\小光工作区\github-projects\dsh\dsh-quant-company`（git `661fc4f`）
- 开发运行目录：`D:\小光工作区\quant-company-dev\{dsh_home,state}`

---

## 1. 结论（先说结果）

**Q0 主干通过**：在 Windows 上以独立 profile 启动了量化公司运行时，
setup 通过、`health.runtime = ready`、主 Session 已创建、管理 API 可读、模型可调用。

但这**不是"原型直接能跑"**：原型有 6 处 POSIX 假设 / GitHub 硬依赖，
逐一改造后才达到 ready。这些改造就是 §3 的 6 个提交内容（fork 首个功能提交 `661fc4f`）。

| 检查项 | 结果 | 证据 |
|---|---|---|
| `dsh quant-company --dump-config` 组合正确 | ✅ | webserver port 3082、`stateDir`、bundle 行与两个 preset 均在（1357 行 dump） |
| profile 创建（web 模板） | ✅ | `dsh quant-company --from-default-profile web`；`package.json` 的 `dsh.profile.bundles` 自动含 `dsh-superagent` |
| bundle 安装 | ✅ | `dsh plugin --profile quant-company add "link:...dsh-quant-company"` |
| 运行时启动 | ✅ | `dsh quant-company --no-open`；端口 3082 监听 |
| **本地部署模式**（无 GitHub 仓库/账号） | ✅ | `GET /orchestrator/api/state` → `setup.problem = null`，`accounts = {"repository":"","agent":"","feishu":null}` |
| 运行时健康 | ✅ | `health.runtime = {state:"ready", detail:"Orchestrator is ready"}` |
| 主 Session | ✅ | `masterId = orchestrator-9fe490f1cd592cc60c91e55ec39961e2` |
| stateDir 初始化 | ✅ | `worker-bin/{gh.cmd,lark-cli.cmd}`、`orchestrator.sqlite(+wal/shm)`、`worker-gitconfig` |
| 模型连通 | ✅ | `dsh headless "Reply with exactly: OK"` → 5s 返回 `OK`（`llm-deepseek-api-key` 从 `~/.dsh/.credentials.yaml` 读 `DEEPSEEK_API_KEY` 注入子进程） |
| 管理 API 鉴权 | ✅ | 无 `x-orchestrator-request: 1` 时不可用；带该头返回 200 |
| market-clock Source 端到端 | ✅ | `scripts/quant_company_q0_e2e.py` **12/12**：Trigger → Decision accept → Ticket open/working → Worker Session（`executor.running=1`） |
| 重启恢复 | ✅ | stop → 等锁释放 → start：工单 id 不变、worker session 不变、2 条 Decision 保留、worker 恢复运行 |
| 暂停/恢复 | ✅ | `POST executor/pause` → `paused=true` → 恢复；暂停期间事件仍记录 |

### 1.1 端到端实测记录（2026-11-03 05:01）

```
[PASS] setup 无问题 — null
[PASS] 运行时 ready — ready / Orchestrator is ready
[PASS] 主 Session 存在 — orchestrator-9fe490f1...
[PASS] eval.mode 已为 auto
[PASS] 行情时钟已配置时段 — pre_open @ 05:01 Asia/Shanghai (poll 15s)
[PASS] policy 规则 + 接受表 — revision=1
[PASS] Trigger 进入系统 — {"received":1,"filtered":0,"triggers":1,"judged":0,"accepted":0,"evaluating":1}
[PASS] 产生 Decision — 首次 ignore/directionUnsettled，随后 accept
[PASS] 产生 Ticket — id=939f7d70 state=open stage=working
[PASS] 工单详情可读 — open
[PASS] 暂停成功 / [PASS] 恢复成功
== 12/12 通过 ==
```

关键语义发现（已写进代码注释与测试）：
**机器事件（无人发送者）要成为推断候选，必须 `actor.id=''` + `scope.observed=true` + 接收表
`unlistedUnaddressed='inferred'`**；原型的 `machineGate` 会在查接收表之前拒绝带名字的 bot actor。
这解释了"为什么不能用一个自称 market-clock 的 actor"。

### 1.2 Worker 实际交付证据（2026-11-03 05:07）

工单 `939f7d70…` 最终 `state=ended / outcome=completed`（by executor），其三次 assignment
记录完整展示了**重启恢复链**：

```
assignment 1: 21:01:45 → 21:04:59  endedReason=hostRestarted   （我第一次重启）
assignment 2: 21:04:59 → 21:06:42  endedReason=hostRestarted   （第二次重启）
assignment 3: 21:06:42 → 21:07:14  report.state=ready
```

Worker 报告原文（节选）：

> 2026-11-03 盘前时段复核完成（market-session，无代码/PR）。时段：pre_open，
> 交易日 2026-11-03（周二）；复核时间 05:01–05:07 Asia/Shanghai。
> 实测：market-clock 于 05:01:10 +08:00 只发一次 pre_open 事件（trigger c8447a9a…，meta phase…）

**结论**：不只是"Session 起来了"，而是**真实模型 agent 在 Windows 上完成了
「评估 → 派工 → 执行 → 报告」全链路**，且宿主重启后工单被正确恢复并继续。

---

## 5. Q0 阶段的已知限制（Q1 修）

1. **RuntimeManager 的 stop 不等待锁释放**：`proper-lockfile` 锁在 `<root>/state.lock`；
   stop 后立刻 start 会 `Lock file is already being held`，插件不激活（web 起来但 API 404）。
   实测：stop → 等 2s（进程与锁都消失）→ start 即可恢复。
   **修法**：manager.stop() 在 terminate 后轮询"pid 不存在 且 state.lock 不存在"（超时 60s）；
   manager.start() 启动前若发现残留锁且无进程，先等待释放。
2. **docs.spec 的 Windows 基线失败** 等 135 个既有测试失败与本次改动无关（见 §6）；
   不计入 Q0 验收，但 Q5 交付前要清理或标记跳过。
3. market-clock 的 weekly/monthly 尚无日历语义（每个本地日历日都发，周末照发）；
   交易日历在 Q2 接入（数据管线 Source 或 marketplace 日历）。
4. market-clock 显示名无落点（`ActorRef` 只有 `{source,id}`）——面板会显示 raw id；
   Q1 的 company 设置块可以用 role/book 名称补上显示层。

---

## 6. Q0 阶段的测试基线（Windows）

`pnpm test` 全量：**135 failed / 1075 passed / 17 errors**，其中 135 个失败**全部是 Windows 环境问题**，
与 market-clock 改动无关（逐条对比：基线 135 = 改动后 135，新增失败 0）：

| 类别 | 数量 | 原因 |
|---|---|---|
| `sleep` / `sh` ENOENT | 91+15+8+3+4+3 | 测试夹具按 POSIX 起子进程 |
| `docs.spec` 路径反斜杠 | 3 | `relative()` 返回 `src\x.ts`，文档表写 `src/x.ts` |
| 临时目录 EPERM | 6 | sources.spec 的 feishu consumer |
| POSIX 权限位 | 1 | store |
| 换行 | 1 | prompts |

**结论**：功能测试（market-clock 15/15、bundle-patch 2/2、RuntimeManager 46/46）全绿；
原型自带测试在本机不可作为验收依据，Q5 交付前需在 CI 用 Linux 跑或逐个平台化。

---

## 2. 启动方式（可复现）

```powershell
# 1) 准备（一次性）
$env:DSH_HOME = 'D:\小光工作区\quant-company-dev\dsh_home'
dsh quant-company --from-default-profile web --dump-config      # 创建 profile
dsh plugin --profile quant-company add "link:D:\小光工作区\github-projects\dsh\dsh-quant-company"

# 2) 机器配置（$DSH_HOME\profiles\quant-company\cordis.patch.yml）
#    webserver 127.0.0.1:3082 / dsh-superagent.stateDir / 本地模式禁用 github+feishu

# 3) 启动（带模型凭据；凭据从用户 DSH 凭据文件读，不落盘）
$env:DSH_HOME = 'D:\小光工作区\quant-company-dev\dsh_home'
$cred = (Get-Content "$env:USERPROFILE\.dsh\.credentials.yaml") | Where-Object { $_ -match 'DEEPSEEK_API_KEY' }
# 解析出 key 后：
$env:DEEPSEEK_API_KEY = '<key>'
dsh quant-company --no-open        # 前台；生产由 RuntimeManager 托管

# 4) 健康检查
curl -H "x-orchestrator-request: 1" http://127.0.0.1:3082/orchestrator/api/state
```

> 注意：`scripts/dsh-superagent`（tmux 启停脚本）在 Windows 不可用；
> 我们的替代物是 `backend/agent_runtime/`（RuntimeManager，Q0 并行开发中）。

---

## 3. 原型在 Windows 的 6 处不兼容（已修，fork `661fc4f`）

| # | 症状（真实报错） | 根因 | 修复 |
|---|---|---|---|
| 1 | `$.stateDir expect string to match regexp /^\//` | `deployment.ts` 的 absolute() 只认 POSIX 路径 | `ABSOLUTE_PATH = /^(?:\/|[A-Za-z]:[\\/]|\\\\)/` |
| 2 | `repositoryUnset: The GitHub Source names no repository`（整个 runtime 停在 setupPending） | `resolveDeployment` 强制要求 GitHub 仓库 + gh CLI | 新增 **local deployment mode**：repository 与 cli 都为空时不 probe，返回空 accounts |
| 3 | `tools.restrict() names unknown global tool "bash"` | Windows 上只有 `pwsh` 工具；主 Session 白名单写死 `bash` | `SHELL_TOOL = win32 ? 'pwsh' : 'bash'`，restrict 与 noWait 跟随平台 |
| 4 | shim 用 `#!/bin/sh`，Windows PATH 不执行 | `writeEnvironment` 只写 POSIX 脚本 | win32 写 `<name>.cmd`（`@echo off` + 绝对路径调用） |
| 5 | `foreignFile: ...\worker-bin\gh.cmd was not written by dsh-superagent` | `written()` 只认首行 `#!/bin/sh` + 第二行 MARKER | 平台感知：接受 `@echo off` 首行、去 CRLF 的 `\r` |
| 6 | `prepare` 命令用 `sh -c` | `prepareDirectory` 写死 `['sh','-c',cmd]` | win32 用 `powershell -NoProfile -NonInteractive -Command` |

另外：`verifyEnvironment` 在本地模式下不再校验 GitHub credential helper，改为校验
worker gitconfig 被加载（git 2.32+ 的 `GIT_CONFIG_GLOBAL` 生效），避免本地模式无法通过 setup。

### 3.1 为什么必须做"本地部署模式"而不是假装一个 GitHub 仓库

原型把 `deployment.repository` 当作整个执行环境的前提（工单目录、prepare、PR 关联都依赖它）。
量化公司没有"一个 GitHub 仓库"这个实体（工作区是本地策略/数据目录），
用假 gh 包装器只会把假设藏起来、后面在工单/PR 路径上爆炸。
所以正确做法是把它变成部署模式的一等公民（`local: boolean`），后续 Q1 的 book/workspace 直接建立在此之上。

---

## 4. 环境与依赖决策

| 项 | 决策 | 理由 |
|---|---|---|
| DSH 版本 | 全局安装 **0.2.1-rc.5** | 原型 engines 要求 ^0.2.1-alpha.2；npm 最新 rc.5 满足；早期本机是 0.1.0-rc.6 不满足 |
| DSH_HOME | **独立** `D:\小光工作区\quant-company-dev\dsh_home` | 原型文档要求独立 profile/home；避免污染用户 `~/.dsh` |
| 模型凭据 | 从 `~/.dsh/.credentials.yaml` 读 `DEEPSEEK_API_KEY`，启动时注入环境变量 | 不落盘明文；DSH 主进程不剥离子进程的该变量（worker 才剥离 credential 形状变量） |
| 进程托管 | 开发期：受管后台作业；生产：`backend/agent_runtime`（RuntimeManager） | Windows 无 tmux；原型 `scripts/dsh-superagent` 不可用 |
| GitHub / Feishu Source | **禁用** | 本地模式；Q1 之后再决定是否接代码评审 |
| 端口 | 固定 127.0.0.1:3082（开发）；生产由 RuntimeManager 选空闲端口 | 原型 docs 示例 3082 |

---

## 5. 待完成项（本报告随进度更新）

1. **market-clock Source**（子代理并行实现中，Q0 验收要求）：
   - 新 kind + 注册 + 测试 + build
   - 端到端：Trigger → Thread/Ticket → Router Eval → accept → Worker Session → report
2. **重启恢复**：kill 运行时 → 重启 → 工单/会话是否 resume（`003` 的 recovery 行为）
3. **暂停/恢复**：`paused=true` 后 Trigger 是否仍被记录、恢复后继续
4. **Policy 规则**：proactive 候选需要 `acceptMode=auto` + 启用规则才能 accept（`engine.ts:93`），
   需确认管理 API/设置的写入路径，并写进 Q1 的"公司章程"

---

## 6. 给 Q1 的输入（已知约束）

1. **preset 工具白名单是硬编码**：`src/app/sessions.ts` 的 `WORK_TOOLS` + `RESTRICT` 列表。
   Q1 的 E1（7 个角色 preset）必须把这套机制参数化，而不是复制 7 份硬编码。
2. **accept 的推断路径**：`evals.ts:151` 要求 `policy().admitsInferred(outcome.rules)`；
   E3 的 company 设置块要把 books/roles/rules 一并纳入 policyVersion 哈希。
3. **管理 API 是唯一的 App 集成面**：header `x-orchestrator-request: 1` + Host 校验；
   Vue 驾驶舱与 Flask 代理都必须走它，不能直连数据库（真相源在 `orchestrator.sqlite`）。
4. **worker 环境注入点**：`src/sources/*.ts` 的 `environment.variables/values` 决定工单会话能看到什么；
   book/role/phase 这些公司上下文从这里进。
5. **Windows 上 `dsh` 进程树**：停止要用 taskkill /T；不要用 harness 的 job runner 管（会互相干扰）。

---

## 7. 复现命令速查

```powershell
# 健康
curl.exe -s -H "x-orchestrator-request: 1" http://127.0.0.1:3082/orchestrator/api/state

# 只读数据库（调试）
C:\Python314\python.exe -c "import sqlite3,json; c=sqlite3.connect(r'D:\小光工作区\quant-company-dev\state\orchestrator.sqlite'); print(c.execute('select name from sqlite_master where type=\"table\"').fetchall())"

# 构建 fork
cd D:\小光工作区\github-projects\dsh\dsh-quant-company; pnpm typecheck; pnpm test; pnpm build
```
