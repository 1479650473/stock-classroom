# Q2 验收报告：公司感官 + 部门角色 + 领域工具 + 章程 v1

- 日期：2026-11-03
- 范围：Q2（5 个量化 Source 中的另外 4 个 / 研究·实验·数据角色闭环 / MCP 领域工具 / Policy v1 / 6 个领域技能 / 角色级 OS 沙箱）
- fork：`68fd5f0`（4 Source + 沙箱 + 技能 + requestRoles）；本次追加 MCP 工具放行
- stock-classroom：`3b95d81`（MCP 服务端 + E2E 脚本）；本次追加 bootstrap 与 insert 修复
- 运行：独立验收实例（全新 `q2-accept` DSH_HOME/state，端口 3182），DSH 0.2.1-rc.5，Windows 11

---

## 1. 结论

**Q2 全部验收项通过**，且是在**全新机器状态**（空 DSH_HOME、空数据库、空 inbox）上验证的：
- 4 个新 Source 各自产生工单，工单角色/资金簿由章程决定，环境变量正确注入；
- 部门 worker 以对应 preset 与 **OS 级沙箱**运行（researcher=read-only、experimenter=workspace-write）；
- worker 通过 MCP 实际调用领域工具并把 `wb-proto-v0` 写进报告；
- 公司宪章 v1 可由一条命令幂等初始化。

---

## 2. 交付物

### 2.1 4 个量化 Source（JSONL inbox）

| kind | Thread | 触发 | 角色（章程映射） |
|---|---|---|---|
| `data-pipeline` | `data:<dataset>:<snapshot>` | 快照/质量/新鲜度异常 | data-steward（book=alpha） |
| `research-backlog` | `research:<hypothesis_id>` | 新研究假设 | researcher |
| `workbench-runs` | `run:<run_id>` | 运行完成/失败/回放不一致 | experimenter（book=alpha） |
| `human-chat` | `chat:<conversation>` | 人 @ / 直接消息（explicit） | researcher（book=alpha，`requestRoles`） |

共享 `src/sources/inbox.ts`：按 `seq` 游标、坏行跳过、`receive` 成功后推进、健康上报。
机器事件 `actor.id=''` + `observed:true` 才可成为 inferred 候选（Q0 的 machineGate 结论）。

### 2.2 角色级 OS 沙箱

| 角色 | sandbox |
|---|---|
| researcher / risk-officer / auditor | `read-only` |
| experimenter / data-steward / reporter / portfolio-manager | `workspace-write` |
| 未指定/未知角色 | `workspace-write`（不再是 danger-full-access） |
| 主 Session | `danger-full-access`（不变） |
可经 `executor.roleSandbox` 显式覆盖（含 danger-full-access，排障用）。

### 2.3 MCP 领域工具（stdio）

`backend/mcp_server/`（标准库、无第三方依赖）：`sc_protocol_info`、`sc_snapshot_describe`、
`sc_wb_list_runs`、`sc_wb_get_run`、`sc_data_quality_report`、`sc_book_state`，全部只读。
RuntimeManager 把 `mcp-client` 行写入 profile patch（必须放在 `insert:` 列表，否则
`patch: entry not found`）。worker 的工具白名单动态放行 `mcp__*`。

### 2.4 章程 v1 + 技能

- `company.requestRoles`（explicit 请求按 Source 映射角色/簿）+ `ruleRoles`（主动规则映射）+ 7 部门；
- 5 条主动规则 + 各 Source 接受表 + human-chat 允许名单；
- 6 个部门技能（中文 95–140 行），`Prompts.skills()` 注册，团队可按名覆盖；
- `scripts/quant_company_bootstrap.py`：一条命令幂等写入章程并回读校验。

---

## 3. 实测证据

### 3.1 全新实例的 Q2 端到端（13/13）

