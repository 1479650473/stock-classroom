# P11：主管对话附件 —— 图片/文件上传、发送、历史渲染

- 日期：2026-11-05
- 目标（承接 P10）：让原生主管对话支持**图片/文件附件**：粘贴 / 拖拽 / 选择上传 → 随消息发送 →
  历史里显示缩略图/文件面片；复用 DSH 自带 `ctx.attachments` 服务，不另造附件存储。

---

## 1. 架构

```
Vue 输入区：选择/粘贴/拖拽 → FileReader base64
   │ POST /api/agent_runtime/supervisor/attachments（桌面通道 + 本机回环，25 MiB）
Flask 代理（只转发 kind/name/mediaType/data 白名单；不记 base64/文件名）
   │ POST /orchestrator/api/supervisor/attachments
dsh-superagent fork
   ├─ ctx.attachments.saveImage({data, mediaType, name}) → ImageAttachmentRef
   └─ ctx.attachments.saveFile({data, name})            → FileAttachmentRef
发送：POST supervisor/messages {text, attachments:[完整 ref（无字节）]}
   └─ content = text block + image/file blocks → sessions.prompt({source:'human', content})
历史：timeline/SSE message.attachments → 前端 fetch blob → objectURL 缩略图 / 下载
读取：GET /api/.../supervisor/attachments/<attachmentId>?kind=image|file → 字节流
```

## 2. 接口契约

### fork
- `POST /orchestrator/api/supervisor/attachments`：
  - `{kind:'image', mediaType:'image/png'|'image/jpeg'|'image/webp'|'image/gif', name?, data:<规范 base64>}`；
  - `{kind:'file', name?, data:<规范 base64>}`（空文件允许）；
  - 200 `{attachment:{attachmentId, ...ref}}`（**不回传 base64**）；400 `supervisor_invalid_attachment`（details.reason=AttachmentError code）；上限 20 MiB。
- `GET /orchestrator/api/supervisor/attachments/<id>?kind=`：image → 校验 mediaType + Content-Length + `private, no-store` + nosniff；
  file → `application/octet-stream` + RFC5987 `Content-Disposition`，`readFileStream` 逐块写；404/400/503 明确错误码。
- `POST supervisor/messages` 增加 `attachments?: 完整 ref[]`（≤20）；`text` 在 attachments 非空时可为空（纯附件消息）；
  content = 文本块 + image/file blocks；纯文本消息行为不变。
- 附件注册表：进程内 `Map<'kind:id', ref>`（上限 2048 FIFO）+ 懒扫描 master Session 日志（user/assistant/tool 的 image/file blocks），
  旧上传/DSH Web UI 上传/工具产出的附件仍可读；读取仍经 `readImage/readFileStream` 校验摘要。
- timeline/SSE `message` 增加 `attachments`；字节永不进入文字字段；`GET supervisor/messages` 保持纯文本语义（attachment-only 只在 timeline/SSE）。

### stock-classroom 后端
- `POST /api/agent_runtime/supervisor/attachments`：25 MiB 上限（413 `company_payload_too_large`）、kind/data/mediaType/name 校验、
  上游 400 → 400（安全 code）、503/502；日志只记 kind 与 base64 字符数。
- `GET /api/agent_runtime/supervisor/attachments/<id>?kind=`：`read1(65536)` 逐块转发，透传 Content-Type/Length/Disposition（白名单/单行/长度校验），
  no-store；上游 404 → 404 `supervisor_attachment_missing`。
- `POST supervisor/messages`：attachments 完整 ref 白名单转发（`kind/attachmentId/mediaType/name/bytes/width/height`，
  **丢弃 data/未知字段**）；attachments 非空时允许空 text；上游 400 → 400（不再误报 502）。

### 前端
- 输入区附件按钮 + 粘贴（剪贴板图片）+ 拖拽（Files 才拦截）+ 上传队列（串行，避免 20 份 base64 同时进内存）；
- chips：缩略图/文件名/大小/上传中/失败重试/删除；单文件 16 MiB 软限、单条 20 个；
- 发送：只带 ready refs（body 不含 base64）；无文字但附件也可发；成功后清空 chips；
- 渲染：历史 timeline 与实时 SSE 同一模板；图片 fetch blob → objectURL 缩略图（点击大图预览/下载），
  文件面片点击 fetch blob 下载；失败占位可重试；objectURL 在卸载/替换时 revoke；
- 不出现 `<img src="http://127.0.0.1:3082...">`（附件读取需桌面通道头，必须走 fetch+blob）。

## 3. 真机验收（开发版）

| 场景 | 结果 |
|---|---|
| 文件上传→读取 | 200 `application/octet-stream`，56 字节与原文 **逐字节一致** |
| 图片上传→读取 | 200 `image/png`，70 字节与源 PNG **逐字节一致** |
| 带附件发消息 | 200 accepted；timeline 用户消息 `human=true`，`attachments=[{kind:'file', attachment:{attachmentId, bytes, name}}]` |
| 纯附件消息（text 空） | 200 accepted；timeline 该条 `text=null`、带附件；主管回复："收到 `pure.txt`（15 字节，sha256:bd1c14dd…），尚未读取内容，需要我做什么请说。" |
| 无头 UI | DOM 含「与主管对话 / 附件 / note.txt / 系统通知 / 发送」（历史附件已渲染） |

## 4. 测试

| 套件 | 结果 |
|---|---|
| fork supervisor-chat + reply-outbox | **75 tests OK**（supervisor 60，含附件 20 项） |
| backend attachments / api / stream / timeline / blueprint | 33 + 31 + 23 + 22 + 34 = **143 tests OK** |
| web `npm run build` | 0 错误 |

## 5. 边界与已知问题

1. **模型是否支持图片取决于所用 provider/模型**：DeepSeek chat 路线通常无视觉；图片会作为 content block 发送，
   该回合可能被模型拒绝或忽略（文件附件无此问题）。后续可在发送前按 provider 能力提示。
2. 附件注册表是进程内状态：插件重启后依靠 Session 日志懒扫描找回旧附件；日志中没有的（如上传后从未发送）会丢失读取入口。
3. 无删除附件端点：移除未发送的 chip 可能在磁盘留下孤儿附件（DSH 内容寻址存储、无引用回收）。
4. 上传无进度百分比（串行队列 + queued/uploading/ready 状态）；无客户端压缩/EXIF 处理。
5. `GET supervisor/messages` 不返回纯附件消息（保持纯文本语义）；前端历史用 timeline，不受影响。
6. 前端附件 blob 缓存无 LRU，超长会话大量图片占内存。
7. 生产（Tauri）未打包验证；本轮只做开发版。

## 6. 下一步

1. 按 provider/模型能力提示图片可用性（或自动降级为文件）；
2. 会话管理（多会话/清空/未读）与附件删除/回收；
3. 工具活动可读化模板（工具名→业务语义）；
4. 生产壳层联调与打包。
