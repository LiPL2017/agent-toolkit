"""直接生成模型执行适配器（``direct_model``）。

仅依赖 Python 3.11+ 标准库，支持两类执行模式：
- ``http_api``：直连 ``openai_compatible`` 与 ``gemini_image`` HTTP API 生成或编辑图片；
- ``host_native``：编译 ``host_delegation.json`` 委托清单，交由宿主 Agent 调用内置能力并经
  ``studio_cli.py register-output`` 登记产物。

安全与计费契约：
- 严禁在 ``direct_jobs.json``、``manifest.json``、``raw.meta.json`` 或错误文本中持久化任何密钥；
- API Key 仅在 ``execute_batch`` 运行时通过 ``os.environ.get(api_key_env)`` 读取；
- Gemini 密钥仅通过 ``x-goog-api-key`` 请求头传递，严禁拼接到 URL 查询参数；
- 派发后的超时、断连、HTTP 5xx 或响应无法解析均标记为 ``unknown``（T11），禁止盲目重跑。
"""

from __future__ import annotations

import base64
import copy
import http.client
import json
import mimetypes
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import AdapterError, BaseAdapter

_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"
_DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
_DEFAULT_TIMEOUT_SEC = 120.0
_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"openai_compatible", "gemini_image"})
_DEFAULT_API_KEY_ENV: dict[str, str] = {
    "openai_compatible": "OPENAI_API_KEY",
    "gemini_image": "GEMINI_API_KEY",
}
_DEFAULT_EXPECTED_ARTIFACTS: list[dict[str, str]] = [
    {
        "id": "primary",
        "role": "primary",
        "filename": "primary.png",
        "media_type": "image/png",
    }
]

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INVALID_API_KEY_ENV_SENTINEL = "__INVALID_API_KEY_ENV__"
_INVALID_URL_SENTINEL = "__INVALID_URL__"
_CAMEL_UPPER_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_LOWER_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_BEARER_TOKEN_RE = re.compile(r"(?i)(Bearer\s+)\S+")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:key|api_key|token|access_token)=)[^&\s\"'<>]+")
_URL_FIELDS: frozenset[str] = frozenset({"base_url", "api_url", "endpoint", "endpoint_url"})
_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "token",
        "access_token",
        "auth_token",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "private_key",
        "access_key",
        "client_secret",
    }
)
_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "credential",
    "private_key",
    "access_key",
    "authorization",
)


def _normalize_key_name(key: str) -> str:
    """将短横线与 camelCase 键名归一化为小写 snake_case。"""
    step = _CAMEL_UPPER_BOUNDARY_RE.sub(r"\1_\2", key)
    step = _CAMEL_LOWER_BOUNDARY_RE.sub(r"\1_\2", step)
    return re.sub(r"[-_\s]+", "_", step).strip("_").lower()


def _is_secret_key(key: str) -> bool:
    """判断配置键名是否属于敏感凭证字段（显式放行 ``api_key_env`` 环境变量引用名）。"""
    normalized = _normalize_key_name(key)
    if normalized == "api_key_env":
        return False
    if normalized in _SECRET_EXACT_KEYS or normalized.endswith("_token"):
        return True
    return any(marker in normalized for marker in _SECRET_SUBSTRINGS)


def _sanitize_url(raw_url: Any) -> str | None:
    """剥离 URL 中的 userinfo、query 与 fragment，防止密钥随 URL 落盘。"""
    if not isinstance(raw_url, str):
        return None
    stripped = raw_url.strip()
    if not stripped:
        return None
    parsed = urllib.parse.urlsplit(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = f"{host}:{port}" if port is not None else host
    clean_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, netloc, clean_path, "", ""))


