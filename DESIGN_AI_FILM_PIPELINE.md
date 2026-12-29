# 通用自动化生产工作流架构设计文档（Universal Agent Studio Architecture）

> **架构定位**：领域无关的多专家 Agent 生产底座（Studio Core）+ 声明式领域包（Domain Packs）+ 可插拔执行后端 + 被动式本地 Web 预览面板  
> **适用仓库**：`agent-colab-studio` / `agent-toolkit`（兼容 [Agent Skills](https://agentskills.io/specification) 规范，面向 Antigravity / Codex / Gemini CLI / Claude Code）  
> **首个验证领域包**：影视产品广告（`film-commercial`），并保留完整影视/动画全流程演进蓝图及跨领域（游戏资产、平面/电商视觉、文档/报告等）扩展规范。

---

## 1. 愿景、范式与核心架构不变量

### 1.1 项目愿景
在软件开发领域，AI Agent 已经抹平了底层技术门槛——普通用户无需理解编程语言、数据库、并发、设计模式或部署环境，只需用自然语言和参考截图描述目标，AI Agent 就能自动完成需求拆解、架构设计、编码、编译测试与问题修复。

本项目的目标是将同一套范式复制到**影视、动画、游戏，以及任何其他可自动化的专业创作与生产领域**：
* **对外零门槛（Zero-Jargon UX）**：不懂美术、灯光、摄影、建模或剪辑的外围人员，只需提供**参考素材（参考图/参考物）+ 大白话需求描述**，并在直观的本地网页预览中做审美拍板或用大白话提修改意见。
* **对内极致专业（Domain-Standard Execution）**：由多专业角色 Agent 代理自动解码参考素材、将大白话翻译为真实行业专业术语与制作规范，并按标准化流水线驱动确定性执行引擎与多模态自动质检。
* **先搭底座，后期只需扩 Skill / 领域包**：底层工作流状态机、契约管理、版本化产物、精准返工、依赖标脏、质检护栏与本地可视化审批面板 **100% 领域无关**；未来扩展新领域只需新增声明式领域包（Domain Pack）与专家 Skill。

### 1.2 四条不可违反的架构不变量（Hard Invariants）
本架构所有组件、契约与 CLI 实现必须无条件遵守以下四条硬约束：
1. **执行可追溯性**：任何生成结果都必须能够追溯到唯一的执行实例（`run_id`）、业务依赖指纹（`dependency_hash`）与完整执行输入快照（`input_hash`）。
2. **审批幂等与版本绑定**：任何审批只能作用于用户实际看到的版本（`base_project_revision`，涉及已生成产物的卡点还须绑定 `artifact_revision`），并且最多生效一次（按 `review_id` 幂等）。
3. **成本显式授权**：任何可能产生真实费用（云端 GPU 或付费模型 API）的操作，都必须能够证明其处于用户明确授权的本轮预算范围内。
4. **声明式领域隔离**：任何领域扩展都必须通过声明式依赖、多产物契约和受信任的领域包接入；底座代码不得理解、硬编码或分支判断具体专业语义。

### 1.3 架构设计原则
* **双层代理支架（Agent Brain + Deterministic Harness）**：复用宿主 AI Agent（Antigravity / Codex / Claude Code / Gemini CLI），不自建 LLM 运行时；通过开放的 Agent Skills 规范封装总控代理与各岗位专家代理（支持子 Agent 角色隔离，宿主不支持时自动降级顺序切换 Skill），底层由纯 Python 标准库微内核 CLI + 零依赖本地 HTTP 被动预览面板托底。
* **能力与执行后端解耦**：领域管线只声明阶段所需**能力**（如 `image_generation`、`single_image_edit`、`video_generation`、`3d_previs`、`media_compose` 等），**Colab 仅为可选后端之一**，与**直接调用生图/生视频大模型 API（或宿主内置多模态生成工具）**、**本地工具链**及**离线 Mock 适配器**平权可热切换。
* **双语契约**：每个生产单元同时携带面向外行的 `summary_plain` 与面向专家/引擎的 `spec_pro`。本地 Web 面板默认纯净外行视图，专业详情折叠隐藏。

---

## 2. 总体架构与 Agent 协作协议

### 2.1 四层解耦架构图

```text
+-----------------------------------------------------------------------------+
| Layer 1: 大脑层 — 多角色 Agent 代理 (复用宿主 Agent，不自建 LLM 运行时)       |
|  • 总控代理 [studio-orchestrator]: 外行入口接待、预算确认、范围审查、CLI 提交  |
|  • 领域专家代理 [skills/<domain>-*]: 产出限定作用域的结构化变更提案            |
|      (Subagent 隔离与顺序切换 Skill 严格共享同一套输入/输出交接协议)          |
+--------------------------------------+--------------------------------------+
                                       | 结构化提案 -> 总控审核 -> CLI 原子提交
                                       v
+-----------------------------------------------------------------------------+
| Layer 2: 声明式领域包层 — Domain Packs (受信任安装目录 domains/<domain-id>/)  |
|  • domain.json: 阶段顺序 / 人工卡点 / 绑定 Skill / 能力需求 / UI 视图 / Critic|
|  • validator.py (可选): 领域专属结构校验钩子                                  |
+--------------------------------------+--------------------------------------+
                                       | 驱动确定性微内核
                                       v
+-----------------------------------------------------------------------------+
| Layer 3: 通用微内核底座 — Studio Core (100% 领域无关，纯 Python 标准库)       |
|  • 契约体系: assets_bible.json + project.json + review.json + reviews/       |
|  • 执行与版本: work/runs/<run_id>/manifest.json + outputs/<unit>/vNNN/       |
|  • 核心 CLI (studio_cli.py): init / validate / commit / compile / authorize /  |
|      run / cancel-run / register-output / sync / apply-review / mark-stale /  |
|      serve                                                                    |
|  • 被动本地 Web 预览面板 (127.0.0.1:0 + 原生 HTML/JS，4 类基础通用视图)       |
+--------------------------------------+--------------------------------------+
                                       | 统一三段式 Adapter 契约 (compile/run/sync)
                                       v
+-----------------------------------------------------------------------------+
| Layer 4: 可插拔执行引擎适配层 — Pluggable Execution Adapters (adapters/)      |
|  • direct_model : 直接调用生图/生视频大模型 HTTP API 或宿主内置生成能力        |
|  • colab_media  : [可选] 复用 colab-media-pipeline (按脚本分批 + 引擎初始化)  |
|  • colab_blender: [可选] 复用 colab-blender-previs                           |
|  • local_*      : [可选] 本地 FFmpeg / ComfyUI / Blender / 游戏引擎 CLI      |
|  • mock_media   : [内置] 纯标准库离线占位产物与标准元数据 (零费用全链路联调)   |
+-----------------------------------------------------------------------------+
```

### 2.2 宿主 Agent 与专家 Skill 的结构化交接协议
为防止多岗位专家并发覆盖契约，或单个镜头修改意见意外污染全局设定，**无论运行在 Subagent 隔离模式还是单 Agent 顺序切换模式，必须遵守同一交接协议**：
1. **单写者提交原则**：专家 Skill/Subagent 只读取总控提供的只读快照，**严禁直接修改 `project.json` 或 `assets_bible.json`**；所有改动必须输出为限定作用域的结构化变更提案（Change Proposal），由总控代理校验范围后通过 `studio_cli.py commit` 原子落盘：
   ```json
   {
     "scope": "unit",
     "target_id": "shot_02_kf",
     "source_review_id": "rev_0002",
     "base_project_revision": 5,
     "changes": {
       "spec_pro.prompt": "Side-angle 85mm close-up of the matte brushed titanium smartwatch, brighter cool key light revealing textured black fluoroelastomer strap weave..."
     },
     "summary_plain": "仅提亮第 2 个镜头的左侧轮廓光以清晰展现表带纹理，其余设定保持不变"
   }
   ```
2. **作用域硬约束**：
   * 针对单单元的审批反馈默认仅允许 `scope: "unit"`；
   * 涉及 `scope: "group"` 或 `scope: "bible"` 的改动，必须先经总控预检受影响的 `stale` 单元范围，确认属于用户真实意图后才允许提交。
3. **冲突裁决**：多个专家提案存在字段冲突时，由总控代理按阶段权威顺序（如方案阶段导演优先、画面规格阶段摄影优先）裁决后再提交。

---

## 3. 仓库布局、安装模型与领域包扩展标准

### 3.1 区分三类目录与受信任插件加载
系统严格区分以下三个路径，杜绝跨目录加载失败或任意代码执行风险：
1. **Studio 安装根目录（`STUDIO_ROOT`）**：完整克隆或安装的本仓库根目录，包含 `skills/`、`domains/`、`adapters/`。CLI 默认通过自身文件路径反推 `STUDIO_ROOT`，亦支持环境变量 `STUDIO_HOME` 或 `--studio-root` 覆盖。
2. **Agent Skill 发现目录**：例如 `.agents/skills/` 或用户全局 skills 目录。推荐将 `skills/` 下所需技能目录软链接或复制至发现目录，并在需要时设置 `STUDIO_HOME` 指向 `STUDIO_ROOT`。
3. **用户项目工作目录（`<studio-project-dir>`）**：仅存放项目数据契约、参考素材、运行记录与产物。当用户未显式指定目录时，默认创建在当前工作区的 `projects/<project_slug>/`（亦支持环境变量 `STUDIO_PROJECTS_DIR` 指定统一项目库目录）；仓库根目录 `.gitignore` 默认忽略 `projects/`，避免创作大文件误入工具仓库。

> **安全边界**：`domains/` 中的 `validator.py` 与 `adapters/` 中的 Python 引擎适配器**只能通过已注册标识符从受信任的 `STUDIO_ROOT` 加载**；用户项目 `project.json` 中严禁指定任意 Python 模块路径或外部脚本路径。针对 `colab_media` 等需要项目级冻结引擎副本的后端，冻结脚本属于受信任适配器托管的特殊执行资源（见第 5.4 节），通过已注册脚本标识符与冻结指纹双重校验。

### 3.2 仓库目录树

```text
agent-colab-studio/                        # STUDIO_ROOT
├── DESIGN_AI_FILM_PIPELINE.md             # 本主架构设计文档
├── skills/                                # [标准平铺] 所有通用与领域专家 Skill
│   ├── studio-orchestrator/               # [M1] 通用总控 Skill + 微内核 CLI + 被动 Web 面板
│   │   ├── SKILL.md
│   │   ├── scripts/
│   │   │   ├── studio_cli.py              #   微内核 CLI 入口
│   │   │   ├── contract.py                #   双契约读写、原子写入、依赖哈希与标脏
│   │   │   ├── state_machine.py           #   严格状态转换校验与审批幂等引擎
│   │   │   ├── adapter_loader.py          #   受信任适配器加载与三段式执行协调
│   │   │   └── web_server.py              #   127.0.0.1:0 本地被动 HTTP 服务与安全边界
│   │   └── viewer/                        #   零依赖原生 HTML/CSS/JS 被动预览面板
│   │       ├── index.html
│   │       ├── app.js
│   │       └── styles.css
│   ├── film-commercial-director/          # [M2] 影视广告导演专家 Skill
│   ├── film-art-director/                 # [M2] 美术指导与参考图解码专家 Skill
│   ├── film-cinematographer/              # [M2] 摄影指导与灯光专家 Skill
│   ├── colab-media-pipeline/              # [已有零改动] Colab 媒体批产引擎
│   ├── colab-blender-previs/              # [已有零改动] Colab Blender 3D 预演
│   └── codex/                             # [已有零改动] Codex 协作审查
├── adapters/                              # [受信任] 领域无关可复用执行适配器
│   ├── base.py                            #   三段式 Adapter 基类与元数据标准化工具
│   ├── mock_media.py                      #   [M1] 纯标准库离线占位产物适配器
│   ├── direct_model.py                    #   [M2] 直接模型 HTTP API + Host Native 委托适配器
│   └── colab_media.py                     #   [M2] 适配现有 colab-media-pipeline
├── domains/                               # [受信任] 声明式领域包注册目录
│   └── film-commercial/                   #   [M1 最小声明 / M2 完备] 产品广告领域包
│       ├── domain.json
│       └── validator.py
└── tests/                                 # [M1/M2] 自动化测试与离线端到端验收套件
    └── fixtures/
        └── domains/
            └── report-brief/              #   [M1] 极简非图片测试领域夹具（验证底座零影视硬编码）
```

### 3.3 声明式领域包规范（`domains/<domain-id>/domain.json`）

`domain.json` 声明阶段顺序、人工卡点、Skill 绑定、能力需求、Critic 规则与 UI 视图类型。标注 `"status_hint": "planned"` 的后续占位阶段**不参与 V1 执行、必需 Skill 校验与项目完成判定**。以下为 **M2 完备版**示例（M1 验证底座时使用不依赖真实外部专家与付费后端的最小 `mock_media` 版本，测试夹具 `report-brief` 则输出 `text/markdown` 文本产物）：

```json
{
  "schema_version": "1.0",
  "domain_id": "film-commercial",
  "display_name": "产品广告短片",
  "description": "面向产品卖点呈现的电影级广告制作管线，支持零门槛参考图输入与单镜精准返工。",
  "unit_label": "镜头",
  "group_label": "场次",
  "default_engine_profiles": {
    "image_generation": {
      "adapter": "direct_model",
      "alternatives": ["colab_media", "mock_media"]
    },
    "single_image_edit": {
      "adapter": "direct_model",
      "alternatives": ["colab_media", "mock_media"]
    }
  },
  "stages": [
    {
      "id": "intake",
      "title_plain": "需求与参考素材收集",
      "kind": "intake",
      "skills": ["film-commercial-director", "film-art-director"],
      "ui_widget": "intake_upload",
      "gate": null
    },
    {
      "id": "plan",
      "title_plain": "创意方案与分镜规划",
      "kind": "plan",
      "skills": ["film-commercial-director", "film-art-director"],
      "ui_widget": "plan_cards",
      "gate": {
        "id": "gate_1_plan",
        "title_plain": "方案确认（尚未产生生成费用）",
        "gate_kind": "plan_approval",
        "blocking": true
      }
    },
    {
      "id": "keyframe_production",
      "title_plain": "画面定稿（母版首帧生成）",
      "kind": "unit_production",
      "skills": ["film-cinematographer"],
      "supported_capabilities": ["image_generation", "single_image_edit"],
      "critic": {
        "enabled": true,
        "max_auto_retries": 2,
        "rules": [
          "universal_artifact_free",
          "commercial_product_fidelity",
          "commercial_no_rendered_small_text",
          "commercial_overlay_safe_space"
        ]
      },
      "ui_widget": "gallery_review",
      "gate": {
        "id": "gate_2_keyframes",
        "title_plain": "画面逐镜验收与锁版",
        "gate_kind": "artifact_lock",
        "blocking": true
      }
    },
    {
      "id": "video_production",
      "title_plain": "动态镜头生成（后续阶段占位）",
      "kind": "unit_production",
      "status_hint": "planned",
      "skills": ["film-motion-director"],
      "supported_capabilities": ["video_generation"],
      "ui_widget": "gallery_review",
      "gate": {
        "id": "gate_3_videos",
        "title_plain": "动态镜头验收",
        "gate_kind": "artifact_lock",
        "blocking": true
      }
    },
    {
      "id": "post_delivery",
      "title_plain": "配音、剪辑与品牌图文合成（后续阶段占位）",
      "kind": "assemble",
      "status_hint": "planned",
      "skills": ["film-sound-designer", "film-post-editor"],
      "supported_capabilities": ["media_compose"],
      "ui_widget": "delivery_view",
      "gate": {
        "id": "gate_4_final",
        "title_plain": "成片终审交付",
        "gate_kind": "delivery_accept",
        "blocking": true
      }
    }
  ]
}
```

### 3.4 扩展新领域的 3 步标准流程
1. 在 `skills/` 下编写新领域的专家 `SKILL.md`（封装领域专业术语、工作标准、变更提案规范与 Critic 规则）。
2. 在 `domains/<new-domain-id>/domain.json` 中声明阶段、卡点、Skill 绑定、能力需求与 UI 基础视图（可选增加 `validator.py`）。
3. 若复用已有执行能力则零代码直接接入；若引入全新外部引擎（如 Unity CLI、3D 网格生成器、CAD 渲染器），在 `adapters/` 下新增一个实现 `compile / run / sync` 的受信任适配器即可。

---

## 4. 通用项目数据契约（SSOT）

### 4.1 项目目录布局与文件写入所有权

```text
<studio-project-dir>/
├── assets_bible.json          # [SSOT 1] 全局约束、参考素材清单与领域设定（仅经 CLI 提交）
├── project.json               # [SSOT 2] 阶段状态机、引擎配置、groups[]、units[]（仅 CLI 原子写）
├── review.json                # 最新一次提交的审批快照副本（权威归档位于 reviews/<review_id>.json）
├── reviews/                   # 不可变审批历史归档（rev_0001.json, rev_0002.json...）
├── refs/                      # 原始上传参考素材（服务端生成安全文件名）
├── work/
│   ├── .lock                  # 项目级跨文件互斥写锁（commit/apply-review/sync/mark-stale/intake移交共用）
│   ├── intake.json            # [活跃上传区] Web/CLI 新上传的素材暂存，处理时原子移交为快照
│   ├── intake_snapshots/      # 原子移交后的只读导入快照（intake_0001.json...），防并发上传丢失
│   ├── server.json            # 当前项目 Web 面板实例状态（pid/port/token/started_at）
│   ├── engines/               # [仅限 colab_media 等适配器托管] 经冻结校验的项目级引擎与依赖副本
│   └── runs/                  # 每次执行的独立隔离目录
│       └── run_0001/
│           ├── manifest.json  #   执行清单（不可变编译快照 + 可变执行态，明细列表统一为 items[]）
│           ├── tasks.*.json   #   适配器编译产生的后端原生任务文件
│           └── raw/           #   后端原始输出暂存区（经 sync 校验后才发布至 outputs/）
├── outputs/                   # 已发布版本化产物目录（禁止直接覆写旧版，文件统一命名为 <artifact_id>.<ext>）
│   └── shot_01_kf/
│       ├── v001/
│       │   ├── primary.png    #   单主产物默认 primary.<ext>，多产物如 mesh.glb / preview.png / depth.mp4
│       │   ├── meta.json      #   标准化元数据
│       │   └── raw.meta.json  #   后端原始元数据保留副本
│       └── v002/
└── deliverables/              # 最终交付产物目录（统一命名 <project_name>_<deliverable_id>_vNNN.<ext>，并在 project.json 中显式登记）
```

**严格单写者所有权矩阵（消除多写者竞态）**：

| 文件/目录 | 唯一允许写入者 | 原子性 / 保护机制 |
| :--- | :--- | :--- |
| `refs/`、`work/intake.json` | Web / CLI 素材导入入口 | 共享项目写锁 + 服务端生成安全文件名 + 内容 SHA-256；Agent 导入前通过 `os.replace()` 将 `work/intake.json` 原子移交至 `work/intake_snapshots/`，并发新上传自动写入新 `intake.json` |
| `review.json`、`reviews/<review_id>.json` | Web 审批入口 | 校验 `base_project_revision` + 不可变历史归档，`review.json` 为最新副本 |
| `assets_bible.json` | 总控代理通过 `studio_cli.py commit` | 项目写锁 + 临时文件 + `os.replace()` 原子替换 |
| `project.json` | 仅微内核 CLI（`init`/`commit`/`run`/`sync`/`apply-review`/`mark-stale`） | 与 `assets_bible.json` 共享项目写锁 + 临时文件 + `os.replace()`；`project.json` 记录 `synced_bible_hash`，启动加载时若与 `assets_bible.audit_hash` 不一致则先自动恢复标脏再允许后续操作 |
| `work/runs/<run_id>/raw/` | Adapter `run()` / `register-output` | 按 `run_id` 隔离，绝不触碰已发布 `outputs/` |
| `outputs/<unit_id>/vNNN/` | 仅 `studio_cli.py sync` | 校验 `base_revision == current_revision` 与产物完整后发布新版本目录并原子推进指针 |

### 4.2 底座核心字段 vs 领域专属字段边界
为了防止契约滑向“影视专用”，底座只理解以下**领域无关核心字段**，其余专业语义全部隔离在 `domain_data`、`spec_pro` 与 `ext` 中：
* **底座必填/理解的通用概念**：`schema_version`、`project_name`、`domain_id`、`project_revision`、`stages[]`、`groups[]`（`id`/`order`/`summary_plain`/`spec_pro`）、`units[]`（`id`/`group_id`/`stage_id`/`status`/`current_revision`/`summary_plain`/`dependencies`/`depends_on`/`spec_pro`/`artifacts[]`/`lineage`）、`engine_profiles`、`applied_review_ids[]`。
* **领域专属隔离区**：`assets_bible.json` 的 `domain_data`（如影视色板、布光基调、参考图视觉解码）、`unit.spec_pro` 内部参数、`unit.ext`（如 `commercial.overlay`、`narrative.eyeline_direction`）。

### 4.3 最小自洽结构示例（测试夹具中哈希字段使用真实完整 SHA-256）

#### A. `assets_bible.json`
```json
{
  "schema_version": "1.0",
  "audit_hash": "sha256:8c1e4a0b...",
  "project_name": "smartwatch_launch_01",
  "domain_id": "film-commercial",
  "user_brief_plain": "给这款钛金属智能手表做一个 15 秒高级感暗黑科技风广告，突出轻薄与精致质感",
  "global_sections": {
    "global_style": {
      "summary_plain": "暗黑低调奢华质感，深石板背景搭配冷银色金属高光与暖琥珀点缀",
      "domain_data": {
        "visual_tone_pro": "cinematic commercial photography, understated luxury, high dynamic range",
        "color_palette": ["obsidian black", "brushed titanium silver", "warm amber accent"],
        "lighting_baseline": "controlled studio rim light with soft diffused key light",
        "forbidden_elements": ["rendered small text", "distorted logo", "plastic texture"]
      }
    }
  },
  "reference_assets": [
    {
      "id": "ref_watch_front",
      "path": "refs/asset_001_watch_front.png",
      "media_type": "image/png",
      "sha256": "sha256:5e2d9f11...",
      "role": "hero_subject",
      "user_note": "产品实拍正面图，表壳和表冠造型不能变",
      "domain_data": {
        "decoded_visuals": {
          "geometry": "matte brushed titanium circular bezel, thin chamfered edge, right-side knurled crown",
          "material": "micro-blasted grade-5 titanium, dark sapphire glass face, textured black fluoroelastomer strap"
        }
      }
    },
    {
      "id": "ref_brand_logo",
      "path": "refs/asset_002_brand_logo_white.png",
      "media_type": "image/png",
      "sha256": "sha256:9a4c1d22...",
      "role": "brand_overlay",
      "user_note": "透明背景白色品牌 Logo，仅供后期叠加使用，不可交由生图模型绘制",
      "domain_data": {}
    }
  ],
  "subjects": {
    "hero_watch": {
      "type": "product",
      "ref_ids": ["ref_watch_front"],
      "locked_description": "matte brushed titanium circular smartwatch with dark sapphire glass face and black fluoroelastomer strap",
      "strict_constraints": "strictly preserve dial proportions, lug curvature, and crown placement"
    }
  }
}
```
> 注：`audit_hash` 计算时显式排除 `audit_hash` 字段本身，仅作双契约一致性与审计记录；单元标脏使用下文第 7.2 节定义的业务依赖指纹 `dependency_hash`。

#### B. `project.json`
```json
{
  "schema_version": "1.0",
  "project_name": "smartwatch_launch_01",
  "domain_id": "film-commercial",
  "project_revision": 4,
  "synced_bible_hash": "sha256:8c1e4a0b...",
  "current_stage_id": "keyframe_production",
  "applied_review_ids": ["rev_0001"],
  "engine_profiles": {
    "image_generation": {
      "adapter": "direct_model",
      "execution_mode": "http_api",
      "provider": "gemini_image",
      "model": "imagen-3",
      "api_key_env": "GEMINI_API_KEY",
      "options": { "aspect_ratio": "16:9", "resolution": "1280x720" }
    },
    "single_image_edit": {
      "adapter": "colab_media",
      "options": {
        "script_id": "render_image_edit",
        "gpu": "l4",
        "engine_fingerprint": "sha256:1b9a7c3d...",
        "requirements_fingerprint": "sha256:6d2e8f4a..."
      }
    }
  },
  "stages": [
    { "id": "intake", "status": "completed" },
    { "id": "plan", "status": "approved", "approved_review_id": "rev_0001" },
    { "id": "keyframe_production", "status": "awaiting_review" }
  ],
  "groups": [
    {
      "id": "sc_01",
      "order": 1,
      "summary_plain": "场景 1：深色湿润石板展台，微弱冷光勾勒出金属轮廓",
      "spec_pro": {
        "location": "dark wet slate stone pedestal in pitch-black studio",
        "lighting_rig": "top-left cool rim light + subtle warm bounce from below",
        "color_grade_lut": "luts/luxury_dark.cube"
      },
      "ext": {}
    }
  ],
  "units": [
    {
      "id": "shot_01_kf",
      "group_id": "sc_01",
      "order": 1,
      "stage_id": "keyframe_production",
      "status": "critic_passed",
      "current_revision": 1,
      "summary_plain": "【镜头 1 · 3.5秒】极近特写：一束细窄冷光缓缓扫过钛金属表圈边缘，营造神秘高级的开场钩子",
      "dependencies": {
        "global_sections": ["global_style"],
        "subjects": ["hero_watch"],
        "references": ["ref_watch_front"]
      },
      "depends_on": [],
      "spec_pro": {
        "capability": "single_image_edit",
        "prompt": "Macro 100mm close-up of the matte brushed titanium smartwatch resting on dark wet slate stone, single crisp cool rim light catching the chamfered titanium bezel edge, f/2.8 shallow depth of field",
        "inputs": { "image": "refs/asset_001_watch_front.png" },
        "params": { "seed": 42081 }
      },
      "artifacts": [
        {
          "id": "primary",
          "role": "primary",
          "revision": 1,
          "path": "outputs/shot_01_kf/v001/primary.png",
          "media_type": "image/png",
          "sha256": "sha256:ab12cd34..."
        }
      ],
      "lineage": {
        "last_run_id": "run_0001",
        "dependency_hash_used": "sha256:20e4b7a1...",
        "input_hash_used": "sha256:31f0a8c2...",
        "exempted_dependency_hash": null,
        "pre_stale_status": null,
        "dispatch_count": 1,
        "published_count": 1,
        "auto_retry_count": 0,
        "max_auto_retries": 2,
        "resolved_adapter": "colab_media",
        "resolved_provider": "colab_l4",
        "resolved_model": "black-forest-labs/FLUX.1-Kontext-dev",
        "resolved_seed": 42081,
        "critic_report": {
          "passed": true,
          "retryable": false,
          "score": 0.94,
          "summary_plain": "产品表壳与表冠还原准确，光影干净，底部留有清晰安全区供后期叠加文案。",
          "issues": []
        }
      },
      "ext": {
        "commercial": {
          "selling_point": "五级拉丝钛金属机身",
          "preserve_regions": ["dial_proportions", "side_crown"],
          "overlay": {
            "headline": "FORGED IN TITANIUM",
            "subline": "42g Aerospace Unibody",
            "logo_ref_id": "ref_brand_logo",
            "position": "bottom_center",
            "in_sec": 1.0,
            "out_sec": 3.2
          }
        }
      }
    },
    {
      "id": "shot_02_kf",
      "group_id": "sc_01",
      "order": 2,
      "stage_id": "keyframe_production",
      "status": "critic_passed",
      "current_revision": 1,
      "summary_plain": "【镜头 2 · 3.5秒】侧拍中近景：展现超薄机身线条与黑色纹理表带质感",
      "dependencies": {
        "global_sections": ["global_style"],
        "subjects": ["hero_watch"],
        "references": ["ref_watch_front"]
      },
      "depends_on": [],
      "spec_pro": {
        "capability": "single_image_edit",
        "prompt": "Side-angle 85mm close-up of the matte brushed titanium smartwatch on dark wet slate stone, highlighting thin unibody profile and black fluoroelastomer strap",
        "inputs": { "image": "refs/asset_001_watch_front.png" },
        "params": { "seed": 88310 }
      },
      "artifacts": [
        {
          "id": "primary",
          "role": "primary",
          "revision": 1,
          "path": "outputs/shot_02_kf/v001/primary.png",
          "media_type": "image/png",
          "sha256": "sha256:ef56ab78..."
        }
      ],
      "lineage": {
        "last_run_id": "run_0001",
        "dependency_hash_used": "sha256:61c3d9e2...",
        "input_hash_used": "sha256:77d19b04...",
        "exempted_dependency_hash": null,
        "pre_stale_status": null,
        "dispatch_count": 1,
        "published_count": 1,
        "auto_retry_count": 0,
        "max_auto_retries": 2,
        "resolved_adapter": "colab_media",
        "resolved_provider": "colab_l4",
        "resolved_model": "black-forest-labs/FLUX.1-Kontext-dev",
        "resolved_seed": 88310,
        "critic_report": {
          "passed": true,
          "retryable": false,
          "score": 0.90,
          "summary_plain": "机身线条准确，表带暗部细节偏暗。",
          "issues": []
        }
      },
      "ext": {
        "commercial": {
          "selling_point": "42g 超轻机身与亲肤氟橡胶表带",
          "preserve_regions": ["dial_proportions", "side_crown"],
          "overlay": null
        }
      }
    }
  ]
}
```

#### C. `review.json`（与上文 `project.json` 严格一致的审批快照）
```json
{
  "schema_version": "1.0",
  "review_id": "rev_0002",
  "gate_id": "gate_2_keyframes",
  "base_project_revision": 4,
  "submitted_at": "2026-12-29T10:15:00+08:00",
  "gate_decision": "rework_requested",
  "global_comment_plain": "第 1 镜质感很好直接锁版，第 2 镜表带偏暗请提亮细节",
  "unit_decisions": {
    "shot_01_kf": {
      "artifact_revision": 1,
      "action": "lock",
      "tags": [],
      "comment_plain": ""
    },
    "shot_02_kf": {
      "artifact_revision": 1,
      "action": "rework",
      "tags": ["太暗", "细节不清"],
      "comment_plain": "把左侧轮廓光提亮一点，表带纹理要能看出来"
    }
  }
}
```

---

## 5. 可插拔执行引擎适配层（Pluggable Engine Adapters）

### 5.1 能力与后端平权解耦（Colab 仅为可选后端之一）

通用底座与领域专家 Skill **绝不假设用户必须使用 Google Colab**。后端热切换语义明确为：**修改 `engine_profiles` 后，后续新执行使用新后端；已经 `locked` 的产物保留原有执行谱系，除非用户明确要求重新生成。**

| 后端类型 | 适配器标识 | 支持模式 | 典型实现与适用场景 |
| :--- | :--- | :--- | :--- |
| **直接生成模型** | `direct_model` | `http_api` / `host_native` | **最快上手 / 免运维 GPU**：直接调用生图/生视频云端大模型 HTTP API（如 Gemini/Imagen、Veo、Flux API、Kling、Wan API 等），或委托宿主 Agent 内置多模态生成工具（如 `image-generator`） |
| **Colab GPU（可选）** | `colab_media` | `subprocess` | 复用本仓库既有 [colab-media-pipeline](./skills/colab-media-pipeline/SKILL.md)，适合开源可控模型与按需 Colab GPU 批产 |
| **Colab 3D 预演（可选）** | `colab_blender` | `subprocess` | 复用本仓库既有 [colab-blender-previs](./skills/colab-blender-previs/SKILL.md)，适合严格 3D 空间透视与 Depth Pass 引导 |
| **本地工具链（可选）** | `local_ffmpeg` / `local_comfyui` | `subprocess` / `http_api` | 本地音画剪辑、LUT 调色、Overlay 烧录或本地 GPU 渲染 |
| **离线联调（内置）** | `mock_media` | `in_process` | 纯 Python 标准库（`struct` + `zlib`）生成轻量合法占位 PNG 与标准 `.meta.json`，零成本支撑全链路开发测试（复杂镜头文字与联系表网格由 Web HTML/CSS 渲染） |

### 5.2 统一执行实例协议（`compile` → `authorize` → `run` → `sync`）

所有执行统一围绕 `work/runs/<run_id>/manifest.json` 运转，并**明确划分不可变编译快照与可变执行态**，彻底消除旧产物误接纳、重复并发编译与重复扣费：

1. **`manifest.json` 字段可变性分区**：
   | 分区 | 字段 | 写入规则 |
   | :--- | :--- | :--- |
   | **不可变编译快照** | `run_id`、`stage_id`、`adapter`、`execution_mode`、`items[].{unit_id, base_revision, target_revision, dependency_hash, input_hash, expected_artifacts[]}` | `compile` 写入后**永久不可修改** |
   | **一次冻结授权记录** | `budget_auth`（含唯一 `authorization_id`、授权时间、本轮允许单元范围/后端/模型及最大生成次数额度） | 编译时为 `null`（或继承同轮有效 `authorization_id`）；经 `authorize` 确认写入后冻结（零费用 `mock_media` 自动豁免） |
   | **可变执行状态** | `status`（`prepared` / `running` / `awaiting_host` / `succeeded` / `partial_succeeded` / `failed` / `unknown` / `cancelled`）及每个 `items[]` 独立的 `{item_status, job_ref, registered_outputs[], synced, error}` | 仅允许按合法运行态流转在项目写锁内原子更新 |

2. **执行互斥、授权继承与版本防冲突约束**：
   * **单单元活跃互斥（持续至 `sync` 发布）**：同一 `unit_id` 不得同时存在两个未完成发布的执行资格——包括 `prepared` / `running` / `awaiting_host` / `unknown` 状态，以及 `succeeded` / `partial_succeeded` 中**尚未 `sync`（`synced == false`）的成功 item**；若上次 `prepared` 尚未执行，须先 `cancel-run`（置为 `cancelled`）才允许重新 `compile`。`compile` 的互斥检查与清单创建、`run` 的状态检查与资格占用必须在同一项目写锁内原子完成。
   * **禁止重复启动与整轮授权继承**：`run` 必须校验 `manifest.status == "prepared"` 且具备有效授权；初次生成与其 Critic 自动重试产生的新 `run_id` 共享同一 `authorization_id` 与累计消耗（仅在原授权单元范围、后端、模型及剩余额度内允许继承）。每次实际提交前在项目写锁内检查并扣减授权额度，结果落入 `unknown` 的调用**不得自动返还额度**；人工发起新一轮返工或超出原授权范围时须重新确认。

3. **标准接口流程**：
   * **`compile(project_dir, stage_id, unit_ids)`**：
     * **未处理素材自动刹车检查**：在项目写锁内先检查 `work/intake.json` 是否非空（存在尚未移交合并的新上传素材）；若非空则直接拦截并提示先完成素材导入与影响确认，绝不带着漏掉新素材的旧设定发起生成。
     * 仅筛选当前活跃阶段中状态为 `pending` / `rework` / `critic_retry` 且无活跃/未同步运行资格的单元（已 `locked` 单元自动跳过）。
     * 校验所有参考输入路径均严格落在 `<project-dir>` 内部且文件存在，固化每个单元的 `base_revision`、`target_revision = base_revision + 1`、`dependency_hash` 与 `input_hash`，写入 `manifest.json`（`status: "prepared"`）及后端原生任务文件，返回**本轮成本确认摘要**。
   * **`authorize(project_dir, run_id, budget_auth)`**：
     * 在用户确认成本预览后冻结写入带唯一 `authorization_id` 的 `manifest.budget_auth`（免费离线 `mock_media` 自动标记免付费授权）。
   * **`run(project_dir, run_id, dry_run=False)`**：
     * 非 `dry_run` 发起真实执行前同样检查 `work/intake.json` 是否非空；若存在未处理新素材则自动暂停拦截并提示先导入确认，避免浪费 API/GPU 额度。
     * `dry_run=True` 时仅打印执行计划与预估消耗，不修改运行态也不产生真实调用。
     * `http_api` / `subprocess` / `in_process` 模式：在项目写锁内扣减授权额度、将 `manifest.status` 置为 `running` 并递增涉及单元的 `dispatch_count`，将产物写入 `work/runs/<run_id>/raw/`，按每个 item 更新 `item_status` 与 `job_ref`；若已发起付费调用但网络中断无法确认结果，对应 item 与 run 置为 `unknown`（**严禁自动重发且不返还额度**，支持查询外部 `job_ref` 恢复，否则交由人工确认）。
     * **`host_native`（宿主内置生成工具委托模式）**：
       * `run()` 在项目写锁内扣减授权额度、将 `manifest.status` 与各待办 `item_status` 置为 `awaiting_host` 并递增 `dispatch_count`（以委托发出的时点计为一次实际调用尝试），返回标准化委托清单；
       * 宿主 Agent 调用内置工具后，通过 `studio_cli.py register-output --run-id <run_id> --unit-id <uid> --artifact-id <aid> --file <path>` 校验任务归属与预期产物后登记到 `work/runs/<run_id>/raw/`（同结果重复登记幂等返回，冲突覆写拒绝；不暴露的 `seed`/`model` 允许写 `null`，**严禁编造**）；
       * 当某单元全部预期产物登记完成，该 `item_status` 置为 `succeeded`；所有 items 均终结后，`manifest.status` 置为 `succeeded`（全成）或 `partial_succeeded` / `failed`；若宿主进程中断且已交付的 `awaiting_host` item 无法确认是否已调用成功，恢复时必须置为 `unknown` 并禁止自动重发。
   * **`sync(project_dir, run_id)`**：
     * **仅验收指定 `run_id` 的 `manifest.json` 中 `item_status == "succeeded"` 的预期产物**（V1 支持部分同步：仅发布验证成功的单元，失败或未知项保留原版本），绝不盲目扫描 `outputs/` 全局目录；逐一核对文件非空与元数据完整性。
     * **幂等优先于版本冲突检查**：先检查该 item 是否已发布（`synced == true`），若是则直接幂等返回，不递增版本号也不误报版本冲突；未发布时再校验 `item.base_revision == unit.current_revision`，若晚于新版本返回则仅归档至 `outputs/<unit_id>/archived_<run_id>/`，**严禁覆盖当前已发布版本**。
     * 校验通过后发布至 `outputs/<unit_id>/vNNN/`（保留 `raw.meta.json` 并写出标准化 `meta.json`），将 item 标记 `synced = true`，原子更新 `project.json` 中的 `artifacts[]`、`current_revision`、`published_count += 1`，清空上一版的 `exempted_dependency_hash` 与 `pre_stale_status`。
     * **在途上游变更检测**：发布先将单元置为 `generated`，随即比对当前实时 `dependency_hash` 与 `manifest` 固化的 `dependency_hash`；若不一致，则按第 7.1 节标准路径立即从 `generated` 转入 `stale`（`pre_stale_status = "generated"`，`lineage.dependency_hash_used` 真实记录旧快照哈希）。

### 5.3 标准化元数据与凭据安全规范
* **标准 `meta.json` 字段**：`id`、`run_id`、`revision`、`adapter`、`provider`、`model`（可为 `null`）、`seed`（可为 `null`）、`prompt`（非生成类适配器可为 `null`）、`full_prompt`（可为 `null`，保留引擎追加后缀）、`requested`、`resolved`、`inputs`、`artifacts[]`（多产物清单，含 `id`/`role`/`path`/`media_type`/`sha256`）、`generated_at`（后端未提供时为 `null`）、`synced_at`。
* **凭据生命周期安全**：`project.json` 仅保存环境变量引用（如 `api_key_env: "GEMINI_API_KEY"`），严禁明文密钥落盘；执行时实时从环境读取，编译清单、元数据、异常日志与 Web 响应一律禁止出现密钥或含凭据的 URL；切换外部后端前向用户明确告知参考素材将发送至哪个服务提供方。

### 5.4 附录：`colab_media` 适配器与现有仓库引擎对齐规范
经对照验证 [run_colab.py](./skills/colab-media-pipeline/scripts/run_colab.py)、[render_images.py](./skills/colab-media-pipeline/templates/render_images.py) 与 [render_image_edit.py](./skills/colab-media-pipeline/templates/render_image_edit.py)，`colab_media` 适配器必须严格遵守以下接口约定：
1. **能力 → 已注册脚本标识 → 任务数组映射**：
   | 通用能力 | 已注册 `script_id` | 对应冻结模板 | `tasks.json` 数组键 | 备注 |
   | :--- | :--- | :--- | :--- | :--- |
   | `image_generation` | `render_images` | `render_images.py` | `images` | 纯文生图；忽略参考图字段 |
   | `single_image_edit` | `render_image_edit` | `render_image_edit.py` | `images` | 仅传 `image` 单参考图编辑（V1 产品广告默认） |
   | `person_swap_edit` | `render_image_edit` | `render_image_edit.py` | `images` | `image` + `ref_image`/`ref_images`（当前模板双参考模式硬编码了人物替换提示词，**不可直接用于商品双图替换**；需多图商品替换时须在初始化阶段准备对应受信任模板并冻结） |
   | `video_generation` | `render_videos` | `render_videos.py` | `videos` | 当前模板仅消费 `job["image"]` 执行 I2V；V2V 需后续专用引擎模板 |
2. **分批与绝对路径规则**：
   * 同阶段若混合多种脚本能力，按 `script_id` 拆分为独立批次任务文件（如 `work/runs/<run_id>/tasks.render_images.json`、`tasks.render_image_edit.json`），且同一 Colab 会话内**严格串行**执行（因远端固定复用 `/content/tasks.json` 与 `/content/pipeline_run/`）。
   * 实测 `run_colab.py` 中 `--tasks` / `--script` / `--requirements` 相对 `--project-dir` 解析，而 `--output-dir` **相对调用进程 CWD 解析**；因此适配器调用 `run_colab.py` 时，**`--project-dir`、`--script`、`--tasks`、`--requirements`、`--output-dir` 全部必须传绝对路径**，且 `--output-dir` 指向 `work/runs/<run_id>/raw/<batch>`，每个任务显式写入 `overwrite: true` 以杜绝旧同名文件跳过。
   * 任务内的参考素材路径保持相对 `<project-dir>`，并在编译阶段通过 `Path.resolve().is_relative_to(project_root)` 校验其归属。
3. **冻结引擎信任边界与一次性初始化**：
   * 项目级冻结引擎与 `requirements.txt` 统一由受信任的 `colab_media` 适配器托管于 `work/engines/` 目录；`engine_profiles.*.options.script_id` 仅为已注册标识符，**严禁将项目配置解析为任意外部脚本路径**。
   * 首次初始化时，适配器从受信任模板复制生成项目级副本，检测 `MODEL_ID` 是否仍为占位符及门控模型是否需要本地 `HF_TOKEN`，经成本确认执行 1 张冒烟测试后冻结，同时将脚本与 `requirements.txt` 的 SHA-256 写入 `engine_fingerprint` 与 `requirements_fingerprint`；后续每次执行前强校验双指纹一致，若文件发生任何篡改或变更则拒绝执行并要求重新初始化确认。
4. **原始元数据标准化转换**：
   * 保留模板写出的原始 `.meta.json` 为 `raw.meta.json`，适配器补齐标准化 `meta.json`（映射 `model_id -> model`、补充 `adapter`/`provider`/`artifacts[]`/`synced_at`、保留 `full_prompt`、结合 `manifest.json` 还原 `inputs`）。
5. **Colab 容错、资源清理与 M2 兼容性检查**：
   * 继承既有策略：默认 `--gpu l4`（24GB）；突发仅用标准 `--gpu a100`（40GB，**严禁 `--high-mem`**），503 重试后自动回退 L4，永不回退 T4；长耗时渲染通过 `run_colab.py` 后台进程 + 短轮询防断连。
   * 会话生命周期：只要未传 `--keep`，即使带 `--reuse-session`，`run_colab.py` 结束时也会自动停止会话；仅显式开启 `--keep` 时才保留热机，由会话所有者负责最终释放。
   * **M2 接入前兼容性检查项**：核查 [run_colab.py](./skills/colab-media-pipeline/scripts/run_colab.py) 中远端临时 `/content/pipeline_run/env.json` 传递、启动后台任务时的 `net_retries=3`（区分可安全重试的轮询查询与可能重复触发渲染的启动请求）以及代理 URL 日志脱敏，确保与第 5.3 节安全与防重发约束对齐（不影响 M1 离线开发）。

---

## 6. 外行零门槛交互与被动本地 Web 预览面板

### 6.1 双入口互通与权威反馈流
1. **启动与素材接入**：用户在聊天框用大白话提需求 → 总控代理调用 `studio_cli.py init` 建项并启动 `studio_cli.py serve`，返回带会话令牌的本地地址 → 用户在网页拖拽上传参考素材并写下备注（写入 `refs/` 与 `work/intake.json`），也可直接在聊天中发图。
2. **专家拆解、未处理素材自动刹车与 Gate 审批**：总控代理通过 CLI 将 `work/intake.json` 原子移交至 `work/intake_snapshots/` 后交专家解码，并原子提交至 `assets_bible.json` / `project.json`。在进入 Gate 审阅或发起 `compile / run`（含自动重试）前，若检测到 `work/intake.json` 又有新上传素材，系统自动刹车暂停向下推进，先将新素材移交合并并评估影响范围（不强杀已在途的付费云端任务，但阻止继续消耗下一批额度），确认无误后再通知用户刷新网页审阅。
3. **单一权威回聊机制**：用户在网页提交审批后，面板自动落盘不可变归档 `reviews/<review_id>.json` 并同步写入最新副本 `review.json`；页面上的「一键复制继续指令」仅生成带项目和审批标识的简短唤醒语（如：`已提交第 2 轮画面审核，请读取审批记录 rev_0002 并继续处理`），**审批内容始终以 `reviews/<review_id>.json` 为准**；若用户在聊天框额外追加新要求，总控将其登记为独立的新变更提案，绝不覆写历史审批。

### 6.2 四类领域无关通用视图（纯净外行视图 + 折叠专业详情）
本地被动面板通过读取 `domain.json` 当前阶段的 `ui_widget` 动态渲染，**默认完全隐藏 JSON 与专业黑话**，每张卡片提供可折叠的「专业详情」开关供进阶排障：
1. **`intake_upload`**：拖拽上传参考素材、标注素材角色与大白话说明、选择执行后端（直接生成模型 / Colab GPU / 离线演练）。
2. **`plan_cards`**：按 `groups[]` 分组呈现通俗方案卡片（`summary_plain` + 绑定参考缩略图），支持逐项勾选“认可 / 需修改”与大白话批注。
3. **`gallery_review`**：对比原始参考图与最新产物（按 `media_type` 自动选择图片/视频/音频预览，未知或文档/3D 原始类型自动降级为文本/表格/文件清单与下载入口，3D 领域由适配器附带预览图）；展示 Critic 绿灯/红灯通俗提示与黄色 `stale` 过期徽章；提供「锁定通过（Lock）」「打回重做（Rework）」「保留旧版（Accept Stale）」与快捷问题标签。
4. **`delivery_view`**：展示最终交付产物列表、播放器/下载链接与定向返工入口。

### 6.3 本地 Web 服务生命周期与安全边界（Milestone 1 必验）
* **生命周期管理**：`studio_cli.py serve` 默认绑定 `127.0.0.1:0`（系统分配空闲端口），每项目独立实例，将 `{pid, port, token, started_at}` 写入 `work/server.json`；同项目重复启动自动检测并复用存活实例；提供 `serve --status` / `serve --stop` 及默认空闲超时自动退出（如 60 分钟无请求自动退出），防止僵尸进程残留。
* **本地安全边界**：
  1. 静态文件访问仅限当前项目的 `refs/`、`outputs/` 以及受控的已登记 `deliverables/` 下载入口（严禁暴露整个项目根目录或 `work/`/`project.json` 原始路径），所有路径经 `Path.resolve()` 规范化后采用目录包含判断（`resolved.is_relative_to(allowed_dir)`，严禁字符串前缀匹配）。
  2. 上传文件由服务端生成随机安全文件名（杜绝路径穿越与覆盖），限制单文件大小、请求体上限与允许 MIME 类型。
  3. 所有写接口（上传、提交审批）必须校验 `Host`、`Origin` 以及单实例随机 `X-Studio-Token`。
  4. 所有用户批注与模型输出在前端严格按纯文本渲染（禁止 `innerHTML` 拼接），杜绝 XSS。
  5. Web 服务严格只读展示 + 写入受控的 `refs/`、`work/intake.json`、`review.json`/`reviews/`，**严禁暴露任何执行 CLI、Adapter 或加载领域 Python 代码的接口**。

---

## 7. 状态机、精确标脏、自动 Critic 与成本护栏

### 7.1 单元状态机（单一事实来源）

彻底移除冗余的 `locked` 布尔字段，`unit.status` 为唯一真相；运行态枚举（见第 5.2 节 `manifest.json` 定义）严格归属 `work/runs/<run_id>/manifest.json`。所有非法转换一律由 `state_machine.py` 拒绝：

| 当前状态 | 触发事件 | 目标状态 | 关键约束与副作用 |
| :--- | :--- | :--- | :--- |
| `plan_draft` | Gate 1 方案审批通过（`approve_plan`） | `pending` | 绑定 `base_project_revision`（尚无产物时 `artifact_revision` 缺省）；**绝不提前锁定未生成产物** |
| `pending` / `rework` / `critic_retry` | 指定 `run_id` `sync` 发布成功 | `generated` | 发布 `vNNN`，更新 `current_revision` 与 `published_count += 1`，清空上一版 `exempted_dependency_hash` 与 `pre_stale_status`；若同步时检测到在途 `dependency_hash` 已变化，随即立即执行下方 `generated → stale` 转换（`pre_stale_status = "generated"`） |
| `generated` | 当前阶段未启用 Critic | `awaiting_human` | 直接进入 Gate 人工审阅 |
| `generated` | Critic 判定通过 | `critic_passed` | 进入 Gate 人工审阅（绿灯） |
| `generated` | Critic 判定失败、`retryable=true` 且 `auto_retry_count < max_auto_retries` | `critic_retry` | `auto_retry_count += 1`，在本轮已授权预算内自动更换参数/seed 重跑 |
| `generated` | Critic 判定失败且（`retryable=false` 或重试耗尽或无法完成质检） | `needs_human` | 停止自动重试，进入 Gate 人工审阅（标红） |
| `awaiting_human` / `critic_passed` / `needs_human` | 人工审批 `lock` | `locked` | 必须校验 `artifact_revision == current_revision` |
| `awaiting_human` / `critic_passed` / `needs_human` / `locked` | 人工审批 `rework` | `rework` | 重置 `auto_retry_count = 0`，记录反馈引用 |
| `generated` / `awaiting_human` / `critic_passed` / `needs_human` / `locked` / `critic_retry` | 业务 `dependency_hash` 发生变化（且 `!= exempted_dependency_hash`） | `stale` | 仅当当前尚未处于 `stale` 时保存 `pre_stale_status`（再次漂移不覆盖首次值）；`critic_retry` 标脏后立即暂停自动重试，待人工确认 |
| `stale` | 用户确认重跑（`rework`） | `rework` | 重置 `auto_retry_count = 0` |
| `stale` | 用户明确保留旧结果（`accept_stale`） | 恢复 `pre_stale_status` | 写入 `exempted_dependency_hash = 当前新 dependency_hash`，**保留真实历史 `dependency_hash_used` 与 `input_hash_used` 不伪造谱系**（在途标脏恢复至 `generated` 后继续正常质检与审批） |

**阶段推进、幂等顺序与重开规则**：
* **`apply-review` 校验顺序**：先检查 `review_id in applied_review_ids`（命中则直接幂等返回原结果），再校验 `base_project_revision == project_revision` 与产物版本匹配（不匹配则拒绝并提示刷新）。
* `gate_kind == "plan_approval"`（如 Gate 1）：通过后将对应单元由 `plan_draft` 置为 `pending`，允许进入生产编译。
* `gate_kind == "artifact_lock"`（如 Gate 2）：仅当该阶段所有必需单元均为 `locked` 且无任何 `stale` 单元时，该阶段才标记 `approved` 并允许推进下一阶段。
* **已批准阶段重新激活规则**：已 `approved` 阶段内任一必需单元转为 `rework` 或 `stale` 时，该阶段自动撤销 `approved` 状态恢复为 `awaiting_review` / `in_progress`；若项目已完成或 `current_stage_id` 位于其下游，则自动重新激活最早需要处理的阶段；依赖该单元结果的下游已生成产物按 `depends_on` 标为 `stale`，未经人工确认不得自动重跑。

### 7.2 双指纹分离：业务依赖指纹（`dependency_hash`）vs 执行输入指纹（`input_hash`）
为同时满足**精准标脏**与**后端热切换不误伤已锁版产物（T16）**，将指纹拆分为两层：
```text
dependency_hash = SHA256(
    引用的 assets_bible.global_sections 内容
  + 引用的 assets_bible.subjects 定义
  + 引用的 refs/* 文件真实字节 SHA-256
  + 所属 group.spec_pro
  + 本单元 unit.spec_pro
  + depends_on 引用的上游产物版本与文件 SHA-256
)

input_hash = SHA256(
    dependency_hash
  + 当前 capability 对应 engine_profile 生效参数
  + engine_fingerprint & requirements_fingerprint (如适用)
)
```
* **`mark-stale` 仅比对 `dependency_hash`**：修改未被引用的主体 → 零单元标脏；同路径替换参考图内容 → 引用单元精准标脏；切换 `engine_profiles`（如 `direct_model → colab_media`）→ **已锁版产物保持原样不标脏**，仅后续新执行/返工使用新后端。
* **`input_hash` 写入 `manifest.json` 与 `lineage`**：完整保留复现与审计证据；用户如希望按新引擎重绘已锁版单元，显式标记 `rework` 即可。
* **排除无关噪声**：项目名称、审批时间戳、`summary_plain` 与运行日志均不参与两类哈希计算。

### 7.3 自动 Critic 与整轮成本授权门禁
* **计数语义明确**：`dispatch_count` 记录该单元累计实际提交执行的次数，`published_count` 记录累计成功发布版本的次数，`auto_retry_count` 仅记录当前人工返工轮次内的自动重试次数。默认 `max_auto_retries = 2`（每轮单单元最多 `1 次初次生成 + 2 次自动重试 = 3 次`）。
* **整轮预算授权与重试继承**：在触发任何付费 API 或云端 GPU 前，总控先执行 `compile` + `run --dry-run`，一次性向用户确认**本轮授权范围**（待执行单元数、所选后端与模型、含重试上限的最坏生成次数、预计花费上限），经用户同意后通过 `studio_cli.py authorize` 写入带唯一 `authorization_id` 的 `manifest.budget_auth`。授权内 Critic 对 `retryable=true` 的质量缺陷自动重试产生的新 `run_id` 共享同一 `authorization_id` 并按实际提交扣减剩余额度（`unknown` 不返还额度），不再反复打断用户；一旦超出预算上限、遇到 `retryable=false`（鉴权/安全拦截/缺失输入）或 `unknown` 状态，立即停机转人工。

---

## 8. 首个参考领域包（`film-commercial`）与多领域演进蓝图

### 8.1 V1 首个参考领域包：`film-commercial`（至 Gate 2）
* **M1（底座验证版）**：提前交付最小可运行 `domains/film-commercial/domain.json`（使用 `mock_media` 与模拟 Critic 结果驱动全状态机，避免 M1/M2 依赖倒置），同步配备一个极简非图片测试领域夹具 `tests/fixtures/domains/report-brief/` 验证底座零影视硬编码。
* **M2（真实专家与多后端版）**：补齐完整 `validator.py` 与 3 个专业专家 Skill：
  * `skills/film-commercial-director/SKILL.md`：卖点拆解（USP）、黄金 3 秒视觉钩子、15–30s 强节奏切分、Packshot 定版；**红线：严禁让模型渲染小号营销文字或变形 Logo**，剥离至 `ext.commercial.overlay`。
  * `skills/film-art-director/SKILL.md`：参考图视觉解码（提取构图、材质、光比、色板与主体几何约束）、沉淀 `assets_bible.json` 与场次光影基调。
  * `skills/film-cinematographer/SKILL.md`：焦段（24/50/85/100mm 微距）、景深、布光法、材质微瑕；自动选择 `image_generation` 或 `single_image_edit` 并填充参考槽位。

### 8.2 影视与动画全流程演进（Milestone 3）
* **激活视频与后期阶段**：以显式跨阶段依赖 `depends_on: [{unit_id: "shot_01_kf", artifact_id: "primary"}]` 连接首帧与动态镜头，交付 `film-motion-director`（物理运镜/`frame_bucket` 对齐）、`film-sound-designer`（`audio_first` / `video_first` 时长对齐）、`film-post-editor` 与 `adapters/local_ffmpeg.py`（剪辑、LUT 调色、响度归一化与 `ext.commercial.overlay` 图文烧录）。
* **剧情短片领域包（`domains/film-narrative/`）**：复用上述基础专家 Skill，仅新增 `film-narrative-director`（180° 轴线、`eyeline_direction`、`state_carryover`），专属字段隔离在 `ext.narrative`。
* **3D 灰模预演（路线 B）**：新增 `film-previs-layout` Skill 与 `adapters/colab_blender.py`，其多产物输出（`animatic.mp4`、`first_frame.png`、`last_frame.png`、`depth.mp4`）原生落入通用 `artifacts[]` 清单供下游引用。

### 8.3 跨领域扩展边界与适用条件
底座的“零代码改动接入新领域”**适用于所有可分解为「素材输入 → 方案确认 → 单元批产与多产物预览 → 交付验收」的标准工作流**（对非媒体产物自动降级为文本/表格/文件下载清单；3D 资产由适配器附带预览图即可在通用画廊中审批）。若未来某领域需要专用浏览器交互式编辑器（例如 WebGL 实时 3D 检视器或时间轴多轨剪辑器），属于超出 4 类基础视图的专业前端扩展，不在当前底座承诺范围内。

| 未来领域包 | `groups[]` 含义 | `units[]` 含义 | 复用底座与基础视图条件 | 只需新增的部分 |
| :--- | :--- | :--- | :--- | :--- |
| **动画角色与番剧** (`animation-series`) | 集数 / 场次 | 角色三视图、表情表、原画、镜头 | 复用状态机、标脏、4 视图及图像/视频适配器 | 动画编剧/人设/原画 Skills + `domain.json` |
| **游戏美术与 3D 资产** (`game-asset-3d`) | 阵营 / 关卡 | 概念图 → 三视图 → 3D 网格+贴图多产物包 | 适配器生成预览图后即可在通用画廊审批与下载 | 游戏美术/规范 Skills + 3D 生成适配器 |
| **电商视觉与海报** (`ecommerce-campaign`) | 推广渠道组 | 主图、详情页模块、Banner 变体 | 直接复用底座、Web 面板与生图/合成适配器 | 电商策划/排版 Skills + `domain.json` |
| **结构化报告/方案** (`report-brief`) | 章节分组 | 章节草稿、图表与汇总文档 | 通过文本/文件卡片视图直接审批 | 领域研究/写作 Skills + 文本/导出适配器 |

---

## 9. 分阶段实施路线图、验收矩阵与非目标

### 9.1 修订后的分阶段路线图

#### Milestone 1 — 通用微内核底座、被动 Web 面板与离线正确性闭环
* **交付物**：
  1. `skills/studio-orchestrator/`：总控 `SKILL.md`、纯 Python 标准库 CLI（`init` / `validate` / `commit` / `compile` / `authorize` / `run` / `cancel-run` / `register-output` / `sync` / `apply-review` / `mark-stale` / `serve`）、内置 4 类基础视图的被动 Web 面板（含完整安全边界、受控交付物下载与生命周期管理）。
  2. `adapters/base.py` 与 `adapters/mock_media.py`（纯标准库生成轻量占位 PNG 或 `text/markdown` 文本产物与标准元数据）。
  3. 最小可运行领域包 `domains/film-commercial/domain.json`（M1 Mock 驱动版）+ 极简非图片测试领域夹具 `tests/fixtures/domains/report-brief/`（产出真实 `text/markdown` 文本产物以真实验证 T15）。
  4. 确定性单元测试与离线端到端验收套件（使用确定性模拟 Critic 结果驱动真实状态机，**不依赖真实多模态模型或 GPU**）。

#### Milestone 2 — 首个真实领域包与多后端实测验证
按以下内部顺序推进：
1. 完善 `domains/film-commercial/`（`validator.py`）与 3 个影视专家 Skill（`film-commercial-director` / `film-art-director` / `film-cinematographer`）。
2. 在 `adapters/direct_model.py` 中先接入 **1 个真实 HTTP 生图模型提供方**，并验证 **`host_native` 宿主内置生成委托**。
3. 交付 `adapters/colab_media.py`（含冻结引擎一次性初始化、绝对路径分批调用与 `.meta.json` 标准化）。
4. 使用真实产品参考图完成端到端跑片：跨后端热切换（已锁版产物保持不变）、单镜精准返工与 Gate 2 验收。

#### Milestone 3 — 影视全流程完整闭环
激活 `film-commercial` 视频/音频/后期合成阶段，交付 `film-motion-director`、`film-sound-designer`、`film-post-editor`、`adapters/local_ffmpeg.py`，并扩展 `domains/film-narrative/` 与路线 B `film-previs-layout`。

#### Milestone 4 — 跨领域横向扩展
接入动画设定或游戏资产等第二个真实异构领域包，实战验证通用底座的长期扩展能力。

### 9.2 核心验收测试矩阵（T01–T24）

| 编号 | 验收场景 | 必须满足的结果 | 所属里程碑 |
| :--- | :--- | :--- | :--- |
| **T01** | 同一 `review_id` 连续两次执行 `apply-review` | 幂等检查优先于过期版本检查，仅发生一次状态变更 | M1 |
| **T02** | 旧浏览器标签页提交已更新产物的审批 | 校验版本不匹配并拒绝过期审批 | M1 |
| **T03** | 5 个单元全部 `locked`，仅将 1 个标记 `rework` | `compile` 仅包含并执行该 1 个单元 | M1 |
| **T04** | 修改 `assets_bible.json` 中未被引用的主体 | 0 个单元被标脏 | M1 |
| **T05** | 修改被 2 个单元引用的主体定义 | 仅该 2 个单元变为 `stale` | M1 |
| **T06** | 同路径替换 `refs/` 下参考图文件内容 | 引用该文件的所有单元精准变为 `stale` | M1 |
| **T07** | 执行进行中上游依赖发生变更 | `sync` 先发布进入 `generated` 再转 `stale`（`pre_stale_status="generated"`），真实保留旧 `dependency_hash_used` | M1 |
| **T08** | 注入确定性 Critic 连续失败（`retryable=true`） | 1 次初次生成 + 2 次自动重试后自动转 `needs_human` 停止 | M1 |
| **T09** | 已存在旧版产物 `v001`，新执行失败 | `sync` 拒绝推进版本，不得将旧产物认定为本次成功 | M1 |
| **T10** | 对同一 `run_id` 重复执行 `sync` | 幂等不产生重复版本号 `v002` | M1 |
| **T11** | `host_native` 或付费调用中断进入 `unknown` | 恢复时禁止盲目自动重发付费请求 | M1 / M2 |
| **T12** | 同阶段混合 `image_generation` 与 `single_image_edit` | `colab_media` 按脚本拆分为两个独立串行批次且全用绝对路径 | M2 |
| **T13** | 两个项目同时启动 `studio_cli.py serve` | 动态端口、素材目录、Token 与审批互不串扰 | M1 |
| **T14** | Web 访问项目外路径或无 Token/非法 Origin 写请求 | 采用 `is_relative_to()` 边界检查一律拒绝（403/400） | M1 |
| **T15** | 加载非图片测试领域 `report-brief` 产出 `text/markdown` 并完成审批 | 无需修改底座 CLI 或前端代码即可完整运行 | M1 |
| **T16** | 锁定部分单元后将后端从 `direct_model` 切换为 `colab_media` | `mark-stale` 仅比对 `dependency_hash`，已锁版单元不标脏且保留原谱系 | M2 |
| **T17** | 用户对 `stale` 单元选择 `accept_stale` 保留旧版 | 恢复 `pre_stale_status` 并记录 `exempted_dependency_hash`，再次 `mark-stale` 不重复标脏 | M1 |
| **T18** | Gate 1 方案审批通过（`approve_plan`） | 单元由 `plan_draft` 转为 `pending`，下游生产阶段可正常编译 | M1 |
| **T19** | 同一单元连续两次 `compile`、成功未 `sync` 时再 `compile`，或对已提交运行重复 `run` | 项目写锁内互斥拦截（含未 `sync` 成功 item），不产生重复活跃执行与重复费用；须 `cancel-run` 或 `sync` 后方可再次编译 | M1 |
| **T20** | 旧执行结果晚于更新版本返回并执行 `sync` | 因 `base_revision != current_revision` 仅历史归档，绝不覆盖当前版本 | M1 |
| **T21** | 在途标脏（T07）后用户执行 `accept_stale` | 合法恢复为 `generated` 并继续正常质检与人工审批 | M1 |
| **T22** | Gate 2 已 `approved` 后用户发起单镜返工 | 阶段自动重新激活，仅返工指定单元，下游依赖标 `stale` 不自动重跑 | M1 |
| **T23** | Agent 正在解码素材期间用户继续在网页上传新素材 | `intake.json` 原子移交至快照后新上传进入新文件，不丢失也不被提前归档 | M1 |
| **T24** | `work/intake.json` 存在未处理新素材时执行 `compile` 或 `run` | CLI 自动刹车拦截并提示先导入确认，绝不带着遗漏素材继续消费额度 | M1 |

### 9.3 V1 明确推迟的非目标（Non-Goals / YAGNI）
以下能力明确排除在 V1 范围之外，避免过度工程化：
* 通用 DAG 并发调度引擎（V1 采用线性阶段 + 显式 `depends_on` 依赖引用）。
* 自研 Agent Runtime、LLM API 网关或多 Agent 消息总线。
* 通用工作流脚本 DSL 或动态规则解释器。
* 数据库、消息队列、分布式 Worker 集群。
* WebSocket 实时推送、动态前端插件系统或浏览器原生 3D/多轨视频编辑器。
* 全厂商模型能力自动发现（V1 先实装 1 个真实 HTTP 模型提供方 + 宿主委托 + Colab 适配器）。
