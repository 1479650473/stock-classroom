# P16 原生 Harness 能力矩阵与验收状态

> 核验日期：2026-11-05；对应提交至 `6fd3a2b`；最终验收：`scripts/accept_native_harness.py` 全部 PASS。
> 本文件只记录**已验证**的能力；未验证/未完成项明确标 ❌/⚠️。

## 1. 引擎与运行时

| 能力 | 状态 | 证据 |
|---|---|---|
| 原生引擎（stock-classroom 内，非外部 DSH） | ✅ | `9185810`，`harness/src/*.ts` |
| Node 24 TS 直接运行（无构建） | ✅ | `verify_native_harness.py` node 24.21.0 |
| stdio JSONL 协议 / Python 管理器 | ✅ | `af4e49f`，单测 8 |
| 流式回复 / 工具调用循环 / 中断 | ✅ | 真机对话、E2E PTC/审批 |
| 会话 JSONL 持久化 / 重启恢复 | ✅ | `data/harness/sessions/`，任务恢复 P3.14 |
| 上下文压缩 | ✅ | `0fc5c54`，E2E 第 4 轮触发 removed=3 |
| presets（standard/ptc/minimal） | ✅ | `3f973df`，4/39 工具 |
| MCP 客户端 + 自动重连 | ✅ | `37adbca`、`af4e49f`，21 公司工具 |

## 2. 能力与治理

| 能力 | 状态 | 证据 |
|---|---|---|
| 工具审批（主管） | ✅ | 批准执行/拒绝不执行 E2E |
| 部门写权限走审批 | ✅ | `4006f02`，approval_probe E2E |
| 单主管 + 8 部门 + 内部任务 | ✅ | `382eb8d`，真实数据部任务 |
| 任务轨迹/详情 | ✅ | `3a347ec` |
| 异步任务 / 取消（即时） | ✅ | `4a3e640`、`0872eeb`，1s 取消 |
| 多部门并行派单 | ✅ | `076ec86`，data+risk 同时 running |
| 压缩/技能参与部门 | ✅ | `c3d7d6d`，worker 能列出技能 |
| Creator 技能生成→审批→应用→生效 | ✅ | `93eb5df`，quality-gate E2E |
| 工程只读 + 补丁提案 | ✅ | `b57ede2` |
| 变更 worktree 隔离 + 自动回滚 | ✅ | `6e8bf3c`，失败不污染主仓 |
| PTC / run_code 沙箱 + 审批 | ✅ | `058a5aa`，books_count=4 E2E |
| 附件上传/读取 | ✅ | `2f9ca0`，quality-note.txt 总结 |
| 历史消息分页 | ✅ | `d0e8243`，before 分页测试 |
| 诊断接口/抽屉 | ✅ | `38a6a67`，tools=39/alive |
| 正式主管页默认原生 | ✅ | `6413df2`，`#/company` 截图 |
| 旧 DSH 运行时主管链路下线 | ✅ | `09b8fc8`，:3082 down 仍可对话 |
| 安全/可分发性验证 | ✅ | 7 项 PASS |
| 引擎 zip 打包 + 解包自检 | ✅ | `dist/native-harness-*.zip` |
| 一键验收脚本 | ✅ | `scripts/accept_native_harness.py` |
| 交付/回滚手册 | ✅ | `P16_DELIVERY_RUNBOOK.md` |

## 3. 明确未完成（不计入“已完成”）

| 项 | 状态 | 说明 |
|---|---|---|
| Tauri/桌面安装包级打包 | ❌ | 当前只有引擎 zip + 开发启动，未做安装器 |
| 完整 DSH 技能/插件/preset 生态 | ❌ | 仅 Markdown 技能目录，无插件市场/技能脚本 |
| 真正的并行 subagent 池 | ⚠️ | 部门任务是受限子 agent；同批工具仍串行 |
| 进程级 PTC 沙箱 | ⚠️ | `node:vm` + 只读工具，不是容器/进程隔离 |
| 按角色模型路由 | ✅ | `6fd3a2b`：`HARNESS_WORKER_MODEL` / `HARNESS_DEPARTMENT_MODELS`；`TaskRecord.model` |
| 旧 DSH 页面/运行时功能迁移 | ⚠️ | 主管链已不依赖；部分旧页面功能 unavailable |
| 99% DSH 功能面 | ❌ | 综合评估约 **95% 本项目 P16 规划范围**，非 DSH 参考 99% |

## 4. 结论

- 本项目 **P16 规划范围**（原生引擎 + 单主管/部门/任务 + MCP/审批 + 工程变更 + Creator/PTC + 附件/诊断/分页 + 正式切换 + 旧运行时下线 + 安全/打包验证）已基本完成并通过验收；
- 但对照“DSH 参考实现 99% 能力面”仍有明确差距（安装包、插件/技能生态、并行 subagent、进程级沙箱、模型路由）；
- **不宣称达到 DSH 99%**；后续应按上表 ❌/⚠️ 逐项补齐，而不是用增量提交数替代能力证据。
