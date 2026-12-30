"""双契约管理、双指纹精准标脏、作用域提交与 Intake 原子移交。

本模块仅依赖 Python 3.11+ 标准库，依托 ``studio_paths`` 提供的路径安全、
原子 JSON 读写与项目级互斥写锁，维护 ``project.json`` 与 ``assets_bible.json`` 的一致性。
"""

from __future__ import annotations

if __package__:
    from . import visual_analysis
else:
    import visual_analysis

import copy
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any

try:
    from .studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        resolve_studio_root,
        validate_identifier,
    )
except ImportError:
    from studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        resolve_studio_root,
        validate_identifier,
    )

SCHEMA_VERSION = "1.0"

# 单元状态唯一真源（SSOT）允许枚举集合
VALID_UNIT_STATUSES: frozenset[str] = frozenset(
    {
        "plan_draft",
        "pending",
        "generated",
        "awaiting_human",
        "critic_passed",
        "critic_retry",
        "needs_human",
        "locked",
        "rework",
        "stale",
    }
)

# 依赖变化时需要被自动标脏的已产出/已流转状态
STALE_ELIGIBLE_STATUSES: frozenset[str] = frozenset(
    {
        "generated",
        "awaiting_human",
        "critic_passed",
        "needs_human",
        "locked",
        "critic_retry",
    }
)

# 项目目录标准子目录结构
PROJECT_SUBDIRS: tuple[str, ...] = (
    "refs",
    "outputs",
    "reviews",
    "deliverables",
    "work/runs",
    "work/intake_snapshots",
)

# 双契约必填顶层字段
PROJECT_REQUIRED_KEYS: tuple[str, ...] = (
    "schema_version",
    "project_name",
    "domain_id",
    "project_revision",
    "synced_bible_hash",
    "current_stage_id",
    "applied_review_ids",
    "engine_profiles",
    "stages",
    "groups",
    "units",
    "deliverables",
)

BIBLE_REQUIRED_KEYS: tuple[str, ...] = (
    "schema_version",
    "audit_hash",
    "project_name",
    "domain_id",
    "user_brief_plain",
    "global_sections",
    "reference_assets",
    "subjects",
)

# commit_proposal 允许在 project 作用域修改的顶层结构字段白名单
PROJECT_MUTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "current_stage_id",
        "groups",
        "units",
        "engine_profiles",
        "deliverables",
        "stages",
    }
)

# commit_proposal 在 unit 作用域禁止修改的字段（防止篡改标识或写入冗余 locked 布尔）
UNIT_FORBIDDEN_FIELDS: frozenset[str] = frozenset({"id", "locked"})

# commit_proposal 允许的作用域集合
VALID_PROPOSAL_SCOPES: frozenset[str] = frozenset({"unit", "group", "bible", "project"})

# Intake 快照命名正则
_SNAPSHOT_RE = re.compile(r"^intake_(\d+)\.json$")


class ContractError(StudioError):
    """契约校验失败、领域包缺失、版本冲突或非法作用域提交异常。"""


def _canonical_json(data: Any) -> str:
    """将数据结构序列化为确定性紧凑 JSON 字符串，用于哈希计算。"""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    """计算 UTF-8 文本的带前缀 SHA-256 指纹。"""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_audit_hash(bible: dict[str, Any]) -> str:
    """计算 ``assets_bible.json`` 的规范化审计哈希（排除顶层 ``audit_hash`` 字段）。"""
    payload = {k: v for k, v in bible.items() if k != "audit_hash"}
    return _sha256_text(_canonical_json(payload))


