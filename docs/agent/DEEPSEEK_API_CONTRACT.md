# DeepSeek API 工程契约（本地开发基准）

> 用途：本项目所有模型调用、上下文/计费/多模态/工具/搜索实现的唯一事实来源。
> 目标：避免上下文压缩后凭记忆改代码，导致模型参数、窗口、图片格式、思考模式回传等低级错误。
> 核对日期：2026-11-07（Asia/Shanghai）。
> 官方文档：https://api-docs.deepseek.com/zh-cn/
> 维护规则：只记录与工程实现相关的结论；每条都标注来源 URL + 核对日期；改代码前先读本文件对应章节。

---

## 0. 当前基线（2026-11 官方）

| 项 | 值 |
|---|---|
| OpenAI 兼容 Base URL | `https://api.deepseek.com` |
| Anthropic 兼容 Base URL | `https://api.deepseek.com/anthropic` |
| 可用模型 | `deepseek-flash`（DeepSeek-V4.1-Flash-1017）、`deepseek-v4-pro`（DeepSeek-V4-Pro-0813） |
| 上下文窗口 | **1,000,000 tokens**（官方表；`GET /models` 实测为 1,048,576） |
| 单次输出上限 | 384K tokens |
| 思考模式 | 默认开启，effort 默认 `high` |
| 视觉 | **仅 `deepseek-flash` 支持**；`deepseek-v4-pro` 不支持 |
| 工具调用 | 两个模型都支持；思考模式下必须回传 `reasoning_content` |
| JSON Output | 支持 |
| 并发 | flash 2500 / v4-pro 500（账号级） |

> 来源：<https://api-docs.deepseek.com/zh-cn/quick_start/pricing>（2026-11-07）

**旧名说明**：`deepseek-v4-flash`、`deepseek-v4-flash-vision-exp` 仍可调用但已下线，请求由 V4.1-Flash 承接并按 Flash 计费；新代码只写 `deepseek-flash` / `deepseek-v4-pro`。
**不要**再把 `deepseek-chat` / `deepseek-reasoner` 当可用模型（旧版文档的模型名，当前模型目录已变化）。

---

## 1. 价格（元 / 百万 tokens）

| 项目 | deepseek-flash 空闲 | flash 高峰 | deepseek-v4-pro 空闲 | pro 高峰 |
|---|---|---|---|---|
| 输入（缓存命中） | 0.02 | 0.04 | 0.15 | 0.30 |
| 输入（缓存未命中） | 1 | 2 | 4.5 | 9.0 |
| 输出 | 4 | 8 | 13.5 | 27.0 |

- 空闲价 = 高峰价的一半。
- 北京时间周一至周五（法定节假日除外）**9:00–12:00、14:00–18:00 为高峰**；其余时间为空闲。
- 赠送余额优先于充值余额扣减。
- Search / Fetch 独立计费：每 1,000 次**成功**请求 5 元；失败/无结果不计费。

> 来源：<https://api-docs.deepseek.com/zh-cn/quick_start/pricing>（2026-11-07）

---

## 2. 思考模式（Thinking Mode）

### 2.1 请求参数（Chat Completions OpenAI 格式）

```json
{
  "model": "deepseek-flash",
  "thinking": { "type": "enabled" },
  "reasoning_effort": "high",
  "messages": [...]
}
```

- 原生 JSON 直接放顶层 `thinking`；**OpenAI SDK 需要放 `extra_body`**。
- `thinking.type`: `enabled` / `disabled`；默认 `enabled`。
- `reasoning_effort` 仅思考模式有效；官方取值 `low` / `high` / `max`，以及别名映射：
  - `minimal`→low，`low`→low，`medium`→high，`high`→high，`xhigh`→high，`max`→max，`ultra`→max。
- 关闭思考时不要传 `reasoning_effort`（传了也不该依赖其效果）。
- **思考模式不支持** `temperature`、`presence_penalty`、`frequency_penalty`；传了不报错但不生效。
- `top_p`：
  - flash：仅思考模式生效，范围 0.95–1.0（<0.95 按 0.95）；非思考恒为 1.0。
  - v4-pro：思考模式忽略（启用工具时固定 0.95，否则 1.0）；非思考生效。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/thinking_mode>（2026-11-07）

### 2.2 返回与历史回传（最重要）

- 思维链通过 `choices[].message.reasoning_content` 返回，与 `content` 同级；流式则在 delta 中。
- **请求携带 `tools` 时**：历史轮次的 `reasoning_content` 必须完整回传给 API，并会被拼进上下文；未回传会 **HTTP 400**。
  - 包括“模型没有实际调用工具”的轮次。
