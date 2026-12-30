# OnlineLaTeX 实时协议与 HTTP 端点（实测记录）

本文记录 `onlinelatex`（`https://www.onlinelatex.com`，Overleaf/ShareLaTeX 系）前端实际使用的
协议。工具实现基于下面的帧格式；站点升级后请以浏览器 DevTools 的 WebSocket 帧为准。

> 所有请求都需要浏览器登录后的 Cookie。实时层只认 `onlatex.sid`（本工具已带上
> `route` 与握手返回的负载均衡 Cookie）。

## 1. Socket.IO 0.9 握手

```
GET /socket.io/1/?projectId=<projectId>&esh=1&ssp=1&t=<unix_ms>
Cookie: onlatex.sid=...; route=...
```

响应（text/plain）：

```
<sid>:60:60:websocket,flashsocket,htmlfile,xhr-polling,jsonp-polling
```

- `<sid>` 是本次实时会话 id。
- 响应可能通过 `Set-Cookie` 下发负载均衡亲和 Cookie（例如 `GCLB`）。**后续 WebSocket 必须
  带上它**，否则请求可能落到另一个后端，出现 `7:::1+0` 或 `joinLeaveEpoch mismatch`。
- `esh=1&ssp=1` 是站点前端使用的参数，建议保留。

## 2. WebSocket

```
wss://www.onlinelatex.com/socket.io/1/websocket/<sid>?projectId=<projectId>&esh=1&ssp=1
Cookie: onlatex.sid=...; route=...; GCLB=...
Origin: https://www.onlinelatex.com
User-Agent: <浏览器 UA>
```

### 帧格式

```
<type>:<id>:<endpoint>:<data>
```

| type | 含义 | 说明 |
|---|---|---|
| 0 | disconnect | 服务端关闭 |
| 1 | connect | 服务端在连接建立后发送；**客户端不要手动发送 `1::`** |
| 2 | heartbeat | 收到任意 `2` 开头的帧回复 `2::` |
| 5 | event | `5:<id>+::<json>` 请求 ack；`5:::<json>` 不请求 |
| 6 | ack | `6:::<ackId>+<json>` 或 `6:::<ackId>` |
| 7 | error | 例如 `7:::1+0` = 未完成握手 |
| 8 | noop | 忽略 |

> **重要坑**：不要在 WebSocket 打开后手动发送 `1::`。服务端已经会发 `1::` 并自动
> `joinProject`；再发一次会让同一物理连接产生两个逻辑客户端/两个 epoch，导致
> `joinDoc` 一次报错一次成功、`applyOtUpdate` 被应用两次。工具早期实现踩过这个坑。

### 事件负载

服务端事件是 `5:::{"name": "...", "args": [...]}`；客户端请求 ack：

```
5:1+::{"name":"joinDoc","args":["<docId>",{"encodeRanges":true}]}
```

服务端 ack：

```
6:::1+[null,["line1","line2"],12,[],{}]
```

## 3. 加入项目

连接建立后，服务端主动发送：

```json
{
  "name": "joinProjectResponse",
  "args": [{
    "publicId": "P.xxxx",
    "project": {
      "_id": "...",
      "name": "test",
      "rootDoc_id": "...",
      "rootFolder": [{
        "_id": "...", "name": "rootFolder",
        "docs": [{"_id": "...", "name": "main.tex"}],
        "fileRefs": [{"_id": "...", "name": "fig.png"}],
        "folders": [...]
      }],
      "owner": {"email": "..."},
      "members": [],
      "features": {...}
    },
    "permissionsLevel": "owner",
    "protocolVersion": 2
  }]
}
```

- `permissionsLevel`: `owner` / `readAndWrite` / `readOnly`。
- `publicId`: 当前实时客户端 id，用来从在线用户列表中排除自己。
- 文件树在 `project.rootFolder[0]`，递归包含 `docs`/`fileRefs`/`folders`。

## 4. 读取文档

请求：

```
5:2+::{"name":"joinDoc","args":["<docId>",{"encodeRanges":true}]}
```