def _sanitize_value(value: Any) -> Any:
    """递归移除敏感凭证字段并清理 URL 查询参数，生成可安全落盘的配置快照。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, val in value.items():
            if not isinstance(key, str):
                cleaned[key] = _sanitize_value(val)
                continue
            if _is_secret_key(key):
                continue
            normalized = _normalize_key_name(key)
            if normalized == "api_key_env":
                if val is None:
                    continue
                if isinstance(val, str) and (
                    val == _INVALID_API_KEY_ENV_SENTINEL or _ENV_VAR_NAME_RE.fullmatch(val)
                ):
                    cleaned[key] = val
                else:
                    # 非法 api_key_env 替换为无效哨兵，既避免泄漏原值又阻止静默回退至默认环境变量
                    cleaned[key] = _INVALID_API_KEY_ENV_SENTINEL
                continue
            if normalized in _URL_FIELDS and isinstance(val, str):
                cleaned_url = _sanitize_url(val)
                cleaned[key] = (
                    cleaned_url if cleaned_url is not None else _INVALID_URL_SENTINEL
                )
                continue
            cleaned[key] = _sanitize_value(val)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(entry) for entry in value]
    return copy.deepcopy(value)


def _redact_secret(text: str, secret: str) -> str:
    """从错误或日志文本中脱敏已知 API Key、Bearer 令牌与 URL 查询密钥。"""
    redacted = text
    if secret:
        redacted = redacted.replace(secret, "[REDACTED]")
    redacted = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def ensure_within(root: Path, target: str | Path) -> Path:
    """校验目标路径解析后严格位于 ``root`` 目录之内，防止路径穿越。"""
    if not isinstance(target, (str, Path)):
        raise AdapterError(f"非法路径类型: {type(target).__name__}")
    raw_target = str(target)
    if "\x00" in raw_target:
        raise AdapterError("路径包含非法空字节")
    root_resolved = Path(root).expanduser().resolve()
    target_path = Path(target)
    target_resolved = (
        target_path.resolve()
        if target_path.is_absolute()
        else (root_resolved / target_path).resolve()
    )
    if not target_resolved.is_relative_to(root_resolved):
        raise AdapterError(f"路径越界拒绝访问: {raw_target!r}")
    return target_resolved


def _safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
    """校验 ``unit_id`` 为单个安全目录名并返回 ``raw/<unit_id>``。"""
    if (
        not unit_id
        or unit_id in (".", "..")
        or "/" in unit_id
        or "\\" in unit_id
        or "\x00" in unit_id
    ):
        raise AdapterError(f"非法的 unit_id: {unit_id!r}")
    return ensure_within(raw_root, unit_id)


def _safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录且不指向目录本身。"""
    if not relative_name or "\x00" in relative_name:
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = base_dir.resolve()
    candidate = ensure_within(base_resolved, relative_name)
    if candidate == base_resolved:
        raise AdapterError(f"{label}不能指向目录本身: {relative_name!r}")
    return candidate


def _write_json_lf(path: Path, data: Any) -> None:
    """以 UTF-8 编码和 LF 换行符写入 JSON 文件。"""
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _extract_profile_field(profile: dict[str, Any], field: str) -> Any:
    """按顶层优先、``options`` 次之的顺序读取引擎配置字段。"""
    if field in profile and profile[field] is not None:
        return profile[field]
    options = profile.get("options")
    if isinstance(options, dict) and field in options and options[field] is not None:
        return options[field]
    return None


def _resolve_timeout_sec(profile: dict[str, Any]) -> float:
    """解析超时秒数，默认 120 秒。"""
    raw = _extract_profile_field(profile, "timeout_sec")
    if raw is None:
        return _DEFAULT_TIMEOUT_SEC
    if isinstance(raw, bool):
        raise AdapterError(f"非法的 timeout_sec 配置: {raw!r}")
    timeout = float(raw)
    if timeout <= 0:
        raise AdapterError(f"timeout_sec 必须大于 0: {timeout!r}")
    return timeout


def _resolve_endpoint(
    provider: str | None,
    capability: str,
    model: str | None,
    base_url: str | None,
) -> str | None:
    """计算脱敏后的目标 HTTP API 端点 URL（不含任何查询参数）。"""
    if base_url == _INVALID_URL_SENTINEL:
        return None
    if provider == "openai_compatible":
        base = base_url or _DEFAULT_OPENAI_BASE_URL
        suffix = "/v1/images/edits" if capability == "single_image_edit" else "/v1/images/generations"
        return f"{base}{suffix}"
    if provider == "gemini_image":
        if not model:
            return None
        base = base_url or _DEFAULT_GEMINI_BASE_URL
        safe_model = urllib.parse.quote(model, safe="-_.")
        return f"{base}/v1beta/models/{safe_model}:generateContent"
    return None