- **请求不携带 `tools` 时**：`reasoning_content` 无需回传，传了也被忽略。
- 工具调用轮：assistant 消息应同时带 `content`、`reasoning_content`、`tool_calls`；tool 结果按 `tool_call_id` 回填。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/thinking_mode#工具调用>（2026-11-07）

**工程规则**：只要工具定义非空（本项目始终有 MCP 工具），历史重建必须保留并回传 `reasoning_content`。当前实现只在内存轮次保存，重启后 tool-step 的 reasoning 尚未持久化 —— 见 §9 已知缺口。

---

## 3. Chat Completions / 工具调用

- 端点：`POST /chat/completions`（OpenAI 兼容）。
- 工具定义：`tools: [{type:"function", function:{name,description,parameters}}]`。
- 流式工具调用：`delta.tool_calls[]` 里按 `index` 累积 `id/function.name/arguments`，结束时组装。
- `tool_calls` 后必须回填 `role:"tool", tool_call_id, content`；同一轮多个工具调用都要回填。
- Chat Completions **不支持**在对话历史中间插入工具调用；如需动态插入（非模型生成）改 Anthropic/Responses API。
- `strict` 模式（Beta）：`base_url` 需 `https://api.deepseek.com/beta`；所有 function 设 `strict:true`；参数 schema 有限制（object 必须 `additionalProperties:false` + 全字段 required；string 不支持 minLength/maxLength；array 不支持 minItems/maxItems；支持 enum/anyOf/$ref/$def 等）。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/tool_calls>（2026-11-07）

---

## 4. 图像理解（Vision）

### 4.1 模型与格式

- **仅 `deepseek-flash`**；`deepseek-v4-pro` 不支持（送图前必须检查模型）。
- 格式：JPEG / PNG / GIF / WebP；**按文件实际内容判断**，不信文件名/MIME。
- 图片只能出现在 **user 消息**；system/assistant 带图 → 400。

### 4.2 三种传图方式（OpenAI Chat Completions）

```json
{
  "role": "user",
  "content": [
    { "type": "text", "text": "这张图里有什么？" },
    { "type": "image_url", "image_url": {
        "url": "data:image/png;base64,<B64>",
        "detail": "auto"
    }}
  ]
}
```

1. **base64 data URL**：本地文件最简单，计入 48 MiB 请求体限制。
2. **外部 http(s) URL**：URL ≤ 8192 字符；图片 ≤ 32 MiB；60 秒内下载完成。
3. **Files API file_id**：`{"type":"file","file_id":"file-api-..."}`；单图 ≤ 64 MiB，不受 32 MiB 检查；复用/大图首选。
   - 也可 `{"type":"file","file_data":"data:image/png;base64,...","filename":"x.png"}`（file_id/file_data 互斥）。

`detail` 可选：`low`（缩到 512×512，省 token）、`high`/`original`、`auto`（当前等价 original）。

### 4.3 限制

- 请求体 48 MiB；单图（base64/URL）32 MiB；Files API file_id 单图 64 MiB。
- 单请求最多 600 张图；无 file_id 时总图 ≤64 MiB，含 file_id 最高 200 MiB。
- 单边最长 8192px；请求图片 ≥15 张时降为 4096px。
- 图片 token：进入模型前自动缩放，总像素约 1300×1300 上限，**每张最多 1024 tokens**（2000² 与 5000² 同价）；小图保持比例放大；多图独立计算。
- 更精确规则：按 14px patch、3×3 patch 一个 token cell，取 `rows × (columns + 1) + 2 ≤ 1024` 的最大网格（DSH 的 `image-tokens.ts` 有 v41 求解器）。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/vision>（2026-11-07）、
> DSH 源码 `packages/llm/llm-deepseek/src/image-tokens.ts` 与 `.agents/notes/.../2026-09-10-deepseek-v41-request-image-projection.md`

### 4.4 工程规则

- 本项目附件存 `data/harness/attachments/<id>.bin`；送图时 base64 编码为 data URL。
- 只对 `kind=image` 且模型为 flash 的请求送图；v4-pro 直接拒绝并提示切换模型。
- 历史重放（后续轮次）需要把图片重新投影进请求；当前实现只保当前轮，重启后图片历史丢失 —— 已知缺口。

---

## 5. Files API

所有端点 OpenAI 兼容，Bearer 鉴权，`base_url=https://api.deepseek.com`。

