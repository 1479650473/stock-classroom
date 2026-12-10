> **P12 最终落地（2026-11-05）**：supervisor-tools.ts 737 行、AiTab 5759 行；补齐了后端截断 JSON 的部分提取、结果摘要增强、导出下载与跟随/滚动细节。\n> 本文件描述的功能随后被 P13 重构布局（对话优先公司驾驶舱），功能保留，见 P13_CHAT_FIRST_REDESIGN.md。\n\n# P12：工具活动可读化 + 会话/消息操作

- 日期：2026-11-05
- 目标（承接 P11）：让主管对话的工具活动从「原始工具名 + JSON」变成业务可读；
  补齐单主管会话的管理操作（导出、复制、重发、会话信息、跟随控制、快捷指令）。
- 纯前端改动，无后端/fork 变更。

---

## 1. 工具活动可读化

新增 `web/src/views/company/supervisor-tools.ts`（572 行）：

| 工具名 | 显示 | 图标 | 摘要规则（真实样例） |
|---|---|---|---|
| `orchestrator_eval` | 受理评估 | 🩺 | `trigger_id` → 「事件 3d1b32b1…」 |
| `orchestrator_eval_decide` | 评估决定 | ⚖️ | `decision` + `ticket.ticket_id` → 「采纳 → 工单 6d136604…」 |
| `orchestrator_route` | 分派路由 | 🧭 | `decisions.length` + kind 分布 → 「3 项决定：2 采纳 / 1 忽略」 |
| `orchestrator_read` | 读取公司状态 | 📖 | `resource` → 「ticket/6d136604…/result」 |
| `orchestrator_reply` | 向人回复 | 📨 | `human_action`/`text` 前 80 字 |
| `orchestrator_ticket` | 工单操作 | 🎫 | `ticket_id` + action |
| 通用工具（read/write/exec/grep/glob/edit…） | 对应中文 | 对应图标 | 参数首个关键字段/截断 |
| 未知工具 | 原始 name | 🔧 | 参数原始截断 |

- 结果摘要：解析 `output` JSON（`status`/`decision`/`ok`/`results.length`/`items.length`），
  错误 `is_error` 红色；成功绿色；
- 展开详情保留原始参数/结果 JSON（格式化）；历史 timeline 与实时 SSE 共用同一套映射与渲染；
- 无耗时数据时省略耗时字段。

## 2. 会话/消息操作（单主管会话）

- **消息操作**（hover 渐显）：复制消息文本（含附件名标记）、重发（回填输入框，不自动发送）；
- **会话工具栏**：
  - 导出：当前已加载对话 → Markdown 下载（会话 id/title/时间/消息/工具摘要/系统通知数量；不含 base64）；
  - 会话信息：session_id、title、status、last_seq、message_count、连接状态、已加载条数、系统通知数；
  - 刷新：重新拉取 timeline；
  - 系统通知：显示/隐藏切换（默认折叠）；
  - 跟随：开启时新消息自动滚底；关闭时显示「↓ 新消息」；
  - 跳到最新；
- **快捷指令** chips（点击填入输入框，不自动发送）：
  「公司现在在做什么？」「有哪些事需要我决定？」「今天有哪些风险？」「最近在跑哪些工单？」「查看账户与暴露」；
- 未读提示/自动滚动逻辑与既有流式渲染兼容。

## 3. 验收

- `npm run build`（vue-tsc + vite）**0 错误**（built in 12.04s）；
- 无头 Chrome 渲染 `#/company?tab=ai`：DOM 含
  「受理评估 / 评估决定 / 分派路由 / 读取公司状态 / 向人回复」（历史工具行已人话化）、
  「导出 / 会话信息 / 快捷指令 / 公司现在在做什么 / 有哪些事需要我决定 / 跟随 / 跳」；
- 附件、系统通知、真人标记等 P11 功能不受影响。

## 4. 边界

1. 单主管会话（DSH main Session 固定），无多会话切换/清空/重命名；「清空」未实现（避免误删 DSH 日志）；
2. 导出只覆盖**已加载**的消息（前端缓存上限 2000 条；更早需先「加载更早」）；
3. 工具摘要依赖参数/结果 JSON 形状；未知工具/非 JSON 自动降级为原始截断；
4. 重发只回填文字，不回填附件；
5. 前端无自动化交互测试（仅 build + 无头 DOM）；生产（Tauri）未打包验证。

## 5. 下一步

1. 生产壳层联调与打包（体验轮）；
2. 可选：多会话/线程视图、工具耗时统计、主管主动提醒接入通知中心。