def _extract_reference_paths(inputs: Any) -> list[str]:
    """递归提取输入字段中的全部参考文件路径字符串。"""
    paths: list[str] = []
    if isinstance(inputs, str) and inputs:
        paths.append(inputs)
    elif isinstance(inputs, list):
        for entry in inputs:
            paths.extend(_extract_reference_paths(entry))
    elif isinstance(inputs, dict):
        for entry in inputs.values():
            paths.extend(_extract_reference_paths(entry))
    return paths


def _pick_reference_image(inputs: Any) -> str | None:
    """从 ``spec_pro.inputs`` 提取单图编辑的主参考图相对路径。"""
    if isinstance(inputs, dict):
        image_ref = inputs.get("image")
        if isinstance(image_ref, str) and image_ref:
            return image_ref
    elif isinstance(inputs, list) and inputs:
        first = inputs[0]
        if isinstance(first, str) and first:
            return first
    return None


def _pick_primary_artifact(item: dict[str, Any]) -> dict[str, Any]:
    """选择主输出产物描述（优先 ``role == 'primary'``，否则取首项）。"""
    expected = item.get("expected_artifacts")
    if isinstance(expected, list) and expected:
        for art in expected:
            if isinstance(art, dict) and art.get("role") == "primary":
                return art
        if isinstance(expected[0], dict):
            return expected[0]
    return _DEFAULT_EXPECTED_ARTIFACTS[0]


def _encode_multipart_form_data(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
) -> tuple[bytes, str]:
    """使用纯标准库构造 ``multipart/form-data`` 请求体与 ``Content-Type`` 头。"""
    boundary = f"----StudioBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{value}\r\n".encode("utf-8"))

    safe_name = filename.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _build_register_command(
    project_dir: Path,
    run_id: str,
    unit_id: str,
    artifact_id: str,
    expected_filename: str,
) -> str:
    """生成 ``host_native`` 模式下供宿主 Agent 调用的 ``studio_cli.py register-output`` 提示命令。"""
    proj_str = Path(project_dir).resolve().as_posix()
    placeholder = f"<generated_{unit_id}_{expected_filename}>"
    return (
        "python skills/studio-orchestrator/scripts/studio_cli.py register-output "
        f'--project-dir "{proj_str}" '
        f"--run-id {run_id} "
        f"--unit-id {unit_id} "
        f"--artifact-id {artifact_id} "
        f'--file "{placeholder}" '
        "--provider host"
    )


