> **P8 修正（2026-11-04）**：P7 一度移除对话交互是过度执行。用户要求保留与**主管 Agent** 的对话（native UI，不嵌 DSH 前端）。
> 现已在 AI 控制台顶部实现原生「与主管对话」，见 `P8_SUPERVISOR_CHAT.md`；本文其余架构（AI 控制者定位、多模型 API、官方账号禁用）保持不变。

# P7：AI 控制台 —— AI 成为软件实际控制者 / 下线 DSH 前端嵌入 / 多模型 API 接入

- 日期：2026-11-04
- 范围：**只做开发版**（Vite 5173 / Flask 5000 / DSH 3082），不打包、不重打 sidecar/安装器。
- 用户方向：AI 不再是"助手"（早期临时功能），而是**软件的实际控制者**；前序工作是把 DSH 引擎改造成量化专项引擎，
  **不再把 DSH 前端嵌入软件作为 agent 交互页**；**不再用 DeepSeek 官方账户登录**，改为 **API Key 形式接入大模型，
  以支持更多模型**。

---

## 1. 架构变化

| 维度 | 之前（P6） | 现在（P7） |
|---|---|---|
| AI 定位 | 「AI 助手」/ 对话面板 | **软件实际控制者**：AI 调度研究/交易/风控流程，人只做授权、审批、纠偏 |
| 交互面 | 嵌入 DSH Web iframe（P6-2）+ 旧 AI 操盘台 | **原生 AI 控制台**（无 iframe、无聊天输入）；决策/审批在原生驾驶舱 |
| 模型接入 | DeepSeek 官方账户登录 + 内置 key | **多提供方 API Key**（pi-ai 适配器：OpenAI-compatible / Anthropic Messages / 自托管网关），官方账号路由禁用 |
| 运行时配置 | DSH 默认 profile（账号路由） | 应用侧模型配置 → DSH profile patch + 启动 env，应用可改/重启生效 |

## 2. 交付

### 2.1 后端：多模型接入
- `backend/agent_runtime/model_config.py`（新）：模型配置存储/校验/公开视图/审计
  - 存储：`<state_dir>/model_providers.json`（`SC_AGENT_MODEL_CONFIG` 可覆盖），原子写 + 尽力 `0o600`；
  - provider：`{id, displayName, api: deepseek-messages|openai-completions|openai-responses|anthropic-messages,
    baseURL, apiKeyEnv, apiKey?, builtin, models:[{id,name?,contextWindow?}]}`；
  - 默认：内置 `deepseek-official`（`deepseek-messages`，`apiKeyEnv=DEEPSEEK_API_KEY`，模型 deepseek-flash/v4-pro），
    default = `deepseek-official/deepseek-flash`；
  - 校验（id/api/baseURL/models/default/上限）、`env_for_providers`、`public_settings`（**永不返回 apiKey**，只 hasKey）。
- `manager.py`：`apply_model_settings()` 写入 `cordis.patch.yml`：
  - 禁用账号路由：`deepseek-account`、`llm-deepseek-account`、`account-controller`（后者原本等待账号服务导致 pending 噪音）；
  - 内置 provider → `llm-deepseek.config`（apiKeyEnv/baseURL/models）；
  - 自定义 provider → `llm-pi-ai.config.providers`（OpenAI 兼容/Anthropic Messages/自托管网关）；
  - 默认模型 → `agent-default-model.config.{provider,model}`；
  - 幂等、写前 `.bak`（1 份）、保留手写字段；ensure_profile 自动应用。
  - `_build_env` 叠加 `env_for_providers()`（API Key 仅注入运行时子进程，不落 patch/日志）。
- API（`backend/api/blueprints/agent_runtime.py`，桌面通道 + 本机回环）：
  - `GET /api/agent_runtime/models`（无 apiKey，hasKey）；
  - `PUT /api/agent_runtime/models`（apiKey 缺省/`***` 保持、`""` 清空；`restart` 可选）；
  - `POST /api/agent_runtime/models/test`（自定义 provider 走 `GET {baseURL}/models`；内置只校验凭据）。
- 测试：`test_model_config` 43、`test_agent_runtime` 182、`test_agent_runtime_blueprint` 34，全绿。

### 2.2 前端：AI 控制台（原生）
- `web/src/views/company/AiTab.vue` 重写（1824 行）：**无 iframe / 无 webview / 无聊天输入**，四区块：
  1. **运行状态**：ready/paused/未运行、pid/port、管理 API、profile、启动时间、看门狗、启动/停止/刷新；
     未运行提示"公司流程暂停，数据仍可查看"；setup 阻塞项跳诊断；
  2. **模型接入（多模型 API）**：默认模型/provider、API Key 状态、凭据来源；provider 表（内置标记、协议、baseURL/env、
     模型数、hasKey、编辑）；新增/编辑弹窗（id/displayName/api/baseURL/apiKey/apiKeyEnv/models）；测试连接；
     保存配置 / 应用并重启（needs_restart 提示）；错误按 `details.reason` 给可读文案；**key 永不回显/不 console**；
  3. **决策与工单监督**：待决 attention 列表（已答复状态由 human replies 还原）、去总览答复；只读、无输入框；
  4. **自动化控制**：调度器/看门狗/首启章程/告警 摘要卡（只导航）+ AgentTools 折叠。
     底部折叠：工具能力（AgentOps 只读/按需）。
