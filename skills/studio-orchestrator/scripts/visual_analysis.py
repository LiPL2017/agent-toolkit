"""按需启用的参考图分析与逐维复核。图像判断由能看图的宿主完成。"""

PREFIX = "visual_profile_"
CORE = "style mood composition focus shape color value lighting depth scale material detail".split()
OPTIONAL = "world architecture creature atmosphere camera motion vfx post character product ui".split()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _validate_profile(profile, assets):
    _check(isinstance(profile, dict) and profile.get("version") == "1", "需要版本 1")
    _check(set(profile) == {"version", "sources", "rules"}, "方案字段不正确")
    sources = profile.get("sources")
    _check(isinstance(sources, dict) and sources, "缺少参考图分析")
    for ref, observations in sources.items():
        _check(_text(ref) and ref in assets, f"未登记的参考图 {ref}")
        _check(isinstance(observations, dict) and set(CORE) <= observations.keys(),
               f"{ref} 缺少基础分析维度")
        for key, value in observations.items():
            _check(key in CORE + OPTIONAL and _text(value), f"{ref} 无效观察 {key}")

    rules = profile.get("rules")
    _check(isinstance(rules, dict) and rules, "缺少风格迁移规则")
    for key, rule in rules.items():
        _check(isinstance(rule, dict), f"{key} 规则须为对象")
        _check(set(rule) == {"source", "mode", "reason", "instruction"}, f"{key} 规则字段不正确")
        ref = rule.get("source")
        _check(_text(ref) and ref in sources and key in sources[ref], f"{key} 缺少对应来源")
        _check(rule.get("mode") in ("preserve", "prefer", "replace", "exclude"),
               f"{key} 无效迁移方式")
        _check(_text(rule.get("reason")) and _text(rule.get("instruction")),
               f"{key} 缺少视觉成因、取舍理由或制作指令")


def sections(unit):
    deps = unit.get("dependencies")
    return deps if isinstance(deps, dict) else {}


def selected(unit):
    raw = sections(unit).get("global_sections")
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(
        k for k in raw if isinstance(k, str) and k.startswith(PREFIX)
    ))


def validate_profiles(bible, units, *, only_bound=False):
    """校验视觉方案及单元绑定；一个单元最多绑定一份已解决来源冲突的方案。"""
    _check(isinstance(units, list), "units 须为列表")
    data = bible.get("global_sections") or {}
    _check(isinstance(data, dict), "global_sections 须为对象")
    profiles = {k: v for k, v in data.items()
                if isinstance(k, str) and k.startswith(PREFIX)}
    registered = bible.get("reference_assets") or []
    _check(isinstance(registered, list), "reference_assets 须为列表")
    assets = {a["id"] for a in registered
              if isinstance(a, dict) and _text(a.get("id"))}

    bound_keys = set()
    unit_bindings = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        raw_sections = sections(unit).get("global_sections")
        _check(raw_sections is None or isinstance(raw_sections, list),
               f"{unit.get('id')} 的 dependencies.global_sections 须为列表")
        keys = selected(unit)
        if keys:
            _check(len(keys) == 1 and keys[0] in profiles, "须绑定唯一且存在的视觉方案")
            bound_keys.add(keys[0])
            unit_bindings.append((unit, keys[0]))

    targets = bound_keys if only_bound else profiles.keys()
    for name in targets:
        try:
            _validate_profile(profiles[name], assets)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc

    for unit, key in unit_bindings:
        refs = sections(unit).get("references") or []
        _check(isinstance(refs, list) and all(r in refs for r in profiles[key]["sources"]),
               f"{unit.get('id')} 未绑定全部风格参考图")


def validate_review(profile, report):
    """允许其他质检项否决通过。硬约束不符合时不允许报告整体通过。"""
    checks = report.get("visual_checks")
    _check(isinstance(checks, dict) and checks.keys() == profile["rules"].keys(),
           "须逐项复核全部风格迁移规则")
    for key, rule in profile["rules"].items():
        check = checks[key]
        _check(isinstance(check, dict) and type(check.get("matched")) is bool
               and _text(check.get("evidence")), f"{key} 缺少比对证据或布尔结论")
        if not check["matched"]:
            _check(_text(check.get("fix")), f"{key} 缺少修改建议")
            if rule["mode"] != "prefer":
                _check(report.get("passed") is False, f"{key} 未满足，禁止通过")


def validate_bound_report(bible, unit, report):
    """仅校验当前产物绑定的视觉方案。"""
    validate_profiles(bible, [unit], only_bound=True)
    validate_review(bible["global_sections"][selected(unit)[0]], report)
    if (unit.get("spec_pro") or {}).get("capability") == "scene_variation":
        continuity = report.get("scene_checks")
        _check(isinstance(continuity, dict), "衍生镜头须与原始定帧对照")
        for key in ("identity", "shot"):
            item = continuity.get(key)
            _check(isinstance(item, dict) and type(item.get("matched")) is bool
                   and _text(item.get("evidence")), f"缺少场景核对证据：{key}")
            if not item["matched"]:
                _check(_text(item.get("fix")) and report.get("passed") is False,
                       f"{key} 未满足，须给出修正建议并退回")
