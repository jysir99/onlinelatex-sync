---
name: onlinelatex-sync
description: 面向 agent 的 OnlineLaTeX（https://www.onlinelatex.com，Overleaf 系）论文项目修改/同步 skill（随附 olsync.py CLI）：查看某行、替换行/行范围、插入/删除行、整文件写入、本地镜像 pull/push/sync、查看历史版本与恢复、检测登录与他人协作状态、编译 PDF。用户给出 onlinelatex 项目链接并说“改第几行/替换某段/同步文件/看看有没有人在改/看历史版本”时使用；内置授权红线，用户明确确认「推」之前不得写线上。
---

# OnlineLaTeX 论文修改 / 同步

本 skill 的入口是这份 `SKILL.md`，目录里同时带一个可直接运行的 CLI 工具，不需要安装到全局。所有命令都在本目录下执行（把路径换成你自己的 checkout 位置）：

```powershell
cd <onlinelatex-sync 目录>
python olsync.py status
```

配置优先从当前目录 `config.json` 读取，也支持通过 `--config <路径>` 指定项目专属配置文件。**不要直接修改本 skill 目录下的 `config.json`**：为新论文项目同步时，应在目标项目目录（或项目内 `.onlinelatex/`）创建独立的 `config.json`，并通过 `--config` 传入，以保证本工具可跨项目复用。Cookie 过期时，重新从浏览器复制 `onlatex.sid`（必需）和 `route`（可选）到配置文件的 `cookies` 字段即可。

## 授权红线（先读，任何情况下都不可跳过）

这个工具直接修改线上项目，并与网页端、其他人的编辑共享同一份文档。**本地改好了不等于可以推到线上。**
除非用户在**本轮对话中明确说**「推 / push / 同步 / 上传 / 改线上」等授权，否则**只准读，不准写任何东西**。

### 读与写的边界

| 类别 | 命令 | 是否需要用户授权 |
|---|---|---|
| 只读 | `status`、`ls`、`read`、`line`、`diff`、`history`、`show-version`、`history-diff`、`history-tree`、`comments`、`compile` | 不需要，可直接执行 |
| 拉取本地 | `pull` | 不需要（不得覆盖本地未同步修改，不要随手 `--force`） |
| 写远端 / 改远端文件树 / 写批注 | `replace-line`、`replace-lines`、`insert-line`、`delete-line`、`delete-lines`、`replace`、`append`、`write`、`push`、`sync`、`create`、`mkdir`、`mv`、`rm`、`upload`、`restore-version`、`comment-add`、`comment-reply`、`comment-resolve`、`comment-reopen`、`comment-delete` | **必须先获得本轮对话里的明确授权** |
| 预览 | 任意写命令加 `--dry-run` | 不需要，但只能展示，不得当作已批准 |

- **默认禁止**：没有明确授权时，不得执行 `push` / `sync` / `create` / `mv` / `rm` / `upload`，更不得把「顺手同步一下」「收尾 sync」当成默认步骤。
- **只推点名的文件**：用户说「推 main.tex」就只推 `main.tex`，其余文件保持线上原状；即使 `push` / `sync` 支持批量，也不能顺带把未点名的改动推上去。
- **没授权就停在本地**：改动留在本地镜像/本地文件中，直接向用户汇报「已改本地，未推线上」。
- **授权不跨轮次**：只认用户在当前任务中明确给出的指令；之前的批准、别的项目的批准都不延续到现在。用户说「先别推」「等我看下」时立即停在本地。

### 推送到线上的标准顺序（逐项执行，不得跳步）

1. **修改前先查最新版**：执行 `status --json`、`history --limit 5 --json` 与 `diff`，确认本地底稿未落后于线上版本；若线上有新版本，先停下来汇报并按下方「同步强制留痕」规则拉取后再改。
2. 本地改完，跑过项目自己的构建/验收命令（例如 `bash build_paper.sh`，要求 0 error / 0 undefined），并确保待推改动已在本地完成 `git commit`（无 `.git` 时先在 `<项目根>/archive/` 建立推送前快照）。
3. 先 `diff` 或对写命令加 `--dry-run`，把将要发生的变更展示给用户。
4. **停下来等用户明确说「推」**。不要替用户做决定，不要用「既然验证通过就默认推了」推进。
5. 只对用户点名的文件执行；局部修改按行号从大到小、逐项带 `--expect-version <v>`，内容匹配优先用 `replace --old ... --new ...`。
6. 推送后 `compile` 验证，并在回复里列清「改了哪些 / 没动哪些」、推送前后的线上版本号与对应本地 commit hash（无 Git 时说明已建 `archive/` 快照并推荐用户 `git init`）；失败就如实报告，不要静默重试或改用 `--force`。

