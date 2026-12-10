# P6-3 验收：AI 与公司合并为一个功能页（去重）

- 日期：2026-11-04
- 范围：**只做开发版**（Vite 5173 / Flask 5000 / DSH 3082），不打包、不重打 sidecar/安装器。
- 目标：重新设计旧「AI」功能，去掉重复，把「公司」与「AI」整合到一个功能页。

---

## 1. 合并前的问题

| 位置 | 内容 | 问题 |
|---|---|---|
| 导航「AI」 | AI 操盘台（旧 LLM 对话 `Agent.vue`） | 已被 P6-2 的 DSH 对话面板取代，两套对话并存 |
| 导航「AI」 | AI 工具台（`AgentOps.vue`：信号扫描/个股深挖/组合重平衡） | 唯一仍在用的旧 AI 功能 |
| 导航「AI」 | AI 操盘手（`TraderHub.vue`） | 已停用（enabled=0），默认落点是死功能 |
| 导航「公司」 | 驾驶舱 6 tab（总览/研究/交易/风控/审计/设置） | 与 AI 页割裂 |
| 设置页 | 「AI 模型」配置 | 与 AI 页分离，且设置保存会用空 agent 段覆盖 |
| 设置页 | 「AI 定时自主交易」 | 与公司调度器（P0）重复，两套定时会打架 |
| 设置页 | Agent 自动化工具（AgentTools，识屏驱动券商） | 属于 Agent 专用能力，埋在设置页 |

## 2. 合并后的信息架构

### 导航（8 项）
工作台 / 行情 / 策略 / Alpha 因子 / 交易模型 / 交易 / **公司 & AI** / 数据（设置仍在顶栏）。

### 公司 & AI（`/company`，7 个 tab）
**总览 → AI 助手 → 研究流水线 → 交易台（人审） → 风控 → 审计 → 设置/诊断**。

### AI 助手（3 个子 tab，深链 `?tab=ai&sub=`）

| sub | 内容 | 实现 |
|---|---|---|
| `dialogue` | DSH 对话面板（与页头「AI 对话」抽屉同一组件两种形态） | `<PanelDrawer :open="true" inline />`，复用一次性 token/同源反代/12s 黄条/新窗口/一键启动 |
| `tools` | 分析工具：信号扫描 · 个股深挖 · 组合重平衡 | `<AgentOps embedded />`（内部零改动） |
| `settings` | 模型与自动化：AI 模型配置（API Base/Key/Model/测试）+ Agent 自动化工具（折叠） | 从设置页迁移 |

### 深链与旧入口兼容

| 入口 | 行为 |
|---|---|
| `/company?tab=ai&sub=dialogue\|tools\|settings` | 标准深链 |
| `/company` / `?tab=overview` | 默认总览（省略 tab） |
| `/ai` | → `/company?tab=ai`（补 `sub=dialogue`） |
| `/ai?tab=chat\|trader` | → `?tab=ai&sub=dialogue`（trader 额外提示"自主交易员已停用"） |
| `/ai?tab=tools\|auto` | → `?tab=ai&sub=tools` |
| `/agent` | → `/company?tab=ai` |
| `/agentops` | → `/company?tab=ai&sub=tools` |
| `?panel=ai` | 页头 AI 抽屉深链（保留） |

## 3. 去重决策

**删除**
- `/ai` 路由与独立导航条目；
- 旧「AI 操盘台」对话（`Agent.vue`）——被 DSH 面板取代；
- 「自主交易员」入口（`TraderHub`，已停用）；
- 设置页「AI 定时自主交易」整卡（公司调度器已覆盖）；
- 设置保存不再提交 agent 段（避免覆盖迁移后的模型配置）。

**迁移**
- 设置页「AI 模型」卡片 → AI 助手 · 模型与自动化（API/逻辑原样；
  掩码 key 时测试连接省略 api_key 用后端真 key；保存后回读掩码）；
- `AgentTools`（识屏驱动券商客户端）→ 同一子页折叠区；
- 旧页面的 `?tab=` 语义 → 新 `sub=` 归一。

**保留**
- `AgentOps`（唯一在用旧 AI 功能，内部零改动）；
- `PanelDrawer` 一套组件两种形态：页头抽屉 + AI tab inline；
- 旧文件本体（`v6/AI.vue`、`Agent.vue`、`TraderHub.vue`）不删除，仅加弃用注释，可回滚。

## 4. 涉及文件

| 文件 | 说明 |
|---|---|
| `web/src/views/company/AiTab.vue`（新 253 行） | AI 助手三个子 tab |
| `web/src/views/Company.vue` | 新增 AI tab、旧 `?tab=` 归一、sub 同步 |
| `web/src/views/company/PanelDrawer.vue` | 新增 `inline` prop（无遮罩/固定定位/ESC/关闭按钮） |
| `web/src/views/company/shared.ts` | AI 子 tab 类型/归一/旧 tab 映射 |
| `web/src/views/Settings.vue` | 删除三段旧 AI 内容（-137 行） |
| `web/src/router/index.ts`、`web/src/lib/nav.ts` | 路由重定向、导航合并 |
| `web/src/components/TitleBar.vue`、`TradeSystems.vue`、`AgentOps.vue` | 入口跳转更新 |
| `web/src/stores/app.ts`、`App.vue`、`views/v6/Trader.vue` | 清掉旧 AI 预取/KEEP_ALIVE/死链 |
| `web/src/views/v6/AI.vue`、`views/Agent.vue`、`views/v6/TraderHub.vue` | 仅顶部弃用注释 |

## 5. 验证

- `npm run build`（vue-tsc --noEmit + vite）：**EXIT=0**，0 个 TS 错误；旧 `AI-*.js` chunk 已消失（预取清理后）。
- 无头 Chrome DOM 验证 `#/company?tab=ai&sub=settings`：包含「AI 助手 / 对话 / 分析工具 / 模型与自动化 /
  API Base URL / 总览 / 研究流水线」，导航含「公司 &amp; AI」、**无独立 AI 导航项**。
- `#/company?tab=ai&sub=dialogue` 无头验证会因 inline iframe 的 DSH WebSocket 长连接而挂起（非页面错误）；
  iframe 逻辑与 P6-2 相同，需在真实浏览器点验。
- 旧 `/ai` 重定向依赖 hash 路由运行时跳转，静态构建无法用 dump-dom 验证（无头同因 iframe 挂起），
  路由表已改为 redirect，建议真实浏览器点一次 `/ai`。

## 6. 已知边界

1. inline 对话面板每次进入子页重建（重新取一次性 token），离开再回 DSH 客户端视图状态会重置（服务端会话仍在）；
2. AI tab 与页头「AI 对话」抽屉同时存在时，用户主动操作会出现两个 iframe（同一功能的不同入口）；
3. DSH 面板不支持 prompt：`AgentOps` 的「交给 AI 操盘」现在只跳转对话子页，原 prompt 丢弃；
4. 旧文件（Agent.vue / v6/AI.vue / TraderHub.vue）保留未删，后续可清理；
5. 生产（Tauri）的 DSH iframe 同源反代仍未做（本轮只做 dev）；
6. 设置页现只剩外观/桌面；公司诊断/运行时设置在公司页「设置/诊断」tab，二者不重复。
