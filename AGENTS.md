# AGENTS.md

本文件面向执行安装、调度与开发的宿主 Agent（Codex、Antigravity、Gemini CLI、Claude Code 等）。**面向最终用户沟通时必须保持零术语**——不要向用户暴露适配器名、阶段 ID、CLI 参数、JSON 字段或底层软件选型。

## 1. 仓库结构与硬规则

- `skills/studio-orchestrator/`：通用微内核调度 Skill（`scripts/studio_cli.py`）与零依赖本地被动 Web 审核面板（`viewer/`）。
- `domains/`：声明式领域包与专属校验插件（`domain.json` + `validator.py`）。
  - `film-commercial`：产品广告短片（`intake` → `plan` → `keyframe_production` → `video_production` → `post_delivery`）
  - `film-narrative`：剧情短片（`intake` → `plan` → `keyframe_production` → `video_production` → `post_delivery`）
  - `game-asset-3d`：游戏美术与 3D 资产（`intake` → `plan` → `concept_art` → `turnaround_sheet` → `asset_3d_pack` → `delivery`）
- `adapters/`：受信任执行后端（`direct_model`、`colab_media`、`colab_blender`、`local_ffmpeg`）。
- 独立工具/辅助 Skill：
  - `skills/film-previs-layout/`：路线 B 3D 灰模预演（调用 `colab_blender`）
  - `skills/colab-media-pipeline/`：Google Colab GPU 批量生图/改图/视频脚本与模板
  - `skills/colab-blender-previs/`：Google Colab Blender (`bpy`) 灰模预演脚本与模板
  - `skills/codex/`：Codex CLI 协作审查脚本
  - `mcp/local-dev-mcp/`：本地开发工作区 MCP 服务

**核心约束：**
- **Python 3.11+，零第三方运行时依赖**：`skills/studio-orchestrator/`、`domains/`、`adapters/` 仅使用标准库与原生 HTML/CSS/JS。
- **禁止拆分仓库核心**：`studio_cli.py` 启动时定位 `STUDIO_ROOT`（需同时存在 `domains/film-commercial/domain.json` 与 `adapters/`）。不能只单独复制 `skills/studio-orchestrator/`。
- **语言与目录约束**：新增/修改的代码注释、docstring 与 Git 提交说明默认使用中文；不要跟踪 `superpowers/` 或 `.superpowers/`。
- **密钥安全**：严禁要求用户将 API Key、Token 或账号密码明文发到聊天里；严禁在日志或回复中回显原始 Token。

## 2. 交互式安装协议（对用户零术语）

当用户说“按说明安装”“根据 GitHub 地址安装到当前目录”时，**先按以下顺序用大白话确认（用户已明确说的项不重复问）**，再执行安装与自检：

### 2.1 只问外行能回答的问题
1. **安装位置**：装在当前文件夹里（仅这里用），还是装到整台电脑都能用（全局）？
2. **想做什么内容**（决定需要检查哪些组件与如实告知能力边界）：
   - 产品广告短片（→ `film-commercial`）
   - 剧情短片（→ `film-narrative`）
   - 游戏角色/道具设计与 3D 资产（→ `game-asset-3d`；**须如实告知：概念图与三视图可用，真实 3D 建模与打包后端尚未接入，后段 `adapter` 为空，执行会直接提示未接入**）
   - 仅单独做云端批量出图/视频（→ `colab-media-pipeline`）
   - 全部都准备好
3. **画面怎么生成**（内部映射，不对用户念英文适配器名）：
   - “自动调云端 AI 生成” → `direct_model`（`execution_mode: http_api`）或 `colab_media`
   - “我自己在网页工具（如 Google Flow）做好，或让你用内置浏览器配合，完成后交给你” → `direct_model`（`execution_mode: host_native` + `register-output`）
4. **作品默认存放位置**：放当前文件夹下的 `projects/`，还是指定一个统一目录？（→ 决定是否配置 `STUDIO_PROJECTS_DIR`）

### 2.2 内部环境检查清单（Agent 主动检测，缺什么才提醒）

各领域依赖的机器可读真源为 `domains/<domain_id>/domain.json` 中的 `runtime_requirements` 字段（安装或启动项目时先读取该字段自动检测本机/云端依赖，下表为跨领域速查）。**若某一步存在多个可选软件、后端或安装方式**（例如不同云端服务商、`uv` vs `pip`、多种 `ffmpeg` 安装渠道等），先用大白话说明差异（如免费/付费、云端/本地、推荐项）并**等用户确认选择后再安装**，不要擅自替用户选定或全装一遍。

