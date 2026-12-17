# Agent Toolkit

Reusable Agent Skills and MCP servers for software development and AI media production.

Designed for **Antigravity**, **Codex**, **Gemini CLI**, **Claude Code**, and other agents supporting the [Agent Skills](https://agentskills.io/specification) format.

## Modules

| Module | Purpose |
| --- | --- |
| [`colab-media-pipeline`](./skills/colab-media-pipeline/SKILL.md) | Generate images and video on Google Colab GPUs via `google-colab-cli`. |
| [`colab-blender-previs`](./skills/colab-blender-previs/SKILL.md) | Build 3D Blender (`bpy`) greybox previs scenes on Google Colab GPUs and export animatics, preview grids, and depth passes. |
| [`codex`](./skills/codex/SKILL.md) | Use Codex CLI for peer review and delegated implementation. |
| [`local-dev-mcp`](./mcp/local-dev-mcp/README.md) | Give Gemini Web access to a selected Windows development workspace through Cloudflare Tunnel and OAuth 2.0. |

## Colab Media Pipeline

### [`colab-media-pipeline`](./skills/colab-media-pipeline/SKILL.md)
Batch image and video rendering on Google Colab GPUs (**L4 24GB** / **A100 40GB**) with:
- **Frozen Engine + Dynamic `tasks.json`**: Locks model, aspect ratio, steps, style suffix, and VRAM strategy in fixed scripts (`render_images.py` for text-to-image, `render_image_edit.py` for single/dual-reference image editing & subject swap, `render_videos.py` for I2V) while agents only edit scene prompts.
- **Agent-Driven Intake & Checkpoints**: Automatically checks project readiness, active sessions, and `HF_TOKEN` requirements before spending Compute Units (CU).
- **L4 Default, A100 Burst**: Retries standard A100 (40GB, never `--high-mem`) on `503 Service Unavailable` and automatically falls back to L4.
- **Auto Asset Upload**: Automatically detects, deduplicates, and uploads local reference images (`image`, `ref_image`, `ref_images`, `start_frame`, `end_frame`), reference videos (`video`, `ref_video`, `ref_videos`), and audio referenced in `tasks.json`.
- **Guaranteed Cleanup & Resilience**: Auto-retries transient proxy/SSL drops, verifies non-empty remote outputs, pulls results + `.meta.json` (with exact `seed`), and always runs `colab stop -s <session>` in `finally`.

## Prerequisites

1. **Install `google-colab-cli`**:
   ```bash
   uv tool install google-colab-cli
   # or: pip install google-colab-cli
   ```
2. **Authenticate `colab` CLI** and verify access:
   ```bash
   colab sessions
   ```
3. *(Optional, for gated Hugging Face models like `FLUX.1`)* Accept the model license on Hugging Face, create a Read token, and set `HF_TOKEN` in your local environment (`run_colab.py` automatically forwards it securely with redacted logs; note that `colab` CLI cannot read Colab Web UI Secrets).

## Installation

Copy or symlink the skill folder into your project or global agent skills directory:

### Project-scoped (recommended for team/repo sharing)
```bash
# Inside your media project root:
mkdir -p .agents/skills
cp -r path/to/agent-toolkit/skills/colab-media-pipeline .agents/skills/
```

### Global (available across all projects on your machine)
```bash
# Cross-runtime (Codex / Gemini CLI / Copilot CLI):
mkdir -p ~/.agents/skills
cp -r path/to/agent-toolkit/skills/colab-media-pipeline ~/.agents/skills/

# Antigravity global:
mkdir -p ~/.gemini/config/skills
cp -r path/to/agent-toolkit/skills/colab-media-pipeline ~/.gemini/config/skills/
```

## Quick Usage

Once installed, simply prompt your agent in natural language:

> "Use Colab to generate 5 rain-chase storyboard frames."

The agent will automatically check whether your project has a frozen engine, confirm model/aspect-ratio/GPU choices if missing, write `tasks.json`, run `run_colab.py`, pull images and `.meta.json` into `outputs/`, and stop the Colab VM.

## License

MIT — see [LICENSE](./LICENSE).
