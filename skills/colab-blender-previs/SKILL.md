---
name: colab-blender-previs
description: Use when building 3D greybox/previs scenes with Blender Python (bpy) scripts, rendering animatic MP4s, configurable preview grids, and optional depth passes headlessly on Google Colab GPUs via the colab CLI, and iterating visually before AI video refinement (Google Flow, colab-media-pipeline, or other engines).
---

# Colab Blender Previs (3D 灰模预演 + Colab 无头渲染 + 视觉迭代闭环)

## Overview

Use **Blender (`bpy`)** as the **skeleton & director** (locking 3D space, perspective, character blocking, and camera trajectory) and **Google Colab GPUs** as the headless render farm.

This skill produces an **engine-agnostic handoff package** (`animatic.mp4`, `preview_grid.png`, `first_frame.png`, `last_frame.png`, plus optional `depth.mp4` and `depth_first_frame.png`) that feeds cleanly into downstream AI refinement (**Google Flow**, **`colab-media-pipeline`**, or future 3D/video engines like UE4).

**Core contrast with `colab-media-pipeline`:** Here, `scene.py` (`bpy`) is intentionally **iterative** (typically 3–5 visual review rounds), while the Colab runner and Blender render driver stay standardized.

## Agent-Driven Intake & Iteration Loop

Drive the workflow proactively so the user focuses on directing rather than CLI flags:

1. **Inspect project & active sessions first:** Check `<project-dir>` for `previs.json`, `scene.py`, `assets/`, and `outputs/`, and run `colab sessions`.
2. **Confirm configurable parameters before spending Compute Units (CU)** (ask concisely in one message whenever not already specified by the user or saved in `previs.json` — never silently assume):
   - **Resolution / aspect ratio:** Confirm target resolution (default `1280x720` / `16:9`; presets include `16:9`, `9:16`, `1:1`, `4:3`, `2.39:1`, `720p`, `1080p`, or custom `WxH`).
   - **Preview grid layout:** Confirm how `preview_grid.png` should sample frames for visual review (default `1x3` = First/Mid/Last; common alternatives: `2x2` for 4 frames, `2x3` for 6 frames, `3x3` for 9 frames, or any `ROWSxCOLS` up to 16 tiles).
   - **Shot duration, GPU & depth pass:** Confirm duration/FPS (default 5s @ 24fps = 120 frames), GPU tier (default **`l4`** 24GB; **`a100`** 40GB burst if needed, never auto-fallback to `t4`), and whether to export Depth Pass (enabled by default).
   - **Persist project defaults:** Once confirmed for a new project, save the user's choices into `<project-dir>/previs.json` (from `./templates/previs.example.json`) so subsequent rounds don't need repeated flags.
   - **Stray active session:** If `colab sessions` shows an active VM, ask whether to reuse (`--reuse-session`) or stop it first.
