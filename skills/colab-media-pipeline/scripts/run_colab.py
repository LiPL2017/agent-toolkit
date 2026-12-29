#!/usr/bin/env python3
"""Reusable local orchestrator for running frozen Colab media engines.

Handles:
- Auto-resolving `colab` / `colab.exe` and OS system proxy (`urllib.request.getproxies()`)
- Auto-reading `HF_TOKEN` from process env or Windows User Registry (`HKCU\\Environment`)
- Checking active sessions via `colab sessions`
- Provisioning L4 (default) or A100 40GB (never --high-mem, never T4 fallback)
- Installing requirements via `colab install -r`
- Uploading `tasks.json` and any local reference images/videos to `/content/...`
- Running the engine in cloud background + short 15s polling to avoid WebSocket timeouts
- Silent Windows execution (no console popup flashing) + optional `--detach`
- Zipping and downloading `/content/outputs` back to `<project_dir>/outputs`
- Guaranteed cleanup via `try/finally: colab stop -s <session>` (unless `--keep`)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable


def resolve_colab_bin() -> str:
    env_bin = os.environ.get("COLAB_BIN", "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin
    found = shutil.which("colab")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "colab.exe",
        home / ".local" / "bin" / "colab",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return "colab"


def resolve_proxy(cli_proxy: str | None, no_proxy: bool) -> str | None:
    if no_proxy:
        return None
    if cli_proxy:
        return cli_proxy.strip()
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    try:
        sys_proxies = urllib.request.getproxies()
        for key in ("https", "http", "all"):
            val = sys_proxies.get(key, "").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def resolve_hf_token() -> str | None:
    for key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    if sys.platform == "win32":
        try:
            import winreg

            for root, sub in (
                (winreg.HKEY_CURRENT_USER, "Environment"),
                (
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
                ),
            ):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        for name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
                            try:
                                val, _ = winreg.QueryValueEx(k, name)
                                if isinstance(val, str) and val.strip():
                                    return val.strip()
                            except OSError:
                                pass
                except OSError:
                    pass
        except Exception:
            pass
    token_file = Path.home() / ".cache" / "huggingface" / "token"
    if token_file.exists():
        val = token_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    return None


def build_env(proxy_url: str | None) -> dict[str, str]:
    env = os.environ.copy()
    # Disable colab-cli internal exponential sleep so our outer loop sees real 503s fast
    env.setdefault("COLAB_CLI_ASSIGN_RETRIES", "0")
    if proxy_url:
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
    return env


def _win_hidden_kwargs() -> dict:
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": si,
    }


def _redact_proxy_url(proxy_url: str) -> str:
    """使用 urlsplit 脱敏代理 URL 中的用户名与密码，避免凭证落入终端日志。"""
    parsed = urllib.parse.urlsplit(proxy_url)
    if parsed.username is None and parsed.password is None:
        return proxy_url
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return urllib.parse.urlunsplit((parsed.scheme, "***", "", "", ""))
    auth_mask = "***:***" if parsed.password is not None else "***"
    netloc = f"{auth_mask}@{host}:{port}" if port is not None else f"{auth_mask}@{host}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _redact_cmd(cmd: list[str]) -> str:
    redacted: list[str] = []
    for part in cmd:
        if "=" in part:
            k, _ = part.split("=", 1)
            if any(tok in k.upper() for tok in ("TOKEN", "SECRET", "KEY", "PASSWORD")):
                redacted.append(f"{k}=***")
                continue
        redacted.append(part)
    return " ".join(redacted)


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str],
    dry_run: bool = False,
    capture: bool = False,
    check: bool = True,
    input_text: str | None = None,
    net_retries: int = 1,
    cmd_timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    printable = _redact_cmd(cmd)
    attempts = max(1, net_retries)
    for attempt in range(1, attempts + 1):
        print(f"[run_colab] $ {printable}", flush=True)
        if dry_run:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        try:
            res = subprocess.run(
                cmd,
                input=input_text,
                text=True,
                capture_output=capture,
                check=False,
                env=env,
                timeout=cmd_timeout,
                **_win_hidden_kwargs(),
            )
        except subprocess.TimeoutExpired:
            res = subprocess.CompletedProcess(cmd, 124, stdout="", stderr="Local command timeout")

        if res.returncode == 0 or attempt == attempts:
            if check and res.returncode != 0:
                raise subprocess.CalledProcessError(
                    res.returncode, cmd, output=res.stdout, stderr=res.stderr
                )
            return res
        print(
            f"[run_colab] Transient error (exit {res.returncode}), retrying ({attempt}/{attempts}) in 3s...",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(3)
    raise RuntimeError("Unreachable")


def check_sessions(colab_bin: str, *, env: dict[str, str], dry_run: bool) -> str:
    res = run_cmd(
        [colab_bin, "sessions"],
        env=env,
        dry_run=dry_run,
        capture=True,
        check=False,
        cmd_timeout=30,
    )
    if res.stdout:
        print(res.stdout.rstrip(), flush=True)
    if res.stderr:
        print(res.stderr.rstrip(), file=sys.stderr, flush=True)
    return (res.stdout or "") + "\n" + (res.stderr or "")


def provision_gpu(
    colab_bin: str,
    session: str,
    gpu: str,
    *,
    env: dict[str, str],
    retries: int,
    retry_interval: int,
    allow_fallback: bool,
    dry_run: bool,
) -> str:
    target_gpu = gpu.upper()
    if target_gpu not in {"L4", "A100"}:
        raise ValueError(f"Unsupported GPU '{gpu}'. Use 'l4' or 'a100'.")

    capacity_keywords = ("503", "Service Unavailable", "allocation refused", "precondition failed", "capacity limit")

    def _try_provision(gpu_name: str, max_attempts: int) -> bool:
        for attempt in range(1, max_attempts + 1):
            print(
                f"[run_colab] Requesting {gpu_name} attempt {attempt}/{max_attempts}...",
                flush=True,
            )
            res = run_cmd(
                [colab_bin, "new", "-s", session, "--gpu", gpu_name],
                env=env,
                dry_run=dry_run,
                capture=True,
                check=False,
                cmd_timeout=90,
            )
            combined = f"{res.stdout or ''}\n{res.stderr or ''}"
            if res.returncode == 0:
                if res.stdout:
                    print(res.stdout.rstrip(), flush=True)
                if not dry_run:
                    time.sleep(5)
                return True

            print(combined.rstrip(), file=sys.stderr, flush=True)
            is_cap = (
                res.returncode == 124
                or "timeout" in combined.lower()
                or any(k.lower() in combined.lower() for k in capacity_keywords)
            )
            if not is_cap:
                raise RuntimeError(
                    f"Failed to provision {gpu_name} (exit {res.returncode})."
                )
            if attempt < max_attempts:
                print(
                    f"[run_colab] {gpu_name} capacity busy. Sleeping {retry_interval}s...",
                    flush=True,
                )
                if not dry_run:
                    time.sleep(retry_interval)
        return False

    if target_gpu == "L4":
        if _try_provision("L4", max(1, retries)):
            return "L4"
        raise RuntimeError("L4 unavailable after retries.")

    if _try_provision("A100", max(1, retries)):
        return "A100"

    if not allow_fallback:
        raise RuntimeError("A100 unavailable after retries and --no-fallback is set.")

    print("[run_colab] A100 unavailable after retries. Falling back to L4...", flush=True)
    if _try_provision("L4", 3):
        return "L4"
    raise RuntimeError("Both A100 and L4 unavailable after retries.")


SINGLE_ASSET_KEYS = (
    "image",
    "ref_image",
    "start_frame",
    "end_frame",
    "video",
    "ref_video",
    "audio",
    "depth_image",
)
LIST_ASSET_KEYS = ("ref_images", "ref_videos")


def collect_local_assets(tasks_data: dict, project_dir: Path, mode: str) -> list[tuple[Path, str]]:
    """Find local image/video/audio reference paths declared in tasks.json to upload."""
    section = tasks_data.get(mode, [])
    assets: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def _add_asset(job_id: str, raw_path: str) -> None:
        rel_posix = raw_path.replace("\\", "/").lstrip("/")
        local_path = (project_dir / rel_posix).resolve()
        if not local_path.exists():
            raise FileNotFoundError(
                f"Task '{job_id}' references missing local asset: {local_path}"
            )
        remote_path = posixpath.join("/content", rel_posix)
        if remote_path not in seen:
            seen.add(remote_path)
            assets.append((local_path, remote_path))

    for job in section:
        job_id = str(job.get("id", "?"))
        for key in SINGLE_ASSET_KEYS:
            val = job.get(key)
            if isinstance(val, str) and val.strip():
                _add_asset(job_id, val)
        for key in LIST_ASSET_KEYS:
            vals = job.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        _add_asset(job_id, item)
    return assets


def upload_assets(
    colab_bin: str,
    session: str,
    assets: Iterable[tuple[Path, str]],
    *,
    env: dict[str, str],
    dry_run: bool,
) -> None:
    asset_list = list(assets)
    if not asset_list:
        return

    remote_dirs = sorted({posixpath.dirname(r) for _, r in asset_list})
    mkdir_code = (
        "import os\n"
        + "\n".join(f"os.makedirs({d!r}, exist_ok=True)" for d in remote_dirs)
        + "\n"
    )
    run_cmd(
        [colab_bin, "exec", "-s", session, "--timeout", "60"],
        env=env,
        dry_run=dry_run,
        input_text=mkdir_code,
        net_retries=3,
        cmd_timeout=75,
    )
    for local_path, remote_path in asset_list:
        run_cmd(
            [colab_bin, "upload", "-s", session, str(local_path), remote_path],
            env=env,
            dry_run=dry_run,
            net_retries=3,
            cmd_timeout=180,
        )


def build_remote_runner_source(remote_engine_path: str, remote_output_dir: str) -> str:
    """Build the remote background runner script as clean standalone Python."""
    return (
        "import json, os, subprocess, sys\n"
        "env = os.environ.copy()\n"
        "env_path = '/content/pipeline_run/env.json'\n"
        "if os.path.exists(env_path):\n"
        "    with open(env_path, encoding='utf-8') as ef:\n"
        "        env.update(json.load(ef))\n"
        "    try:\n"
        "        os.remove(env_path)\n"
        "    except OSError:\n"
        "        pass\n"
        f"os.makedirs({remote_output_dir!r}, exist_ok=True)\n"
        "with open('/content/pipeline_run/engine.log', 'w', encoding='utf-8', buffering=1) as lf:\n"
        f"    p = subprocess.run([sys.executable, '-u', {remote_engine_path!r}], env=env, stdout=lf, stderr=subprocess.STDOUT)\n"
        "with open('/content/pipeline_run/status.txt', 'w', encoding='utf-8') as sf:\n"
        "    sf.write(f'DONE:{p.returncode}\\n')\n"
    )


def run_remote_engine_background(
    colab_bin: str,
    session: str,
    remote_engine_path: str,
    remote_output_dir: str,
    remote_env: dict[str, str],
    *,
    env: dict[str, str],
    poll_interval: int,
    dry_run: bool,
) -> None:
    """Launch engine script in Colab background and short-poll status/log."""
    runner_src = build_remote_runner_source(remote_engine_path, remote_output_dir)
    runner_b64 = base64.b64encode(runner_src.encode("utf-8")).decode("ascii")
    env_b64 = base64.b64encode(json.dumps(remote_env).encode("utf-8")).decode("ascii")

    launch_code = (
        "import base64, os, subprocess, sys\n"
        "os.makedirs('/content/pipeline_run', exist_ok=True)\n"
        f"os.makedirs({remote_output_dir!r}, exist_ok=True)\n"
        f"with open('/content/pipeline_run/env.json', 'wb') as f:\n"
        f"    f.write(base64.b64decode({env_b64!r}))\n"
        "os.chmod('/content/pipeline_run/env.json', 0o600)\n"
        f"with open('/content/pipeline_run/run_bg.py', 'wb') as f:\n"
        f"    f.write(base64.b64decode({runner_b64!r}))\n"
        "with open('/content/pipeline_run/status.txt', 'w', encoding='utf-8') as f:\n"
        "    f.write('RUNNING\\n')\n"
        "proc = subprocess.Popen(\n"
        "    [sys.executable, '/content/pipeline_run/run_bg.py'],\n"
        "    start_new_session=True,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "print(f'BG_LAUNCHED_PID={proc.pid}', flush=True)\n"
    )

    res = run_cmd(
        [colab_bin, "exec", "-s", session, "--timeout", "60"],
        env=env,
        dry_run=dry_run,
        capture=True,
        input_text=launch_code,
        net_retries=1,
        cmd_timeout=75,
    )
    if res.stdout:
        print(res.stdout.rstrip(), flush=True)
    if dry_run:
        return

    poll_code = (
        "import os\n"
        "st = 'MISSING'\n"
        "if os.path.exists('/content/pipeline_run/status.txt'):\n"
        "    st = open('/content/pipeline_run/status.txt', encoding='utf-8').read().strip()\n"
        "tail = ''\n"
        "if os.path.exists('/content/pipeline_run/engine.log'):\n"
        "    lines = open('/content/pipeline_run/engine.log', encoding='utf-8', errors='replace').read().splitlines()\n"
        "    tail = ' | '.join(l.strip() for l in lines[-4:] if l.strip())[-400:]\n"
        f"out_dir = {remote_output_dir!r}\n"
        "out_cnt = len(os.listdir(out_dir)) if os.path.isdir(out_dir) else 0\n"
        "print(f'POLL_STATUS={st}')\n"
        "print(f'POLL_OUT_COUNT={out_cnt}')\n"
        "print(f'POLL_TAIL={tail}')\n"
    )

    while True:
        time.sleep(max(5, poll_interval))
        poll_res = run_cmd(
            [colab_bin, "exec", "-s", session, "--timeout", "45"],
            env=env,
            dry_run=False,
            capture=True,
            check=False,
            input_text=poll_code,
            net_retries=3,
            cmd_timeout=60,
        )
        stdout = poll_res.stdout or ""
        status = "UNKNOWN"
        out_cnt = "?"
        tail = ""
        for line in stdout.splitlines():
            if line.startswith("POLL_STATUS="):
                status = line.split("=", 1)[1].strip()
            elif line.startswith("POLL_OUT_COUNT="):
                out_cnt = line.split("=", 1)[1].strip()
            elif line.startswith("POLL_TAIL="):
                tail = line.split("=", 1)[1].strip()
        print(f"[run_colab] Poll: status={status}, outputs={out_cnt} | {tail}", flush=True)

        if status.startswith("DONE:"):
            rc = int(status.split(":", 1)[1])
            if rc != 0:
                log_res = run_cmd(
                    [colab_bin, "exec", "-s", session, "--timeout", "45"],
                    env=env,
                    dry_run=False,
                    capture=True,
                    check=False,
                    input_text="print(open('/content/pipeline_run/engine.log', encoding='utf-8', errors='replace').read()[-4000:])",
                    cmd_timeout=60,
                )
                print(log_res.stdout or "", file=sys.stderr, flush=True)
                raise RuntimeError(f"Remote engine exited with code {rc}.")
            return


def download_outputs(
    colab_bin: str,
    session: str,
    remote_output_dir: str,
    local_output_dir: Path,
    *,
    env: dict[str, str],
    dry_run: bool,
) -> None:
    bundle_base = f"{remote_output_dir}_bundle"
    bundle_zip = f"{bundle_base}.zip"
    zip_code = (
        "import os, shutil\n"
        f"os.makedirs({remote_output_dir!r}, exist_ok=True)\n"
        f"shutil.make_archive({bundle_base!r}, 'zip', {remote_output_dir!r})\n"
        f"print('PACKED {bundle_zip}')\n"
    )
    run_cmd(
        [colab_bin, "exec", "-s", session, "--timeout", "120"],
        env=env,
        dry_run=dry_run,
        input_text=zip_code,
        net_retries=3,
        cmd_timeout=135,
    )

    local_output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        local_zip = Path(tmpdir) / "outputs_bundle.zip"
        run_cmd(
            [colab_bin, "download", "-s", session, bundle_zip, str(local_zip)],
            env=env,
            dry_run=dry_run,
            net_retries=3,
            cmd_timeout=300,
        )
        if not dry_run:
            with zipfile.ZipFile(local_zip, "r") as zf:
                zf.extractall(local_output_dir)
            print(f"[run_colab] Extracted outputs to {local_output_dir}", flush=True)


def launch_detached(log_file: Path) -> int:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    child_args = [sys.executable, "-u", str(Path(__file__).resolve())]
    skip_next = False
    for arg in sys.argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if arg == "--detach":
            continue
        if arg == "--log-file":
            skip_next = True
            continue
        if arg.startswith("--log-file="):
            continue
        child_args.append(arg)

    lf = log_file.open("w", encoding="utf-8")
    kwargs: dict = {
        "stdout": lf,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs.update(_win_hidden_kwargs())
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(child_args, **kwargs)
    lf.close()
    print(f"[run_colab] Detached background job started (PID={proc.pid})", flush=True)
    print(f"[run_colab] Log file: {log_file}", flush=True)
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a frozen Colab media engine against tasks.json with safe GPU lifecycle."
    )
    parser.add_argument("--project-dir", default=".", help="Project root containing engines & tasks.json")
    parser.add_argument("--mode", choices=["images", "videos"], default="images")
    parser.add_argument("--script", default=None, help="Override engine script path")
    parser.add_argument("--tasks", default="tasks.json", help="Tasks JSON path (relative to project-dir or absolute)")
    parser.add_argument("--requirements", default="requirements.txt", help="Optional requirements file for colab install -r")
    parser.add_argument("--output-dir", default=None, help="Override local output directory (default: <project-dir>/outputs)")
    parser.add_argument("--gpu", choices=["l4", "a100"], default="l4", help="Target GPU (default: l4)")
    parser.add_argument("--retries", type=int, default=6, help="GPU capacity retry count (default: 6)")
    parser.add_argument("--retry-interval", type=int, default=25, help="Seconds between GPU retries (default: 25)")
    parser.add_argument("--no-fallback", action="store_true", help="Do not fall back to L4 if A100 stays busy")
    parser.add_argument("--session", "-s", default="media-pipeline", help="Colab session name")
    parser.add_argument("--reuse-session", action="store_true", help="Reuse an already running session (skip colab new)")
    parser.add_argument("--skip-install", action="store_true", help="Skip colab install -r requirements.txt")
    parser.add_argument("--keep", action="store_true", help="Keep session alive after completion (default: auto-stop)")
    parser.add_argument("--poll-interval", type=int, default=15, help="Cloud background poll interval in seconds (default: 15)")
    parser.add_argument("--proxy", default=None, help="HTTP/HTTPS proxy URL (auto-detects OS system proxy if omitted)")
    parser.add_argument("--no-proxy", action="store_true", help="Disable automatic OS proxy detection")
    parser.add_argument("--detach", action="store_true", help="Run detached in background and write output to --log-file")
    parser.add_argument("--log-file", default=None, help="Log file path when using --detach")
    parser.add_argument("--env", action="append", default=[], help="Extra KEY=VALUE env vars for remote engine (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="Print colab commands without executing")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.detach:
        log_path = (
            Path(args.log_file).resolve()
            if args.log_file
            else (project_dir / "outputs" / f"colab_media_{args.mode}.log")
        )
        return launch_detached(log_path)

    colab_bin = resolve_colab_bin()
    proxy_url = resolve_proxy(args.proxy, args.no_proxy)
    env = build_env(proxy_url)
    if proxy_url:
        print(f"[run_colab] Using proxy: {_redact_proxy_url(proxy_url)}", flush=True)

    tasks_path = Path(args.tasks)
    if not tasks_path.is_absolute():
        tasks_path = project_dir / tasks_path
    if not tasks_path.exists():
        print(f"[run_colab] ERROR: tasks file not found: {tasks_path}", file=sys.stderr)
        return 1

    default_engine = "render_images.py" if args.mode == "images" else "render_videos.py"
    engine_path = Path(args.script) if args.script else (project_dir / default_engine)
    if not engine_path.is_absolute():
        engine_path = project_dir / engine_path
    if not engine_path.exists():
        print(f"[run_colab] ERROR: engine script not found: {engine_path}", file=sys.stderr)
        return 1

    req_path = Path(args.requirements)
    if not req_path.is_absolute():
        req_path = project_dir / req_path

    output_dir = Path(args.output_dir).resolve() if args.output_dir else (project_dir / "outputs")

    with tasks_path.open("r", encoding="utf-8") as f:
        tasks_data = json.load(f)

    assets = collect_local_assets(tasks_data, project_dir, args.mode)

    print("[run_colab] Checking active Colab sessions...", flush=True)
    check_sessions(colab_bin, env=env, dry_run=args.dry_run)

    provisioned = False
    try:
        if not args.reuse_session:
            actual_gpu = provision_gpu(
                colab_bin,
                args.session,
                args.gpu,
                env=env,
                retries=args.retries,
                retry_interval=args.retry_interval,
                allow_fallback=not args.no_fallback,
                dry_run=args.dry_run,
            )
            provisioned = True
            print(f"[run_colab] Active GPU: {actual_gpu} (session: {args.session})", flush=True)

        if req_path.exists() and not args.skip_install:
            run_cmd(
                [colab_bin, "install", "-s", args.session, "-r", str(req_path)],
                env=env,
                dry_run=args.dry_run,
                net_retries=3,
                cmd_timeout=600,
            )

        # Upload tasks.json, engine script, and any local input frames/reference images
        run_cmd(
            [colab_bin, "upload", "-s", args.session, str(tasks_path), "/content/tasks.json"],
            env=env,
            dry_run=args.dry_run,
            net_retries=3,
            cmd_timeout=120,
        )
        remote_engine = f"/content/{engine_path.name}"
        run_cmd(
            [colab_bin, "upload", "-s", args.session, str(engine_path), remote_engine],
            env=env,
            dry_run=args.dry_run,
            net_retries=3,
            cmd_timeout=120,
        )
        upload_assets(colab_bin, args.session, assets, env=env, dry_run=args.dry_run)

        remote_output_dir = f"/content/outputs_{args.mode}"
        remote_env: dict[str, str] = {
            "PIPELINE_TASKS": "/content/tasks.json",
            "PIPELINE_OUTPUT_DIR": remote_output_dir,
            "HF_XET_HIGH_PERFORMANCE": "1",
        }
        has_hf_token = False
        for kv in args.env:
            if "=" in kv:
                k, v = kv.split("=", 1)
                remote_env[k] = v
                if k == "HF_TOKEN" and v:
                    has_hf_token = True
        if not has_hf_token:
            token = resolve_hf_token()
            if token:
                remote_env["HF_TOKEN"] = token
                has_hf_token = True
                print("[run_colab] Detected local HF_TOKEN (will forward securely to Colab).", flush=True)

        if not has_hf_token:
            print(
                "[run_colab] Note: HF_TOKEN is not set. Public models work fine; "
                "gated Hugging Face repos (e.g. FLUX.1) will fail with 401.",
                flush=True,
            )

        run_remote_engine_background(
            colab_bin,
            args.session,
            remote_engine,
            remote_output_dir,
            remote_env,
            env=env,
            poll_interval=args.poll_interval,
            dry_run=args.dry_run,
        )

        # Verify remote outputs exist
        verify_code = (
            "import os\n"
            f"out = {remote_output_dir!r}\n"
            "files = [f for f in os.listdir(out)] if os.path.isdir(out) else []\n"
            "print(f'REMOTE_OUTPUT_COUNT={len(files)}')\n"
        )
        verify_res = run_cmd(
            [colab_bin, "exec", "-s", args.session, "--timeout", "60"],
            env=env,
            dry_run=args.dry_run,
            capture=True,
            check=False,
            input_text=verify_code,
            cmd_timeout=75,
        )
        if not args.dry_run and "REMOTE_OUTPUT_COUNT=0" in (verify_res.stdout or ""):
            raise RuntimeError(
                f"Remote engine produced 0 files in {remote_output_dir} (check engine log)."
            )

        download_outputs(
            colab_bin,
            args.session,
            remote_output_dir,
            output_dir,
            env=env,
            dry_run=args.dry_run,
        )
        return 0
    finally:
        if args.keep:
            print(
                f"[run_colab] --keep set; leaving session '{args.session}' running. "
                f"Remember to run: colab stop -s {args.session}",
                flush=True,
            )
        elif provisioned or args.reuse_session:
            print(f"[run_colab] Stopping session '{args.session}'...", flush=True)
            run_cmd(
                [colab_bin, "stop", "-s", args.session],
                env=env,
                dry_run=args.dry_run,
                check=False,
                net_retries=3,
                cmd_timeout=60,
            )
            check_sessions(colab_bin, env=env, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