- 移除：`Company.vue` 页头「AI 对话」按钮/`?panel=ai`/PanelDrawer/open-panel；`OverviewTab`「查看对话」；
  `PanelDrawer.vue` 改为弃用空壳；`vite.config.ts` 删除 `/dsh-panel` 反代；旧「AI 助手/AI 对话」文案清理
  （TitleBar/TradeSystems/AgentOps 跳转/Settings 注释/nav hint/router 注释）。
- 导航：`公司 & AI`（第 7 项）hint 改为「AI 控制台（软件实际控制者）· 运行时/模型接入 · 研究流水线 · …」；
  公司页 tab：总览 / **AI 控制台** / 研究流水线 / 交易台 / 风控 / 审计 / 设置。
- 构建：`npm run build` EXIT=0（0 TS 错误）。

## 3. 真机验收（开发版）

1. **模型配置应用**（POST/PUT 实际执行）：
   - 禁用官方账号后，DSH `/orchestrator/api/models` 的 `routableProviders` 从
     `["deepseek-official","deepseek-account"]` 变为 **`["deepseek-official","deepseek-openai"]`**（账号路由消失）；
   - 自定义 provider `deepseek-openai`（`openai-completions`，`https://api.deepseek.com/v1`，
     models deepseek-chat/deepseek-reasoner）注册成功并出现在模型目录；
   - 默认模型切到 `deepseek-openai / deepseek-chat`，重启后 runtime ready（约 10s）。
2. **真实 LLM 调用（自定义 provider）**：造 p7-api-paper 风险事件 →
   - `decision kind=accept`（risk-monitor:risk:p7-api-paper:concentration）
   - `decision kind=accept`（account-paper:account:p7-api-paper:2026-11-04）
   - 对应工单进入 `working`（风控越限复核 / 纸面账户核对）→ 证明模型调用走的是 API provider，而非账号登录。
3. **账号插件清理**：patch 写入 `deepseek-account` / `llm-deepseek-account` / `account-controller` 全部 `disabled: true`；
   最新一次启动日志中 `account-controller ... pending` 消失。
4. **AI 控制台渲染**：无头 Chrome 加载 `#/company?tab=ai` / `#/ai`（重定向）：
   DOM 含「AI 控制台 / 运行状态 / 模型接入 / 决策与工单 / 自动化控制 / deepseek-openai / deepseek-chat / 公司 & AI」，
   无「AI 助手/AI 对话/对话面板」可见文案（仅 CSS 弃用注释）。

## 4. 安全与边界

- API Key：只存在应用侧配置文件（原子写、0600 尽力）与运行时子进程 env；**不进 GET/PUT 响应、日志、审计、错误信息、patch**；
  patch 只写 `apiKeyEnv` 引用。
- 模型配置端点：桌面通道头 + 本机回环双闸门；GET 也要求回环。
- `~/.dsh/.credentials.yaml` 里历史官方授权/API key **不再被账号路由使用**（插件已禁用），但文件仍存在（可后续清理/迁移）。
- 已知边界：
  1. pi-ai 高级字段（`compat`/`modelOverrides`/`headers`/`retryPolicy`）未建模，手改会在下次应用时被覆盖；
  2. patch 变更默认需**重启运行时**生效（`needs_restart`），未做热更新端到端；
  3. 内置 provider 固定 `deepseek-messages` 路由；自定义走 pi-ai 三类协议；
  4. 模型发现/目录：UI 目前展示配置的 models；未做"从网关拉取模型列表并点选"（后端 test 已能返回列表，可后续加）；
  5. 原生监督仍以「待决回复 + 工单链接」为主；完整 tickets/threads/队列/worker 负载的深度页面留待 P7.1；
  6. 旧的 `PanelDrawer.vue` 空壳、`.cq-panel*` 死样式、`views/v6/AI.vue`、`Agent.vue`、`TraderHub.vue` 保留可回滚，可后续清理；
  7. 生产（Tauri）打包未更新（用户要求本轮只做开发版）。

## 5. 下一步建议（P7.1）

1. 原生「工单/线程/队列/worker」监督页（用 orchestrator management API 的 tickets/threads/decisions 只读数据）；
2. 模型目录从网关发现并点选（`POST /models/test` 已有 models 返回）；
3. 按部门/角色配置模型路由（公司宪章 role → provider/model）；
4. 用量/成本统计（从 DSH 会话事件聚合 token）；
5. 清理旧 AI 文件与死样式；生产壳层验证（走打包轮次）。