## 修改前版本检查与 Git / Archive 留痕硬规

### 1. 修改前必查是否最新版（Pre-Edit Freshness Gate）
在开展任何本地改稿（计划推线上）或线上写入前，必须先跑只读检查：`status --json`（在线协作者与权限）+ `history --limit 5 --json`（最新 `latest_version`、修订人、改动文件）+ `diff`。
- 若线上 `latest_version` 高于本地基线：**必须先停止修改**，向用户汇报最新版本号、修订人与改动摘要，先拉取并按下方规则同步到本地后，再基于最新版开展修改；严禁在过期底稿上继续改。

### 2. 同步（远端 → 本地工作区）强制 Git 留痕 + 修订人归属
- 同步覆盖本地工作区前，先运行 `git status` 确保本地未提交改动不会被冲掉。
- 若项目存在 `.git`，同步进本地工作区后**必须立即 `git commit`**，且 **commit 的 `author` 必须以在线修订记录的实际修订人为准**（严禁修改全局或本地 `git config user.name/email`，仅使用单次 `--author` 参数）：
  - **单一修订人**：`git commit --author="<First Last> <<email>>" --date="<ISO-8601>" -m "同步线上 v<toV>：<改动摘要>"`
  - **多人修订区间**：优先按修订人/版本节点分批同步提交；若合并为一次提交，以区间内**最新一条更新的修订人**作 `--author`，在 commit 正文逐行追加 `Co-authored-by: <Name> <<email>>`，并注明 `v<fromV>..v<toV>`。
- **快速提取最近版本与修订人（只读查询）**：
  ```powershell
  @'
  import subprocess, json
  from datetime import datetime, timezone, timedelta
  tz = timezone(timedelta(hours=8))
  p = subprocess.run(
      ["python", r"<onlinelatex-sync目录>\olsync.py", "--config", "<项目config.json>", "history", "--limit", "10", "--json"],
      capture_output=True, text=True, encoding="utf-8", check=True,
  )
  data = json.loads(p.stdout)["data"]
  print("latest_version:", data["latest_version"])
  for u in data["updates"]:
      ts = datetime.fromtimestamp((u["meta"].get("end_ts") or 0) / 1000, tz).isoformat(timespec="seconds")
      users = ", ".join(f"{x.get('first_name','')} {x.get('last_name','')}".strip() + f" <{x.get('email','')}>" for x in (u["meta"].get("users") or []))
      print(f"v{u['fromV']}->v{u['toV']} | {ts} | {users} | {u.get('pathnames') or u.get('summary')}")
  '@ | python -
  ```

### 3. 上传/推送（本地 → 远端）强制 Git 留痕
- 推送前必须确认待推改动已在本地形成清晰的 `git commit`（使用本地当前 Git 用户，不冒充线上他人）。
- 推送并完成线上 `compile` 后，在回复中同时记录**推送前后线上版本号**与**本地 commit hash**。

### 4. 无本地 Git 时的降级方案（`archive/` 快照 + 推荐 Git）
若目标项目根目录不存在 `.git`：
1. 同步覆盖本地前或推送线上前，**必须先在 `<项目根>/archive/` 下建立带时间戳与线上版本号的快照**（如 `archive/YYYY-MM-DD_HHMM_pre-sync_v<N>/` 或 `archive/YYYY-MM-DD_HHMM_pre-push_v<N>/`），仅复制受影响的 `.tex` / `.bib` / `tables/` / 改动图件（不复制编译产物与 `.onlinelatex` 凭据）。
2. 每次操作结束后**必须明确推荐用户为该项目初始化 Git**（提示执行 `git init` 并配置 `.gitignore` 忽略编译垃圾、`.onlinelatex/` 与 `archive/`），说明只有 Git 才能精确保留每次线上修订人与本地改动历史。

### 其他不可协商项

- **文本文件禁止 `write` / `push` 整文件覆盖**：会破坏并发编辑与 OT 合并，并让评论锚点失效。局部改动只用按行/按块命令（见「修改命令」）。
- **`--force` 慎用**：它会跳过在线用户、本地未同步、版本/哈希检查；只有用户明确确认「可以覆盖远端」时才用。
- **`rm` / `restore-version`**：必须有 `--yes` 且是用户明确要求；`restore-version` 是整文件恢复，不能拿来代替局部编辑。
- **不要改工具目录的 `config.json`**：项目配置放项目内 `.onlinelatex/config.json`，用 `--config` 传入。
- 图注/正文改不改由用户裁定，不为「图文一致」擅自改线上内容。
- 用户拒绝或撤销授权时立即停止，不重试、不换命令绕过。