def compute_file_sha256(path: Path) -> str:
    """分块读取真实文件字节并计算带 ``sha256:`` 前缀的 SHA-256 指纹。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _resolve_domain_location(
    domain_id: str,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> tuple[Path, Path]:
    """解析并返回受信任 ``(domains_root, domain_json_path)``。

    绝不从用户项目 JSON 读取外部路径，所有 ``domain_id`` 必须先通过标识符校验。
    """
    validated_id = validate_identifier(domain_id, label="domain_id")
    root = resolve_studio_root(studio_root)

    search_roots: list[Path] = [(root / "domains").resolve()]
    if extra_domains_dir is not None:
        search_roots.append(Path(extra_domains_dir).expanduser().resolve())

    for domains_dir in search_roots:
        if not domains_dir.is_dir():
            continue
        candidate = ensure_within(domains_dir, Path(validated_id) / "domain.json")
        if candidate.is_file():
            return domains_dir, candidate

    raise ContractError(f"未找到领域包声明: {validated_id!r}")


def load_domain(
    domain_id: str,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> dict[str, Any]:
    """从受信任根目录（及可选测试夹具目录）加载并校验领域包 ``domain.json``。

    绝不从用户项目 JSON 读取外部路径，所有 ``domain_id`` 必须先通过标识符校验。
    """
    validated_id = validate_identifier(domain_id, label="domain_id")
    _domains_root, domain_path = _resolve_domain_location(
        validated_id,
        studio_root=studio_root,
        extra_domains_dir=extra_domains_dir,
    )

    data = read_json(domain_path)
    if not isinstance(data, dict):
        raise ContractError(f"领域包内容必须是 JSON 对象: {domain_path}")
    if data.get("domain_id") != validated_id:
        raise ContractError(
            f"领域包 domain_id 不匹配: 期望 {validated_id!r}，实际 {data.get('domain_id')!r}"
        )
    if not isinstance(data.get("stages"), list):
        raise ContractError(f"领域包缺少有效的 stages 列表: {domain_path}")
    return data


def _run_domain_validator(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    domain: dict[str, Any],
    trusted_domains_root: Path,
    domain_path: Path,
) -> list[str]:
    """从受信任领域目录动态加载并执行可选的 ``validator.py`` 校验插件。"""
    validator_path = ensure_within(trusted_domains_root, domain_path.parent / "validator.py")
    if not validator_path.is_file():
        return []

    domain_id = str(domain["domain_id"]).replace("-", "_")
    path_digest = hashlib.sha256(str(validator_path).encode("utf-8")).hexdigest()[:12]
    module_name = f"_studio_domain_validator_{domain_id}_{path_digest}"
    spec = importlib.util.spec_from_file_location(module_name, validator_path)
    if spec is None or spec.loader is None:
        raise ContractError(f"无法构建领域校验插件加载规范: {validator_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    validate_fn = getattr(module, "validate_domain", None)
    if not callable(validate_fn):
        raise ContractError(f"领域校验插件缺少可调用入口 validate_domain: {validator_path}")

    result = validate_fn(project_dir, project, bible, domain)
    if not isinstance(result, list) or not all(isinstance(item, str) for item in result):
        raise ContractError(
            f"领域校验插件 validate_domain 返回值必须是 list[str]: {validator_path}"
        )
    return result


def active_stages(domain: dict[str, Any]) -> list[dict[str, Any]]:
    """过滤掉 ``status_hint == "planned"`` 的占位阶段，返回当前活跃阶段深拷贝列表。"""
    return [
        copy.deepcopy(stage)
        for stage in domain.get("stages", [])
        if isinstance(stage, dict) and stage.get("status_hint") != "planned"
    ]


def init_project(
    project_dir: Path,
    project_name: str,
    domain_id: str,
    user_brief_plain: str = "",
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
    default_adapter: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """初始化项目目录骨架与双契约文件（``assets_bible.json`` 与 ``project.json``）。"""
    validated_adapter = (
        validate_identifier(default_adapter, label="adapter")
        if default_adapter is not None
        else None
    )
    domain = load_domain(
        domain_id,
        studio_root=studio_root,
        extra_domains_dir=extra_domains_dir,
    )
    stages_def = active_stages(domain)
    if not stages_def:
        raise ContractError(f"领域包 {domain_id!r} 不包含任何活跃阶段")

    engine_profiles = copy.deepcopy(domain.get("default_engine_profiles", {}))
    if validated_adapter is not None and isinstance(engine_profiles, dict):
        for profile in engine_profiles.values():
            if isinstance(profile, dict):
                original_adapter = profile.get("adapter")
                profile["adapter"] = validated_adapter
                # 切换为不同适配器时，剥离旧的 execution_mode 与 api_key_env，防止残留如 http_api
                if validated_adapter != original_adapter:
                    profile.pop("execution_mode", None)
                    profile.pop("api_key_env", None)

    proj_dir = Path(project_dir)
    for rel_dir in PROJECT_SUBDIRS:
        (proj_dir / rel_dir).mkdir(parents=True, exist_ok=True)

    with ProjectLock(proj_dir):
        bible: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "audit_hash": "",
            "project_name": project_name,
            "domain_id": domain["domain_id"],
            "user_brief_plain": user_brief_plain,
            "global_sections": {},
            "reference_assets": [],
            "subjects": {},
        }
        bible["audit_hash"] = compute_audit_hash(bible)

        stages: list[dict[str, Any]] = []
        for idx, stage in enumerate(stages_def):
            stage_copy = copy.deepcopy(stage)
            stage_copy["status"] = "in_progress" if idx == 0 else "pending"
            stages.append(stage_copy)

        project: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "project_name": project_name,
            "domain_id": domain["domain_id"],
            "project_revision": 1,
            "synced_bible_hash": bible["audit_hash"],
            "current_stage_id": stages[0]["id"],
            "applied_review_ids": [],
            "engine_profiles": engine_profiles,
            "stages": stages,
            "groups": [],
            "units": [],
            "deliverables": [],
        }

        atomic_write_json(proj_dir / "assets_bible.json", bible)
        atomic_write_json(proj_dir / "project.json", project)
        return project, bible


def compute_dependency_hash(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    unit: dict[str, Any],
) -> str:
    """计算单元内容级依赖指纹（显式排除项目名、时间戳、白话摘要与引擎配置）。"""
    proj_dir = Path(project_dir)
    # 优先读取规范字段 dependencies，仅在未提供时回退兼容旧字段 deps
    deps = (
        unit.get("dependencies")
        if unit.get("dependencies") is not None
        else (unit.get("deps") or {})
    )

    global_sections_src = bible.get("global_sections") or {}
    global_sections = {
        key: global_sections_src.get(key)
        for key in sorted(deps.get("global_sections") or [])
    }

    subjects_src = bible.get("subjects") or {}
    subjects = {
        key: subjects_src.get(key)
        for key in sorted(deps.get("subjects") or [])
    }

    ref_assets_by_id = {
        asset["id"]: asset
        for asset in (bible.get("reference_assets") or [])
        if isinstance(asset, dict) and "id" in asset
    }
    references: dict[str, str] = {}
    for ref_id in sorted(deps.get("references") or []):
        asset = ref_assets_by_id.get(ref_id)
        if asset is None or not isinstance(asset.get("path"), str):
            references[ref_id] = "missing"
            continue
        # 无论文件是否存在，都先校验路径是否严格位于项目目录内，杜绝穿越绕过
        ref_path = ensure_within(proj_dir, asset["path"])
        references[ref_id] = compute_file_sha256(ref_path) if ref_path.is_file() else "missing"

    group_id = unit.get("group_id")
    group_spec: Any = {}
    for group in project.get("groups") or []:
        if isinstance(group, dict) and group.get("id") == group_id:
            group_spec = group.get("spec_pro", {})
            break

    unit_spec = unit.get("spec_pro", {})

    units_by_id = {
        u["id"]: u
        for u in (project.get("units") or [])
        if isinstance(u, dict) and "id" in u
    }
    depends_on_snapshot: list[dict[str, Any]] = []
    raw_depends_on = sorted(
        (dep for dep in (unit.get("depends_on") or []) if isinstance(dep, dict)),
        key=lambda d: (str(d.get("unit_id") or ""), str(d.get("artifact_id") or "")),
    )
    for dep in raw_depends_on:
        dep_unit_id = dep.get("unit_id")
        dep_artifact_id = dep.get("artifact_id")
        upstream = units_by_id.get(dep_unit_id)
        if upstream is None:
            depends_on_snapshot.append(
                {
                    "unit_id": dep_unit_id,
                    "artifact_id": dep_artifact_id,
                    "current_revision": None,
                    "artifact_sha256": "missing",
                    "upstream_dirty": False,
                }
            )
            continue
        matched_sha = "missing"
        for artifact in upstream.get("artifacts") or []:
            if isinstance(artifact, dict) and artifact.get("id") == dep_artifact_id:
                matched_sha = artifact.get("sha256", "missing")
                break
        depends_on_snapshot.append(
            {
                "unit_id": dep_unit_id,
                "artifact_id": dep_artifact_id,
                "current_revision": upstream.get("current_revision"),
                "artifact_sha256": matched_sha,
                "upstream_dirty": upstream.get("status") in ("stale", "rework"),
            }
        )

    payload = {
        "global_sections": global_sections,
        "subjects": subjects,
        "references": references,
        "group_spec": group_spec,
        "unit_spec": unit_spec,
        "depends_on": depends_on_snapshot,
    }
    return _sha256_text(_canonical_json(payload))


def compute_input_hash(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    unit: dict[str, Any],
) -> str:
    """计算单元执行级输入指纹（绑定内容依赖指纹与当前能力引擎配置）。"""
    dependency_hash = compute_dependency_hash(project_dir, project, bible, unit)
    capability = (unit.get("spec_pro") or {}).get("capability")
    engine_profiles = project.get("engine_profiles") or {}
    engine_profile = engine_profiles.get(capability, {}) if capability else {}
    payload = {
        "dependency_hash": dependency_hash,
        "capability": capability,
        "engine_profile": engine_profile,
    }
    return _sha256_text(_canonical_json(payload))


def reopen_stages_for_units(project: dict[str, Any], affected_unit_ids: set[str]) -> None:
    """若受影响单元处于 ``rework`` 或 ``stale``，自动重开其所属已批准阶段并回退当前阶段指针。"""
    if not affected_unit_ids:
        return

    units_by_id = {
        u["id"]: u
        for u in (project.get("units") or [])
        if isinstance(u, dict) and "id" in u
    }
    stages = project.get("stages") or []
    reopened = False

    for stage in stages:
        if not isinstance(stage, dict) or stage.get("status") != "approved":
            continue
        stage_id = stage.get("id")
        has_dirty_unit = any(
            (unit := units_by_id.get(uid)) is not None
            and unit.get("stage_id") == stage_id
            and unit.get("status") in ("rework", "stale")
            for uid in affected_unit_ids
        )
        if has_dirty_unit:
            stage["status"] = "awaiting_review"
            stage.pop("approved_review_id", None)
            reopened = True

    if reopened:
        for stage in stages:
            if isinstance(stage, dict) and stage.get("status") not in ("completed", "approved"):
                project["current_stage_id"] = stage["id"]
                break


def _check_input_paths(
    project_dir: Path,
    inputs: Any,
    unit_id: str,
    errors: list[str],
) -> None:
    """递归校验 ``unit.spec_pro.inputs`` 中任意嵌套层级的路径字符串均未越出项目目录。"""
    if isinstance(inputs, str):
        try:
            ensure_within(project_dir, inputs)
        except SecurityError as exc:
            errors.append(f"单元 {unit_id!r} 的 inputs 路径越界 {inputs!r}: {exc}")
    elif isinstance(inputs, list):
        for item in inputs:
            _check_input_paths(project_dir, item, unit_id, errors)
    elif isinstance(inputs, dict):
        for val in inputs.values():
            _check_input_paths(project_dir, val, unit_id, errors)


def validate_project(
    project_dir: Path,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> list[str]:
    """校验项目双契约完整性、状态唯一真源约束、领域一致性与相对路径安全。"""
    proj_dir = Path(project_dir)
    errors: list[str] = []

    project_path = proj_dir / "project.json"
    bible_path = proj_dir / "assets_bible.json"

    try:
        project = read_json(project_path)
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"无法读取 project.json: {exc}")
        return errors

    try:
        bible = read_json(bible_path)
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"无法读取 assets_bible.json: {exc}")
        return errors

    if not isinstance(project, dict):
        errors.append("project.json 顶层必须是 JSON 对象")
        return errors
    if not isinstance(bible, dict):
        errors.append("assets_bible.json 顶层必须是 JSON 对象")
        return errors

    for key in PROJECT_REQUIRED_KEYS:
        if key not in project:
            errors.append(f"project.json 缺少必填顶层字段: {key!r}")
    for key in BIBLE_REQUIRED_KEYS:
        if key not in bible:
            errors.append(f"assets_bible.json 缺少必填顶层字段: {key!r}")

    loaded_domain_info: tuple[Path, Path, dict[str, Any]] | None = None
    proj_domain_id = project.get("domain_id")
    bible_domain_id = bible.get("domain_id")
    if isinstance(proj_domain_id, str):
        if bible_domain_id is not None and proj_domain_id != bible_domain_id:
            errors.append(
                f"domain_id 不一致: project.json 为 {proj_domain_id!r}，"
                f"assets_bible.json 为 {bible_domain_id!r}"
            )
        try:
            trusted_domains_root, domain_path = _resolve_domain_location(
                proj_domain_id,
                studio_root=studio_root,
                extra_domains_dir=extra_domains_dir,
            )
            domain = load_domain(
                proj_domain_id,
                studio_root=studio_root,
                extra_domains_dir=extra_domains_dir,
            )
            loaded_domain_info = (trusted_domains_root, domain_path, domain)
        except (StudioError, OSError, json.JSONDecodeError) as exc:
            errors.append(f"领域包校验失败 ({proj_domain_id!r}): {exc}")

    # 校验参考素材路径安全
    ref_assets = bible.get("reference_assets")
    if not isinstance(ref_assets, list):
        errors.append("assets_bible.json 的 reference_assets 必须是列表")
    else:
        for idx, asset in enumerate(ref_assets):
            if not isinstance(asset, dict):
                errors.append(f"reference_assets[{idx}] 必须是对象")
                continue
            asset_id = asset.get("id", f"#{idx}")
            raw_path = asset.get("path")
            if isinstance(raw_path, str):
                try:
                    ensure_within(proj_dir, raw_path)
                except SecurityError as exc:
                    errors.append(
                        f"参考素材 {asset_id!r} 路径越界 {raw_path!r}: {exc}"
                    )

    # 校验单元状态集合、禁止冗余 locked 布尔字段与 inputs 路径安全
    units = project.get("units")
    if not isinstance(units, list):
        errors.append("project.json 的 units 必须是列表")
    else:
        if isinstance(ref_assets, list):
            try:
                visual_analysis.validate_profiles(bible, units)
            except ValueError as exc:
                errors.append(str(exc))
        for idx, unit in enumerate(units):
            if not isinstance(unit, dict):
                errors.append(f"units[{idx}] 必须是对象")
                continue
            unit_id = str(unit.get("id", f"#{idx}"))
            if "locked" in unit:
                errors.append(
                    f"单元 {unit_id!r} 包含冗余的 'locked' 字段，状态必须仅以 status 作为唯一真源"
                )
            status = unit.get("status")
            if status not in VALID_UNIT_STATUSES:
                errors.append(f"单元 {unit_id!r} 的 status 非法: {status!r}")
            spec_pro = unit.get("spec_pro")
            if isinstance(spec_pro, dict) and "inputs" in spec_pro:
                _check_input_paths(proj_dir, spec_pro.get("inputs"), unit_id, errors)

    # 执行受信任领域包目录中的可选 validator.py 插件钩子
    if loaded_domain_info is not None:
        trusted_domains_root, domain_path, domain = loaded_domain_info
        try:
            domain_errors = _run_domain_validator(
                proj_dir,
                project,
                bible,
                domain,
                trusted_domains_root,
                domain_path,
            )
            errors.extend(domain_errors)
        except (StudioError, OSError, SyntaxError, ImportError) as exc:
            errors.append(f"领域校验插件执行失败 ({proj_domain_id!r}): {exc}")

    return errors


def mark_stale_unlocked(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
) -> list[str]:
    """在调用方已持有 ``ProjectLock`` 的前提下执行精准标脏与 ``depends_on`` 级联传播。"""
    proj_dir = Path(project_dir)
    units = project.get("units") or []
    newly_staled: list[str] = []

    # 第一阶段：基于内容级依赖指纹直接标脏
    for unit in units:
        if not isinstance(unit, dict) or unit.get("status") not in STALE_ELIGIBLE_STATUSES:
            continue
        lineage = unit.setdefault("lineage", {})
        cur_dep = compute_dependency_hash(proj_dir, project, bible, unit)
        if (
            cur_dep != lineage.get("dependency_hash_used")
            and cur_dep != lineage.get("exempted_dependency_hash")
        ):
            # 仅在非 stale 状态转入时记录原始状态，避免覆盖真实 pre_stale_status
            lineage["pre_stale_status"] = unit["status"]
            unit["status"] = "stale"
            if "id" in unit:
                newly_staled.append(unit["id"])

    # 第二阶段：沿 depends_on 不动点传播，上游处于 stale/rework 时下游同步标脏
    units_by_id = {
        u["id"]: u
        for u in units
        if isinstance(u, dict) and "id" in u
    }
    changed = True
    while changed:
        changed = False
        for unit in units:
            if not isinstance(unit, dict) or unit.get("status") not in STALE_ELIGIBLE_STATUSES:
                continue
            upstream_dirty = any(
                isinstance(dep, dict)
                and (up := units_by_id.get(dep.get("unit_id"))) is not None
                and up.get("status") in ("stale", "rework")
                for dep in (unit.get("depends_on") or [])
            )
            if upstream_dirty:
                lineage = unit.setdefault("lineage", {})
                cur_dep = compute_dependency_hash(proj_dir, project, bible, unit)
                # 若当前上游状态（含 upstream_dirty/版本/产物哈希）已被显式豁免，则不重复标脏
                if cur_dep == lineage.get("exempted_dependency_hash"):
                    continue
                lineage["pre_stale_status"] = unit["status"]
                unit["status"] = "stale"
                if "id" in unit and unit["id"] not in newly_staled:
                    newly_staled.append(unit["id"])
                changed = True

    reopen_stages_for_units(project, set(newly_staled))
    return newly_staled


def mark_stale(project_dir: Path) -> list[str]:
    """加锁执行项目级精准标脏，并在发生标脏或审计哈希同步时原子写回契约。"""
    proj_dir = Path(project_dir)
    project_path = proj_dir / "project.json"
    bible_path = proj_dir / "assets_bible.json"

    with ProjectLock(proj_dir):
        project = read_json(project_path)
        bible = read_json(bible_path)

        actual_bible_hash = compute_audit_hash(bible)
        bible_dirty = bible.get("audit_hash") != actual_bible_hash
        if bible_dirty:
            bible["audit_hash"] = actual_bible_hash

        hash_unsynced = project.get("synced_bible_hash") != bible["audit_hash"]
        newly_staled = mark_stale_unlocked(proj_dir, project, bible)

        if newly_staled or hash_unsynced or bible_dirty:
            project["synced_bible_hash"] = bible["audit_hash"]
            project["project_revision"] = int(project.get("project_revision", 0)) + 1
            if bible_dirty:
                atomic_write_json(bible_path, bible)
            atomic_write_json(project_path, project)

        return newly_staled


def load_contracts_with_recovery(
    project_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """加载双契约并检测 ``assets_bible.json`` 带外漂移，必要时加锁自动恢复与标脏。"""
    proj_dir = Path(project_dir)
    project_path = proj_dir / "project.json"
    bible_path = proj_dir / "assets_bible.json"

    project = read_json(project_path)
    bible = read_json(bible_path)
    actual_hash = compute_audit_hash(bible)
    drifted = (
        bible.get("audit_hash") != project.get("synced_bible_hash")
        or actual_hash != bible.get("audit_hash")
    )
    if not drifted:
        return project, bible, False

    with ProjectLock(proj_dir):
        # 锁内二次检查，避免并发恢复导致重复递增版本号
        project = read_json(project_path)
        bible = read_json(bible_path)
        actual_hash = compute_audit_hash(bible)
        still_drifted = (
            bible.get("audit_hash") != project.get("synced_bible_hash")
            or actual_hash != bible.get("audit_hash")
        )
        if not still_drifted:
            return project, bible, False

        bible["audit_hash"] = actual_hash
        mark_stale_unlocked(proj_dir, project, bible)
        project["synced_bible_hash"] = actual_hash
        project["project_revision"] = int(project.get("project_revision", 0)) + 1
        atomic_write_json(bible_path, bible)
        atomic_write_json(project_path, project)
        return project, bible, True


def _validate_dotted_parts(dotted_key: str, label: str = "路径") -> list[str]:
    """拆分并校验点分键路径，拒绝空键、空段与双下划线私有段。"""
    if not isinstance(dotted_key, str) or not dotted_key:
        raise ContractError(f"非法的{label}: {dotted_key!r}")
    parts = dotted_key.split(".")
    if any(not part or part.startswith("__") for part in parts):
        raise ContractError(f"非法的{label}段: {dotted_key!r}")
    return parts


def _navigate_dict(
    root: dict[str, Any],
    dotted_path: str,
    *,
    forbidden_roots: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """沿点分路径定位并按需创建中间字典节点。"""
    parts = _validate_dotted_parts(dotted_path, label="target_id")
    if parts[0] in forbidden_roots:
        raise ContractError(f"禁止直接定位字段: {parts[0]!r}")

    cur: dict[str, Any] = root
    for seg in parts:
        if seg not in cur:
            cur[seg] = {}
        elif not isinstance(cur[seg], dict):
            raise ContractError(f"目标路径段不是字典对象: {dotted_path!r} (段 {seg!r})")
        cur = cur[seg]
    return cur


def _set_dotted_path(
    root: dict[str, Any],
    dotted_key: str,
    value: Any,
    *,
    forbidden_roots: frozenset[str] = frozenset(),
) -> None:
    """在字典上按点分路径写入深拷贝值，拦截禁止根字段与非字典中间节点。"""
    parts = _validate_dotted_parts(dotted_key, label="变更键")
    if parts[0] in forbidden_roots:
        raise ContractError(f"禁止修改字段: {parts[0]!r}")

    cur: dict[str, Any] = root
    for seg in parts[:-1]:
        if seg not in cur:
            cur[seg] = {}
        elif not isinstance(cur[seg], dict):
            raise ContractError(f"无法在非字典路径上写入: {dotted_key!r} (段 {seg!r})")
        cur = cur[seg]
    cur[parts[-1]] = copy.deepcopy(value)


def commit_proposal(project_dir: Path, proposal: dict[str, Any]) -> dict[str, Any]:
    """在项目级互斥锁与乐观版本校验下，按作用域提交点分路径变更并触发标脏。"""
    if not isinstance(proposal, dict):
        raise ContractError("proposal 必须是字典对象")

    scope = proposal.get("scope")
    if scope not in VALID_PROPOSAL_SCOPES:
        raise ContractError(f"不支持的 proposal scope: {scope!r}")

    changes = proposal.get("changes")
    if not isinstance(changes, dict):
        raise ContractError("proposal.changes 必须是字典对象")

    proj_dir = Path(project_dir)
    project_path = proj_dir / "project.json"
    bible_path = proj_dir / "assets_bible.json"
    target_id = proposal.get("target_id")

    with ProjectLock(proj_dir):
        project = read_json(project_path)
        bible = read_json(bible_path)

        base_rev = proposal.get("base_project_revision")
        cur_rev = project.get("project_revision")
        if type(base_rev) is not int or base_rev != cur_rev:
            raise ContractError(
                f"项目版本冲突: proposal base_project_revision={base_rev!r}，"
                f"当前 project_revision={cur_rev!r}"
            )

        if scope == "unit":
            unit = next(
                (
                    u
                    for u in (project.get("units") or [])
                    if isinstance(u, dict) and u.get("id") == target_id
                ),
                None,
            )
            if unit is None:
                raise ContractError(f"未找到目标单元: {target_id!r}")
            for key, val in changes.items():
                _set_dotted_path(unit, key, val, forbidden_roots=UNIT_FORBIDDEN_FIELDS)

        elif scope == "group":
            group = next(
                (
                    g
                    for g in (project.get("groups") or [])
                    if isinstance(g, dict) and g.get("id") == target_id
                ),
                None,
            )
            if group is None:
                raise ContractError(f"未找到目标分组: {target_id!r}")
            for key, val in changes.items():
                _set_dotted_path(group, key, val, forbidden_roots=frozenset({"id"}))

        elif scope == "bible":
            if target_id in (None, "", "root"):
                for key, val in changes.items():
                    _set_dotted_path(
                        bible, key, val, forbidden_roots=frozenset({"audit_hash"})
                    )
            else:
                target_dict = _navigate_dict(
                    bible,
                    str(target_id),
                    forbidden_roots=frozenset({"audit_hash"}),
                )
                for key, val in changes.items():
                    _set_dotted_path(target_dict, key, val)

        else:  # scope == "project"
            for key, val in changes.items():
                parts = _validate_dotted_parts(key, label="变更键")
                if parts[0] not in PROJECT_MUTABLE_FIELDS:
                    raise ContractError(f"不允许在 project 作用域修改字段: {parts[0]!r}")
                _set_dotted_path(project, key, val)

            # 整表写入后校验容器类型与单元不变量，防止绕过 unit 作用域约束
            for container_field in ("units", "groups", "stages", "deliverables"):
                if not isinstance(project.get(container_field), list):
                    raise ContractError(f"project.{container_field} 必须是列表")
            for idx, unit in enumerate(project["units"]):
                if not isinstance(unit, dict):
                    raise ContractError(f"project.units[{idx}] 必须是字典对象")
                unit_id = unit.get("id")
                if not isinstance(unit_id, str) or not unit_id:
                    raise ContractError(
                        f"project.units[{idx}] 缺少有效的字符串 'id' 字段"
                    )
                if "locked" in unit:
                    raise ContractError(
                        f"单元 {unit_id!r} 包含禁止的冗余 'locked' 字段"
                    )

        try:
            visual_analysis.validate_profiles(bible, project["units"])
        except ValueError as exc:
            raise ContractError(str(exc)) from exc

        bible["audit_hash"] = compute_audit_hash(bible)
        mark_stale_unlocked(proj_dir, project, bible)
        project["synced_bible_hash"] = bible["audit_hash"]
        project["project_revision"] = cur_rev + 1

        # 先落盘 assets_bible.json 再落盘 project.json，确保异常中断时可由恢复逻辑捕获漂移
        atomic_write_json(bible_path, bible)
        atomic_write_json(project_path, project)
        return project


def has_pending_intake(project_dir: Path) -> bool:
    """判断 ``work/intake.json`` 是否存在且包含非空 ``items`` 列表。"""
    intake_path = Path(project_dir) / "work" / "intake.json"
    if not intake_path.is_file():
        return False
    data = read_json(intake_path)
    return isinstance(data, dict) and isinstance(data.get("items"), list) and len(data["items"]) > 0


def append_intake_item(project_dir: Path, item: dict[str, Any]) -> dict[str, Any]:
    """加锁向 ``work/intake.json`` 原子追加一条 Intake 输入项。"""
    proj_dir = Path(project_dir)
    intake_path = proj_dir / "work" / "intake.json"

    with ProjectLock(proj_dir):
        if intake_path.is_file():
            data = read_json(intake_path)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ContractError(f"work/intake.json 结构损坏: {intake_path}")
        else:
            data = {"schema_version": SCHEMA_VERSION, "items": []}

        item_copy = copy.deepcopy(item)
        data["items"].append(item_copy)
        atomic_write_json(intake_path, data)
        return item_copy


def handoff_intake(project_dir: Path) -> Path | None:
    """加锁将待处理 ``work/intake.json`` 原子移交至 ``work/intake_snapshots/intake_XXXX.json``。"""
    proj_dir = Path(project_dir)
    intake_path = proj_dir / "work" / "intake.json"

    with ProjectLock(proj_dir):
        if not intake_path.is_file():
            return None
        data = read_json(intake_path)
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) == 0:
            return None

        snapshots_dir = proj_dir / "work" / "intake_snapshots"
        snapshots_dir.mkdir(parents=True, exist_ok=True)

        max_seq = 0
        for existing in snapshots_dir.iterdir():
            match = _SNAPSHOT_RE.match(existing.name)
            if match:
                max_seq = max(max_seq, int(match.group(1)))

        snapshot_path = snapshots_dir / f"intake_{max_seq + 1:04d}.json"
        # 同目录/同卷内 os.replace 具备原子性，后续上传会新建全新 work/intake.json 互不污染
        os.replace(intake_path, snapshot_path)
        return snapshot_path
