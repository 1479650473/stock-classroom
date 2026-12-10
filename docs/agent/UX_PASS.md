# 体验调整记录（Q0–Q5 完成后的统一打磨）

- 日期：2026-11-03
- 背景：用户要求"全部功能完成后再统一做体验调整"；本文档记录第一轮体验打磨的内容、
  验收证据与剩余 backlog。功能阶段的验收见 `Q0_SPIKE_REPORT.md` … `Q5_ACCEPTANCE.md`。

---

## 1. 本轮改了什么（按用户第一次打开的顺序）

### 1.1 第一次打开就有数据（不再空白/503）

| 入口 | 行为 |
|---|---|
| 桌面壳启动（Tauri `spawn_backend`） | 注入 `SC_COMPANY_DB=<数据目录>/company.db` + `SC_COMPANY_AUTO_INIT=1`；打包版首次启动自动建库 |
| 驾驶舱「一键初始化公司库」按钮 | `POST /api/company/init`（桌面通道）→ 幂等创建 Alpha 三资金簿 + 纸面账户 + 限额，成功 toast 并自动刷新 |
| CLI（无桌面壳/排障） | `python -m backend.company.bootstrap` |
| 数据目录口径 | 公司库默认路径 `SC_COMPANY_DB` → `SC_DATA_DIR/company.db` → 仓库 `data/company.db`，与行情库同一数据根 |

初始化内容（幂等，已有簿/账户不覆盖）：
`alpha-paper`（paper，100 万，maxSingleWeight 30%）、`alpha-shadow`（shadow，100 万，10%）、
`alpha-live`（live，50 万，20%）；paper/shadow 开纸面账户；全部动作写审计。

### 1.2 安全/运维体感

- **日志落盘脱敏 + 轮转**：`start()` 前脱敏+轮转，`stop()` 后脱敏；UI token 不再长期明文留在
  `runtime-*.log`；超限日志滚成 `.1..N`（默认 20MB × 3 份，可环境变量覆盖）。
- **人类通道闸门**：approve/reject/record-execution 与初始化按钮都要求
  `X-Company-Channel: desktop`，MCP/agent 请求没有该头；CORS 预检已实测放行该头
  （`http://tauri.localhost` → `Access-Control-Allow-Headers: content-type, x-company-channel`）。

### 1.3 开发/演示环境

- 主实例（3082）已用当前构建 + 便携运行时重启：`runtime=ready`，8 个 Source 就绪；
  开发库 `data/company.db` 已初始化并播种一份纸面账本（alpha 薄 99.07% 暴露的 breach +
  critical 两条风险事件、nav/日终），驾驶舱打开即可看到真实内容而不是空态。

---

## 2. 验收证据

| 检查 | 结果 |
|---|---|
| 公司库初始化 CLI | 首次 `created=[alpha-live,alpha-paper,alpha-shadow]`、`accounts=[alpha-paper,alpha-shadow]`；二次 `created=[]` |
| 公司库初始化 API | 无桌面通道 → 400 `company_human_channel_required` 且不建库；带通道 → 200 三簿；重复 → `created=[]` |
| 自动初始化 | 启动 `SC_COMPANY_AUTO_INIT=1` 后 DB 自动生成且 3 簿；默认不开启（测试断言） |
| 公司库路径 | `SC_DATA_DIR` 生效；`SC_COMPANY_DB` 优先（测试断言） |
| 日志脱敏 | 主实例停/启后真实日志内无 `token=<明文>`；`LogHousekeepingTests` 6 例 |
| 前端构建 | `vue-tsc --noEmit` 0 错误，vite 862 modules，Company 页产物正常 |
| 桌面壳 | `cargo check` 通过（stock-classroom v5.3.0 dev profile） |
| 测试 | company 89 + bootstrap 8、company API 52、mcp_server 49、agent_runtime 97，全绿 |
| 真实数据面 | `overview` 4 簿（alpha/alpha-live/alpha-paper/alpha-shadow）、风险事件 2 条、审计 17 条、live KPI 未授权 0 |

---

## 3. 怎么体验（真机路径）

1. **桌面壳**：`cd web && npm run tauri dev`（或已打包 exe）→ 侧边栏「公司」→ `/company`；
   首启自动初始化后应看到三资金簿 + alpha 演示账本。
2. **纯前端 + 后端**：`python -m backend.api.server`（Flask :5000）+ `cd web && npm run dev`
   → 浏览器打开 Vite 地址 → `/company`。（Flask 本身不托管 SPA，这是设计：桌面壳提供 dist。）
3. **驾驶舱内建议动线**：
   总览（先看未授权实盘订单=0 的护栏 tile）→ 交易台（人审队列，批准需二次确认+备注）→
   风控（alpha 的 exposure breach / concentration critical）→ 审计（每笔动作的 sha256 摘要）→
   设置/诊断（运行时启停、日志尾部 120 行、公司库 health）。
4. **让公司真正动起来**：`python scripts/company_seed.py --db data/company.db --inbox-dir data/company_inbox`
   → 三十分钟内监控 Source 产出风控/账户工单（需运行时运行且 profile 已配 ruleRoles）。

---

## 4. 剩余 UX backlog（按优先级，待用户试用反馈后逐项做）

1. 投委会在驾驶舱内开票/投票/收口（当前只读钻取，写入仍走 MCP）；
2. 账户持仓明细接线（`GET /api/company/account?book=` 已在 client 封装，总览未展开）；
3. 风控事件→工单的一键跳转（从事件直接打开关联 Ticket，需要后端把 ticket id 写进事件/视图）；
4. 首屏信息密度与空态文案微调（真机点击后按实际观感调整）；
5. 日志/审计时间线合并视图（运维排障视角）；
6. 打包体积（789MB 便携运行时）与签名（无证书，SHA256 登记）——分发阶段处理；
7. 真实模型离线网关（当前模型调用必须联网）。