## 先做这三件事

1. **确认登录和项目**：`python olsync.py --config <项目config> status`
   - 输出 `Logged in as ...`、项目名、权限（`owner` / `readAndWrite` / `readOnly`）。
   - 同时列出当前在线客户端；若另一个账号正在看同一文件，默认会阻止修改。
2. **拉取本地镜像**：`python olsync.py --config <项目config> pull`
   - 远端文本和图片会下载到配置指定的 `mirror_dir`，状态保存在 `state_dir`。
3. **看要改哪里**：`python olsync.py --config <项目config> read main.tex --start 10 --end 30`
   - 行号从 1 开始，范围包含首尾，和编辑器/`sed` 一致。

## 修改命令（核心接口）

> **先确认授权**：以下都是写远端的命令，用户在**本轮对话中明确说「推 / 改线上」**之前不得执行。
> 拿不准时先 `read --json` / `--dry-run` 给用户看，停在本地。

> **强制规范：严禁对已有文件使用 `write` 或 `push` 进行整文件覆盖！**
> 已有文件的任何局部改动，必须使用精确修改命令（`delete-line` + `insert-line`、`delete-lines`、`replace`）。**实测注意**：`replace-line` 在 OnlineLaTeX 服务端 OT 同步时可能出现“插入新行但保留旧行”且偶发挤掉相邻行的情况，因此**优先使用 `delete-line` + `insert-line`**（配合 `--expect-version <v>`），改后立即 `read` 复核。整文件替换会破坏共同工作者在同一文件中的并发修改与 OT 合并，并导致原有的评论/注释（comments）丢失锚点位置。`write` 仅可用于全新空文件或用户明确要求整文件重写的场景。

行号一律 **1-based、闭区间**。文本参数可以是普通字符串；多行文本建议用 `--stdin` 或
`--text-file`，避免 PowerShell 转义问题。默认不解释反斜杠（LaTeX 的 `\n` 不会被当成换行）；
只有加 `--escape` 才会把 `\n`、`\t` 转成真实字符。

> 文件以换行结尾时，`read` 会多显示一个空的末行（例如 15 行文件显示第 15 行为空）。
> 这是正常的：删除这个空行等于删除文件末尾的换行；保留它则文件仍以换行结尾。

| 目的 | 命令 |
|---|---|
| 查看一行 | `python olsync.py line main.tex 12` |
| 查看一段 | `python olsync.py read main.tex --start 12 --end 20` |
| 替换一行 | `python olsync.py replace-line main.tex 12 "新的这一行"` |
| 替换行范围 | `python olsync.py replace-lines main.tex 12 14 "第一行\n第二行"`（多行用 `--text-file`） |
| 在某行前插入 | `python olsync.py insert-line main.tex 12 "插入内容"` |
| 删除行范围 | `python olsync.py delete-lines main.tex 12 14` |
| 删除一行 | `python olsync.py delete-line main.tex 12` |
| 查找替换 | `python olsync.py replace main.tex --old "old text" --new "new text"` |
| 全部查找替换 | `python olsync.py replace main.tex --old "old" --new "new" --all` |
| 正则替换 | `python olsync.py replace main.tex --old "\\bFig\\. (\\d+)" --new "Figure \\1" --regex --all` |
| 追加到末尾 | `python olsync.py append main.tex "% 新的一行"` |
| 整文件覆盖 | `python olsync.py write main.tex --file new_main.tex` |
| 从 stdin 写入 | `Get-Content new.tex -Raw | python olsync.py write main.tex --stdin` |

**多行文本示例**（推荐）：

```powershell
@"
\begin{figure}
  \centering
  \includegraphics[width=0.8\linewidth]{figs/result.png}
\end{figure}
"@ | python olsync.py replace-lines main.tex 42 44 --stdin
```

修改成功后，工具会同时更新 `projects/<项目名>/` 里的本地镜像和 `.state/` 版本记录；
加 `--no-mirror` 可只改远端、不碰本地。

## 批注（review comments）

批注是 OnlineLaTeX/Overleaf 的 review 评论线程：锚定到某行或某段文字，**不改正文**。

