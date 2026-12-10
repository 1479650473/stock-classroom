# P2 报告：Channel 结论回流 + 首启自动写入 DSH 章程

- 日期：2026-11-04
- 背景：P0/P1 之后仍有两块"开箱即用"缺口——
  ① 部门 agent 的结论只存在工单/面板里，驾驶舱看不到（Source 没有 Channel）；
  ② 首启只建公司库，DSH 侧章程（部门/规则/资金簿/cadence）和 7 个 inbox Source 仍要手跑脚本。
- 本报告记录落地、真机验收与剩余边界。

---

## 1. 交付一：inbox Source 的 Channel（fork）

### 1.1 实现
- 新增 `src/sources/reply-outbox.ts`（共享 Channel）：把回复追加到 `<inboxDir>/replies.jsonl`；
- `inbox.ts` 的 `pollInbox` 给每条 Trigger 挂 `channel:{source,thread,address:{inboxDir,conversation}}`
  （Channel 才拿得到投递目录；只挂 kind.channel 会是死代码——Engine 的 ack/answer/result 依赖 trigger.channel）；
- 7 个 inbox kind 全部挂载：human-chat / risk-monitor / account-paper / model-monitor /
  data-pipeline / research-backlog / workbench-runs；
- 行结构（扁平，后端直接读）：
  `{at, source, conversation, thread, ticket_id?, role?, text, id}`；
- 失败抛错交给 Outbox 重试；每进程按 message id 幂等（重复投递不重复写行）；并发串行。

### 1.2 机器工单结论自动回流（关键补洞）
实测发现：机器事件工单结束后**没有任何 result 回复**（只有 human-chat 的 attention/ack）。
新增 `src/app/result-replies.ts` + `src/app/runtime.ts` 唯一结束收口（`ticket.ended`）：
- 条件：`ended.by==='executor'` + origin trigger `human===false` + 工单有 Channel + summary 非空；
- 调 `engine.reply({purpose:'result', ticketId, text:summary})`；>20,000 字截断；
- 去重依赖 Replies 的确定性 id；异常只记日志，绝不影响工单结束；human 工单保持原语义。

### 1.3 真机验收（dev 环境）
```
调度器 close 2026-10-30/2026-11-02（force）
→ inbox account-paper.jsonl / risk-monitor.jsonl
→ Source 消费（account-paper 3 events、risk-monitor 2 events）
→ 5 张新工单（3 account EOD、2 risk）
→ replies.jsonl 3 行：
   [risk-monitor] 风控复核需你决定：alpha 总暴露 99.20%（限额 90%，1.10×）…
   [risk-monitor] 集中度复核也需你决定：alpha 000001 权重 99.20%（限额 30%，3.31×）…
   [account-paper] 完成 alpha-shadow 2026-11-02 日终核对（account-review → reporter），产出日报草稿…
GET /api/company/replies → count=3（新→旧）
```
- 两条 risk 是 **attention**（工单停在 person 等人决定）；一条 account 是自动 **result**（机器工单结论）——
  "human 决策请求 + 部门结论"都回到了驾驶舱。

---

## 2. 交付二：首启自动写入 DSH 章程

### 2.1 模块（`backend/company/first_run.py`，单一事实源）
- 常量：9 条规则（Q2 5 + Q3 3 + Q4 live-trade-request）、3 资金簿（alpha-paper/shadow/live，与公司库 bootstrap 对齐）、
  7 部门、7 inbox Source（inboxDir/pollSeconds/failuresBeforeError）、4 条 cadence、ruleRoles 8 条、
  requestRoles human-chat→portfolio-manager、rolePresets 7 个、policy.sources admission；
- `plan_charter(existing)`：**只返回与现状不同的步骤**（deep compare）→ 已配置的安装重复 apply 零 PUT，
  避免启动时反复触发插件重载；规则/簿/部门按 id upsert 保留未知项；cadence 仅空时写；human-chat 已有 allowed 保留；
- `apply_charter`：GET 失败 → `{applied:false, reason:'runtime_unreachable'}` 不抛；单步 PUT 失败继续其余并记 failed；
- `charter_status`：运行时可达 + 9 规则 + 3 簿 + 7 source enabled + cadence 非空 → `{configured, missing}`；
- `wait_and_apply`：轮询 `/state` 到 ready 再 apply（供 Flask 启动线程）。

