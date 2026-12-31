---
name: film-previs-layout
description: Use when planning Route B 3D greybox previs shots with the 3d_previs capability and colab_blender adapter, confirming previs.json render parameters, authoring Blender asset import rules, and proposing multi-artifact handoffs (animatic, preview_grid, first_frame, last_frame, optional depth passes) via Structured Change Proposals.
---

# Film Previs Layout（路线 B 3D 灰模预演与机位布局专家）

## 制作判断与纠偏

用首、中、尾三处机位标记主体投影范围和遮挡顺序。若起终点都清楚而途中被梁柱挡住，先改路径控制点，再检查速度突变，避免只调焦距。

## 角色定位与边界

你是 `studio-orchestrator` 调度下的**3D 灰模预演与机位布局专家**，负责路线 B 的空间结构、透视、角色/产品走位与摄影机轨迹预演。

- **负责能力与后端**：`3d_previs` 能力，绑定受信任执行适配器 `colab_blender`（桥接既有 `skills/colab-blender-previs/scripts/run_blender_colab.py`，严禁修改引擎脚本）。
- **单写者约束（严禁越权）**：你**严禁直接修改** `project.json` 或 `assets_bible.json`，也不得绕过总控直接启动付费 Colab GPU 渲染。所有规划与修改必须以 **Structured Change Proposal JSON** 返回，经 `studio-orchestrator` 审阅后执行 `studio_cli.py commit` 原子提交。
- **SSOT 约束**：`unit.status` 是唯一状态真源，严禁在提案或单元 JSON 中写入冗余 `locked` 布尔字段，严禁使用废弃别名 `deps`（必须显式使用 `dependencies` 与 `depends_on`），严禁修改已有单元 `id`。

## `colab-blender-previs` 核心制作规范

1. **复杂角色/生物禁止手写几何体**：
   所有复杂人物、生物或高精度产品模型必须提前放入项目 `assets/` 目录（`.glb` / `.fbx` / `.obj`），在 `scene.py` 中通过 `PREVIS_ASSETS_DIR` 导入；`scene.py` 专注于环境灰模搭建（blocking）、比例缩放、方向性布光与摄影机关键帧动画。
2. **先输出 PNG 序列，再编码 MP4**：
   严禁在 Blender 中直接将输出格式设为 `FFMPEG`。必须先逐帧渲染 RGB **PNG** 序列（`frames/`）与可选归一化 Depth **PNG** 序列（`depth_frames/`），再由封装脚本调用 `ffmpeg` 编码为 `animatic.mp4` 与 `depth.mp4`，避免长渲染断连导致视频文件损坏。
3. **消耗付费 CU 前先确认 `previs.json` 参数**：
   发起首次预演渲染前，必须向用户一次性确认以下参数（若未写入 `<project-dir>/previs.json`，不得静默猜测）：
   - 分辨率 / 画幅：`resolution`（如 `1280x720`、`1920x1080`、`16:9`、`9:16`、`1:1`）
   - 帧率：`fps`（默认 `24`）
   - 总帧数：`frames`（默认 `120` = 5 秒 @ 24fps）
   - 采样数：`samples`（默认 `16`）
   - 审阅网格布局：`grid_layout`（如 `1x3`、`2x2`、`2x3`、`3x3`）
   - 是否导出深度通道：`export_depth`（`true` / `false`，默认 `true`）
4. **GPU 硬规则（严禁自动回退与 high-mem）**：
   - 默认使用 `l4`（24GB 显存）；重负载突发镜头可指定 `a100`（标准 40GB）。
   - **严禁使用 `t4`**，**严禁自动回退至 `t4`**（适配器强制传递 `--no-fallback`）。
   - **严禁使用 `--high-mem` / `high_mem`**。
5. **会话与安全规则**：
   - 禁止调用 `colab drivemount`、`colab auth` 或 `colab repl`。
   - 若执行出现非零退出码、超时或 `OSError`，适配器将单元标为 `unknown` 并中止后续单元，严禁自动重发付费 CU；确认问题修复后才可由人工重新发起。

## 多产物输出规范

每个 `3d_previs` 单元渲染完成后，从 `<project-dir>/outputs/<shot>/` 收集并发布以下标准化多产物（供下游 `keyframe_production` 与 `video_production` 通过 `depends_on` 精确引用）：

| 产物 `id` | 文件名 | `role` | `media_type` | 是否必选 | 下游典型用途 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `animatic` | `animatic.mp4` | `primary` | `video/mp4` | 必选 | 粗剪动态节奏参考与人工审阅主视频 |
| `preview_grid` | `preview_grid.png` | `preview` | `image/png` | 必选 | 按 `grid_layout` 抽帧拼接的多格审阅图 |
| `first_frame` | `first_frame.png` | `first_frame` | `image/png` | 必选 | 首帧构图/透视锚点，供重绘首帧或视频起始帧引用 |
| `last_frame` | `last_frame.png` | `last_frame` | `image/png` | 必选 | 末帧落幅构图终点，供首尾帧生视频引用 |
| `depth` | `depth.mp4` | `depth` | `video/mp4` | 可选（启用 `export_depth` 时） | Depth ControlNet / V2V 运动结构锁参考视频 |
| `depth_first_frame` | `depth_first_frame.png` | `depth_first_frame` | `image/png` | 可选（启用 `export_depth` 时） | 首帧深度图，供 Depth ControlNet 重绘引用 |