| 目的 | 命令 |
|---|---|
| 查看批注 | `python olsync.py comments`（`--all` 含已解决；`--json` 结构化输出） |
| 新建批注 | `python olsync.py comment-add main.tex 12 "请核对这个公式"` |
| 锚定行内片段 | `python olsync.py comment-add main.tex 12 "请核对" --quote "\begin{equation}"` |
| 回复批注 | `python olsync.py comment-reply <thread_id> "已修改"` |
| 解决批注 | `python olsync.py comment-resolve <thread_id>` |
| 重新打开 | `python olsync.py comment-reopen <thread_id>` |
| 删除线程 | `python olsync.py comment-delete <thread_id> --yes` |

- `comment-add` 默认锚定整行文字；`--quote` 只锚定该行内精确子串（同线多次出现时用 `--occurrence N`）。
- 线程 id 从 `comments` 输出里取；`comment-resolve/reopen/delete` 默认自动定位线程所在的文档，也可加 `--path main.tex` 省去扫描。
- 内部是两段式写入：先 `POST /project/<id>/thread/<threadId>/messages` 发评论消息，再提交一个文本中性的 ShareJS 评论 op `{p,c,t}` 给文档（文档 OT 版本 +1，正文不变）。
- 以上均为**写线上命令**，同样受「授权红线」约束：没有用户本轮明确授权不得执行。`--dry-run` 只预览计划；`comment-delete` 必须带 `--yes`。
- 多行批注文本用 `--stdin` 或 `--text-file`，避免转义问题。

## 查看历史版本

历史版本使用**项目版本号**（`history` 输出中的 `v12`、`v25-v27`），不是 `read` 返回的文档
OT 版本号。先列历史，再用版本号查看内容：

```powershell
# 整个项目最近的版本
python olsync.py history --limit 20

# 只看某个文件的历史（编辑、添加、删除、重命名都会出现）
python olsync.py history main.tex

# 查看某个版本的完整文件（带行号）
python olsync.py show-version main.tex 12

# 只看某一段 / 不要行号
python olsync.py show-version main.tex 12 --start 10 --end 30
python olsync.py show-version main.tex 12 --plain

# 比较两个历史版本
python olsync.py history-diff main.tex 5 6

# 查看两个版本之间新增/删除/重命名了哪些文件
python olsync.py history-tree --from 65 --to 70

# 把历史内容恢复到当前文件（会走在线/冲突检查，必须加 --yes）
python olsync.py restore-version main.tex 12 --yes --show-diff
```

说明：

- `show-version` 可以查看**已删除的文本文件**，例如 `show-version old.tex 4`。
- 图片/PDF 等二进制文件没有文本历史，`show-version` 会返回 “binary file” 错误（退出码 3）。
- `history` / `show-version` / `history-diff` / `history-tree` 都是只读的；只有
  `restore-version` 会写回项目。`restore-version` 是**整文件恢复**，只应在用户明确要求恢复
  历史版本时使用，不要拿它代替普通局部编辑；它同样会走在线/本地冲突检查和 `--yes` 确认。
  `restore-version` 只能恢复**当前仍存在**的文件；已删除文件可以先 `create` 再用
  `show-version` 的内容写入。
- 当前最新项目版本号可以用 `history --json` 的 `latest_version` 或 `history` 首行获取。
- `history` 默认显示 20 条，`--all` 显示全部；`--json` 输出原始 updates 数据。

## 同步命令

> `push`、`sync` 和 `upload` 会直接改线上项目，**必须先拿到用户明确授权**（见「授权红线」）。
> 禁止把 `sync` 当成收尾步骤；只推用户点名的文件，不要整批推送。

| 目的 | 命令 |
|---|---|
| 远端 -> 本地 | `python olsync.py pull` |
| 本地 -> 远端 | `python olsync.py push` |
| 双向安全同步 | `python olsync.py sync` |
| 只看差异 | `python olsync.py diff` |
| 预览将要做什么 | 任意写命令加 `--dry-run` |
| 列出远端文件 | `python olsync.py ls` / `ls 某目录` |
| 新建文档 | `python olsync.py create sections/new.tex --content "..."` |
| 新建目录 | `python olsync.py mkdir sections` |
| 重命名 | `python olsync.py mv old.tex new.tex` |
| 删除 | `python olsync.py rm old.tex --yes`（目录加 `--recursive`） |
| 查看批注/审阅 | `python olsync.py comments`（加 `--all` 含已解决；`--json` 输出结构化结果） |
| 编译 | `python olsync.py compile`（输出 `_build/output.pdf`） |

`push`/`sync` 的冲突规则：

