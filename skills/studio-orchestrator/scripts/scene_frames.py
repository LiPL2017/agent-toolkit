"""按已锁定定帧编译镜头，项目只保存来源标识，路径从当前版本解析。"""
import copy
from pathlib import Path

if __package__:
    from . import visual_analysis
    from .contract import compute_file_sha256, compute_dependency_hash
    from .studio_paths import ensure_within
else:
    import visual_analysis
    from contract import compute_file_sha256, compute_dependency_hash
    from studio_paths import ensure_within


TASKS = {
    "derive": "Change viewpoint as requested. Preserve scene identity and spatial continuity.",
    "edit": "Change only the requested details. Preserve camera, layout and all other details.",
    "transfer": "Keep the layout and camera. Transfer the designated material, color and lighting.",
}
ROLES = {
    "style": "color, materials and lighting only, ignore its subject and layout",
    "layout": "camera, perspective and placement only",
    "character": "character identity and costume only",
    "prop": "prop shape and details only",
}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def enabled(unit):
    spec = unit.get("spec_pro") or {}
    return "scene_task" in spec or spec.get("capability") in ("scene_frame", "scene_variation")


def _image(root, asset):
    path = asset.get("path")
    _require(isinstance(path, str) and path, "缺少参考图片路径")
    resolved = ensure_within(root, path)
    _require(resolved.is_file() and resolved.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"},
             f"参考图片不存在或格式不支持：{path}")
    return resolved


def _anchor(root, project, bible, unit, task):
    source = task.get("frame")
    _require(isinstance(source, str) and source, "请指定场景定帧单元")
    frame = next((u for u in project["units"] if u["id"] == source), None)
    _require(frame and frame.get("status") == "locked"
             and (frame.get("spec_pro") or {}).get("scene_task") == {"kind": "frame"}
             and frame["spec_pro"].get("capability") == "scene_frame",
             "衍生镜头须直接引用已锁定的原始定帧")
    _require(visual_analysis.selected(frame) == visual_analysis.selected(unit),
             "镜头与定帧须共享美术方案")
    artifact_id = task.get("artifact", "primary")
    _require(any(d.get("unit_id") == source and d.get("artifact_id") == artifact_id
                 for d in unit.get("depends_on") or [] if isinstance(d, dict)),
             "须在 depends_on 绑定定帧产物")
    artifact = next((a for a in frame.get("artifacts") or [] if a.get("id") == artifact_id), None)
    _require(artifact, "定帧产物不存在")
    path = _image(root, artifact)
    _require(compute_file_sha256(path) == artifact.get("sha256"), "定帧文件与锁定版本不符")
    digest = (frame.get("lineage") or {}).get("dependency_hash_used")
    _require(digest == compute_dependency_hash(root, project, bible, frame),
             "定帧依赖已变化，请重新审核")
    return path


def compile_spec(root, project, bible, unit, profile):
    """只改批次副本，保持原始镜头描述和依赖指纹稳定。"""
    spec = copy.deepcopy(unit.get("spec_pro") or {})
    if not enabled(unit):
        return spec
    task = spec.get("scene_task")
    _require(isinstance(task, dict), "缺少 scene_task 对象")
    kind = task.get("kind")
    frame = kind == "frame"
    _require(isinstance(kind, str) and (frame or kind in TASKS), "未知场景任务")
    _require(spec.get("capability") == ("scene_frame" if frame else "scene_variation")
             and unit.get("stage_id") == "keyframe_production", "场景任务与关键帧能力不匹配")
    _require(not spec.get("inputs"), "场景任务的图片输入由来源标识解析，请勿重复传入")
    _require(profile.get("adapter") == "direct_model", "场景任务需要直接生图或宿主模式")
    options = profile.get("options") or {}
    _require(isinstance(options, dict), "图像引擎选项须为对象")
    provider = profile.get("provider") or options.get("provider")
    expected = "openai_compatible" if frame else "gemini_image"
    if profile.get("execution_mode", "http_api") != "host_native":
        _require(profile.get("execution_mode", "http_api") == "http_api", "未知执行方式")
        model = profile.get("model") or options.get("model")
        _require(isinstance(model, str) and model.strip(), "接口模式须配置可用的图像模型")
        _require(provider == expected, f"请为此任务配置 {expected}，或选择宿主模式")
    keys = visual_analysis.selected(unit)
    _require(len(keys) == 1, "场景任务须绑定一份美术方案")
    rules = bible["global_sections"][keys[0]]["rules"]
    for key in ("color", "lighting", "material"):
        _require(key in rules and rules[key]["mode"] != "prefer", f"请为 {key} 设置必检规则")
    prompt = spec.get("prompt")
    _require(isinstance(prompt, str) and prompt.strip(), "缺少镜头描述")
    lines = [prompt.strip()]
    if frame:
        _require(task == {"kind": "frame"}, "原始定帧只使用文字与选定的美术规则")
    else:
        _require(task.keys() <= {"kind", "frame", "artifact", "references"}, "未知场景任务字段")
        refs = task.get("references", {})
        _require(isinstance(refs, dict) and refs.keys() <= ROLES.keys(), "参考图用途无效")
        _require(kind != "transfer" or "style" in refs, "风格迁移需要风格原图")
        paths = [_anchor(root, project, bible, unit, task)]
        lines.extend([TASKS[kind], "Image 1: approved scene identity and architecture."])
        assets = {a["id"]: a for a in bible["reference_assets"] if isinstance(a, dict) and "id" in a}
        for role, meaning in ROLES.items():
            if role not in refs:
                continue
            ref = refs[role]
            _require(isinstance(ref, str) and ref in assets
                     and ref in unit["dependencies"].get("references", []),
                     f"未绑定参考图：{role}")
            asset = assets[ref]
            _require(asset.get("role") != "brand_overlay", "后期品牌素材禁止送入生图")
            if role == "style":
                _require(ref in {r["source"] for r in rules.values()}, "风格图未被美术方案采用")
            path = _image(root, asset)
            if asset.get("sha256"):
                _require(compute_file_sha256(path) == asset["sha256"], f"参考图已变化：{role}")
            _require(path not in paths, "请为不同用途提供不同参考图")
            paths.append(path)
            lines.append(f"Image {len(paths)}: {meaning}.")
        spec["inputs"] = {"images": [p.relative_to(Path(root).resolve()).as_posix() for p in paths]}
    for key, rule in sorted(rules.items()):
        lines.append(f'{rule["mode"].upper()} {key}: {rule["instruction"]}')
    spec["prompt"] = spec["full_prompt"] = "\n".join(lines)
    return spec
