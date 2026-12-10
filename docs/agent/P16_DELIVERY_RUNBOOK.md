# P16 原生 Harness 交付与运维手册

> 状态：开发版已切换正式主管页（`#/company` 默认原生引擎），旧 DSH 运行时已从主管链路下线。
> 本手册覆盖启动、验收、打包、回滚与安全边界。

## 1. 组成

| 路径 | 作用 |
|---|---|
| `harness/src/` | 原生引擎（Node 24 直接运行 TS；stdio JSONL） |
| `backend/native_harness/` | Python 管理器（子进程、IPC、变更 worktree、取消） |
| `backend/api/blueprints/harness.py` | `/api/harness/*`（状态/消息/流/审批/任务/变更/附件/诊断） |
| `web/src/views/HarnessChat.vue` | 原生主管对话页（`/harness`；`/company` 默认嵌入） |
| `data/harness/` | 会话 JSONL、任务板、变更提案、附件（运行数据，不入库） |

## 2. 启动（开发环境）

```powershell
cd D:\小光工作区\projects\stock-classroom
$env:SC_COMPANY_DB="$PWD\data\company.db"
$env:SC_COMPANY_AUTO_INIT="1"
$env:SC_AGENT_RUNTIME_AUTO_START="0"   # 不再拉起旧 DSH 运行时
$env:SC_AGENT_RUNTIME_WATCHDOG="0"
$env:SC_AGENT_RUNTIME_HOME="D:\小光工作区\quant-company-dev"
python run_web.py --port 5000

# 另一个终端（前端）
cd web
npm run dev -- --host 127.0.0.1 --port 5173
```

- 模型：`deepseek-flash`（`deepseek-api`）；API Key 只读项目运行时凭据
  `D:\小光工作区\quant-company-dev\dsh_home\.credentials.yaml`；
- 不读写桌面 `~/.dsh`；
- 首次打开 `/company` 需要启动原生引擎（页面右上「启动引擎」，或 `POST /api/harness/start`）。

## 3. 验收

```powershell
python scripts/accept_native_harness.py
python scripts/verify_native_harness.py
python scripts/package_native_harness.py
```

期望：
- accept 全部 PASS（单测、安全验证、端口、实时诊断）；
- verify 7 项 PASS；package 生成 `dist/native-harness-*.zip` 且解包可启动；
- 旧 DSH `:3082` 未监听不影响原生链。

## 4. 日常操作

| 操作 | 入口 |
|---|---|
| 启动/停止引擎 | `/harness` 或公司对话右上按钮；`POST /api/harness/{start,stop}` |
| 查看诊断 | `/harness` →「诊断」；`GET /api/harness/diagnostics` |
| 审批（工具/部门写/run_code） | 对话中审批卡；`GET/POST /api/harness/approvals` |
| 派单/并行/取消 | 主管工具 `task_dispatch` / `task_dispatch_many` / `task_cancel`；`/api/harness/tasks*` |
| 工程变更 | 工程部 `change_propose` → `/harness`「变更」→ 应用/回滚 |
| 技能 | `creator_propose_skill` → 变更应用 → 重启引擎生效 |
| 附件 | 对话输入框「附件」；`/api/harness/attachments` |

## 5. 回滚

1. **界面回退**：`#/company?legacy=1` 渲染旧 DSH 对话（对照/排障）；
2. **运行时回退**：设置 `SC_AGENT_RUNTIME_AUTO_START=1` 重启 Flask，旧 DSH 运行时恢复；
3. **代码回退**：按提交回退 P16 增量（从 `3f973df` 起），原生引擎与旧 UI 互不破坏；
4. **变更回退**：`POST /api/harness/changes/<id>/rollback`（worktree 验证后应用，测试失败不污染主仓）；
5. **引擎会话**：删除 `data/harness/sessions/native-supervisor.events.jsonl` 可重置主管会话（先停引擎）。

## 6. 安全边界

- `/api/harness/*` 只允许本机回环 + 桌面通道头；
- 附件 id / diff 路径有穿越与受保护路径校验；变更默认在临时 worktree 验证；
- 工具审批：写工具、`run_code` 需要人工批准；拒绝不执行；
- 引擎不读取凭据文件本身，只由 Python 管理器把 Key 注入子进程环境；
- 不修改 DSH 参考仓库；不读写桌面 `~/.dsh`。

## 7. 已知差距（未达 99% 部分）

- 无 Tauri 安装包级打包（当前是引擎 zip + 开发启动）；
- 历史消息仅最近分页（无完整历史浏览/搜索）；
- 无完整 DSH 技能/插件/preset 生态与并行 subagent 池（部门任务为受限子 agent）；
- PTC 沙箱为 vm 只读工具，非完整进程级隔离；
- 旧 DSH 前端页面/部分运行时功能已 unavailable（主管链路不依赖）。