| 操作 | 方法/路径 | 要点 |
|---|---|---|
| 上传 | `POST /files` (multipart) | `file` + `purpose=user_data`；单文件 ≤64 MiB；10 分钟内完成 |
| 列表 | `GET /files?after&limit&order&purpose` | 游标分页；limit 1–1000，默认 1000；order asc/desc；`purpose` 仅 `user_data` |
| 查询 | `GET /files/{file_id}` | 返回 file object |
| 删除 | `DELETE /files/{file_id}` | 返回 `{id,object:"file",deleted:true}` |

- 文件对象：`id`（`file-api-...`）、`object=file`、`bytes`、`created_at`（Unix 秒）、`filename`、`purpose`、可选 `expires_at`。
- 可选过期：`expires_after[anchor]=created_at` + `expires_after[seconds]`，范围 3600–2592000 秒；不传则永久。
- 配额：单用户 25 GiB / 10000 文件；文件名 ≤512 字节。
- 对话引用：`{type:"file", file_id:"file-api-..."}`；Anthropic 端点需 `anthropic-beta: files-api-2025-04-14`。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/files_api>、`/api/create-file`、`/api/list-files`、`/api/retrieve-file`、`/api/delete-file`（2026-11-07）

---

## 6. 网页搜索与抓取（Search / Fetch）

| API | Endpoint | 计费 | QPS |
|---|---|---|---|
| Search | `POST https://api.deepseek.com/v1/tools/search` | 每 1000 成功请求 5 元 | 100 |
| Fetch | `POST https://api.deepseek.com/v1/tools/fetch` | 每 1000 成功请求 5 元 | 25 |

Search 请求：`query`（1–128 字符，必填）、`count`（1–50，默认 10）、`ori_question`、`localization`、`need_content`（默认 false）。
返回：`results[]` 含 `rerank_score`（0–3，≥1.5 优质）、`title`、`url`、`snippet`、`summary`（给模型读）、`content`（need_content 时）、`site_name`、`site_icon`、`date`、`authority`（0–4，-1 未知）。
搜索语法：`site:` / `-site:` / `-词` / `-"短语"` / `"精确短语"` / `lang:` / `after:` / `before:`。

Fetch 请求：`url`（≤8192，必须含 host 的 http/https，不能带用户名密码）；返回 `{title, content(Markdown)}`。
错误：400/401/402/403/404/408/413/429/500/504；408/429/5xx 可重试，402 先充值，其它 4xx 不改请求不要重试。

> 来源：<https://api-docs.deepseek.com/zh-cn/guides/search>（2026-11-07）

---

## 7. 模型列表与余额

### GET /models
返回 `{object:"list", data:[{id, object, owned_by, name?, context_window?, max_output_tokens?, input_modalities?, output_modalities?, effort?:{supported_levels[],default_level?}, api_capabilities?}]}`。
用途：动态模型选择、能力发现（是否支持 image）、effort 档位。**不要硬编码模型列表**。

### GET /user/balance
返回：
```json
{
  "is_available": true,
  "balance_infos": [
    {"currency":"CNY","total_balance":"...","granted_balance":"...","topped_up_balance":"..."}
  ]
}
```
用途：设置页展示余额；402 时提示充值。

> 来源：<https://api-docs.deepseek.com/zh-cn/api/list-models>、`/api/get-user-balance`（2026-11-07）

---

## 8. 已实现状态（2026-11-07 本轮）

| 能力 | 状态 |
|---|---|
| 上下文 1M | ✅ `config.ts` 默认 1,000,000；真机 state `limit=1000000` |
| 模型目录 | ✅ 动态 `/provider/models` 接入；UI 模型选项来自官方 `/models`；回退 `deepseek-flash,deepseek-v4-pro` |
| 余额 | ✅ `/provider/balance` 接入；设置页显示 CNY 余额；真机读到 3.38 CNY |
| 思考模式 | ✅ 请求带顶层 `thinking:{type}`；effort 支持 auto/low/high/max/off；真机 reasoning_content 非空 |
| tools + reasoning 回传 | ✅ 内存轮次回传 `reasoning_content`；连续两轮工具/思考请求成功（37×43 → 1591 → +1 → 1592） |
| 视觉 | ✅ 仅 flash；图片附件 base64 送入 user content block；真机识别截图内容成功（165 output tokens / 112 reasoning） |
| 图片持久化 | ✅ 附件元数据随 user 消息持久化 |
| 工具历史/图片历史重放 | ⚠️ 重启后 tool-step reasoning、图片历史仍缺失（见 §9） |

