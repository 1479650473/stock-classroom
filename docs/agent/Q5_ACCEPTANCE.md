# Q5 验收报告：原生 Vue 驾驶舱 + 产品化交付

- 日期：2026-11-03
- 范围：Q5（原生 Vue 驾驶舱 / 人类通道闸门 / 便携 win-x64 运行时 / 离线校验 / 升级回滚 / 交付文档）
- 提交：stock-classroom（见本节末）
- 验收实例：全新 `q5-accept`（独立 DSH_HOME/state/公司库，端口 3582），
  由**便携运行时** `build/agent-runtime/node.exe` 启动

---

## 1. 结论

**Q5 验收通过**：驾驶舱可构建、可读真实公司/运行时数据；人类决定只能从桌面通道发起；
便携运行时让客户机**不需要系统 Node、不需要联网**即可跑起量化公司；升级前自动备份状态库、
失败自动回滚；离线启动校验脚本通过。唯一未完成项是**代码签名**（无证书，登记 SHA256 并在
交付文档说明），其余验收项全部达成。

---

## 2. 驾驶舱（原生 Vue3）

新增 10 个文件 / 改 3 个（~3,560 行，全部在 `web/src/**`）：

| 文件 | 作用 |
|---|---|
| `views/Company.vue`（368） | 一级页壳：运行时徽标 + 启动/停止 + 5 项 KPI + 6 Tab + `?tab=` 深链 + 20s 轮询 |
| `views/company/OverviewTab.vue` | 资金簿卡片（state/capital/nav/cash/限额）、证据分布、审计水位、未初始化引导 |
| `views/company/ResearchTab.vue` | 证据列表 + 登记表单（协议版本/指标版本/manifest） |
| `views/company/TradingTab.vue`（449） | **人审队列**：批准/驳回（二次确认+备注+操作人）/登记券商执行（必填 order_ref）；KPI 含未授权执行 |
| `views/company/RiskTab.vue`（548） | 生效限额、风险事件着色、影子实盘 runs/NAV、投委会决议钻取 |
| `views/company/AuditTab.vue` | 审计链（sha256 摘要）+ 证据撤回（先撤后改） |
| `views/company/SettingsTab.vue` | 运行时进程/health/日志尾部 120 行/启停/公司库 health/章程限额 |
| `api/company.ts`（696） | 类型化 client：5 运行时 + 11 公司读 + 6 写 + 证据撤回 + health；人类通道头 |
| `views/company/shared.ts`、`company.css` | 格式化/状态字典/错误码提取；`cq-` 前缀样式（只用 tokens） |
| `router/index.ts`、`lib/nav.ts`、`lib/icons.ts` | `/company` 一级路由 + 侧边「公司」入口 + 3 个线性图标 |

**构建（真实）**：`cd web && npm run build` → `vue-tsc --noEmit` 0 错误，`vite` 862 modules，
`Company-*.js 60.24 kB (gzip 21.54)`，`✓ built in 17.64s`，exit 0。

**契约校验**：把 `api/company.ts` 全部 `/api/...` 字面量与 `create_app().url_map` 比对，
23 个真实路径全部命中且方法一致；UI 状态覆盖加载（Skeleton）/空态（EmptyState + 下一步）/
错误（toast + 页内 banner + 错误码）/未授权>0 全页红条。

---

## 3. 人类通道闸门

- `backend/api/blueprints/company.py`：`X-Company-Channel: desktop` 校验，
  覆盖 live 的 **approve / reject / record-execution** 三个决定端点；
  缺失/错误 → `400 company_human_channel_required`（不改变状态）。
- MCP 工具面本来就没有 approve/reject/execute；现在即使 agent 直接打 Flask API，
  也过不了通道闸门。前端所有人类写请求统一带头，`confirmed:true` + `actor_kind:'human'`
  在 client 内固定，表单无法传 system。
- 测试：`backend/api/tests/test_company_api.py` **50 tests OK**（含新用例：
  三个端点无头全被拒、状态不变、带桌面头可批准）。
- 边界（诚实）：本地桌面无鉴权，通道头不是密码学认证；真正的身份隔离需要 OS 账户/桌面壳
  进程边界（Q5 交付文档记录，后续产品化加固项）。

---

## 4. 产品化交付

### 4.1 便携运行时（`scripts/build_agent_runtime.py`，484 行）

