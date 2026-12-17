#!/usr/bin/env python3
"""Local orchestrator for headless Blender previs rendering on Google Colab GPUs.

Handles:
- Loading optional project-level defaults from `previs.json` (overridable via CLI flags)
- Checking active sessions via `colab sessions`
- Provisioning T4 (default, lowest CU cost), L4, or A100 40GB (never --high-mem) with 503 retry + fallback
- Uploading `scene.py` and optional `assets/` directory to `/content/previs/...`
- Executing `templates/render_wrapper.py` via `colab exec --timeout 0 -f`
- Verifying outputs (`animatic.mp4`, `preview_grid.png`, etc.) and pulling `<shot>` back to `outputs/<shot>`
- Supporting `--keep` / `--reuse-session` / `--skip-assets` for fast 3-5 round visual iteration
- Guaranteed cleanup via `try/finally: colab stop -s <session>` (unless `--keep`)
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable


IGNORED_NAMES = {".DS_Store", "Thumbs.db", ".gitkeep"}


def resolve_colab_bin() -> str:
    env_bin = os.environ.get("COLAB_BIN")
    if env_bin and Path(env_bin).exists():
        return env_bin
    found = shutil.which("colab")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "colab.exe",
        home / ".local" / "bin" / "colab",
        home / "AppData" / "Roaming" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "colab.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return "colab"


COLAB_BIN = resolve_colab_bin()


def configure_proxy(explicit_proxy: str | None, *, no_proxy: bool = False) -> None:
    """Resolve proxy for colab CLI: --no-proxy > explicit --proxy/config > env > OS system proxy."""
    if no_proxy:
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
            os.environ.pop(k, None)
        return
    if explicit_proxy:
        os.environ["HTTPS_PROXY"] = explicit_proxy
        os.environ["HTTP_PROXY"] = explicit_proxy
        return
    if any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")):
        return
    sys_proxies = urllib.request.getproxies()
    https_p = sys_proxies.get("https") or sys_proxies.get("http")
    http_p = sys_proxies.get("http") or sys_proxies.get("https")
    if https_p:
        os.environ["HTTPS_PROXY"] = https_p
        os.environ["HTTP_PROXY"] = http_p or https_p
        print(f"[run_blender_colab] Using system proxy: {https_p}", flush=True)

RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (1024, 1024),
    "4:3": (1024, 768),
    "2.39:1": (1280, 536),
    "720p": (1280, 720),
    "1080p": (1920, 1080),
}

DEFAULTS = {
    "blender_version": "4.2.3",
    "gpu": "l4",
    "fps": 24,
    "frame_start": 1,
    "frames": 120,
    "width": 1280,
    "height": 720,
    "samples": 16,
    "export_depth": True,
    "grid_layout": "1x3",
    "grid_tile_width": 640,
    "proxy": None,
}


def parse_resolution(spec: str) -> tuple[int, int]:
    key = spec.strip().lower()
    if key in RESOLUTION_PRESETS:
        return RESOLUTION_PRESETS[key]
    m = re.fullmatch(r"(\d+)\s*[xX]\s*(\d+)", key)
    if not m:
        presets = ", ".join(RESOLUTION_PRESETS.keys())
        raise ValueError(
            f"Invalid resolution '{spec}'. Use WxH (e.g. 1920x1080) or a preset ({presets})."
        )
    w, h = int(m.group(1)), int(m.group(2))
    if w < 64 or h < 64:
        raise ValueError(f"Resolution too small: {w}x{h}")
    return w, h


def validate_grid_layout(layout: str) -> str:
    m = re.fullmatch(r"(\d+)\s*[xX]\s*(\d+)", layout.strip())
    if not m:
        raise ValueError(
            f"Invalid --grid-layout '{layout}'. Use ROWSxCOLS (e.g. 1x3, 2x2, 2x3, 3x3)."
        )
    rows, cols = int(m.group(1)), int(m.group(2))
    if rows < 1 or cols < 1 or rows * cols > 16:
        raise ValueError(
            f"Grid layout '{layout}' out of range (rows>=1, cols>=1, total tiles<=16)."
        )
    return f"{rows}x{cols}"


def load_project_config(project_dir: Path, config_arg: str | None) -> dict:
    if config_arg:
        cfg_path = Path(config_arg)
        if not cfg_path.is_absolute():
            cfg_path = project_dir / cfg_path
        if not cfg_path.exists():
            raise FileNotFoundError(f"Config file not found: {cfg_path}")
    else:
        cfg_path = project_dir / "previs.json"
        if not cfg_path.exists():
            return {}
    with cfg_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a JSON object: {cfg_path}")
    print(f"[run_blender_colab] Loaded config defaults from {cfg_path}", flush=True)
    return data


def resolve_settings(args: argparse.Namespace, cfg: dict) -> dict:
    resolved = dict(DEFAULTS)

    # Apply project config first
    if "resolution" in cfg and cfg["resolution"]:
        w, h = parse_resolution(str(cfg["resolution"]))
        resolved["width"], resolved["height"] = w, h
    for key in (
        "blender_version",
        "gpu",
        "fps",
        "frame_start",
        "frames",
        "width",
        "height",
        "samples",
        "export_depth",
        "grid_layout",
        "grid_tile_width",
        "proxy",
    ):
        if key in cfg and cfg[key] is not None:
            resolved[key] = cfg[key]

    # Explicit CLI flags override project config
    if args.proxy is not None:
        resolved["proxy"] = args.proxy
    if args.resolution is not None:
        w, h = parse_resolution(args.resolution)
        resolved["width"], resolved["height"] = w, h
    if args.width is not None:
        resolved["width"] = args.width
    if args.height is not None:
        resolved["height"] = args.height
    if args.blender_version is not None:
        resolved["blender_version"] = args.blender_version
    if args.gpu is not None:
        resolved["gpu"] = args.gpu
    if args.fps is not None:
        resolved["fps"] = args.fps
    if args.frame_start is not None:
        resolved["frame_start"] = args.frame_start
    if args.frames is not None:
        resolved["frames"] = args.frames
    if args.samples is not None:
        resolved["samples"] = args.samples
    if args.depth is not None:
        resolved["export_depth"] = args.depth
    if args.grid_layout is not None:
        resolved["grid_layout"] = args.grid_layout
    if args.grid_tile_width is not None:
        resolved["grid_tile_width"] = args.grid_tile_width

    resolved["gpu"] = str(resolved["gpu"]).lower()
    if resolved["gpu"] not in {"t4", "l4", "a100"}:
        raise ValueError(f"Unsupported GPU '{resolved['gpu']}'. Use 't4', 'l4', or 'a100'.")
    resolved["grid_layout"] = validate_grid_layout(str(resolved["grid_layout"]))
    resolved["width"] = int(resolved["width"])
    resolved["height"] = int(resolved["height"])
    resolved["fps"] = int(resolved["fps"])
    resolved["frame_start"] = int(resolved["frame_start"])
    resolved["frames"] = max(1, int(resolved["frames"]))
    resolved["samples"] = max(1, int(resolved["samples"]))
    resolved["grid_tile_width"] = max(160, int(resolved["grid_tile_width"]))
    resolved["export_depth"] = bool(resolved["export_depth"])
    return resolved


def run_cmd(
    cmd: list[str],
    *,
    dry_run: bool = False,
    capture: bool = False,
    check: bool = True,
    input_text: str | None = None,
    net_retries: int = 1,
    cmd_timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [COLAB_BIN if part == "colab" and i == 0 else part for i, part in enumerate(cmd)]
    printable = " ".join(cmd)
    attempts = max(1, net_retries)
    for attempt in range(1, attempts + 1):
        print(f"[run_blender_colab] $ {printable}", flush=True)
        if dry_run:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        run_kwargs: dict = {}
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            run_kwargs["startupinfo"] = si
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if cmd_timeout is not None:
            run_kwargs["timeout"] = cmd_timeout
        try:
            res = subprocess.run(
                cmd,
                input=input_text,
                text=True,
                capture_output=capture,
                check=False,
                **run_kwargs,
            )
        except subprocess.TimeoutExpired:
            res = subprocess.CompletedProcess(cmd, 124, stdout="", stderr=f"Local timeout after {cmd_timeout}s")
        if res.returncode == 0 or attempt == attempts:
            if check and res.returncode != 0:
                raise subprocess.CalledProcessError(
                    res.returncode, cmd, output=res.stdout, stderr=res.stderr
                )
            return res
        print(
            f"[run_blender_colab] Transient error (exit {res.returncode}), retrying ({attempt}/{attempts}) in 3s...",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(3)
    raise RuntimeError("Unreachable")


def check_sessions(*, dry_run: bool) -> str:
    res = run_cmd(["colab", "sessions"], dry_run=dry_run, capture=True, check=False)
    if res.stdout:
        print(res.stdout.rstrip(), flush=True)
    if res.stderr:
        print(res.stderr.rstrip(), file=sys.stderr, flush=True)
    return (res.stdout or "") + "\n" + (res.stderr or "")


def provision_gpu(
    session: str,
    gpu: str,
    *,
    retries: int,
    retry_interval: int,
    allow_fallback: bool,
    dry_run: bool,
) -> str:
    target_gpu = gpu.upper()
    if target_gpu not in {"T4", "L4", "A100"}:
        raise ValueError(f"Unsupported GPU '{gpu}'. Use 't4', 'l4', or 'a100'.")

    fallback_chain = {
        "A100": ["A100", "L4"],
        "L4": ["L4"],
        "T4": ["T4", "L4"],
    }
    candidates = fallback_chain[target_gpu] if allow_fallback else [target_gpu]
    retryable_tokens = (
        "503",
        "service unavailable",
        "allocation refused",
        "precondition failed",
        "capacity limit",
        "resource exhausted",
    )

    for idx, cand_gpu in enumerate(candidates):
        attempts = max(1, retries) if idx == 0 else min(3, max(1, retries))
        for attempt in range(1, attempts + 1):
            print(
                f"[run_blender_colab] Requesting {cand_gpu} attempt {attempt}/{attempts}...",
                flush=True,
            )
            res = run_cmd(
                ["colab", "new", "-s", session, "--gpu", cand_gpu],
                dry_run=dry_run,
                capture=True,
                check=False,
            )
            combined = f"{res.stdout or ''}\n{res.stderr or ''}"
            if res.returncode == 0:
                if res.stdout:
                    print(res.stdout.rstrip(), flush=True)
                return cand_gpu

            print(combined.rstrip(), file=sys.stderr, flush=True)
            lowered = combined.lower()
            is_retryable = any(tok in lowered for tok in retryable_tokens)
            if not is_retryable:
                raise RuntimeError(
                    f"Failed to provision {cand_gpu} (non-capacity error, exit {res.returncode})."
                )
            if attempt < attempts:
                print(
                    f"[run_blender_colab] {cand_gpu} capacity refused. Sleeping {retry_interval}s before retry...",
                    flush=True,
                )
                if not dry_run:
                    time.sleep(retry_interval)

        if idx + 1 < len(candidates):
            print(
                f"[run_blender_colab] {cand_gpu} unavailable after {attempts} attempts. Falling back to {candidates[idx + 1]}...",
                flush=True,
            )

    raise RuntimeError(f"Unable to provision GPU (tried: {', '.join(candidates)}).")


def collect_asset_files(assets_dir: Path) -> list[tuple[Path, str]]:
    if not assets_dir.exists() or not assets_dir.is_dir():
        return []
    files: list[tuple[Path, str]] = []
    for path in sorted(assets_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in IGNORED_NAMES or any(part.startswith(".") for part in path.relative_to(assets_dir).parts):
            continue
        rel_posix = path.relative_to(assets_dir).as_posix()
        remote_path = posixpath.join("/content/previs/assets", rel_posix)
        files.append((path, remote_path))
    return files


def upload_files(session: str, files: Iterable[tuple[Path, str]], *, dry_run: bool) -> None:
    file_list = list(files)
    if not file_list:
        return

    remote_dirs = sorted({posixpath.dirname(r) for _, r in file_list})
    mkdir_code = (
        "import os\n"
        + "\n".join(f"os.makedirs({d!r}, exist_ok=True)" for d in remote_dirs)
        + "\n"
    )
    run_cmd(
        ["colab", "exec", "-s", session, "--timeout", "60"],
        dry_run=dry_run,
        input_text=mkdir_code,
        net_retries=3,
    )
    for local_path, remote_path in file_list:
        run_cmd(
            ["colab", "upload", "-s", session, str(local_path), remote_path],
            dry_run=dry_run,
            net_retries=3,
        )


def download_shot_outputs(
    session: str,
    shot: str,
    local_shot_dir: Path,
    *,
    include_frames: bool = False,
    dry_run: bool = False,
) -> None:
    remote_shot_dir = posixpath.join("/content/outputs", shot)
    remote_zip = posixpath.join("/content", f"{shot}_bundle.zip")
    zip_code = (
        "import os, zipfile\n"
        f"src = {remote_shot_dir!r}\n"
        f"dst = {remote_zip!r}\n"
        f"include_frames = {bool(include_frames)!r}\n"
        "if not os.path.isdir(src):\n"
        "    raise RuntimeError(f'Missing output dir: {src}')\n"
        "skip_dirs = set() if include_frames else {'frames', 'depth_frames'}\n"
        "with zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED) as zf:\n"
        "    for root, dirs, files in os.walk(src):\n"
        "        dirs[:] = [d for d in dirs if d not in skip_dirs]\n"
        "        for fn in files:\n"
        "            full = os.path.join(root, fn)\n"
        "            rel = os.path.relpath(full, src)\n"
        "            zf.write(full, rel)\n"
        "print(f'PACKED {dst} ({os.path.getsize(dst)} bytes)')\n"
    )
    run_cmd(
        ["colab", "exec", "-s", session, "--timeout", "180"],
        dry_run=dry_run,
        input_text=zip_code,
        net_retries=3,
    )

    local_shot_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        local_zip = Path(tmpdir) / f"{shot}_bundle.zip"
        run_cmd(
            ["colab", "download", "-s", session, remote_zip, str(local_zip)],
            dry_run=dry_run,
            net_retries=3,
        )
        if not dry_run:
            with zipfile.ZipFile(local_zip, "r") as zf:
                zf.extractall(local_shot_dir)
            print(f"[run_blender_colab] Extracted outputs to {local_shot_dir}", flush=True)


def parse_args() -> argparse.Namespace:
    default_wrapper = Path(__file__).resolve().parent.parent / "templates" / "render_wrapper.py"
    parser = argparse.ArgumentParser(
        description="Run headless Blender previs rendering on Google Colab GPUs."
    )
    parser.add_argument("--project-dir", default=".", help="Project root containing scene.py, optional previs.json and assets/")
    parser.add_argument("--config", default=None, help="Optional JSON config file (default: <project-dir>/previs.json if present)")
    parser.add_argument("--scene", default="scene.py", help="Path to bpy scene script (relative to project-dir or absolute)")
    parser.add_argument("--assets-dir", default="assets", help="Optional 3D assets folder (relative to project-dir or absolute)")
    parser.add_argument("--shot", default="shot_01", help="Shot identifier (outputs saved under outputs/<shot>)")
    parser.add_argument("--wrapper", default=str(default_wrapper), help="Colab render wrapper script path")
    parser.add_argument("--blender-version", default=None, help="Blender Linux x64 version (default: 4.2.3)")
    parser.add_argument("--gpu", choices=["t4", "l4", "a100"], default=None, help="Target GPU (default: t4)")
    parser.add_argument("--retries", type=int, default=6, help="Retry count on 503 Service Unavailable (default: 6)")
    parser.add_argument("--retry-interval", type=int, default=25, help="Seconds between 503 retries (default: 25)")
    parser.add_argument("--no-fallback", action="store_true", help="Do not fall back to L4 if requested GPU stays 503")
    parser.add_argument("--session", "-s", default="blender-previs", help="Colab session name")
    parser.add_argument("--reuse-session", action="store_true", help="Reuse an already running session (skip colab new)")
    parser.add_argument("--skip-assets", action="store_true", help="Skip re-uploading assets/ on fast script-only iterations")
    parser.add_argument("--keep", action="store_true", help="Keep session alive after render for rapid iteration")
    parser.add_argument("--stop-only", action="store_true", help="Only stop --session and check active sessions")
    parser.add_argument("--fps", type=int, default=None, help="Frames per second (default: 24)")
    parser.add_argument("--frame-start", type=int, default=None, help="Start frame (default: 1)")
    parser.add_argument("--frames", type=int, default=None, help="Total frames to render (default: 120 = 5s @ 24fps)")
    parser.add_argument("--resolution", default=None, help="Resolution WxH or preset (e.g. 1280x720, 1920x1080, 16:9, 9:16, 1:1, 2.39:1)")
    parser.add_argument("--width", type=int, default=None, help="Override render width in pixels (default: 1280)")
    parser.add_argument("--height", type=int, default=None, help="Override render height in pixels (default: 720)")
    parser.add_argument("--samples", type=int, default=None, help="Cycles samples per pixel (default: 16)")
    parser.add_argument("--grid-layout", default=None, help="Preview grid ROWSxCOLS layout (e.g. 1x3, 2x2, 2x3, 3x3; default: 1x3)")
    parser.add_argument("--grid-tile-width", type=int, default=None, help="Width in px of each tile in preview_grid.png (default: 640)")
    depth_group = parser.add_mutually_exclusive_group()
    depth_group.add_argument("--depth", dest="depth", action="store_true", default=None, help="Enable depth pass export (default)")
    depth_group.add_argument("--no-depth", dest="depth", action="store_false", help="Disable depth pass export")
    parser.add_argument("--dry-run", action="store_true", help="Print colab commands without executing")
    parser.add_argument("--include-frames", action="store_true", help="Also download raw frames/ and depth_frames/ PNG sequences (omitted by default for fast downloads)")
    parser.add_argument("--proxy", default=None, help="Optional proxy URL for colab CLI (overrides env & OS system proxy)")
    parser.add_argument("--no-proxy", action="store_true", help="Ignore env & OS system proxy and connect directly")
    parser.add_argument("--detach", action="store_true", help="Run in a detached background process and write logs to outputs/<shot>.log")
    return parser.parse_args()


def launch_detached(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir).resolve()
    log_dir = project_dir / "outputs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{args.shot}.log"
    child_argv = [sys.executable, str(Path(__file__).resolve())] + [
        a for a in sys.argv[1:] if a != "--detach"
    ]
    creationflags = 0
    popen_kwargs: dict = {}
    if sys.platform == "win32":
        # Note: DETACHED_PROCESS and CREATE_NO_WINDOW are mutually exclusive on Windows.
        # Use CREATE_NO_WINDOW + STARTF_USESHOWWINDOW so child launchers (e.g. uv colab.exe) never flash a console.
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        popen_kwargs["startupinfo"] = si
    with log_path.open("w", encoding="utf-8") as logf:
        proc = subprocess.Popen(
            child_argv,
            stdout=logf,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            start_new_session=(sys.platform != "win32"),
            close_fds=True,
            **popen_kwargs,
        )
    print(f"[run_blender_colab] Detached background PID={proc.pid}", flush=True)
    print(f"[run_blender_colab] Log file: {log_path}", flush=True)
    return 0


def main() -> int:
    args = parse_args()

    if args.detach:
        return launch_detached(args)

    if args.stop_only:
        configure_proxy(args.proxy, no_proxy=args.no_proxy)
        run_cmd(
            ["colab", "stop", "-s", args.session],
            dry_run=args.dry_run,
            check=False,
            net_retries=3,
        )
        check_sessions(dry_run=args.dry_run)
        return 0

    project_dir = Path(args.project_dir).resolve()
    cfg = load_project_config(project_dir, args.config)
    settings = resolve_settings(args, cfg)
    configure_proxy(
        str(settings["proxy"]) if settings.get("proxy") else None,
        no_proxy=args.no_proxy,
    )

    scene_path = Path(args.scene)
    if not scene_path.is_absolute():
        scene_path = project_dir / scene_path
    if not scene_path.exists():
        print(f"[run_blender_colab] ERROR: scene script not found: {scene_path}", file=sys.stderr)
        return 1

    wrapper_path = Path(args.wrapper)
    if not wrapper_path.is_absolute():
        wrapper_path = project_dir / wrapper_path
    if not wrapper_path.exists():
        print(f"[run_blender_colab] ERROR: wrapper script not found: {wrapper_path}", file=sys.stderr)
        return 1

    assets_dir = Path(args.assets_dir)
    if not assets_dir.is_absolute():
        assets_dir = project_dir / assets_dir
    asset_files = [] if args.skip_assets else collect_asset_files(assets_dir)

    frame_end = settings["frame_start"] + settings["frames"] - 1

    print(
        f"[run_blender_colab] Settings: {settings['width']}x{settings['height']} @ {settings['fps']}fps "
        f"({settings['frames']} frames), samples={settings['samples']}, "
        f"grid={settings['grid_layout']} (tile_w={settings['grid_tile_width']}), "
        f"depth={'on' if settings['export_depth'] else 'off'}, gpu={settings['gpu']}",
        flush=True,
    )
    print("[run_blender_colab] Checking active Colab sessions...", flush=True)
    check_sessions(dry_run=args.dry_run)

    provisioned = False
    try:
        if not args.reuse_session:
            actual_gpu = provision_gpu(
                args.session,
                settings["gpu"],
                retries=args.retries,
                retry_interval=args.retry_interval,
                allow_fallback=not args.no_fallback,
                dry_run=args.dry_run,
            )
            provisioned = True
            print(
                f"[run_blender_colab] Active GPU: {actual_gpu} (session: {args.session})",
                flush=True,
            )
            if not args.dry_run:
                time.sleep(5)

        to_upload: list[tuple[Path, str]] = [
            (scene_path, "/content/previs/scene.py"),
            (wrapper_path, "/content/previs/render_wrapper.py"),
        ]
        to_upload.extend(asset_files)
        upload_files(args.session, to_upload, dry_run=args.dry_run)

        remote_env = {
            "PREVIS_SHOT": args.shot,
            "PREVIS_SCENE_PATH": "/content/previs/scene.py",
            "PREVIS_ASSETS_DIR": "/content/previs/assets",
            "PREVIS_OUTPUT_DIR": f"/content/outputs/{args.shot}",
            "PREVIS_BLENDER_VERSION": str(settings["blender_version"]),
            "PREVIS_FPS": str(settings["fps"]),
            "PREVIS_FRAME_START": str(settings["frame_start"]),
            "PREVIS_FRAME_END": str(frame_end),
            "PREVIS_RES_X": str(settings["width"]),
            "PREVIS_RES_Y": str(settings["height"]),
            "PREVIS_SAMPLES": str(settings["samples"]),
            "PREVIS_EXPORT_DEPTH": "1" if settings["export_depth"] else "0",
            "PREVIS_GRID_LAYOUT": str(settings["grid_layout"]),
            "PREVIS_GRID_TILE_WIDTH": str(settings["grid_tile_width"]),
        }

        # Launch render_wrapper.py detached inside Colab so local proxies cannot kill long exec connections
        launch_code = (
            "import json, os, subprocess, sys\n"
            "os.makedirs('/content/previs', exist_ok=True)\n"
            f"env_cfg = {json.dumps(remote_env)}\n"
            "runner = (\n"
            "    'import os, subprocess, sys\\n'\n"
            "    'status_path = \"/content/previs/render.status\"\\n'\n"
            "    'log_path = \"/content/previs/render.log\"\\n'\n"
            "    'with open(status_path, \"w\") as f: f.write(\"RUNNING\")\\n'\n"
            "    'with open(log_path, \"w\", buffering=1) as lf:\\n'\n"
            "    '    p = subprocess.run([sys.executable, \"-u\", \"/content/previs/render_wrapper.py\"], stdout=lf, stderr=subprocess.STDOUT)\\n'\n"
            "    'with open(status_path, \"w\") as f: f.write(\"DONE\" if p.returncode == 0 else f\"FAILED:{p.returncode}\")\\n'\n"
            ")\n"
            "with open('/content/previs/_bg_runner.py', 'w') as f:\n"
            "    f.write(runner)\n"
            "env = os.environ.copy()\n"
            "env.update(env_cfg)\n"
            "proc = subprocess.Popen([sys.executable, '/content/previs/_bg_runner.py'], env=env, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(f'BG_LAUNCHED_PID={proc.pid}')\n"
        )
        run_cmd(
            ["colab", "exec", "-s", args.session, "--timeout", "60"],
            dry_run=args.dry_run,
            input_text=launch_code,
            net_retries=3,
        )

        # Short-poll status & rendered frame count every 15s (proxy-resilient)
        remote_shot_dir = posixpath.join("/content/outputs", args.shot)
        remote_frames_dir = posixpath.join(remote_shot_dir, "frames")
        if not args.dry_run:
            poll_code = (
                "import os\n"
                "st = open('/content/previs/render.status').read().strip() if os.path.exists('/content/previs/render.status') else 'UNKNOWN'\n"
                f"fdir = {remote_frames_dir!r}\n"
                "fc = len([f for f in os.listdir(fdir) if f.endswith('.png')]) if os.path.isdir(fdir) else 0\n"
                "tail = ''\n"
                "if os.path.exists('/content/previs/render.log'):\n"
                "    lines = [ln.strip() for ln in open('/content/previs/render.log', errors='replace').read().splitlines() if ln.strip()]\n"
                "    tail = ' | '.join(lines[-2:])\n"
                "print(f'POLL_STATUS={st}')\n"
                "print(f'POLL_FRAMES={fc}')\n"
                "print(f'POLL_TAIL={tail}')\n"
            )
            while True:
                time.sleep(15)
                pres = run_cmd(
                    ["colab", "exec", "-s", args.session, "--timeout", "45"],
                    dry_run=False,
                    capture=True,
                    check=False,
                    input_text=poll_code,
                    net_retries=3,
                    cmd_timeout=60,
                )
                out_text = pres.stdout or ""
                status = "UNKNOWN"
                fc = "?"
                tail = ""
                for line in out_text.splitlines():
                    if line.startswith("POLL_STATUS="):
                        status = line.split("=", 1)[1].strip()
                    elif line.startswith("POLL_FRAMES="):
                        fc = line.split("=", 1)[1].strip()
                    elif line.startswith("POLL_TAIL="):
                        tail = line.split("=", 1)[1].strip()
                print(
                    f"[run_blender_colab] Poll: status={status}, frames={fc}/{settings['frames']} | {tail}",
                    flush=True,
                )
                if status == "DONE":
                    break
                if status.startswith("FAILED"):
                    log_dump = run_cmd(
                        ["colab", "exec", "-s", args.session, "--timeout", "45"],
                        dry_run=False,
                        capture=True,
                        check=False,
                        input_text="print(open('/content/previs/render.log', errors='replace').read()[-3000:])\n",
                        net_retries=2,
                    )
                    print(log_dump.stdout or "", file=sys.stderr, flush=True)
                    raise RuntimeError(f"Remote Blender render failed ({status}).")

        # Verify key deliverables exist remotely
        verify_code = (
            "import os\n"
            f"out = {remote_shot_dir!r}\n"
            "required = ['animatic.mp4', 'preview_grid.png', 'first_frame.png', 'last_frame.png']\n"
            "missing = [f for f in required if not (os.path.isfile(os.path.join(out, f)) and os.path.getsize(os.path.join(out, f)) > 0)]\n"
            "print('MISSING_REQUIRED=' + ','.join(missing))\n"
        )
        verify_res = run_cmd(
            ["colab", "exec", "-s", args.session, "--timeout", "60"],
            dry_run=args.dry_run,
            capture=True,
            check=False,
            input_text=verify_code,
        )
        if not args.dry_run:
            stdout = verify_res.stdout or ""
            for line in stdout.splitlines():
                if line.startswith("MISSING_REQUIRED=") and line != "MISSING_REQUIRED=":
                    raise RuntimeError(
                        f"Remote Blender render missing outputs: {line.split('=', 1)[1]}"
                    )

        download_shot_outputs(
            args.session,
            args.shot,
            project_dir / "outputs" / args.shot,
            include_frames=args.include_frames,
            dry_run=args.dry_run,
        )
        return 0
    finally:
        if args.keep:
            print(
                f"[run_blender_colab] --keep set; leaving session '{args.session}' warm for iteration. "
                f"When done, run: python run_blender_colab.py --session {args.session} --stop-only",
                flush=True,
            )
        elif provisioned or args.reuse_session:
            print(f"[run_blender_colab] Stopping session '{args.session}'...", flush=True)
            run_cmd(
                ["colab", "stop", "-s", args.session],
                dry_run=args.dry_run,
                check=False,
                net_retries=3,
            )
            check_sessions(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