- 远端版本变了、本地没变 -> 自动拉取。
- 本地变了、远端没变 -> 自动推送。
- 两边都变 -> **不覆盖**，报告 `[conflict]`，并把远端内容写到 `<文件>.remote`，退出码 4。
- 二进制文件（图片/PDF）两边都变时不能合并，需要 `--force` 才替换远端。

## 覆盖保护 / 协作检测

每次写操作都会：

1. 连接实时服务并 `joinDoc` 读取最新内容与版本。
2. 查询 `clientTracking.getConnectedUsers`：
   - **其他账号**正在同一文件编辑 -> 默认拒绝（`--allow-collaborators` 放行）。
   - 同账号的其他客户端（比如你自己开着的浏览器标签）-> 默认警告；`--strict-presence` 时拒绝。
3. 写前检查本地镜像是否有未同步修改；有则拒绝，避免覆盖本地改动。
4. 可选的乐观锁：
   - `--expect-version 12`
   - `--expect-sha <sha256>`
   不匹配时退出码 4，不做任何修改。
5. 写入后用 `joinDoc` 复核内容；若服务器把并发修改 OT 合并进来，会报告 `merged` 并同步本地镜像。

> 安全默认值：不要随手 `--force`。`--force` 会跳过在线用户、本地未同步、版本/哈希检查，
> 只应在确认远端内容可以被覆盖时使用。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 一般错误 / 编译失败 |
| 2 | 未登录、Cookie 过期、无权限 |
| 3 | 文件/行号/范围不存在 |
| 4 | 冲突（版本、哈希、远端已变、两端都改） |
| 5 | 有人在编辑，或本地锁被占用 |

## JSON 接口（给其他 agent 用）

所有命令加 `--json`，输出一个信封：

```json
{"ok": true, "command": "read", "data": {"path": "main.tex", "version": 16,
 "total_lines": 15, "start": 1, "end": 3,
 "lines": [{"n": 1, "text": "\\documentclass{article}"}],
 "text": "...", "sha256": "..."}}
```

写操作返回 `version_before` / `version_after` / `sha256` / `diff` / `merged`。
失败时输出：

```json
{"ok": false, "error": {"type": "conflict", "message": "...", "exit_code": 4}}
```

建议 agent 流程：

```text
status --json            ->  确认登录/权限/在线人数
history --limit 5 --json ->  确认线上 latest_version 与修订人（落后则先停并同步）
git status               ->  确认本地仓库与未提交改动（无 .git 则先建 archive/ 快照并提醒 git init）
pull                     ->  同步本地镜像（只拉取，不改远端）
【同步进工作区后立即 git commit --author="<线上修订人> <<email>>" --date="<ISO>"】
read --json              ->  拿到 version、sha256、目标行
diff / --dry-run         ->  向用户展示将要做的改动
【停下，等用户明确说「推」】  <-- 没有这句，以下不得执行
确认待推本地改动已 git commit -> 精准 replace/delete-line+insert-line --expect-version <v> --json
compile / 汇报           ->  记录前后线上版本号、本地 commit hash 与「改了哪些 / 没动哪些」
```

只做本地分析/改本地文件时，到 `diff / --dry-run` 就结束，向用户汇报「本地已改、未推线上」。

## 目录与状态

```text
onlinelatex-sync/
  olsync.py                  # 入口
  olsync.cmd                 # Windows 快捷方式
  config.json                # 项目 + Cookie（不要提交到 git）
  projects/<项目名>/          # 本地镜像
  .state/<项目ID>.json       # 每个文件的远端版本/哈希
  .locks/                    # 本地编辑锁（多 agent 防并发）
  onlinelatex_sync/          # 实现代码
  docs/PROTOCOL.md           # 逆向出的实时协议说明
```

## 排错

- **`not logged in` / 退出码 2**：Cookie 过期。浏览器重新登录 onlinelatex，复制新的
  `onlatex.sid` 到 `config.json`；`route` 可选。
- **`joinLeaveEpoch mismatch`**：站点实时服务的瞬态错误，工具会自动退避重试。
- **版本号显示没变但内容变了**：站点的 version token 偶尔滞后；以内容哈希和实际文本为准，
  工具已按内容判断冲突。下一次 `sync` 会自动对齐版本。
- **二进制上传**：`upload` / `push` 通过 `/project/<id>/upload` 上传；同一路径不能重复，
  更新二进制会先删后传（需要 `--force`）。
- **Windows CRLF**：本地文件写入/读入会规范化为 LF，push 后会把镜像写回 LF，避免“刚 push
  就显示 dirty”。