```
build/agent-runtime/   789.4 MB
  node.exe             v24.21.0
  dsh/                 @deepseek-ai/dsh 0.2.1-rc.5 整包依赖树（相对解析）
  VERSION.json         {dsh_version, node_version, built_at, source}
```
- 原子组装（临时目录 → rename），`--force` / `--verify-only`；`build/` 已在 `.gitignore`。
- 启动优先级（`config.resolve_launcher`，4 级 + 单测）：
  ① `SC_AGENT_RUNTIME_LAUNCHER` 显式覆盖 →
  ② 便携运行时 `<repo>/build/agent-runtime/{node.exe,dsh/lib/bin.js}` →
  ③ 全局 node + npm 安装的 dsh →
  ④ PATH 的 dsh。
- **实测**（q5-accept）：`resolve_launcher()` 返回
  `[...\build\agent-runtime\node.exe, ...\build\agent-runtime\dsh\lib\bin.js]`；
  进程树 `node.exe ... bin.js quant-company --no-open` 为运行时父进程，
  MCP 子进程为 `python -m backend.mcp_server`；health `Orchestrator is ready`。

### 4.2 离线校验（`scripts/verify_offline_runtime.py`，404 行）

exit 0，JSON 报告关键项：
`dump_config_exit: 0`、`dump_config_has_webserver: true`、便携运行时/node 版本匹配、
临时 DSH_HOME 能生成 profile；用无效代理环境验证 `--version` / `--dump-config` 不依赖网络。
警告（文档已写）：真实模型调用必须联网；领域 bundle 需另装；便携运行时未签名，仅登记 SHA256。

### 4.3 升级 / 回滚（`RuntimeManager`，+29 单测）

- `backup_state(tag)`：sqlite backup API 复制（含未 checkpoint 的 WAL 行）到
  `<stateDir>/backups/orchestrator-<ts>-<tag>.sqlite`，不移动原库，不留临时文件，tag 防目录逃逸。
- `rollback(backup)`：校验备份可打开 + `PRAGMA integrity_check`；运行时仍活着时拒绝；
  替换前先停运行时、清 stale WAL sidecar；失败保留现库并写审计。
- `upgrade(...)`：备份 → 执行升级动作（默认调 build 脚本 + verify）→ 成功写
  `upgrades.jsonl` 一行一审计；任一步失败自动回滚状态库并审计。
- 测试：`backend/agent_runtime` **91 tests OK**（含 LauncherPriority 4 例、备份 5 例、
  回滚 6 例、升级 8 例）。

### 4.4 交付文档

`docs/agent/Q5_DELIVERY.md`（222 行）：打包布局、启动优先级、升级/回滚步骤、
离线边界（模型/数据/签名）、SHA256 登记方式、体积与后续加固项。

---

## 5. 测试与构建总览

| 套件 / 命令 | 结果 |
|---|---|
| `web: npm run build` | vue-tsc 0 错误；vite 成功 |
| `backend/api/tests/test_company_api` | 50 tests OK（含通道闸门） |
| `backend/agent_runtime` | 91 tests OK（含便携启动/备份/升级/回滚） |
| `backend/company`（Q3+Q4） | 89 tests OK |
| `backend/mcp_server` | 49 tests OK（21 工具） |
| `scripts/verify_offline_runtime.py` | exit 0 |
| `scripts/build_agent_runtime.py --verify-only` | 通过 |

---

## 6. 已知限制（Q5 完成后的产品化加固清单）

1. **无代码签名**：无证书；交付文档要求分发时附 SHA256 并在安装器校验。
2. **真实模型调用需要网络**：离线校验只覆盖运行时自身启动；离线模式需自建模型网关（后续）。
3. **人类身份**：通道头是本地信任模型下的第一道闸门，不是认证；OS 账户/桌面壳签名是下一层。
4. **SPA 由 Tauri/Vue 提供**：Flask 不静态托管 `web/dist`（`/` 返回提示 JSON），
   桌面壳用 Tauri 的 frontendDist；如需浏览器直开需另加静态托管。
5. 驾驶舱未接：账户持仓明细（`/account` 已封装）、投委会写入（仍走 MCP）、真实公司名/章程端点。
6. 便携运行时体积 789 MB（Node + dsh 依赖树原样）；后续可裁剪/压缩。
7. 日志 UI token 只在读取（`tail_log`）时脱敏，磁盘文件仍含明文（Q5 未改；轮转/权限在后续）。

---

## 7. 体验调整入口（用户指令：全部功能完成后统一做体验调整）

1. 主实例（3082）用最新构建重启，浏览器打开驾驶舱做真实点击验收；
2. 首屏信息密度/空态文案/人审弹窗动线微调；
3. 日志落盘脱敏与轮转、统一错误信封；
4. Q1–Q4 已知限制按用户实际使用反馈逐项清理。