3. **Iterate fast with session reuse (3–5 rounds):**
   - **Round 1:** Run with `--keep` so the Colab VM installs Blender once and stays warm.
   - **Visual review:** Inspect `outputs/<shot>/preview_grid.png` (annotated per the configured `grid_layout`) for clipping, scale, framing, and camera motion.
   - **Rounds 2–N:** Edit `scene.py` and re-run with `--reuse-session --keep` (add `--skip-assets` when `assets/` didn't change) to skip Blender reinstall and asset re-upload.
4. **Finalize & stop VM:** Once the user approves the shot, stop the Colab VM (`--stop-only` or `colab stop -s <session>`) and confirm `colab sessions` is clean.

## Project Layout

```text
<project-dir>/
├── previs.json                    # OPTIONAL: project-level defaults (resolution, grid_layout, fps, gpu, depth)
├── scene.py                       # DYNAMIC: bpy script iterated by the agent (scene, assets, lights, camera)
├── assets/                        # Optional external 3D assets (.glb / .fbx / .obj / textures)
└── outputs/
    └── <shot-id>/
        ├── frames/                # PNG sequence (crash/disconnect safe)
        ├── depth_frames/          # Normalized 8-bit depth PNG sequence (when depth export is enabled)
        ├── animatic.mp4           # 5s greybox reference video
        ├── depth.mp4              # Depth reference video (for ControlNet / V2V motion lock)
        ├── preview_grid.png       # Configurable ROWSxCOLS preview grid (e.g. 1x3, 2x2, 2x3) for LLM visual review
        ├── first_frame.png        # Frame 1 RGB (for AI first-frame restyling / Google Flow)
        ├── last_frame.png         # Last frame RGB (for start/end-frame video generation)
        ├── depth_first_frame.png  # Frame 1 depth map (for Depth ControlNet restyling)
        └── render.meta.json       # Render metadata (Blender version, GPU, resolution, grid_layout, fps, timing)
```

Starter templates: `./templates/previs.example.json` and `./templates/scene.example.py`.

## Standard Execution Flow

```bash
# Round 1: Provision T4 (cheapest CU), custom resolution & 2x2 grid, keep VM warm for iteration
python <skill-dir>/scripts/run_blender_colab.py \
  --project-dir . --scene scene.py --shot shot_01 \
  --resolution 1280x720 --grid-layout 2x2 --gpu t4 --keep

# Rounds 2..N: Reuse warm VM (picks up previs.json defaults; CLI flags override any setting)
python <skill-dir>/scripts/run_blender_colab.py \
  --project-dir . --scene scene.py --shot shot_01 --reuse-session --skip-assets --keep

# Finalize: Stop the warm VM once the shot is approved
python <skill-dir>/scripts/run_blender_colab.py --session blender-previs --stop-only

# One-shot vertical 9:16 render with 2x3 preview grid on L4 (auto-stops VM in finally)
python <skill-dir>/scripts/run_blender_colab.py \
  --project-dir . --scene scene.py --shot shot_02 --resolution 9:16 --grid-layout 2x3 --gpu l4 --samples 24

# Preview exact commands without running
python <skill-dir>/scripts/run_blender_colab.py --project-dir . --dry-run
```

## Authoring Rules for `scene.py`

1. **Import complex characters/creatures — never hand-code them:** Put `.glb` / `.fbx` models (Mixamo, Tripo AI, BlenderKit) in `assets/` and load them via `os.environ["PREVIS_ASSETS_DIR"]`. Focus `scene.py` on environment blocking, scale/placement, directional lighting, and camera animation.
2. **Define `build_scene()` and let the driver render:** The bundled `templates/render_wrapper.py` configures Cycles GPU (CUDA + OpenImageDenoise), resolution, FPS, frame range, PNG sequence output, and the Compositor Depth Pass automatically before calling `bpy.ops.render.render(animation=True)`. (If a script renders frames into `PREVIS_FRAMES_DIR` itself, the driver detects them and avoids double rendering.)
3. **Never render directly to MP4 in Blender:** Always output **PNG sequences** first, then let the wrapper encode `animatic.mp4` and `depth.mp4` via `ffmpeg`. This prevents corrupt video files if a long Cycles render disconnects mid-way.
4. **Always set an active camera (`scene.camera`)** and keyframe its location/rotation (or `Track To` constraint) across `PREVIS_FRAME_START..PREVIS_FRAME_END`.

## GPU Strategy & Colab CLI Hard Rules

- **Default to `--gpu l4` (24GB):** Reliable VRAM & fast Cycles CUDA rendering; never automatically fall back to `t4`. Use `--gpu a100` (standard 40GB, never `--high-mem`) for heavy burst renders (retries on capacity refusal and falls back to `l4`).
- **No Google Drive mount needed:** Never call `colab drivemount` (requires interactive TTY and hangs). `run_blender_colab.py` uploads `scene.py` + `assets/` via `colab upload` and pulls `/content/outputs/<shot>` back locally as a zip.
- **Always `--timeout 0`:** `colab exec` defaults to a 30s timeout; `run_blender_colab.py` enforces `--timeout 0`.
- **Always clean up:** Without `--keep`, `run_blender_colab.py` always runs `colab stop -s <session>` in `finally`. When using `--keep` across iterations, always run `--stop-only` when done.

## Red Flags — STOP and Fix

- Hand-coding complex human/creature anatomy with primitive meshes instead of importing `.glb` / `.fbx` from `assets/`.
- Setting Blender output format to `FFMPEG` directly instead of PNG sequence.
- Calling `colab drivemount`, `colab auth`, or `colab repl` from an agent.
- Leaving a `--keep` session running after finishing iteration.
- Starting a render without confirming resolution and preview grid layout when neither the user nor `previs.json` has specified them.
