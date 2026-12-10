# P6-1 验收报告：人工决策闭环（驾驶舱答复 → DSH 工单）

- 日期：2026-11-04
- 目标：驾驶舱里直接回答"待决"（kind=attention）回复，回答进入 DSH `human-chat` Source，
  被工单接收 → 员工继续处理 → 结论以 `kind=result` 回流驾驶舱。
- 结论：**已端到端跑通（真机）**。

---

## 1. 设计（两半）

```
驾驶舱 OverviewTab「最近公司回复」
  └─ 待决(attention) 行 → [答复] → POST /api/company/replies/human {reply_to, text}
        └─ backend/company/human_replies.py
             ├─ 校验：reply_to 在 replies.jsonl 尾窗 / kind=attention / text 1..4000 / 幂等
             ├─ 取原回复的 conversation / thread / ticket_id
             ├─ 追加 <inbox>/human-chat.jsonl（seq 单调、_inbox.lock、审计 human_reply）
             └─ 行带 addressed=true + reply_to + thread（工单订阅的线程 key）
DSH runtime（fork dsh-quant-company）
  └─ human-chat Source tail human-chat.jsonl
       └─ 可选 thread：按第一个冒号拆成 {source, id} → Trigger 投递到该线程
            └─ 工单（person/answer）收到 human Input → 员工作答 → ack/result 回复
```

- **fork 改动**：`human-chat.ts` 可选 `thread`（`<source>:<threadId>`，id 可含冒号）；
  无 thread 保持旧行为 `chat:<conversation>`；非法值回退并 debug 一次。
- **后端**：`POST /api/company/replies/human`（桌面通道）、`GET /api/company/replies/human?limit=`；
  409 幂等（`details.item` 带已有答复）；400 `details.reason` = unknown_reply/not_attention/text_*/missing_conversation；
  503 写盘失败可重试；审计 `human_reply`。
- **seq 修复**：DSH inbox Source 以「文件内最大已消费 seq」为游标（`event.seq <= after` 跳过）。
  历史/导入行可能用更大的 seq（Q2 验收用时间戳 1.79e12），新行若用小计数器会被永久跳过；
  修复为 `seq = counter if counter > 文件末 seq else 文件末 seq + 1`，并加回归测试。

## 2. 前端

- `web/src/api/company.ts`：`listCompanyHumanReplies` / `postCompanyHumanReply`（自动带桌面通道）；
- `OverviewTab.vue`：待决行「答复」→ 内联 textarea（4000 字、Ctrl+Enter、发送/取消）；
  成功→绿色「已答复」徽标 + 答复正文/时间；409→显示已有答复；400 按 `details.reason` 给可读提示；
  刷新后由 GET list 按 `reply_to` 恢复已答复状态；「待决 N」只算未答复的 attention；
- `companies.css` / `shared.ts`：表单/徽标/UTC→本地时间。

## 3. 真机验收（开发版，dev inbox）

```
1) 造场景：p6-risk-d 纸面簿买入 600519 100 股 @1300 → 集中度 65.03% → critical 风险事件
2) Source → 工单「风控越限复核：p6-risk-d 单票集中度 65.03% 超 30% 限额」
3) 员工提问 → replies.jsonl：
   kind=attention id=1d6bf8d0d424f1ce2f5ebea19de81511
4) 驾驶舱 API 答复：
   POST /api/company/replies/human {reply_to: 1d6bf8..., text: "按真实纸面簿处置：暂停新开仓…"}
   → 200, seq=1793658169753, id=human-1793658169753-…
   → human-chat.jsonl 新行：
     {"seq":1793658169753,"id":"human-1793658169753-…","at":"…","conversation":"risk:p6-risk-d:concentration",
      "sender":"desktop","sender_name":"公司驾驶舱","text":"按真实纸面簿处置…","addressed":true,
      "reply_to":"1d6bf8…","thread":"risk-monitor:risk:p6-risk-d:concentration","ticket_id":"…"}
   （seq > 历史最大 1.79e12；thread 与工单订阅线程一致）
5) 工单 p6-risk-d：person/answer → 员工处理 → 工单结束
6) 回流回复（replies.jsonl）：
   kind=acknowledgement "收到：p6-risk-d 按真实纸面簿处置——暂停新开仓、2026-11-05 开盘卖出 600519 全部 100 股…"
   kind=result "## 风控工单收口 · p6-risk-d · 人工决定已记录 … 审计 97 human_reply …"
```