def _extract_response_seed(payload: dict[str, Any], extra: dict[str, Any] | None = None) -> int | None:
    """仅从服务端响应体显式返回的整数 ``seed`` 字段提取真实种子，绝不伪造。"""
    for source in (payload, extra):
        if not isinstance(source, dict):
            continue
        raw_seed = source.get("seed")
        if isinstance(raw_seed, int) and not isinstance(raw_seed, bool):
            return raw_seed
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁用 HTTP 重定向，防止付费 POST 被 307/308 重放或向跳转目标转发 API Key。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _build_item_result(
    *,
    item_status: str,
    provider: str,
    model: str | None,
    seed: int | None,
    raw_outputs: dict[str, str] | None = None,
    raw_meta_path: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """构造符合 ``BaseAdapter.execute_batch`` 契约的单单元结果字典。"""
    return {
        "item_status": item_status,
        "provider": provider,
        "model": model,
        "seed": seed,
        "raw_outputs": raw_outputs if raw_outputs is not None else {},
        "raw_meta_path": raw_meta_path,
        "error": error,
    }


def _read_bounded_bytes(resp: Any, limit: int = 4096) -> bytes:
    """最多读取 ``limit`` 字节用于错误摘要，避免异常响应体耗尽内存。"""
    try:
        return resp.read(limit)
    except OSError:
        return b""


class DirectModelAdapter(BaseAdapter):
    """直接生成模型后端适配器（支持 HTTP API 直连与 ``host_native`` 宿主委托）。"""

    adapter_id: str = "direct_model"
    execution_mode: str = "http_api"
    is_paid: bool = True

    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """编译脱敏任务清单：``http_api`` 输出 ``direct_jobs.json``，``host_native`` 输出 ``host_delegation.json``。"""
        proj_dir = Path(project_dir)
        target_run_dir = Path(run_dir)
        target_run_dir.mkdir(parents=True, exist_ok=True)

        sanitized_profile = _sanitize_value(profile if isinstance(profile, dict) else {})
        effective_mode = str(sanitized_profile.get("execution_mode") or self.execution_mode)

        if effective_mode == "host_native":
            run_id = target_run_dir.name
            delegation_jobs: list[dict[str, Any]] = []
            for item in items:
                unit_id = str(item["unit_id"])
                spec_pro = item.get("spec_pro") or {}
                inputs = spec_pro.get("inputs")
                expected_artifacts = item.get("expected_artifacts") or _DEFAULT_EXPECTED_ARTIFACTS
                expected_outputs: list[dict[str, Any]] = []
                register_commands: list[str] = []
                for art in expected_artifacts:
                    art_id = str(art.get("id") or "primary")
                    filename = str(art.get("filename") or f"{art_id}.png")
                    expected_outputs.append(
                        {
                            "id": art_id,
                            "role": str(art.get("role") or "primary"),
                            "filename": filename,
                            "media_type": str(art.get("media_type") or ""),
                            "expected_raw_path": (Path("raw") / unit_id / filename).as_posix(),
                        }
                    )
                    register_commands.append(
                        _build_register_command(proj_dir, run_id, unit_id, art_id, filename)
                    )

                delegation_jobs.append(
                    {
                        "unit_id": unit_id,
                        "target_revision": int(
                            item.get("target_revision") or (int(item.get("base_revision", 0)) + 1)
                        ),
                        "capability": item.get("capability") or spec_pro.get("capability"),
                        "prompt": spec_pro.get("prompt"),
                        "full_prompt": spec_pro.get("full_prompt", spec_pro.get("prompt")),
                        "summary_plain": str(item.get("summary_plain") or ""),
                        "reference_inputs": _extract_reference_paths(inputs),
                        "expected_outputs": expected_outputs,
                        "register_commands": register_commands,
                        "metadata_note": "仅在宿主工具真实返回时传入 --model / --seed，切勿伪造。",
                    }
                )

            payload = {
                "adapter": self.adapter_id,
                "execution_mode": "host_native",
                "run_id": run_id,
                "profile": sanitized_profile,
                "jobs": delegation_jobs,
            }
            _write_json_lf(target_run_dir / "host_delegation.json", payload)
            return {
                "native_files": ["host_delegation.json"],
                "estimated_dispatches": len(items),
            }

        jobs: list[dict[str, Any]] = []
        for item in items:
            item_profile = _sanitize_value(
                item.get("profile") if isinstance(item.get("profile"), dict) else sanitized_profile
            )
            spec_pro = item.get("spec_pro") or {}
            capability = str(item.get("capability") or spec_pro.get("capability") or "image_generation")
            provider_raw = _extract_profile_field(item_profile, "provider")
            provider = str(provider_raw) if isinstance(provider_raw, str) and provider_raw else None
            model_raw = _extract_profile_field(item_profile, "model")
            model = str(model_raw) if isinstance(model_raw, str) and model_raw else None
            raw_base_url = _extract_profile_field(item_profile, "base_url")
            if raw_base_url is None:
                base_url = None
            else:
                sanitized_base = _sanitize_url(raw_base_url)
                base_url = sanitized_base if sanitized_base is not None else _INVALID_URL_SENTINEL
            endpoint = _resolve_endpoint(provider or None, capability, model, base_url)
            raw_env_name = _extract_profile_field(item_profile, "api_key_env")
            if raw_env_name is None:
                api_key_env = _DEFAULT_API_KEY_ENV.get(provider) if provider else None
            elif isinstance(raw_env_name, str) and (
                raw_env_name != _INVALID_API_KEY_ENV_SENTINEL
                and _ENV_VAR_NAME_RE.fullmatch(raw_env_name)
            ):
                api_key_env = raw_env_name
            else:
                api_key_env = _INVALID_API_KEY_ENV_SENTINEL
            timeout_raw = _extract_profile_field(item_profile, "timeout_sec")

            jobs.append(
                {
                    "unit_id": str(item["unit_id"]),
                    "target_revision": int(
                        item.get("target_revision") or (int(item.get("base_revision", 0)) + 1)
                    ),
                    "capability": capability,
                    "provider": provider,
                    "model": model,
                    "base_url": base_url,
                    "endpoint": endpoint,
                    "api_key_env": api_key_env,
                    "timeout_sec": timeout_raw if timeout_raw is not None else _DEFAULT_TIMEOUT_SEC,
                    "prompt": spec_pro.get("prompt"),
                    "full_prompt": spec_pro.get("full_prompt", spec_pro.get("prompt")),
                    "inputs": copy.deepcopy(spec_pro.get("inputs")),
                    "expected_artifacts": copy.deepcopy(
                        item.get("expected_artifacts") or _DEFAULT_EXPECTED_ARTIFACTS
                    ),
                }
            )

        jobs_payload = {
            "adapter": self.adapter_id,
            "execution_mode": effective_mode,
            "profile": sanitized_profile,
            "jobs": jobs,
        }
        _write_json_lf(target_run_dir / "direct_jobs.json", jobs_payload)
        return {
            "native_files": ["direct_jobs.json"],
            "estimated_dispatches": len(items),
        }

    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """执行 HTTP API 生成批次；支持 ``dry_run`` 预览、密钥运行时读取与 T11 ``unknown`` 保护。"""
        proj_dir = Path(project_dir)
        target_run_dir = Path(run_dir)
        items = manifest.get("items") or []
        effective_mode = str(manifest.get("execution_mode") or self.execution_mode)

        if not dry_run and effective_mode == "host_native":
            raise AdapterError("host_native 批次应交由宿主执行并调用 register_output 登记产物")

        results_items: dict[str, dict[str, Any]] = {}
        succeeded_count = 0
        failed_count = 0
        unknown_count = 0

        for item in items:
            unit_id = str(item["unit_id"])
            spec_pro = item.get("spec_pro") or {}
            capability = str(item.get("capability") or spec_pro.get("capability") or "image_generation")
            prompt = spec_pro.get("prompt")
            full_prompt = spec_pro.get("full_prompt", prompt)
            params = spec_pro.get("params") if isinstance(spec_pro.get("params"), dict) else {}

            raw_profile = item.get("profile") or manifest.get("profile") or {}
            profile = raw_profile if isinstance(raw_profile, dict) else {}
            provider_raw = _extract_profile_field(profile, "provider")
            provider = str(provider_raw).strip() if isinstance(provider_raw, str) else ""
            model_raw = _extract_profile_field(profile, "model")
            model = str(model_raw).strip() if isinstance(model_raw, str) and model_raw.strip() else None
            raw_base_url = _extract_profile_field(profile, "base_url")
            base_url = _sanitize_url(raw_base_url) if raw_base_url is not None else None
            endpoint = _resolve_endpoint(provider or None, capability, model, base_url)
            raw_env_name = _extract_profile_field(profile, "api_key_env")
            if raw_env_name is None:
                api_key_env = _DEFAULT_API_KEY_ENV.get(provider, "")
            elif isinstance(raw_env_name, str):
                api_key_env = raw_env_name.strip()
            else:
                api_key_env = _INVALID_API_KEY_ENV_SENTINEL

            if dry_run:
                dry_env_name = (
                    api_key_env
                    if (
                        api_key_env != _INVALID_API_KEY_ENV_SENTINEL
                        and _ENV_VAR_NAME_RE.fullmatch(api_key_env)
                    )
                    else None
                )
                results_items[unit_id] = {
                    "item_status": "succeeded",
                    "provider": provider or effective_mode,
                    "model": model,
                    "seed": None,
                    "endpoint": endpoint,
                    "api_key_env": dry_env_name,
                    "raw_outputs": {},
                    "raw_meta_path": None,
                    "error": None,
                }
                continue

            # 派发前本地参数与凭证校验：失败一律标记 failed 且绝不发起网络请求
            if provider not in _SUPPORTED_PROVIDERS:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider or "unknown",
                    model=model,
                    seed=None,
                    error=f"unsupported_provider:{provider}",
                )
                continue

            if raw_base_url is not None and base_url is None:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error="invalid_base_url",
                )
                continue

            try:
                timeout_sec = _resolve_timeout_sec(profile)
            except (AdapterError, ValueError, TypeError) as exc:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error=f"invalid_timeout_sec:{exc}",
                )
                continue

            if (
                api_key_env == _INVALID_API_KEY_ENV_SENTINEL
                or not _ENV_VAR_NAME_RE.fullmatch(api_key_env)
            ):
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error="invalid_api_key_env_name",
                )
                continue

            api_key = os.environ.get(api_key_env, "").strip()
            if not api_key:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error=f"missing_api_key_env:{api_key_env}",
                )
                continue

            if provider == "gemini_image" and not model:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error="missing_model_for_gemini_image",
                )
                continue

            assert endpoint is not None

            # 校验输出目标路径，避免派发后才发现路径非法造成计费浪费
            art_spec = _pick_primary_artifact(item)
            art_id = str(art_spec.get("id") or "primary")
            expected_filename = str(art_spec.get("filename") or f"{art_id}.png")
            try:
                unit_raw_dir = _safe_unit_dir(target_run_dir / "raw", unit_id)
                out_path = _safe_child_path(unit_raw_dir, expected_filename, label="artifact filename")
            except AdapterError as exc:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    model=model,
                    seed=None,
                    error=_redact_secret(str(exc), api_key),
                )
                continue

            # 单图编辑需在派发前校验参考图路径位于项目目录内且真实存在
            ref_path: Path | None = None
            ref_bytes: bytes = b""
            ref_mime: str = "image/png"
            if capability == "single_image_edit":
                ref_rel = _pick_reference_image(spec_pro.get("inputs"))
                if not ref_rel:
                    failed_count += 1
                    results_items[unit_id] = _build_item_result(
                        item_status="failed",
                        provider=provider,
                        model=model,
                        seed=None,
                        error="missing_reference_image",
                    )
                    continue
                try:
                    ref_path = ensure_within(proj_dir, ref_rel)
                    if not ref_path.is_file():
                        raise AdapterError(f"reference_image_not_found:{ref_rel}")
                    ref_bytes = ref_path.read_bytes()
                    ref_mime = mimetypes.guess_type(ref_path.name)[0] or "image/png"
                except (AdapterError, OSError) as exc:
                    failed_count += 1
                    results_items[unit_id] = _build_item_result(
                        item_status="failed",
                        provider=provider,
                        model=model,
                        seed=None,
                        error=_redact_secret(f"invalid_reference_input:{exc}", api_key),
                    )
                    continue

            # 构造对应供应商的真实 HTTP 请求
            if provider == "openai_compatible":
                req = self._build_openai_request(
                    endpoint=endpoint,
                    api_key=api_key,
                    capability=capability,
                    prompt=str(prompt) if prompt is not None else "",
                    model=model,
                    params=params,
                    ref_path=ref_path,
                    ref_bytes=ref_bytes,
                    ref_mime=ref_mime,
                )
            else:
                req = self._build_gemini_request(
                    endpoint=endpoint,
                    api_key=api_key,
                    capability=capability,
                    prompt=str(prompt) if prompt is not None else "",
                    ref_bytes=ref_bytes,
                    ref_mime=ref_mime,
                )

            # 发起网络调用：4xx 标记 failed；3xx 重定向 / 5xx / 超时 / 断连 / 200 解析失败一律标记 unknown（T11）
            item_status, http_status, image_bytes, resolved_seed, err_msg = self._dispatch_and_decode(
                req=req,
                provider=provider,
                api_key=api_key,
                timeout_sec=timeout_sec,
            )

            if item_status != "succeeded" or not image_bytes:
                if item_status == "failed":
                    failed_count += 1
                else:
                    unknown_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status=item_status,
                    provider=provider,
                    model=model,
                    seed=None,
                    error=err_msg,
                )
                continue

            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(image_bytes)

            raw_meta = {
                "id": unit_id,
                "provider": provider,
                "model": model,
                "seed": resolved_seed,
                "prompt": prompt,
                "full_prompt": full_prompt,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "http_status": http_status,
            }
            raw_meta_file = unit_raw_dir / "raw.meta.json"
            _write_json_lf(raw_meta_file, raw_meta)

            succeeded_count += 1
            results_items[unit_id] = _build_item_result(
                item_status="succeeded",
                provider=provider,
                model=model,
                seed=resolved_seed,
                raw_outputs={art_id: (Path("raw") / unit_id / expected_filename).as_posix()},
                raw_meta_path=(Path("raw") / unit_id / "raw.meta.json").as_posix(),
                error=None,
            )

        if dry_run:
            overall_status = "dry_run"
        elif not items:
            overall_status = "failed"
        elif unknown_count > 0:
            overall_status = "unknown"
        elif failed_count == 0:
            overall_status = "succeeded"
        elif succeeded_count == 0:
            overall_status = "failed"
        else:
            overall_status = "partial_succeeded"

        return {
            "status": overall_status,
            "items": results_items,
        }

    def _build_openai_request(
        self,
        *,
        endpoint: str,
        api_key: str,
        capability: str,
        prompt: str,
        model: str | None,
        params: dict[str, Any],
        ref_path: Path | None,
        ref_bytes: bytes,
        ref_mime: str,
    ) -> urllib.request.Request:
        """构造 ``openai_compatible`` 文生图 JSON 或单图编辑 multipart/form-data 请求。"""
        headers = {"Authorization": f"Bearer {api_key}"}
        if capability == "single_image_edit":
            assert ref_path is not None
            fields: list[tuple[str, str]] = [
                ("prompt", prompt),
                ("response_format", "b64_json"),
            ]
            if model:
                fields.append(("model", model))
            if isinstance(params.get("size"), str) and params["size"].strip():
                fields.append(("size", params["size"].strip()))
            body, content_type = _encode_multipart_form_data(
                fields=fields,
                file_field="image",
                filename=ref_path.name,
                content_type=ref_mime,
                file_bytes=ref_bytes,
            )
            headers["Content-Type"] = content_type
            return urllib.request.Request(endpoint, data=body, headers=headers, method="POST")

        payload: dict[str, Any] = {
            "prompt": prompt,
            "response_format": "b64_json",
        }
        if model:
            payload["model"] = model
        if isinstance(params.get("size"), str) and params["size"].strip():
            payload["size"] = params["size"].strip()
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        return urllib.request.Request(endpoint, data=body, headers=headers, method="POST")

    def _build_gemini_request(
        self,
        *,
        endpoint: str,
        api_key: str,
        capability: str,
        prompt: str,
        ref_bytes: bytes,
        ref_mime: str,
    ) -> urllib.request.Request:
        """构造 ``gemini_image`` 请求，密钥仅置于 ``x-goog-api-key`` 请求头中。"""
        parts: list[dict[str, Any]] = []
        if capability == "single_image_edit":
            parts.append(
                {
                    "inlineData": {
                        "mimeType": ref_mime,
                        "data": base64.b64encode(ref_bytes).decode("ascii"),
                    }
                }
            )
        parts.append({"text": prompt})
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        return urllib.request.Request(endpoint, data=body, headers=headers, method="POST")

    def _dispatch_and_decode(
        self,
        *,
        req: urllib.request.Request,
        provider: str,
        api_key: str,
        timeout_sec: float,
    ) -> tuple[str, int | None, bytes | None, int | None, str | None]:
        """发送禁重定向 HTTP 请求并解码图片字节流，区分 ``failed``（4xx）与 ``unknown``（3xx/5xx/超时/断连）。"""
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout_sec) as resp:
                http_status = int(getattr(resp, "status", 200))
                raw_body = resp.read()
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return "unknown", exc.code, None, None, f"http_redirect_blocked_{exc.code}"
            snippet = _redact_secret(
                _read_bounded_bytes(exc).decode("utf-8", errors="replace").strip(),
                api_key,
            )
            status = "failed" if 400 <= exc.code < 500 else "unknown"
            return (
                status,
                exc.code,
                None,
                None,
                f"http_{exc.code}:{snippet}" if snippet else f"http_{exc.code}",
            )
        except (TimeoutError, socket.timeout) as exc:
            return "unknown", None, None, None, f"timeout:{_redact_secret(str(exc), api_key)}"
        except urllib.error.URLError as exc:
            return "unknown", None, None, None, f"network_error:{_redact_secret(str(exc.reason), api_key)}"
        except (http.client.HTTPException, OSError) as exc:
            return "unknown", None, None, None, f"connection_error:{_redact_secret(str(exc), api_key)}"

        # 服务端已返回 HTTP 200（可能已计费），后续解析或图片 URL 下载异常统一标为 unknown 避免重复扣费
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return (
                "unknown",
                http_status,
                None,
                None,
                f"invalid_json_response:{_redact_secret(str(exc), api_key)}",
            )

        if not isinstance(payload, dict):
            return "unknown", http_status, None, None, "invalid_response_payload"

        if provider == "openai_compatible":
            return self._parse_openai_response(payload, http_status, api_key, timeout_sec)
        return self._parse_gemini_response(payload, http_status, api_key)

    def _parse_openai_response(
        self,
        payload: dict[str, Any],
        http_status: int,
        api_key: str,
        timeout_sec: float,
    ) -> tuple[str, int, bytes | None, int | None, str | None]:
        """解析 ``openai_compatible`` 响应中的 ``b64_json`` 或回退下载 ``url``，不伪造 ``seed``。"""
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return "unknown", http_status, None, None, "missing_image_data"

        first = data[0]
        resolved_seed = _extract_response_seed(payload, first)
        b64_value = first.get("b64_json")
        if isinstance(b64_value, str) and b64_value.strip():
            try:
                image_bytes = base64.b64decode(b64_value, validate=True)
            except (ValueError, base64.binascii.Error) as exc:
                return "unknown", http_status, None, None, f"invalid_base64_image:{exc}"
            if not image_bytes:
                return "unknown", http_status, None, None, "empty_image_bytes"
            return "succeeded", http_status, image_bytes, resolved_seed, None

        image_url = first.get("url")
        if isinstance(image_url, str) and image_url.strip():
            parsed = urllib.parse.urlsplit(image_url.strip())
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                return "unknown", http_status, None, None, "invalid_image_download_url"
            # 下载签名图片 URL 时不附加 Authorization 请求头，防止向第三方 CDN 泄漏 API Key
            dl_req = urllib.request.Request(image_url.strip(), method="GET")
            try:
                with urllib.request.urlopen(dl_req, timeout=timeout_sec) as dl_resp:
                    image_bytes = dl_resp.read()
            except (
                urllib.error.HTTPError,
                urllib.error.URLError,
                TimeoutError,
                socket.timeout,
                http.client.HTTPException,
                OSError,
            ) as exc:
                return (
                    "unknown",
                    http_status,
                    None,
                    None,
                    f"image_download_error:{_redact_secret(str(exc), api_key)}",
                )
            if not image_bytes:
                return "unknown", http_status, None, None, "empty_downloaded_image"
            return "succeeded", http_status, image_bytes, resolved_seed, None

        return "unknown", http_status, None, None, "missing_b64_or_url"

    def _parse_gemini_response(
        self,
        payload: dict[str, Any],
        http_status: int,
        api_key: str,
    ) -> tuple[str, int, bytes | None, int | None, str | None]:
        """解析 ``gemini_image`` 响应中的 ``inlineData`` / ``inline_data`` 图片字节，不伪造 ``seed``。"""
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            return "unknown", http_status, None, None, "missing_candidates"

        content = candidates[0].get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            return "unknown", http_status, None, None, "missing_candidate_parts"

        resolved_seed = _extract_response_seed(payload)
        for part in parts:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if not isinstance(inline, dict):
                continue
            b64_value = inline.get("data")
            if isinstance(b64_value, str) and b64_value.strip():
                try:
                    image_bytes = base64.b64decode(b64_value, validate=True)
                except (ValueError, base64.binascii.Error) as exc:
                    return (
                        "unknown",
                        http_status,
                        None,
                        None,
                        f"invalid_base64_image:{_redact_secret(str(exc), api_key)}",
                    )
                if not image_bytes:
                    return "unknown", http_status, None, None, "empty_image_bytes"
                return "succeeded", http_status, image_bytes, resolved_seed, None

        return "unknown", http_status, None, None, "missing_inline_image_data"