### 2.2 接线
- Flask `SC_COMPANY_FIRST_RUN=1`：`create_app` 起 daemon 单例线程 `wait_and_apply(timeout=180)`（不阻塞 API，失败 warning）；
- `GET /api/company/first-run`（状态）、`POST /api/company/first-run`（桌面通道，一键同步；运行时不可达 502）；
- `GET /api/company/replies?limit=`：读 `SC_COMPANY_REPLIES` → `SC_COMPANY_INBOX/replies.jsonl` → 默认路径；
  容错（缺文件 200 空/坏行跳过/末尾 512KB/倒序）；
- 桌面壳 `spawn_backend` 注入 `SC_COMPANY_FIRST_RUN=1` 与 `SC_COMPANY_INBOX=<数据目录>/company_inbox`；
- `scripts/quant_company_bootstrap.py` 改为薄封装（保留参数/退出码，复用同一模块）。

### 2.3 真机验收
```
GET /api/company/first-run → configured=True runtime_ready=True missing=0
GET /settings              → rules 11 条（含 Q2 既有）、books alpha/alpha-paper/shadow/live、
                              departments 7、cadence 4、rolePresets 7、7 个 source enabled 且 inboxDir 指向同一目录
```
修复了一个真问题：运行时读回的 source 是 `{value:{enabled,config}}` 包装形状，`charter_status` 原先读顶层
`enabled` 导致刚同步完仍报 `configured=False`（已兼容两种形状 + 回归测试）。

### 2.4 驾驶舱
- 总览新增「最近公司回复」卡片（source chip / conversation / ticket / role / 两行正文 / 空态说明）；
- 设置新增「首启配置（DSH 章程）」：configured/runtime_ready/missing、一键同步按钮（二次确认）、
  最近一次 apply 的 steps 表与 summary；构建 vue-tsc 0 错误。

---

## 3. 测试

| 套件 | 结果 |
|---|---|
| backend/company（52+37+8+43+44+39） | **223 OK** |
| backend/agent_runtime | 148 OK |
| backend/api（53+11+24） | 88 OK |
| backend/mcp_server | 49 OK |
| fork：result-replies(11)/reply-outbox(13)/core-engine(113)/quant(21)/monitor(19)/bundle(2) | **179 OK** |
| fork typecheck / build；`cargo check`；web `npm run build` | 全部 0 错误 |

---

## 4. 剩余边界（下一批）

1. **replies.jsonl 没有 kind 字段**：attention（提问）、result（结论）、acknowledgement 混在同一文件；
   驾驶舱目前按 source/text 展示，长期建议加 `kind`/`purpose` 或按 ticket_id 过滤；
2. `role` 拿不到（OutboundMessage 没有 mandate role）→ 行里通常无 role，驾驶舱按 source 展示；
3. 严格"每工单只发一次"未持久化（依赖结束事件一次 + 文本级去重；被人类唤醒后再次结束且结论不同会再发）；
4. 旧 Trigger/工单（Channel 上线前产生）没有 channel，不会回结论（无迁移）；
5. `first_run` 只校验 source enabled，不校验 inboxDir/pollSeconds；启动线程每进程只尝试一次（失败靠 GET/POST 重试）；
6. 首启 `wait_and_apply` 只看 `health.runtime.state`，不检查 setup.problem；
7. 7 个 source 若配置到不同 inboxDir，replies 只读当前目录；
8. PR closed（未合并）结束不发结论（core result 规则限制，helper 静默跳过）；
9. Feishu 长文本 100 词限制对自动 result 可能拒绝回复（驾驶舱 JSONL 无此限制）；
10. 驾驶舱两块新 UI 只做了构建级验收（本机无浏览器点击环境），需用户实际刷新确认观感。

---

## 5. 文件索引

- fork：`src/sources/{reply-outbox.ts,inbox.ts,7 个 kind}`、`src/app/{result-replies.ts,runtime.ts}`、`tests/{reply-outbox,result-replies}.spec.ts`、`docs/007`
- stock-classroom：`backend/company/{first_run.py,tests/test_first_run.py}`、`backend/api/{blueprints/company.py,server.py,tests/test_p2_api.py}`、`scripts/quant_company_bootstrap.py`、`web/src-tauri/src/lib.rs`、`web/src/{api/company.ts,views/Company.vue,views/company/*}`