幂等/校验实测：重复答复 → **409**（带已有 item）；无通道 → 400；unknown_reply / 非 attention / 空文本 → 400；
前端构建 vue-tsc 0 错误。

## 4. 测试

| 套件 | 结果 |
|---|---|
| backend/company/tests/test_p6.py | 29 OK（行格式/seq/幂等/并发/尾窗/审计/list） |
| backend/api/tests/test_p6_api.py | 16 OK |
| backend/api/tests/test_company_api.py + test_p2_api | 80 OK |
| fork tests/human-chat.spec.ts + reply-outbox | 20 OK（含真实 Store/Engine 集成：risk-monitor 工单收到 human Input） |
| fork typecheck / build | 通过 |
| web `npm run build` | 通过（vue-tsc 0 错误） |

## 5. 边界与后续

1. **尾窗 512KB**：reply_to 只在 replies.jsonl 末尾 512KB 内可答（更老的行 400 unknown_reply）；
2. **幂等**读全 human-chat 文件（文件很大时逐次扫描，无索引）；
3. sender 默认 `desktop`、不校验 DSH allowed 名单（inbox 必须保持本机受控）；
4. 无 outbox 兜底/无撤回编辑：写盘失败 503 重试；同一 reply_to 不能改答案；
5. fork 的回复行 `source=human-chat`、`thread=risk-monitor:...`，驾驶舱按 thread 前缀分组时需注意（当前 UI 不依赖该前缀）；
6. 安装版内置运行时（P5 §14）与本轮同一构建：安装器含 agent-runtime + dsh-superagent。

---


## 6. 封装版验证（5.4.0 便携目录）

- 重建 sidecar（PyInstaller，06:19）后重新组装 `release/股票教室-5.4.0/`；
- 冻结 sidecar 行为测试：注入 legacy `human-chat.jsonl`（seq=1793658169752）+ 一条 attention 回复，
  POST `/api/company/replies/human` → 返回 seq=1793658169753（> legacy）→ **seq 修复已进入冻结 exe**；
- 启动封装版：后端 `:/api/company/health` 正常（release/data/company.db）、DSH 运行时 8 Source ready、
  `GET /api/company/replies/human` 可用（count=0，新库）；
- 安装器：`股票教室_5.4.0_x64-setup.exe` **274.4 MB**（内置 agent-runtime + dsh-superagent，
  与便携目录同一份资源）；安装后首次启动即由壳探测 `<安装目录>/agent-runtime` 与
  `<安装目录>/dsh-superagent` 注入环境变量（lib.rs 既有逻辑）。

## 7. 封装首启发现的 bug 与修复（重要）

封装版首次启动验收时发现：公司 AI 只记录决策（`kind=ignore` / `outcome=wouldAccept`），
**不真正接单**。根因：全新 DSH profile 的 `eval.mode` 默认 `observe`（只记录不执行）；
`first_run._eval_value` 原有逻辑只在 mode 不在 {auto, observe} 时才写 auto → 首启保持 observe。

修复：`plan_charter` 把 `setting/eval revision==0` 视为"全新安装"（用户从未写过设置），
此时若 mode 为 observe → 改为 **auto**；revision>0 的显式 observe 保持不动。
新增 3 个测试（fresh observe→auto、显式 observe 保留、fresh auto no-op），test_first_run 42 OK。

封装验证：清空 data 后重新启动 → `first-run configured=True`、`eval mode=auto revision=1`、8 Source ready；
demo-paper 风险事件随后产出真实 attention（`kind=attention`，含三个选项），可在驾驶舱答复。

**注意**：安装器（274.3MB）的 sidecar 构建早于该修复；便携目录已含修复。
安装器需在下一轮变更后重切（或用便携版体验公司 AI）。