```
[PASS] setup 无问题 / 运行时 ready
[PASS] executor.rolePresets 写入
[PASS] company.ruleRoles 回读
[PASS] policy 4 条规则 + 接受表写入
[PASS] 4 个 inbox source 已配置
[PASS] 清场：停止之前遗留的 open 工单 — stopped=0
[PASS] 4 个 Source 各产生新工单 — fresh=4
[PASS] Trigger 全部进入系统 — received 0 -> 4
[PASS] workbench-runs → experimenter + DSH_QUANT_RUN_ID/RUN_STATE
[PASS] research-backlog → researcher + DSH_QUANT_HYPOTHESIS
[PASS] data-pipeline → data-steward + DSH_QUANT_DATASET/SNAPSHOT
[PASS] human-chat → researcher + DSH_QUANT_CONVERSATION   ← requestRoles 生效
== 13/13 通过 ==
```

### 3.2 沙箱 canary（worker session 投影）

```
worker-… | preset: quant-researcher  | permissions: read-only
worker-… | preset: quant-experimenter | permissions: workspace-write
worker-… | preset: quant-researcher  | permissions: read-only
```

### 3.3 MCP 端到端（worker 真实调用）

工单 `0cefe033` → worker 报告原文节选：

> ### 工具返回的原文（protocol_version 字段逐字）
> ```json
> "protocol_version": "wb-proto-v0"
> ```
> `engine_version`: `wb-engine-v0`；`source`: `backend/workbench/protocol.py`
> 结论：当前工作台冻结协议版本为 wb-proto-v0……

即：**部门 worker 通过 MCP 读取领域真相源**，不是读文件猜的。

### 3.4 章程 v1 初始化

`scripts/quant_company_bootstrap.py` → 7/7 校验通过（eval.mode、7 角色 preset、
1 book、7 departments、ruleRoles、requestRoles、policy rules ≥5）。

### 3.5 测试

| 套件 | 结果 |
|---|---|
| fork 关键 10 spec（company/request-roles/panel-settings/model-surface/roles/sandbox/inbox/quant-sources/bundle-patch/market-clock） | 94 tests 全绿 |
| fork typecheck / build | 0 错误 / 成功 |
| `backend/agent_runtime` | 58 tests OK |
| `backend/mcp_server` | 20 tests OK（含真实子进程 NDJSON） |
| MCP 与 DSH 内置 SDK 兼容性 | connected、6 工具可见、调用成功（negotiated 2025-11-25） |

---

## 4. 已知限制（进入 Q3）

1. **inbox Source 没有 Channel**：回复只进面板，不写回 stock-classroom；Q3 加 App 回写通道。
2. **prompt 预算只剩 ~119 字符**（worker）：下一条公司条款要么进技能、要么清理原型遗留的
   UI/auto-merge 文案（`cards.spec`/`runtime.spec` 逐句断言，需连带改测试）。
3. **MCP 只实现 legacy 协议**（2024-11-05 ~ 2025-11-25），不实现 2026-07-28 现代协议；
   只声明 tools 能力，无 resources/prompts/分页/结构化输出。
4. **inbox 每轮读整个文件**：量大后需改字节偏移游标。
5. **market-clock 的 weekly/monthly 尚无交易日历语义**（每个本地日历日都发，周末照发）。
6. **`roleSandbox` 不进 policyVersion**（有意：沙箱不属于授权），改配置只在下一次 Session ensure 生效。
7. **read-only preset 依赖 dsh-base 的 preset 表**；换 profile/升级若丢该名称会启动失败，
   需在 Q3 加启动健康检查。
8. 技能中文、团队提示词英文（受 `docs/004` 与既有断言约束），中英混排是已知状态。
9. 所有测试都在 Windows；POSIX 分支仍只有代码路径，Q5 交付前需 Linux CI。

---

## 5. Q3 入口

1. 风控/账户/模型监控 Source + book 限额实际执行（越限 → 风控工单 → 人审）；
2. 纸面账户 + 订单意向（`sc_paper_order_intent`）与账本；
3. 证据库（结论/撤回登记）+ 审计视图；
4. App 侧回写 Channel（inbox 的反向流）+ 运行时日志脱敏（UI token）；
5. MCP 写工具只在 Q3 开放，且必须审批 + 幂等 + 审计。