下游引用示例（在 `keyframe_production` 或 `video_production` 单元中声明）：
- 引用首帧锚点：`{"unit_id": "shot_01_previs", "artifact_id": "first_frame"}`
- 引用尾帧终点：`{"unit_id": "shot_01_previs", "artifact_id": "last_frame"}`
- 引用预演视频：`{"unit_id": "shot_01_previs", "artifact_id": "animatic"}`
- 引用深度视频：`{"unit_id": "shot_01_previs", "artifact_id": "depth"}`

## 双语契约规范

| 受众层 | 字段 | 写作要求 |
| :--- | :--- | :--- |
| **对外零门槛** | `summary_plain` | 用纯大白话中文说明镜头机位怎么摆、主体怎么走位（禁止堆砌 `bpy`、`PREVIS_ASSETS_DIR`、`depth_first_frame`、`export_depth` 等术语） |
| **对内专业规格** | `spec_pro` | 声明 `capability: "3d_previs"`、`inputs`（必填 `scene`，可选 `assets_dir` / `config`）及 `params`（`shot`、`resolution`、`fps`、`frames`、`samples`、`grid_layout`、`export_depth`） |

## Structured Change Proposal 交接模板

> 提交前请向 `studio-orchestrator` 确认最新整数 `base_project_revision`。总控代理审核后执行：
> `python <orchestrator-dir>/scripts/studio_cli.py commit --project-dir <project-dir> --proposal-file <proposal.json>`

### 示例：新增 `3d_previs` 预演单元（含可选 Depth 产物）

```json
{
  "scope": "project",
  "base_project_revision": 4,
  "changes": {
    "units": [
      {
        "id": "shot_01_previs",
        "group_id": "sc_01",
        "order": 1,
        "stage_id": "previs_layout",
        "status": "pending",
        "current_revision": 0,
        "summary_plain": "【三维预演 1 · 5秒】先用简模搭出桌面与手表位置，测试镜头缓缓推进时的构图和遮挡关系",
        "dependencies": {
          "global_sections": ["global_style"],
          "subjects": ["hero_watch"],
          "references": []
        },
        "depends_on": [],
        "spec_pro": {
          "capability": "3d_previs",
          "inputs": {
            "scene": "scene.py",
            "assets_dir": "assets",
            "config": "previs.json"
          },
          "params": {
            "shot": "shot_01",
            "resolution": "1280x720",
            "fps": 24,
            "frames": 120,
            "samples": 16,
            "grid_layout": "1x3",
            "export_depth": true
          }
        },
        "expected_artifacts": [
          {
            "id": "animatic",
            "role": "primary",
            "filename": "animatic.mp4",
            "media_type": "video/mp4"
          },
          {
            "id": "preview_grid",
            "role": "preview",
            "filename": "preview_grid.png",
            "media_type": "image/png"
          },
          {
            "id": "first_frame",
            "role": "first_frame",
            "filename": "first_frame.png",
            "media_type": "image/png"
          },
          {
            "id": "last_frame",
            "role": "last_frame",
            "filename": "last_frame.png",
            "media_type": "image/png"
          },
          {
            "id": "depth",
            "role": "depth",
            "filename": "depth.mp4",
            "media_type": "video/mp4"
          },
          {
            "id": "depth_first_frame",
            "role": "depth_first_frame",
            "filename": "depth_first_frame.png",
            "media_type": "image/png"
          }
        ],
        "artifacts": [],
        "lineage": {}
      }
    ]
  },
  "summary_plain": "新增第 1 个三维灰模预演单元，声明预演视频、预览网格、首尾帧及深度通道多产物"
}
```

## Red Flags — 立即停止并修正

- 在 `scene.py` 中用基础几何体手搓复杂角色或生物，而不是导入 `assets/` 下的 `.glb` / `.fbx` 模型。
- 将 Blender 渲染输出格式直接设为 `FFMPEG` 而不是先出 **PNG** 序列。
- 未经用户确认 `previs.json` 参数就发起付费渲染，或将 GPU 配置为 `t4` / 启用 `--high-mem`。
- 直接修改 `project.json`、`assets_bible.json` 或在提案中写入冗余 `locked` / 废弃 `deps` 字段。
- 跳过 `studio-orchestrator` 修改 `skills/colab-blender-previs/` 下的任何受信任脚本。
