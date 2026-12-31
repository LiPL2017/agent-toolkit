"""按需应用受信任的专业校验器，不从项目文件导入代码。"""
if __package__:
    from . import visual_analysis
else:
    import visual_analysis

CHECKS = (visual_analysis,)


def validate_profiles(bible, units, *, only_bound=False):
    for check in CHECKS:
        check.validate_profiles(bible, units, only_bound=only_bound)


def validate_report(unit, report, config, load_bible):
    if type(report.get("passed")) is not bool:
        raise ValueError("质检结论必须是布尔值")
    if config.get("require_evidence"):
        checks = report.get("checks")
        for rule in config["rules"]:
            item = checks.get(rule) if isinstance(checks, dict) else None
            if not isinstance(item, dict) or type(item.get("matched")) is not bool:
                raise ValueError(f"{rule} 缺少布尔结论")
            evidence = item.get("evidence")
            if not isinstance(evidence, str) or not evidence.strip():
                raise ValueError(f"{rule} 缺少证据")
            if report["passed"] and not item["matched"]:
                raise ValueError(f"{rule} 未满足，禁止通过")
    for check in CHECKS:
        if check.selected(unit):
            check.validate_bound_report(load_bible(), unit, report)