成功 ack：

```json
[null, ["\\documentclass{article}", "\\begin{document}", "..."], 12, [], {}]
```

- `[1]` 行数组；用 `\n` 连接即文档全文。
- `[2]` 版本号（见第 7 节的滞后问题）。
- `[3]` 待应用 op（通常空）。
- `[4]` ranges/comments（track changes 等）。

错误：

```json
[{"message":"joinLeaveEpoch mismatch"}]
```

这是瞬态错误（常见于刚断开/重连后服务端还在清理旧连接），退避后重试即可。工具默认
重试 6 次（0.4s、0.8s、1.2s、2s、3s、4s）。

### 文本编码

服务端返回的字符串是 **UTF-8 字节的 Latin-1 视图**：每个字节变成 U+0000–U+00FF 的一个
字符。需要：

```python
text = s.encode("latin-1").decode("utf-8")
```

发送 op 时则相反：JSON 中直接放真实 Unicode 字符（浏览器 `JSON.stringify` 的行为），
WebSocket 文本帧会以 UTF-8 发出。工具用 `json.dumps(..., ensure_ascii=False)`。

## 5. 修改文档

请求：

```
5:3+::{"name":"applyOtUpdate","args":["<docId>",{"doc":"<docId>","op":[...],"v":12}]}
```

- `v` 必须是基于的版本。
- `op` 是 ShareJS 文本 op，组件按顺序应用；每个组件的 `p` 是**应用完前面组件后的文档**中的
  偏移：

```json
[
  {"p": 10, "d": "old text"},
  {"p": 10, "i": "new text"}
]
```

- 插入：`{"p": offset, "i": "text"}`
- 删除：`{"p": offset, "d": "text"}`（`d` 必须与当前文本完全匹配）
- 替换：同一位置先 `d` 后 `i`。

成功时先是 `6:::<ackId>`（空 payload），随后收到自己的确认事件：

```
5:::{"name":"otUpdateApplied","args":[{"v":12,"doc":"<docId>"}]}
```

其他客户端会收到带 op 的版本：

```
5:::{"name":"otUpdateApplied","args":[{"v":12,"doc":"<docId>","op":[...]}]}
```

失败：

```
5:::{"name":"otUpdateError","args":["...",{"doc_id":"..."}]}
```

### 全量替换

工具不直接 delete-all + insert-all（对并发编辑不友好），而是用
`difflib.SequenceMatcher` 对旧文本和新文本做字符级 diff，生成紧凑 op；超过 60 万字符时
退化为整体删除+插入。

## 6. 在线用户 / 协作状态

```
5:4+::{"name":"clientTracking.getConnectedUsers"}
```

ack：

```json
[null, [
  {
    "client_id": "P.xxx",
    "user_id": "696b...",
    "first_name": "Jy", "last_name": "L",
    "email": "...",
    "connected": true,
    "client_age": 3.2,
    "cursorData": {"doc_id": "6b08...", "row": 1, "column": 48}
  }
]]
```

- 用 `client_id == joinProjectResponse.publicId` 排除自己。
- 用 `user_id != 当前登录用户` 判断“其他账号”。
- `cursorData.doc_id` 表示该客户端当前在哪个文档；没有 cursorData 表示只打开了项目。
- 更新自己的光标（可选）：

```
5:::{"name":"clientTracking.updatePosition","args":[{"row":0,"column":0,"doc_id":"..."}]}
```

服务端也可能发 `serverPing`，需要回 `clientPong`。

## 7. version token 滞后

刚写完立刻 `joinDoc`，内容已更新但 `version` 可能仍是旧值；换一个新连接再读又可能变成
新值。因此：

- 冲突判断以内容 SHA-256 为主，version 为辅。
- 写入后工具会短暂重试 `joinDoc`，最多约 1.2s，等待 token 追上。
- 本地 state 里的 version 即使落后/超前，下一次 `sync` 会按内容自动对齐，不会误覆盖。

## 8. HTTP 端点（需要 Cookie + CSRF）

