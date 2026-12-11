# 本机开发 MCP Server

在 Gemini Web 中通过 Cloudflare Tunnel 操作一个指定的 Windows 工作区。Python 服务只监听 `127.0.0.1`，并为一个预先授权的客户端提供 OAuth 授权码和 PKCE 流程。Gemini 自动完成回跳，服务使用固定 Client ID 和 Client Secret 换发令牌。

## 本机启动

需要 Python 3.11 或更新版本。以下步骤使用 `uv` 按锁文件安装依赖。启用 Git diff 时需要 Git。

从仓库根目录进入 MCP 模块，再复制配置模板。

```powershell
cd mcp/local-dev-mcp
Copy-Item config.example.json config.local.json
```

启动前修改 `config.local.json` 中的以下值。

| 配置项 | 值 |
| --- | --- |
| `publicUrl` | Tunnel 应用的 HTTPS URL，以 `/mcp` 结尾 |
| `oauthClientId` | 固定客户端标识，例如 `gemini-dev` |
| `oauthClientSecret` | 固定客户端密钥，至少 32 个字符 |
| `workspace` | 要管理的现有项目目录的绝对路径，与 MCP 服务和配置文件分开。也可以在启动时直接传入项目路径 |
| `port` | 本机端口，默认 `8765` |
| `permissions` | 工具规则，包含 `allow`、`deny` 和 `ask`。旧配置可继续使用 `allowedTools` |
| `gitExecutable` | 可选，`git.exe` 的绝对路径，用 `(Get-Command git.exe).Source` 查看；不填时自动从 `PATH` 查找 |
| `auditLog` | 可选，审计日志文件路径（JSONL 格式，相对路径相对于配置文件目录解析，且必须在工作区外） |

用 Python 生成一次随机密钥并保存在本机配置中。

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

首次安装依赖时运行 `uv sync --locked --python 3.11`。填好配置后，在资源管理器中双击 `start-mcp.bat` 启动。控制台会显示填入 Gemini 的 MCP URL、Client ID 和 Client Secret。也可以在项目目录直接运行 Python。

要允许 `bash` 执行测试、构建或脚本，在 `permissions.allow`（或 `ask`）中添加对应的 `Bash(...)` 规则，例如 `Bash(pytest:*)`、`Bash(python -m unittest *)`、`Bash(go test *)`。命令以启动 MCP 服务的 Windows 账号权限在 `workspace` 目录中运行（`shell=False`），单次限时 45 秒。

```powershell
.\.venv\Scripts\python.exe -m local_dev_mcp
```

如果当前终端的 `python` 已指向装有依赖的环境，可以直接运行 `python -m local_dev_mcp`。两种命令默认读取 `config.local.json`，也可传入配置文件路径。

直接传入项目目录即可为本次启动选择工作区。只传目录时读取 `config.local.json`。同时传入配置文件和目录时，配置文件放在前面。切换项目时，先按 `Ctrl+C` 停止当前服务，再用新路径启动。

```powershell
.\start-mcp.bat "D:\MyCode\golang"
.\start-mcp.bat .\config.local.json "D:\MyCode\java"
.\.venv\Scripts\python.exe -m local_dev_mcp "D:\MyCode\golang"
```

启动窗口逐条记录时间戳、HTTP 方法、路由、状态码、耗时（毫秒）、来源头摘要（`CF-Connecting-IP`、`CF-Ray`、`User-Agent`）、403 边界拦截原因以及权限决策（`allow` / `deny` / `ask:approved` / `ask:denied`）。`/mcp` 还会记录 MCP 方法、请求 ID、工具名、轻量入参摘要（不记录文件内容全文）、`is_error`、响应字节数及降噪后的结果或错误（精简 `tools/list`、脱敏图片 base64，响应体超过 4 KiB 时截断预览）。`bash` 调用开始时会先输出一条 `RequestStart` 日志。OAuth 请求只记录 HTTP 概要，不记录任何令牌或密钥。配置 `auditLog` 后会同步以 JSONL 格式追加写入本地审计日志文件。

## Cloudflare 和 Gemini

