# onlinelatex-sync

一个面向 AI agent 的 [OnlineLaTeX](https://www.onlinelatex.com/)（Overleaf 系在线 LaTeX 编辑器）
**论文修改 / 同步 skill**，同时提供可直接运行的 CLI 工具 `olsync.py`。它把远端项目映射成本地文件树，
并提供与普通文件编辑一致的“看某行、改某行、替换一段、整文件写入”接口；所有修改都通过站点自身的
实时 OT 协议提交，因此和网页编辑器、其他协作者保持同一份文档版本。

**Agent 入口：[SKILL.md](SKILL.md)** — 内含「授权红线」：未获用户明确「推」的授权，只读不写线上。

<img src="assets/demo.gif" alt="用户与 agent 交互演示：用户提出修改需求 → agent dry-run 并等待确认 → 用户回复「推 main.tex」→ agent 推送并 compile，右侧为 OnlineLaTeX 编辑器画面" width="880" />

<sub>用户与 agent 的交互：agent 只有听到用户明确说「推 main.tex」才写线上；右侧是真实的 OnlineLaTeX 编辑器画面。</sub>

## 安装与使用

### 方案一：直接把提示词发给 Agent（推荐）

把下面任意一段复制给 agent 即可（把尖括号里的内容换成你的实际值），agent 会自己完成安装和阅读 `SKILL.md`。

**首次接入**

```text
请把 https://github.com/jysir99/onlinelatex-sync 装到你的 skills 目录，用 onlinelatex-sync skill 操作我的项目：
项目：<项目链接>
Cookie：<onlatex.sid=...; route=...>
先只做 status 和 pull，把状态告诉我；我说「推」之前不要改线上。
```

**日常修改**

```text
用 onlinelatex-sync skill 修改项目 <项目链接> 的 <main.tex>：<具体需求>。
先改本地给我看 diff，我说「推 <文件名>」再推。
```

**只读查看**

```text
用 onlinelatex-sync skill 只读检查项目 <项目链接>，告诉我文件结构、最近历史和批注。
```

### 方案二：手动安装 skill

1. 克隆仓库并放进 agent 的 skills 目录（放进去后 agent 会自动发现；也可放在任意位置，直接把 `SKILL.md` 路径告诉 agent）：

```bash
git clone https://github.com/jysir99/onlinelatex-sync.git
```

| Agent | 技能目录 |
|---|---|
| Claude Code | `~/.claude/skills/onlinelatex-sync` |
| ZCode | `~/.zcode/skills/onlinelatex-sync` |
| Codex | `~/.codex/skills/onlinelatex-sync` |

也可以直接用软链接：

```powershell
# Windows / PowerShell 示例
New-Item -ItemType SymbolicLink -Path "$HOME\.claude\skills\onlinelatex-sync" -Target "C:\path\to\onlinelatex-sync"
```

```bash
# macOS / Linux 示例
ln -s /path/to/onlinelatex-sync ~/.claude/skills/onlinelatex-sync
```

2. 安装 Python 依赖（需要 Python 3.9+）：

```bash
pip install requests websocket-client
# 或者
pip install -e /path/to/onlinelatex-sync
```

装好后让 agent 读取该目录下的 `SKILL.md` 即可；只用 CLI 见下方「CLI 快速开始」。

## 功能

- **行级编辑**：`line` / `read` / `replace-line` / `replace-lines` / `insert-line` /
  `delete-line(s)`，行号 1-based、闭区间。
- **文本替换**：字面量或正则，单次/全部。
- **整文件写入**：从本地文件或 stdin 覆盖远端文档（内部用字符级 diff 生成 ShareJS op）。
- **批注（review comments）**：`comments` 列出评论线程与锚点；`comment-add` / `comment-reply` /
  `comment-resolve` / `comment-reopen` / `comment-delete` 可写入站点原生批注（锚定某行或行内引文，
  不改正文，通过 OT 评论 op + 评论线程 HTTP 接口提交）。
- **本地镜像**：`pull` 下载全部文本和二进制文件；`push` 上传本地改动；`sync` 双向安全同步。
- **历史版本**：`history` 列出版本；`show-version` 查看任意历史版本的完整文件（含已删除的
  文本文件）；`history-diff` 比较两个版本；`history-tree` 列出文件增删/重命名；
  `restore-version` 把历史内容恢复为当前文件。
- **冲突检测**：基于远端 version + 内容 SHA-256 + 本地 state；两边都改时不覆盖，
  把远端版本写成 `<文件>.remote` 并返回退出码 4。
- **登录检测**：读取项目页的 `ol-user_id` / `ol-csrfToken`，Cookie 失效时明确报错。
- **协作检测**：通过 `clientTracking.getConnectedUsers` 判断是否有其他账号/客户端
  正在同一文档；默认阻止其他账号的并发编辑。
- **本地防并发**：每个文件的编辑锁，避免同一台机器上多个 agent 同时改同一文件。
- **编译**：`compile` 调用站点编译接口并下载 `output.pdf`。
- **JSON 输出**：所有命令支持 `--json`，便于其他 agent 或脚本消费。

## CLI 快速开始

```powershell
cd onlinelatex-sync

# 1. 确认配置（按「配置」一节准备 config.json）
python olsync.py status

# 2. 拉取远端项目到本地镜像
python olsync.py pull

# 3. 查看
python olsync.py read main.tex
python olsync.py line main.tex 12

# 4. 修改（本地验证后再按授权推送，见 SKILL.md 授权红线）
python olsync.py replace-line main.tex 12 "\\section{Method}"
python olsync.py replace-lines main.tex 20 22 --text-file replacement.tex
python olsync.py replace main.tex --old "old" --new "new" --all

# 5. 同步 / 编译
python olsync.py sync
python olsync.py compile
```

也可以直接运行 `olsync.cmd`（Windows）：

```powershell
.\olsync.cmd status
```

依赖：Python 3.9+、`requests`、`websocket-client`（`pip install requests websocket-client` 或 `pip install -e .`）。

## 配置

`config.json`：

```json
{
  "base_url": "https://www.onlinelatex.com",
  "project": "https://www.onlinelatex.com/project/REPLACE_WITH_PROJECT_ID",
  "cookies": {
    "onlatex.sid": "s%3A...",
    "route": "..."
  },
  "mirror_dir": "projects/test",
  "state_dir": ".state",
  "lock_dir": ".locks",
  "block_on_collaborators": true,
  "block_on_other_clients": false,
  "request_timeout": 30
}
```

字段说明：

| 字段 | 说明 |
|---|---|
| `project` | 项目 ID 或完整 URL（`https://www.onlinelatex.com/project/<id>`） |
| `cookies` | 浏览器 Cookie，支持 `{name: value}` 或浏览器导出的 `[{name,value},...]` |
| `mirror_dir` | 本地镜像目录，默认 `projects/<项目ID>` |
| `state_dir` | 同步状态目录，默认 `.state` |
| `lock_dir` | 编辑锁目录，默认 `.locks` |
| `block_on_collaborators` | 其他账号正在同一文档时是否拒绝写入，默认 `true` |
| `block_on_other_clients` | 同账号其他客户端是否也拒绝，默认 `false`（CLI 可用 `--strict-presence` 临时打开） |
| `request_timeout` | HTTP 超时秒数 |

### 获取 Cookie

1. 浏览器登录 `https://www.onlinelatex.com/`。
2. 打开开发者工具 → Application/Storage → Cookies → `https://www.onlinelatex.com`。
3. 复制 `onlatex.sid` 的值（形如 `s%3A...`）到 `config.json`；`route` 不是必需，但建议保留。
4. 或者把浏览器导出的 Cookie JSON 数组直接放进 `cookies` 字段，工具会自动转换。

Cookie 过期时 `status` 会返回退出码 2，并提示重新复制。

### 行号约定

- 行号 1-based、闭区间，和编辑器/`sed` 一致。
- 文件以换行结尾时，最后会有一个空的“末行”；`read` 会把它显示出来。删除这一行等于去掉
  文件末尾的换行；保留它则文件仍以换行结尾。
- `insert-line N` 表示插入到第 N 行之前；`append` 表示追加到最后一个内容行之后。

## 命令参考

### 查看

```powershell
python olsync.py status                 # 登录、项目、权限、在线客户端、本地状态
python olsync.py ls                     # 远端文件树
python olsync.py ls sections            # 某个目录
python olsync.py read main.tex          # 全文（带行号）
python olsync.py read main.tex --start 10 --end 30
python olsync.py read main.tex --plain  # 不带行号
python olsync.py line main.tex 12
python olsync.py diff                   # 本地镜像 vs 远端
```

### 历史版本

历史版本使用**项目历史版本号**（不是文档 OT 版本号）：

```powershell
python olsync.py history                    # 最近 20 个版本
python olsync.py history --all              # 全部版本
python olsync.py history main.tex           # 只列 main.tex 的变更
python olsync.py show-version main.tex 12   # 查看 v12 时的 main.tex
python olsync.py show-version main.tex 12 --start 10 --end 30
python olsync.py show-version old.tex 4     # 已删除文件的历史
python olsync.py history-diff main.tex 5 6  # v5 -> v6 的 diff
python olsync.py history-tree --from 65 --to 70
python olsync.py restore-version main.tex 12 --yes --show-diff
```

`history` 的每行格式是 `版本号 时间 作者 变更摘要`。`show-version` 只读；`restore-version`
会走正常写入的在线/本地冲突检查，并要求 `--yes`。它只能恢复当前仍存在的文件；要恢复已删除
文件，可先 `create` 一个空文件，再用 `show-version` 的内容写入。二进制文件（图片/PDF）没有
文本历史，`show-version` 会报错并返回退出码 3。

### 编辑

```powershell
python olsync.py replace-line main.tex 12 "new text"
python olsync.py replace-lines main.tex 12 14 --text-file block.tex
python olsync.py insert-line main.tex 12 "before line 12"
python olsync.py delete-line main.tex 12
python olsync.py delete-lines main.tex 12 14
python olsync.py replace main.tex --old "foo" --new "bar"
python olsync.py replace main.tex --old "foo" --new "bar" --all
python olsync.py replace main.tex --old "Fig\. (\d+)" --new "Figure \1" --regex --all
python olsync.py append main.tex "% end"
python olsync.py write main.tex --file local_main.tex
Get-Content local_main.tex -Raw | python olsync.py write main.tex --stdin
```

常用保护参数：

```powershell
--expect-version 12        # 远端版本不是 12 就拒绝
--expect-sha <sha256>      # 远端内容哈希不匹配就拒绝
--dry-run                  # 只显示 diff，不写入
--force                    # 跳过在线/本地/版本检查（慎用）
--allow-collaborators      # 允许其他账号同时编辑
--strict-presence          # 同账号其他客户端也阻止
--no-mirror                # 只改远端，不更新本地镜像
--json                     # 机器可读输出
```

### 批注（review comments）

```powershell
python olsync.py comments                                  # 列出未解决批注
python olsync.py comments --all                           # 含已解决
python olsync.py comment-add main.tex 12 "请核对该公式"     # 新建批注，锚定第 12 行
python olsync.py comment-add main.tex 12 "请核对" --quote "\begin{equation}"
python olsync.py comment-reply <thread_id> "已修改"         # 回复
python olsync.py comment-resolve <thread_id>              # 解决
python olsync.py comment-reopen <thread_id>               # 重新打开
python olsync.py comment-delete <thread_id> --yes         # 删除线程
```

批注写入属于写远端操作，同样需要 `--dry-run` 预览和用户明确授权。`comment-add` 默认锚定整行文字，
`--quote` 只锚定该行内精确子串（重复时加 `--occurrence N`）；`comment-resolve/reopen/delete`
会自动定位线程所在文档，也可用 `--path main.tex` 直接指定。详见 [SKILL.md](SKILL.md)。

### 同步

```powershell
python olsync.py pull                 # 远端 -> 本地
python olsync.py pull --text-only     # 不下载图片/PDF
python olsync.py pull --force         # 覆盖本地未同步修改
python olsync.py push                 # 本地 -> 远端
python olsync.py push --no-add-new    # 不自动创建远端新文件
python olsync.py push --delete-remote # 本地删除的文件也删除远端
python olsync.py sync                 # 双向：能自动合并的自动处理，冲突只报告
python olsync.py sync --dry-run
```

### 文件/目录管理

```powershell
python olsync.py create sections/new.tex --content "\\section{New}"
python olsync.py create sections/new.tex --text-file new.tex --mirror
python olsync.py mkdir sections
python olsync.py mv old.tex new.tex
python olsync.py rm old.tex --yes
python olsync.py rm sections --recursive --yes
python olsync.py download figs/result.png --out result.png
python olsync.py upload result.png figs/result.png
```

### 编译

```powershell
python olsync.py compile
python olsync.py compile --root main.tex --out build/output.pdf
```

默认保存到工具目录的 `_build/output.pdf`（不放进同步镜像，避免下次 `push` 把 PDF 上传成项目文件）。

编译结果状态通常是 `success`，即使 LaTeX 有错误也可能生成 PDF；详细错误在远端
`output.log` 里（`compile` 会列出所有输出文件）。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 一般错误 / 编译失败 |
| 2 | 未登录 / Cookie 过期 / 无权限 |
| 3 | 文件或行号不存在 |
| 4 | 冲突（版本、哈希、远端已变、两端都改） |
| 5 | 有人在编辑，或本地锁被占用 |

## 工作原理

OnlineLaTeX 的前端使用 **Socket.IO 0.9 + ShareJS** 实时协议：

1. HTTP 握手：`GET /socket.io/1/?projectId=<id>&esh=1&ssp=1`，拿到 sid 和负载均衡
   Cookie（如 `GCLB`）。
2. WebSocket：`wss://.../socket.io/1/websocket/<sid>?projectId=...`，Cookie 必须带上
   握手响应里的负载均衡 Cookie，否则会被路由到另一个后端。
3. 服务端主动发送 `joinProjectResponse`，包含完整文件树、权限和 `publicId`。
4. `joinDoc(docId, {encodeRanges:true})` 返回 `[err, lines, version, ops, ranges]`。
   文档是“行数组”，用 `\n` 连接；非 ASCII 文本在传输层是 UTF-8 字节的 Latin-1 视图，
   需要 `latin-1 -> utf-8` 解码。
5. `applyOtUpdate(docId, {doc, op, v})` 提交 ShareJS op；op 是
   `{p, i}` / `{p, d}` 组件列表，`p` 是**当前文档**中的偏移，组件按顺序应用。
6. 服务端用 `otUpdateApplied` 广播；自己的更新收到不带 op 的确认，别人的更新带 op。
7. 在线状态通过 `clientTracking.getConnectedUsers` 查询，返回每个客户端的
   `user_id`、`cursorData.doc_id`、`row/column` 等。

更细的帧格式、编码坑和 HTTP 端点见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

### 历史版本

历史版本走普通 HTTP，不需要实时连接：

- `GET /project/<id>/updates?min_count=100` 返回按时间倒序的版本区间
  （`fromV`/`toV`、作者、时间、`pathnames`、文件增删/重命名）。
- `GET /project/<id>/diff?from=V&to=V&pathname=<path>` 返回该版本的完整文件内容
  （单个 `{"u": "..."}` 组件）；`from != to` 时返回 `u`/`i`/`d` 组件，可重建两端内容。
- `GET /project/<id>/filetree/diff?from=A&to=B` 返回文件树变化。
- 历史接口返回真实 Unicode（不是实时协议的 Latin-1 字节视图），因此历史内容不需要额外解码。
- 历史版本号是**项目版本**（0、1、2…），不等于 `joinDoc` 返回的文档 OT 版本。

`show-version` 对 `from == to` 的请求重建 `to` 侧文本；`history-diff` 用 `u` 同时累积两端，
`i` 只加到 `to`，`d` 只加到 `from`。图片/PDF 的历史接口返回 `{"binary": true}`，工具会明确报错。

### 与网页编辑器的互操作

工具不模拟鼠标，而是直接说编辑器同样的 OT 协议，因此：

- 网页上打开同一文档时，会看到工具的修改（服务端广播）。
- 工具写入前 `joinDoc` 拿最新内容和版本；如果网页刚改过，会基于新内容生成 diff。
- 两边同时改时，服务端做 OT 合并；如果合并结果与本地期望不同，工具会标记 `merged`
  并把合并后的文本写回镜像。

### 版本 token 的注意事项

站点的 `version` token 偶尔会比内容“慢一拍”（刚写完再 `joinDoc` 可能还是旧版本号，
但内容已经是新的）。因此冲突判断以 **内容 SHA-256** 为主，version 只作为辅助；
`sync` 会在下次运行时自动对齐 token。看到“版本 16 -> 16 但内容已更新”是正常现象。

## 覆盖保护模型

1. **在线检测**：写入前查询在线客户端；其他账号正在同一文件 -> 默认拒绝。
2. **本地镜像检查**：本地文件有未同步修改 -> 拒绝，避免覆盖本地工作。
3. **乐观锁**：`--expect-version` / `--expect-sha` 可选。
4. **写后复核**：写入后重新 `joinDoc`，比较实际文本；若被 OT 合并则报告。
5. **本地编辑锁**：`.locks/<project>/<hash>.lock`，同一台机器上多个进程/agent 串行化。
6. **同步冲突**：`sync` 对两端都改的文件不覆盖，写 `<文件>.remote` 并退出 4。

## Agent 使用约束

工具本身不限制谁调用，但给 agent 使用时必须遵守 [SKILL.md](SKILL.md) 里的「授权红线」：
读命令（`status` / `ls` / `read` / `line` / `diff` / `history` / `comments` / `compile`）与
`pull` 可直接执行；所有写远端命令（`replace-*` / `insert-*` / `delete-*` / `replace` /
`append` / `write` / `push` / `sync` / `create` / `mkdir` / `mv` / `rm` / `upload` /
`restore-version` / `comment-add` / `comment-reply` / `comment-resolve` / `comment-reopen` /
`comment-delete`）必须在用户于**本轮对话中明确授权**后才可执行，且只操作点名的文件。
完整流程：本地改完并验收 → `diff` / `--dry-run` 展示 → 等用户明确说「推」→ 只推点名文件
→ `compile` 验证并列出「改了哪些 / 没动哪些」。

## 目录结构

```text
onlinelatex-sync/
├─ olsync.py                 # CLI 入口
├─ olsync.cmd                # Windows 包装
├─ config.json               # 当前项目配置（含 Cookie，已被 .gitignore）
├─ config.example.json
├─ pyproject.toml
├─ SKILL.md                  # 给 agent 的 skill 说明
├─ README.md
├─ docs/
│  └─ PROTOCOL.md            # 实时协议/HTTP 端点记录
├─ onlinelatex_sync/
│  ├─ cli.py                 # 命令解析与编辑流程
│  ├─ config.py              # 配置/Cookie
│  ├─ http_client.py         # 项目页、CSRF、文件树 CRUD、上传、编译、历史 HTTP
│  ├─ history.py             # 历史版本列表、快照重建、diff 重建
│  ├─ socket_client.py       # Socket.IO 0.9 + joinDoc/applyOtUpdate/presence
│  ├─ ops.py                 # 文本编码、行操作、ShareJS op、diff
│  ├─ model.py               # 项目树模型
│  ├─ store.py               # 本地镜像、state、pull/push/sync
│  └─ errors.py
├─ tests/
│  ├─ test_ops.py            # 离线单元测试（行操作/批注锚点）
│  └─ test_history.py        # 历史版本重建测试
├─ projects/                 # 本地镜像（运行时生成）
├─ .state/                   # 同步状态（运行时生成）
└─ .locks/                   # 编辑锁（运行时生成）
```

## 测试

```powershell
python -m unittest discover -s tests -v
```

集成测试使用 `config.json` 里的测试项目；写操作会真实修改远端，请只在自己可恢复的项目上做。

## 已知限制

- **非 BMP 字符**（emoji 等）可能被 Overleaf 的存储层破坏；工具会警告。
- 二进制文件不能做 OT 合并：两边都改时需要 `--force`，工具会删除远端文件再上传。
- 二进制文件没有文本历史：`show-version` / `history-diff` 对图片、PDF 会返回退出码 3。
- `mv` 目前只支持同一目录内重命名；跨目录移动未实现。
- 依赖站点前端的私有协议；站点升级后协议可能变化，届时需要更新 `socket_client.py`。
- 没有做 OAuth/登录自动化；Cookie 需手动提供。

## 协议与致谢

实时协议细节参考了 Overleaf/ShareLaTeX 的公开实现，以及社区逆向文档
[claudeleaf protocol.md](https://github.com/lonetis/claudeleaf/blob/main/docs/protocol.md)。
本工具只使用用户自己的登录 Cookie 访问用户有权访问的项目。

## 许可证

[MIT](LICENSE) © 2026 jysir99