---

## 9. 本项目代码映射（改哪里）

| 能力 | 当前代码位置 | 契约要求 |
|---|---|---|
| 模型默认/选项 | `backend/native_harness/manager.py`、`backend/api/blueprints/harness.py::_model_options` | 默认 `deepseek-flash`；选项来自 `/models`，回退 `deepseek-flash,deepseek-v4-pro` |
| 请求体 | `harness/src/llm.ts::streamChat/completeChat` | 顶层 `thinking`；`reasoning_effort` 仅 `low/high/max`；思考关闭时不传 effort |
| 思考强度 UI | `web/src/views/DshChat.vue` | 自动/低/高/最大/关闭；映射见 §2.1 |
| 历史回传 | `harness/src/agent.ts` + `harness/src/session.ts` | tools 存在时必须回传历史 `reasoning_content` |
| 上下文窗口 | `harness/src/config.ts` | 默认 1,000,000，不是 128K |
| 图片输入 | `backend/api/blueprints/harness.py` → `manager.prompt` → `harness/src/agent.ts` | 仅 flash；user content block；base64 data URL；单图 ≤10MB（本地限制） |
| 图片预览 | `web/src/views/DshChat.vue`、`/api/harness/attachments/<id>` | 本地附件 URL；格式按实际内容 |
| 搜索/抓取 | 尚未接入（MCP 工具候选） | Search/Fetch endpoint；计费/重试见 §6 |
| Files / 余额 / 模型 | 余额/模型待接入；Files 未接入 | §5/§7 |
| 附件元数据 | harness user/message events | 已持久化，刷新可见 |

---

## 10. 当前已知缺口（按优先级）

1. **思考模式工具历史回传在重启后不完整**：内存轮次已回传 `reasoning_content`，但重启/切会话后 tool-step 的 reasoning 未持久化；请求仍带 tools，理论上会 400。修复方向：把每个 assistant tool-step 持久化为可重放事件（含 reasoning/tool_calls），`historyMessages()` 重建完整 history。
2. **视觉历史不重放**：当前只把本轮图片送模型；刷新后不重发图片。修复方向：附件 id 持久化 + 请求时重新 base64 / Files API 投影；多轮图片会话需按 DSH `images.ts` 重新投影。
3. **图片 token 估算**：UI 显示 API usage；未按 v41 网格估算图片 token（DSH 有精确实现）。
4. **Files API**：文档已记录，尚未接入；当前仅本地附件 + base64。
5. **Search / Fetch**：文档已记录，尚未接入；可做成 MCP 工具（带权限/审批）。
6. **输出计费峰谷**：未按高峰/空闲价估算成本；只有 token 统计。
7. **模型选项缓存**：UI 优先官方 `/models`，失败时回退静态两项；尚未持久化目录/能力。

---

## 11. DSH 源码参考（优先照搬）

| 主题 | 文件 |
|---|---|
| 默认窗口/输出上限/文件过期 | `packages/llm/llm-deepseek/src/defaults.ts`（context 1,000,000；max output 256,000 默认请求上限；文件 7 天） |
| Thinking + reasoning_content 回传 | `packages/llm/llm-deepseek/src/serialize.ts`；`packages/llm/llm-deepseek/src/adapter.ts` |
| 图片 token v41 | `packages/llm/llm-deepseek/src/image-tokens.ts` |
| 图片请求投影 | `packages/llm/llm-deepseek/src/images.ts`、`request-files.ts`；note `2026-09-10-deepseek-v41-request-image-projection.md` |
| Files API | `packages/llm/llm-deepseek/src/files-api.ts`、`file-store.ts`、`upload-index.ts` |
| 模型目录/能力 | `packages/llm/llm-deepseek/src/models.ts`、`model-info.ts`、`listed-catalog.ts` |
| 账户/余额 | `packages/llm/llm-deepseek-account/src/*` |
| 搜索扩展 | `packages/llm/deepseek-llm-api-extensions/*` |

---

## 12. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-07 | 首版：官方 V4.1/V4 文档核对；记录 1M 上下文、thinking 参数、reasoning 回传、vision/Files/Search/余额/模型列表；标注现有实现偏差 |
| 2026-11-07 | 同轮实现：1M 上下文、动态模型目录、余额、thinking/effort、reasoning_content 内存回传、flash 视觉（base64）；真机验证视觉识别与连续两轮思考请求 |