1. 在现有 Cloudflare Tunnel 中用 **Published application** 将 `publicUrl` 的主机名转发到 `http://127.0.0.1:8765`。如果修改了 `port`，使用对应端口。整站路由同时转发 OAuth 发现和令牌端点。[Cloudflare Tunnel 发布应用](https://developers.cloudflare.com/tunnel/get-started/)
2. 在 Gemini Web 打开 **Settings → Connected Apps → Add a custom app**，输入 `publicUrl`。展开 **Advanced features → Show more**，填写本机配置中的 `oauthClientId` 和 `oauthClientSecret`，然后继续连接。Google 帮助列出的条件包括美国地区、年满 18 岁、个人 Google 账号、启用 Gemini 活动记录和使用英文。[Gemini 自定义应用设置](https://support.google.com/gemini/answer/17209137?hl=en)

从 Cloudflare Access 版迁移时，删除配置中的 `accessTeamUrl` 和 `accessAudience`，使用上面两个新的 OAuth 字段。授权记录保存在配置旁边的 `.oauth.sqlite3` 文件中。更换 Client Secret 会使该客户端此前签发的令牌失效。

在 Gemini 中 `@` 选择刚添加的应用，然后尝试“列出工作区中的源代码文件”。开发者模式可以检查授权和工具调用。[Gemini Developer Mode](https://developers.google.com/connected-apps/mcp/dev-mode/usage)

## MCP 工具

| 工具 | 操作 |
| --- | --- |
| `find_files` | 按相对路径中的文本查找文件 |
| `search_text` | 按字面文本或正则表达式在工作区文件/目录中搜索匹配行（支持 `glob`、`case_sensitive`、`max_results`） |
| `read_file` | 读取 UTF-8 文本文件（全文上限 128 KiB，或传 `start_line`/`end_line` 分段读取）或图片（`.png`/`.jpg`/`.jpeg`/`.webp`/`.gif`，原图上限 20 MiB，超过 1 MiB 自动缩放至长边 ≤ 2048px 并转 WebP 压缩） |
| `edit_file` | 精确替换现有 UTF-8 文件中的局部文本片段（支持 `replace_all` 与 CRLF 兼容） |
| `write_file` | 创建（自动补建缺失父目录）或完整替换不超过 128 KiB 的 UTF-8 文件 |
| `move_file` | 在工作区内移动或重命名单个普通文件（自动补建目标父目录，默认不覆盖已有文件） |
| `delete_file` | 删除工作区内的单个普通文件（拒绝目录、链接及受保护路径，示例配置默认需本机终端确认） |
| `bash` | 在工作区执行一条受 `Bash(...)` 规则控制的命令（测试、构建、脚本、Git 等），`shell=False`，单次限时 45 秒 |

文件工具使用工作区相对路径，并拒绝目录联接、符号链接、硬链接，以及 `.git`、`.env` 一类的路径。`bash` 只允许从 `PATH`（或 `gitExecutable`）解析工作区外的可执行文件，并拒绝管道、重定向和串联操作。

## 工具权限

规则按 `deny`、`ask`、`allow` 的顺序检查。未命中规则的调用会被拒绝。`ask` 在本机启动窗口提示确认，输入 `y` 批准该次调用。文件查找结果只包含规则允许列出的路径。修改配置后重启服务。[Claude Code 权限规则](https://code.claude.com/docs/en/permissions)

```json
{
  "permissions": {
    "allow": ["Read", "Edit(./src/**)", "Write(./src/**)"],
    "deny": ["Read(./secrets/**)", "Bash(git:push)", "Bash(rm:*)", "Bash(Remove-Item:*)"],
    "ask": ["Write(./src/review/**)"]
  }
}
```

`Read` 对应查找、搜索和读文件（`Grep` 也可单独匹配 `search_text`，`Glob` 可单独匹配 `find_files`），`Edit` 与 `Write` 对应局部编辑、写文件和移动文件，`Delete` 可单独控制 `delete_file`（如放在 `ask` 中要求本机终端确认，或放在 `deny` 中禁止删除）。`Read` 的拒绝和确认规则也保护同一路径的搜索、编辑、写入、移动、删除与 Git diff。`./` 从工作区根目录起算，`*` 匹配单层，`**` 可以跨目录。`Bash(...)` 匹配 `bash` 执行的命令。`CronCreate`、`ScheduleWakeup` 等规则可留在配置里。工具是否存在取决于服务注册的功能。

### Bash 命令

Gemini 可以通过 `bash` 的 `command` 参数在工作区目录执行单条命令（如跑测试、构建、脚本或 Git 查询）。命令由服务端解析并通过 `shell=False` 直接启动，管道、重定向、串联操作以及位于工作区内的可执行文件均会被拒绝；未命中 `permissions.allow` 的命令会被拦截或进入 `ask` 本机终端确认。

```sh
pytest tests/test_app.py -k smoke
python -m unittest discover -s tests
git status --short
git diff --staged -- src/example.txt
git log --oneline -n 10
git branch --show-current
```

只读 Git 子命令（`status`、`diff`、`log`、`show`、`branch`）会自动禁用 `.gitattributes` 过滤器并在工作区为 Git 根目录时执行。

## 本地验证

```powershell
uv run --locked python -m unittest discover -s tests -v
```

测试在临时工作区覆盖 OAuth 发现、授权码兑换、刷新、撤销，以及真实 MCP 客户端的工具发现和调用。
