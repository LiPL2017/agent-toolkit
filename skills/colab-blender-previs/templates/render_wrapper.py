#!/usr/bin/env python3
"""Colab-side headless Blender render wrapper.

Executed remotely via `colab exec --timeout 0 -f render_wrapper.py`.
1. Installs Blender LTS once to `/opt/blender` (cached across `--reuse-session` runs).
2. Runs the user's `scene.py` inside Blender with Cycles CUDA, PNG sequence output,
   and optional normalized Depth Pass via Compositor File Output.
3. Packages engine-agnostic handoff deliverables in `PREVIS_OUTPUT_DIR`:
   - `frames/` (PNG sequence)
   - `depth_frames/` (optional normalized depth PNG sequence)
   - `animatic.mp4` + optional `depth.mp4`
   - `preview_grid.png` (First / Mid / Last annotated strip for LLM visual review)
   - `first_frame.png`, `last_frame.png`, optional `depth_first_frame.png`
   - `render.meta.json`
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw


SHOT = os.environ.get("PREVIS_SHOT", "shot_01")
SCENE_PATH = Path(os.environ.get("PREVIS_SCENE_PATH", "/content/previs/scene.py"))
ASSETS_DIR = Path(os.environ.get("PREVIS_ASSETS_DIR", "/content/previs/assets"))
OUTPUT_DIR = Path(os.environ.get("PREVIS_OUTPUT_DIR", f"/content/outputs/{SHOT}"))
BLENDER_VERSION = os.environ.get("PREVIS_BLENDER_VERSION", "4.2.3")
FPS = int(os.environ.get("PREVIS_FPS", "24"))
FRAME_START = int(os.environ.get("PREVIS_FRAME_START", "1"))
FRAME_END = int(os.environ.get("PREVIS_FRAME_END", "120"))
RES_X = int(os.environ.get("PREVIS_RES_X", "1280"))
RES_Y = int(os.environ.get("PREVIS_RES_Y", "720"))
SAMPLES = int(os.environ.get("PREVIS_SAMPLES", "16"))
EXPORT_DEPTH = os.environ.get("PREVIS_EXPORT_DEPTH", "1") == "1"
GRID_LAYOUT = os.environ.get("PREVIS_GRID_LAYOUT", "1x3")
GRID_TILE_WIDTH = int(os.environ.get("PREVIS_GRID_TILE_WIDTH", "640"))

BLENDER_DIR = Path("/opt/blender")
BLENDER_BIN = BLENDER_DIR / "blender"
FRAMES_DIR = OUTPUT_DIR / "frames"
DEPTH_DIR = OUTPUT_DIR / "depth_frames"


def ensure_blender(version: str) -> Path:
    version_marker = BLENDER_DIR / ".installed_version"
    if BLENDER_BIN.exists() and version_marker.exists() and version_marker.read_text().strip() == version:
        print(f"[blender_wrapper] Using cached Blender {version} at {BLENDER_BIN}", flush=True)
        return BLENDER_BIN

    major_minor = ".".join(version.split(".")[:2])
    filename = f"blender-{version}-linux-x64.tar.xz"
    url = f"https://download.blender.org/release/Blender{major_minor}/{filename}"
    archive_path = Path(f"/tmp/{filename}")

    print(f"[blender_wrapper] Downloading Blender {version} from {url}...", flush=True)
    urllib.request.urlretrieve(url, archive_path)

    if BLENDER_DIR.exists():
        shutil.rmtree(BLENDER_DIR)
    BLENDER_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[blender_wrapper] Extracting {archive_path}...", flush=True)
    with tarfile.open(archive_path, "r:xz") as tf:
        top_prefix = tf.getnames()[0].split("/")[0]
        tf.extractall("/tmp")

    extracted = Path("/tmp") / top_prefix
    shutil.rmtree(BLENDER_DIR)
    shutil.move(str(extracted), str(BLENDER_DIR))
    archive_path.unlink(missing_ok=True)
    version_marker.write_text(version)
    print(f"[blender_wrapper] Installed Blender {version} at {BLENDER_BIN}", flush=True)
    return BLENDER_BIN


DRIVER_CODE = r'''
import glob
import os
import runpy
import sys
import bpy

scene_path = os.environ["PREVIS_SCENE_PATH"]
frames_dir = os.environ["PREVIS_FRAMES_DIR"]
depth_dir = os.environ["PREVIS_DEPTH_DIR"]
fps = int(os.environ["PREVIS_FPS"])
frame_start = int(os.environ["PREVIS_FRAME_START"])
frame_end = int(os.environ["PREVIS_FRAME_END"])
res_x = int(os.environ["PREVIS_RES_X"])
res_y = int(os.environ["PREVIS_RES_Y"])
samples = int(os.environ["PREVIS_SAMPLES"])
export_depth = os.environ.get("PREVIS_EXPORT_DEPTH", "1") == "1"

os.makedirs(frames_dir, exist_ok=True)
if export_depth:
    os.makedirs(depth_dir, exist_ok=True)

# Execute user's scene script
ns = runpy.run_path(scene_path, run_name="__main__")
if callable(ns.get("build_scene")):
    ns["build_scene"]()

# If user's scene.py already rendered PNGs into frames_dir, skip duplicate render
existing = sorted(glob.glob(os.path.join(frames_dir, "*.png")))
if existing:
    print(f"[blender_driver] Detected {len(existing)} pre-rendered frames; skipping driver render.", flush=True)
    sys.exit(0)

scene = bpy.context.scene
if scene.camera is None:
    cams = [obj for obj in scene.objects if obj.type == "CAMERA"]
    if cams:
        scene.camera = cams[0]
    else:
        raise RuntimeError("No camera found in scene. Set bpy.context.scene.camera in scene.py.")

# Configure Cycles GPU (CUDA) + OpenImageDenoise for reliable headless Colab rendering
scene.render.engine = "CYCLES"
prefs = bpy.context.preferences.addons["cycles"].preferences
prefs.compute_device_type = "CUDA"
prefs.get_devices()
gpu_enabled = False
for device in prefs.devices:
    if device.type == "CUDA":
        device.use = True
        gpu_enabled = True
    else:
        device.use = False
scene.cycles.device = "GPU" if gpu_enabled else "CPU"
scene.cycles.samples = samples
scene.cycles.use_denoising = True
print(f"[blender_driver] Cycles device={scene.cycles.device}, samples={samples}", flush=True)

# Resolution, frame range, and PNG sequence output (crash/disconnect safe)
scene.render.resolution_x = res_x
scene.render.resolution_y = res_y
scene.render.resolution_percentage = 100
scene.render.fps = fps
scene.frame_start = frame_start
scene.frame_end = frame_end
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGB"
scene.render.filepath = os.path.join(frames_dir, "frame_")

# Optional normalized Depth Pass via Compositor File Output
if export_depth:
    view_layer = bpy.context.view_layer
    view_layer.use_pass_z = True
    scene.use_nodes = True
    tree = scene.node_tree
    tree.nodes.clear()

    rl = tree.nodes.new(type="CompositorNodeRLayers")
    comp = tree.nodes.new(type="CompositorNodeComposite")
    tree.links.new(rl.outputs["Image"], comp.inputs["Image"])

    norm = tree.nodes.new(type="CompositorNodeNormalize")
    invert = tree.nodes.new(type="CompositorNodeInvert")
    # Invert so closer = brighter (standard ControlNet Depth convention)
    invert.inputs["Fac"].default_value = 1.0

    file_out = tree.nodes.new(type="CompositorNodeOutputFile")
    file_out.base_path = depth_dir
    file_out.format.file_format = "PNG"
    file_out.format.color_mode = "BW"
    file_out.file_slots[0].path = "depth_"

    tree.links.new(rl.outputs["Depth"], norm.inputs["Value"])
    tree.links.new(norm.outputs["Value"], invert.inputs["Color"])
    tree.links.new(invert.outputs["Color"], file_out.inputs[0])

bpy.ops.render.render(animation=True)
print("[blender_driver] Render completed.", flush=True)
'''


def encode_mp4(frames: list[Path], out_mp4: Path, fps: int) -> None:
    if not frames:
        return
    # Use ffmpeg concat demuxer to handle arbitrary numbering cleanly
    list_file = out_mp4.parent / f".{out_mp4.stem}_frames.txt"
    frame_dur = 1.0 / max(1, fps)
    lines = []
    for p in frames:
        lines.append(f"file '{p.as_posix()}'")
        lines.append(f"duration {frame_dur:.6f}")
    # Repeat last frame per ffmpeg concat demuxer spec
    lines.append(f"file '{frames[-1].as_posix()}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-vsync",
        "vfr",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "20",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)
    list_file.unlink(missing_ok=True)


def parse_grid_layout(layout: str) -> tuple[int, int]:
    parts = layout.lower().strip().split("x")
    if len(parts) != 2:
        raise ValueError(f"Invalid PREVIS_GRID_LAYOUT '{layout}', expected ROWSxCOLS (e.g. 1x3, 2x2).")
    rows, cols = int(parts[0]), int(parts[1])
    if rows < 1 or cols < 1:
        raise ValueError(f"Grid rows/cols must be >= 1, got {rows}x{cols}")
    return rows, cols


def select_grid_indices(total_frames: int, count: int) -> list[int]:
    if total_frames <= 1 or count <= 1:
        return [0] * max(1, count)
    return [int(round(i * (total_frames - 1) / (count - 1))) for i in range(count)]


def build_preview_grid(
    frames: list[Path], out_path: Path, layout: str = "1x3", tile_w: int = 640
) -> None:
    if not frames:
        return
    rows, cols = parse_grid_layout(layout)
    count = rows * cols
    indices = select_grid_indices(len(frames), count)

    tiles: list[Image.Image] = []
    for pos, idx in enumerate(indices):
        fpath = frames[idx]
        if pos == 0:
            tag = "FIRST"
        elif pos == count - 1:
            tag = "LAST"
        elif count == 3 and pos == 1:
            tag = "MID"
        else:
            tag = f"#{pos + 1}"
        label = f"{tag} ({fpath.stem})"

        img = Image.open(fpath).convert("RGB")
        aspect = img.height / max(1, img.width)
        tile_h = max(1, int(round(tile_w * aspect)))
        img = img.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(img)
        draw.rectangle([8, 8, 280, 36], fill=(0, 0, 0))
        draw.text((16, 15), label, fill=(255, 255, 255))
        tiles.append(img)

    pad = 8
    tile_h = max(t.height for t in tiles)
    total_w = cols * tile_w + pad * (cols + 1)
    total_h = rows * tile_h + pad * (rows + 1)
    canvas = Image.new("RGB", (total_w, total_h), (24, 24, 24))
    for pos, tile in enumerate(tiles):
        r = pos // cols
        c = pos % cols
        x = pad + c * (tile_w + pad)
        y = pad + r * (tile_h + pad)
        canvas.paste(tile, (x, y))
    canvas.save(out_path, format="PNG")


def main() -> None:
    t0 = time.time()
    # Clean previous shot outputs so stale frames from earlier rounds never mix in
    if OUTPUT_DIR.exists():
        shutil.rmtree(OUTPUT_DIR)
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    if EXPORT_DEPTH:
        DEPTH_DIR.mkdir(parents=True, exist_ok=True)

    blender_bin = ensure_blender(BLENDER_VERSION)

    driver_path = Path("/content/previs/_blender_driver.py")
    driver_path.parent.mkdir(parents=True, exist_ok=True)
    driver_path.write_text(DRIVER_CODE, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PREVIS_SCENE_PATH": str(SCENE_PATH),
            "PREVIS_ASSETS_DIR": str(ASSETS_DIR),
            "PREVIS_FRAMES_DIR": str(FRAMES_DIR),
            "PREVIS_DEPTH_DIR": str(DEPTH_DIR),
            "PREVIS_FPS": str(FPS),
            "PREVIS_FRAME_START": str(FRAME_START),
            "PREVIS_FRAME_END": str(FRAME_END),
            "PREVIS_RES_X": str(RES_X),
            "PREVIS_RES_Y": str(RES_Y),
            "PREVIS_SAMPLES": str(SAMPLES),
            "PREVIS_EXPORT_DEPTH": "1" if EXPORT_DEPTH else "0",
        }
    )

    cmd = [str(blender_bin), "--background", "--factory-startup", "--python", str(driver_path)]
    print(f"[blender_wrapper] Running: {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, env=env, check=True)

    rgb_frames = sorted(FRAMES_DIR.glob("*.png"))
    if not rgb_frames:
        raise RuntimeError(f"No PNG frames rendered in {FRAMES_DIR}")

    shutil.copy2(rgb_frames[0], OUTPUT_DIR / "first_frame.png")
    shutil.copy2(rgb_frames[-1], OUTPUT_DIR / "last_frame.png")
    build_preview_grid(
        rgb_frames,
        OUTPUT_DIR / "preview_grid.png",
        layout=GRID_LAYOUT,
        tile_w=GRID_TILE_WIDTH,
    )
    encode_mp4(rgb_frames, OUTPUT_DIR / "animatic.mp4", FPS)

    depth_frames = sorted(DEPTH_DIR.glob("*.png")) if EXPORT_DEPTH else []
    if depth_frames:
        shutil.copy2(depth_frames[0], OUTPUT_DIR / "depth_first_frame.png")
        encode_mp4(depth_frames, OUTPUT_DIR / "depth.mp4", FPS)

    meta = {
        "shot": SHOT,
        "blender_version": BLENDER_VERSION,
        "resolution": [RES_X, RES_Y],
        "fps": FPS,
        "frame_start": FRAME_START,
        "frame_end": FRAME_END,
        "rendered_rgb_frames": len(rgb_frames),
        "rendered_depth_frames": len(depth_frames),
        "samples": SAMPLES,
        "grid_layout": GRID_LAYOUT,
        "grid_tile_width": GRID_TILE_WIDTH,
        "elapsed_seconds": round(time.time() - t0, 2),
        "deliverables": {
            "animatic": "animatic.mp4",
            "preview_grid": "preview_grid.png",
            "first_frame": "first_frame.png",
            "last_frame": "last_frame.png",
            "depth_video": "depth.mp4" if depth_frames else None,
            "depth_first_frame": "depth_first_frame.png" if depth_frames else None,
        },
    }
    (OUTPUT_DIR / "render.meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"[blender_wrapper] Done in {meta['elapsed_seconds']}s: {OUTPUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