项目页 `GET /project/<projectId>` 的 `<meta>` 里有：

```html
<meta name="ol-csrfToken" content="...">
<meta name="ol-project_id" content="...">
<meta name="ol-projectName" content="...">
<meta name="ol-user_id" content="...">
<meta name="ol-user" data-type="json" content="{...}">
```

后续写请求带 `X-CSRF-Token: <ol-csrfToken>`。

### 文件树

```http
POST   /project/<id>/doc                       {"name","parent_folder_id"}
POST   /project/<id>/folder                    {"name","parent_folder_id"}
POST   /project/<id>/doc/<docId>/rename        {"name"}
POST   /project/<id>/file/<fileId>/rename      {"name"}
DELETE /project/<id>/doc/<docId>
DELETE /project/<id>/file/<fileId>
DELETE /project/<id>/folder/<folderId>
```

创建文档返回 `{"name":"...","_id":"..."}`；删除成功返回 204。

### 二进制文件

```http
GET /project/<id>/file/<fileId>       -> 原始字节
POST /project/<id>/upload?folder_id=<folderId>
  multipart/form-data:
    name=<文件名>          # 必须，否则 422 invalid_filename
    type=<mime>
    relativePath=
    qqfile=<文件内容>
```

成功返回：

```json
{"success": true, "entity_id": "...", "entity_type": "file"}
```

> 同一目录不能有同名文件；更新二进制需要先 DELETE 再上传。

### 编译

```http
POST /project/<id>/compile?auto_compile=true
{
  "rootDoc_id": null,
  "draft": false,
  "check": "silent",
  "incrementalCompilesEnabled": true,
  "stopOnFirstError": false
}
```

返回 `status`、`outputFiles`、`clsiServerId`。下载输出：

```
GET <baseUrl><outputFiles[].url>?clsiserverid=<clsiServerId>
```

没有 `clsiserverid` 会 404（必须粘到持有本次构建的编译服务器）。

## 9. 历史版本

### 版本列表

```http
GET /project/<id>/updates?min_count=100
GET /project/<id>/updates?min_count=100&before=<timestamp>
```

返回（按时间倒序）：

```json
{
  "updates": [
    {
      "fromV": 69, "toV": 70,
      "meta": {
        "users": [{"first_name": "Jy", "last_name": "L", "email": "...", "id": "..."}],
        "start_ts": 1795745669819, "end_ts": 1795745669819,
        "origin": {"kind": "upload"}
      },
      "labels": [],
      "pathnames": [],
      "project_ops": [{"remove": {"pathname": "_u.tex"}, "atV": 69}]
    }
  ],
  "nextBeforeTimestamp": 1795745000000
}
```

- 版本号是**项目历史版本**（`fromV`/`toV`），不是 `joinDoc` 的文档 OT 版本。
- `pathnames` 是本次区间内被编辑的文件；`project_ops` 是添加/删除/重命名。
- 有更多历史时返回 `nextBeforeTimestamp`，把它作为下一页的 `before`。

### 历史文件快照

```http
GET /project/<id>/diff?from=12&to=12&pathname=main.tex
```

- `from == to` 时返回完整快照：

```json
{"diff":[{"u":"\\documentclass{article}\n..."}]}
```

- 文件在该版本不存在时返回 500。
- 二进制文件返回：

```json
{"diff":{"binary":true}}
```

### 两个版本之间的文件 diff

```http
GET /project/<id>/diff?from=5&to=6&pathname=main.tex
```

返回组件列表：

```json
{"diff":[
  {"u":"...未变化的前缀..."},
  {"d":"\n% SYNC_TEST_MARKER", "meta":{"users":[...],"start_ts":...,"end_ts":...}},
  {"u":"..."}
]}
```

- `u`：两侧都有的未变化文本。
- `i`：只在 `to` 侧存在的插入文本。
- `d`：只在 `from` 侧存在的删除文本。
- 重建：`from` 累积 `u` + `d`，`to` 累积 `u` + `i`。
- 历史接口返回**真实 Unicode**，不需要 Latin-1 解码。