| 用户目标 / 阶段 | 内部后端 | 需要检查的依赖 | 说明 |
| --- | --- | --- | --- |
| 全流程底座 | `studio-orchestrator` | `python >= 3.11` | 无第三方 pip 依赖 |
| 自动云端生图/改图 | `direct_model` (`http_api`) | 环境变量 `OPENAI_API_KEY` 或 `GEMINI_API_KEY`（只检查是否存在，不打印值） | 引导用户自行配置到本地环境变量 |
| 手动/网页/内置浏览器出图或视频 | `direct_model` (`host_native`) | 无 | 批次进入 `awaiting_host`，读取 `host_delegation.json`，生成下载后由 Agent 调 `register-output` 登记（不限媒体格式，`--seed`/`--model` 仅传真实返回值） |
| 云端 GPU 批量生图/视频 | `colab_media` | `colab` CLI（`uv tool install google-colab-cli` 或 `pip install google-colab-cli`）及 `colab sessions` 登录状态；受限 HF 模型需 `HF_TOKEN` | 严禁 `--high-mem` 与回退 `t4` |
| 云端 3D 灰模预演（路线 B） | `colab_blender` | 同 `colab_media` | Blender 运行在 Colab 云端容器内，**本机无需安装 Blender**（仅导入外部 `.glb`/`.fbx`/`.obj` 时需用户自行准备） |
| 影视后期剪辑/拼接/叠加 | `local_ffmpeg` | 本机 `ffmpeg`（是否在 `PATH`） | 仅在用户要做真实成片剪辑时检测并提示安装 |
| 游戏 3D 网格与 PBR 打包 | `game-asset-3d` 后段 | 当前 `adapter: null`（未接入） | 尚未接入真实 3D 建模/打包后端（如 Tripo / Meshy / Colab 3D / Blender bpy 处理），**不要让用户误以为安装 Blender 就能自动生成 3D 资产** |

### 2.3 执行安装（优先软链接 / Junction）

- **推荐用软链接 / Junction**，让 `studio_cli.py` 通过 `Path(__file__).resolve()` 自动定位 `STUDIO_ROOT`，无需复制 `domains/` 和 `adapters/`，也无需额外设置 `STUDIO_HOME`。
- 若环境不支持软链接必须**复制**，则必须保留完整仓库目录，并设置环境变量 `STUDIO_HOME` 指向仓库根目录。

**项目级安装（当前目录 `.agents/skills/`）：**

macOS / Linux：
```bash
git clone https://github.com/LiPL2017/agent-toolkit.git .vendor/agent-toolkit
mkdir -p .agents/skills
for d in "$(pwd)/.vendor/agent-toolkit/skills"/*/; do
  ln -sfn "$d" ".agents/skills/$(basename "$d")"
done
```

Windows（PowerShell，Junction 无需管理员权限）：
```powershell
git clone https://github.com/LiPL2017/agent-toolkit.git .vendor\agent-toolkit
$repo = (Resolve-Path ".vendor\agent-toolkit").Path
$target = Join-Path (Get-Location).Path ".agents\skills"
New-Item -ItemType Directory -Force -Path $target | Out-Null

Get-ChildItem "$repo\skills" -Directory | ForEach-Object {
  $link = Join-Path $target $_.Name
  if (-not (Test-Path $link)) {
    New-Item -ItemType Junction -Path $link -Target $_.FullName | Out-Null
  }
}
```

**全局安装：**
- Codex / Gemini CLI / 通用跨客户端：`~/.agents/skills`（Windows: `$env:USERPROFILE\.agents\skills`）
- Antigravity 全局：`~/.gemini/config/skills`（Windows: `$env:USERPROFILE\.gemini\config\skills`）

> 若用户只选了指定领域，链接 `studio-orchestrator` + `visual-art-analyst` + 对应领域岗位目录（或仅 `colab-media-pipeline`）。

### 2.4 安装后自检

```bash
python <skills-dir>/studio-orchestrator/scripts/studio_cli.py --help
```

开发调试或回归验证（必须在仓库根目录运行，避免收集 `mcp/local-dev-mcp/tests/`）：
```bash
python -m pytest tests/ -q
```

### 2.5 环境变量参考

- `STUDIO_HOME`：仅在复制安装（脱离仓库路径）时必填，指向包含 `domains/` 与 `adapters/` 的仓库根目录。
- `STUDIO_PROJECTS_DIR`：可选，默认项目存放根目录；未设置时落盘于 `<cwd>/projects/<slug>`。
- `OPENAI_API_KEY` / `GEMINI_API_KEY`：仅在使用 `direct_model`（`http_api`）时按需由用户自行配置。
- `HF_TOKEN`：仅在 Colab 使用受限 Hugging Face 模型时按需由用户自行配置。

## 3. 日常调度入口

- 编排协议详见 [skills/studio-orchestrator/SKILL.md](./skills/studio-orchestrator/SKILL.md)。
- 常用 CLI 子命令：`init`、`validate`、`handoff-intake`、`commit`、`mark-stale`、`compile`、`authorize`、`run`、`cancel-run`、`register-output`、`sync`、`critic`、`apply-review`、`serve`、`init-engine`。
- 涉及网页工具登录、二次验证或人机校验时，停止并交由用户在可见浏览器中亲自完成，完成后再继续执行。
- 付费或 `host_native` 任务进入 `unknown` 状态时，严禁盲目重试或自动退回配额，必须停下向用户说明。
