> **已废弃（2026-11-04，P7）**：用户明确 AI 不再是助手、DSH 前端不再嵌入软件作为 agent 交互页；
> 本文档描述的 iframe 面板已从 UI 下线，改为原生「AI 控制台」+ 多模型 API 接入，见 `P7_NATIVE_CONTROL.md`。

# P6-2 验收：AI 对话面板（iframe + 同源反代 + 新窗口兜底）

- 日期：2026-11-04
- 前提：按用户要求，**只做开发版**（Vite 5173 + Flask 5000 + DSH 3082），不重打 sidecar/安装器。
- 目标：驾驶舱内以 iframe 嵌入 DSH Web 面板，可查看/继续与 AI 员工对话；从待决回复直达。

---

## 1. 交付

### 后端（`backend/agent_runtime/`）
- `RuntimeManager.panel_url()`：读运行时日志尾窗（256KB），取最后一条
  `dsh web: http://127.0.0.1:<port>/?token=<token>`，严格校验 host/port/token 格式；
  进程未运行/无有效行/脱敏行 → `None`；
- `GET /api/agent_runtime/panel`：
  - 200 `{url(带一次性 token), port, ready}` + `Cache-Control: no-store`；
  - 400 `company_human_channel_required`（缺桌面通道头）；
  - 403 `company_local_only`（remote_addr 非 127.0.0.1/::1）；
  - 503 `agent_runtime_not_running`；502 防御性兜底；
  - token 不写日志/审计/错误信息；
- 测试：test_agent_runtime **165 个全绿**（新增 17 个：panel_url 11 + API 6）。

### 前端
- `web/src/views/company/PanelDrawer.vue`（529 行）：右侧抽屉 + iframe；
  状态点（运行中/加载/可能被拦截/未就绪）、刷新（重新取 token）、
  「在新窗口打开」兜底、503 时「启动运行时」+ 轮询、ESC/遮罩关闭、token 打码展示、
  12s 未 load 显示黄色提示但**不卸载 iframe**；
- `Company.vue`：页头「AI 对话」按钮 + `?panel=ai` 深链同步 + 挂载一次；
- `OverviewTab.vue`：待决回复行「查看对话」（答复逻辑不变）；
- `web/src/api/company.ts`：`getAgentRuntimePanel()`（带桌面通道头、`no-store`、不做 TTL 缓存）；
- 样式：`.cq-panel-*` 抽屉/遮罩/骨架/提示条（≤900px 全屏）。

### 开发期同源反代（关键）
DSH 会话 Cookie 实测为 **`SameSite=Strict`**：
- 生产同站场景：`127.0.0.1:<app>` → `127.0.0.1:3082` 端口不同但同站，Cookie 可用；
- **dev 跨站**：`localhost:5173` → `127.0.0.1:3082`，Strict Cookie 不会随 iframe 子请求发送 → 面板必 401。

解决：`vite.config.ts` 增加 `/dsh-panel` → `http://127.0.0.1:3082` 反代（`ws: true`、`rewrite` 去前缀、
`changeOrigin` 改写 Host）；`PanelDrawer.embedUrl()` 在 `import.meta.env.DEV` 下把后端返回的绝对
URL 改写为同源 `/dsh-panel/?token=...`。浏览器把 Cookie 存到 5173 源，iframe 内为第一方请求。

HTTP 层实测（Python urllib + cookiejar 经 5173）：
```
GET http://localhost:5173/dsh-panel/?token=... → 303 → Set-Cookie(dsh-auth-…, HttpOnly, SameSite=Strict)
→ GET /dsh-panel/ → 200，DSH HTML（<base href="./">）
```
`/api/agent_runtime/panel` 直连与经 Vite 代理均 200（port=3082，token URL 长度 72）。

## 2. 使用（开发版）

1. 浏览器打开 `http://localhost:5173/#/company`；
2. 页头「AI 对话」→ 抽屉内 iframe 加载 DSH 面板（首次请求 token，约 1-2s）；
3. 待决回复 → 「查看对话」→ 同一抽屉；
4. 若 iframe 空白/无响应：点「在新窗口打开」（顶层导航，Strict Cookie 可用）；
   运行时未启动时抽屉会提供「启动运行时」。

## 3. 已知边界

1. 生产（Tauri）iframe 还没有同源反代；当前 dev 代理只在 Vite 下生效。
   下一轮若在桌面壳内嵌，需要壳层/后端提供等价的同源代理（或改用独立 webview 窗口）。
2. 无法从父页探测 iframe 内部 401/白屏（浏览器安全模型）；用 12s 超时弱提示 + 新窗口兜底。
3. 「查看对话」只能打开面板根路径，暂不能按 ticket/thread 定位（DSH URL 无该参数）。
4. 面板 URL 为一次性 token，每次打开/刷新重新申请；token 只存内存、展示打码。