### 文件树 diff

```http
GET /project/<id>/filetree/diff?from=65&to=70
```

```json
{"diff":[
  {"pathname":"main.tex","editable":true},
  {"pathname":"_c.tex","operation":"removed","deletedAtV":66}
]}
```

`operation` 可能是 `added` / `removed` / `renamed`；没有 operation 表示被编辑。

## 10. 最小可用流程（伪代码）

```text
handshake -> sid + GCLB
ws connect (Cookie+GCLB), do not send 1::
recv 1::
recv joinProjectResponse -> project tree, publicId
send joinDoc(docId, {encodeRanges:true})
recv ack [null, lines, version, ...] -> text = latin1_to_utf8("\n".join(lines))
op = diff(text, new_text)
send applyOtUpdate(docId, {doc, op, v:version})
recv ack (empty)
recv otUpdateApplied {v:version}
send joinDoc(docId, ...) again -> verify text/version
send leaveDoc(docId)
send 0::
close ws
```

## 11. 已踩过的坑

1. **手动 `1::` 导致重复会话**，op 被应用两次。不要发。
2. **丢 GCLB/route** 导致落到错误后端，出现 epoch mismatch / 未握手错误。
3. **joinDoc 瞬态 epoch mismatch** 要退避重试，不要直接判失败。
4. **文本编码**：读出来要 Latin-1 -> UTF-8；写进去用真实 Unicode。
5. **op 位置**：每个组件的 `p` 是应用前面组件后的偏移，不是原始字符串偏移。
6. **version 滞后**：以内容哈希判断冲突。
7. **上传缺 `name` 字段**：422 `invalid_filename`。
8. **二进制同名**：先删后传。

## 12. 批注 / 评论线程（review comments）

批注采用 Overleaf 的两段式模型：消息存 REST 线程，锚点存文档 ranges（正文不变）。

1. 客户端生成 24-hex 线程 id（Mongo ObjectId 风格）。
2. 写线程消息（第一条消息同时创建线程）：
   `POST /project/<id>/thread/<threadId>/messages`，JSON `{"content": "..."}`，Cookie + CSRF。
3. 提交文本中性的 ShareJS 评论 op（占一个 OT 版本号，但不改正文）：
   `applyOtUpdate(docId, {doc: docId, op: [{p, c, t}], v: version})`
   - `p` 是真实文本（BMP 码点）偏移，`c` 是被锚定的原文，`t` 是线程 id。
   - 之后 `joinDoc` 的 `ranges.comments` 中会出现 `{op:{p,c,t}}`。
   - ranges 里的 `c` 是实时协议的 byte-view（latin-1 → utf-8 解码），REST 的 `message.content` 是真实 Unicode。
4. 读取：`GET /project/<id>/threads` 返回以线程 id 为 key 的字典：
   `{"<threadId>": {"resolved": false, "messages": [{"id","content","user":{...},"timestamp"}]}}`。
5. 解决 / 重开（doc 级路由；旧部署可能只有 project 级路由，工具会回退）：
   `POST /project/<id>/doc/<docId>/thread/<threadId>/resolve`
   `POST /project/<id>/doc/<docId>/thread/<threadId>/reopen`
   空 JSON body，Cookie + CSRF，204。
6. 删除线程：`DELETE /project/<id>/doc/<docId>/thread/<threadId>`（旧部署回退 `DELETE /project/<id>/thread/<threadId>`）。

> 以上流程来自 Overleaf 官方部署的社区已验证实现（claudeleaf / overleaf-mcp），并已在 OnlineLaTeX 测试项目上实测通过：`comment-add` 后 `joinDoc` 的 `ranges.comments` 立即出现锚点，`comment-reply` / `comment-resolve` / `comment-reopen` / `comment-delete` 均生效并在 `GET /threads` 验证。注意实测中评论 op 提交后文档版本号在刷新窗口内仍显示为提交前的值（工具以 `version_token_stale: true` 报告），锚点本身不受影响；冲突判断仍以内容 SHA 与 ranges 为准。
