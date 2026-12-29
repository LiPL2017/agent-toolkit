"""统一微内核命令行入口（studio_cli.py）。

本模块仅依赖 Python 3.11+ 标准库，聚合 ``studio_paths``、``contract``、
``state_machine``、``adapter_loader`` 与延迟加载的 ``web_server``，
为上层宿主编排器提供标准 UTF-8 JSON 输出与结构化错误码的 CLI 子命令集。
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

try:
    from .adapter_loader import (
        _import_studio_module,
        authorize_run,
        cancel_run,
        compile_run,
        execute_run,
        register_output,
        sync_run,
    )
    from .contract import (
        ContractError,
        commit_proposal,
        handoff_intake,
        init_project,
        mark_stale,
        validate_project,
    )
    from .state_machine import apply_critic_result, apply_review
    from .studio_paths import (
        StudioError,
        read_json,
        resolve_default_project_dir,
    )
except ImportError:
    from adapter_loader import (
        _import_studio_module,
        authorize_run,
        cancel_run,
        compile_run,
        execute_run,
        register_output,
        sync_run,
    )
    from contract import (
        ContractError,
        commit_proposal,
        handoff_intake,
        init_project,
        mark_stale,
        validate_project,
    )
    from state_machine import apply_critic_result, apply_review
    from studio_paths import (
        StudioError,
        read_json,
        resolve_default_project_dir,
    )


def _configure_utf8_stdio() -> None:
    """确保 Windows 与 POSIX 下标准输出与标准错误流均使用 UTF-8 编码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


def _emit_json(stream: Any, payload: Any) -> None:
    """以统一格式向指定输出流写入 UTF-8 JSON 字符串。"""
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _parse_optional_path(raw: str | None) -> Path | None:
    """将可选路径参数展开并解析为绝对 Path；为空时返回 None。"""
    if raw is None:
        return None
    return Path(raw).expanduser().resolve()


def _resolve_project_dir(raw: str) -> Path:
    """解析必填项目目录参数为绝对 Path。"""
    return Path(raw).expanduser().resolve()


def _load_json_dict(file_path: str, label: str) -> dict[str, Any]:
    """读取 JSON 文件并校验顶层必须是对象字典。"""
    data = read_json(Path(file_path).expanduser().resolve())
    if not isinstance(data, dict):
        raise ContractError(f"{label} 内容必须是 JSON 对象: {file_path}")
    return data


def _add_studio_root_args(
    parser: argparse.ArgumentParser,
    *,
    include_extra_domains: bool = False,
) -> None:
    """为子命令注册受信任的 ``--studio-root`` 与可选 ``--extra-domains-dir`` 参数。"""
    parser.add_argument(
        "--studio-root",
        default=None,
        help="受信任 STUDIO_ROOT 根目录路径（可选）",
    )
    if include_extra_domains:
        parser.add_argument(
            "--extra-domains-dir",
            default=None,
            help="受信任扩展领域包目录路径（可选，常用于测试夹具）",
        )


def _handle_init(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``init`` 子命令：初始化项目目录骨架与双契约文件。"""
    proj_dir = (
        _resolve_project_dir(args.project_dir)
        if args.project_dir is not None
        else resolve_default_project_dir(args.name)
    )
    project, bible = init_project(
        proj_dir,
        project_name=args.name,
        domain_id=args.domain,
        user_brief_plain=args.brief,
        studio_root=_parse_optional_path(args.studio_root),
        extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
        default_adapter=args.adapter,
    )
    return {
        "project_dir": str(proj_dir),
        "project": project,
        "bible": bible,
    }, 0


def _handle_init_engine(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``init-engine`` 子命令：冻结 ``work/engines/`` 脚本并记录双 SHA-256 指纹。"""
    capabilities: list[str] | None = None
    if args.capabilities is not None:
        capabilities = [item.strip() for item in args.capabilities.split(",") if item.strip()]
        if not capabilities:
            raise ValueError("--capabilities 不能为空")

    model_overrides: dict[str, str] = {}
    for kv in args.model_override or []:
        if "=" not in kv:
            raise ValueError(f"--model-override 必须为 KEY=VALUE 格式: {kv!r}")
        key, value = kv.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value:
            raise ValueError(f"--model-override 键值不能为空: {kv!r}")
        model_overrides[key] = value

    studio_root = _parse_optional_path(args.studio_root)
    colab_module = _import_studio_module("adapters.colab_media", studio_root=studio_root)
    summary = colab_module.bootstrap_colab_engines(
        _resolve_project_dir(args.project_dir),
        capabilities=capabilities,
        model_overrides=model_overrides or None,
        gpu=args.gpu,
        studio_root=studio_root,
    )
    return summary, 0


def _handle_validate(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``validate`` 子命令：校验项目契约、唯一状态真源与路径边界。"""
    errors = validate_project(
        _resolve_project_dir(args.project_dir),
        studio_root=_parse_optional_path(args.studio_root),
        extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
    )
    return {"valid": len(errors) == 0, "errors": errors}, (0 if not errors else 1)


def _handle_handoff_intake(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``handoff-intake`` 子命令：原子移交待处理 ``work/intake.json``。"""
    snapshot = handoff_intake(_resolve_project_dir(args.project_dir))
    return {
        "handed_off": snapshot is not None,
        "snapshot_path": str(snapshot) if snapshot is not None else None,
    }, 0


def _handle_commit(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``commit`` 子命令：提交作用域变更提案并触发精准标脏。"""
    proposal = _load_json_dict(args.proposal_file, "proposal-file")
    project = commit_proposal(_resolve_project_dir(args.project_dir), proposal)
    return project, 0


def _handle_mark_stale(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``mark-stale`` 子命令：执行项目级精准标脏与依赖级联传播。"""
    staled = mark_stale(_resolve_project_dir(args.project_dir))
    return {"staled_unit_ids": staled}, 0


def _handle_compile(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``compile`` 子命令：编译不可变执行批次清单 ``manifest.json``。"""
    unit_ids: list[str] | None = None
    if args.units is not None:
        unit_ids = [item.strip() for item in args.units.split(",") if item.strip()]
    manifest = compile_run(
        _resolve_project_dir(args.project_dir),
        stage_id=args.stage,
        unit_ids=unit_ids,
        inherit_authorization_id=args.inherit_auth,
        studio_root=_parse_optional_path(args.studio_root),
        extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
    )
    return manifest, 0


def _handle_authorize(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``authorize`` 子命令：为 ``prepared`` 批次签发并冻结预算授权。"""
    record = authorize_run(
        _resolve_project_dir(args.project_dir),
        args.run_id,
        max_dispatches=args.max_dispatches,
        note=args.note,
    )
    return record, 0


def _handle_run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``run`` 子命令：执行已编译批次或无副作用 ``--dry-run`` 预览。"""
    result = execute_run(
        _resolve_project_dir(args.project_dir),
        args.run_id,
        dry_run=args.dry_run,
        studio_root=_parse_optional_path(args.studio_root),
    )
    return result, 0


def _handle_cancel_run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``cancel-run`` 子命令：取消尚未执行的 ``prepared`` 批次。"""
    manifest = cancel_run(_resolve_project_dir(args.project_dir), args.run_id)
    return manifest, 0


def _handle_register_output(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``register-output`` 子命令：登记 ``host_native`` 批次外部生成产物。"""
    manifest = register_output(
        _resolve_project_dir(args.project_dir),
        args.run_id,
        args.unit_id,
        args.artifact_id,
        Path(args.file).expanduser().resolve(),
        seed=args.seed,
        model=args.model,
        provider=args.provider,
    )
    return manifest, 0


def _handle_sync(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``sync`` 子命令：幂等同步批次产物至正式版本目录并推进状态。"""
    result = sync_run(
        _resolve_project_dir(args.project_dir),
        args.run_id,
        studio_root=_parse_optional_path(args.studio_root),
        extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
    )
    return result, 0


def _handle_critic(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``critic`` 子命令：应用 Critic 质检报告并推进单元状态。"""
    report = _load_json_dict(args.report_file, "report-file")
    unit = apply_critic_result(
        _resolve_project_dir(args.project_dir),
        args.unit_id,
        report,
        critic_enabled=not args.critic_disabled,
    )
    return unit, 0


def _handle_apply_review(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``apply-review`` 子命令：幂等应用人类审批记录并归档快照。"""
    review_payload = _load_json_dict(args.review_file, "review-file")
    result = apply_review(
        _resolve_project_dir(args.project_dir),
        review_payload,
        studio_root=_parse_optional_path(args.studio_root),
        extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
    )
    return result, 0


def _import_web_server() -> Any:
    """延迟加载 ``web_server`` 模块，未安装时抛出友好 ``StudioError``。"""
    try:
        if __package__:
            return importlib.import_module(".web_server", package=__package__)
        return importlib.import_module("web_server")
    except ModuleNotFoundError as exc:
        expected = f"{__package__}.web_server" if __package__ else "web_server"
        if exc.name == expected:
            raise StudioError("web_server 模块尚未安装或不可用（将在 Task 7 落地后启用）") from exc
        raise


def _handle_serve(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """处理 ``serve`` 子命令：查询、停止或启动本地被动 Web 预览服务。"""
    web_server = _import_web_server()
    proj_dir = _resolve_project_dir(args.project_dir)

    if args.status:
        return web_server.get_server_status(proj_dir), 0
    if args.stop:
        return web_server.stop_running_server(proj_dir), 0
    return (
        web_server.run_server_blocking(
            proj_dir,
            idle_timeout_sec=args.idle_timeout,
            studio_root=_parse_optional_path(args.studio_root),
            extra_domains_dir=_parse_optional_path(args.extra_domains_dir),
        ),
        0,
    )


def build_parser() -> argparse.ArgumentParser:
    """构建覆盖全部微内核操作与 Web 服务管理的 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="studio_cli.py",
        description="通用自动化生产工作流微内核统一 CLI",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # 1. init
    p_init = subparsers.add_parser("init", help="初始化项目目录与双契约")
    p_init.add_argument("--name", required=True, help="项目名称（省略 --project-dir 时须为合法 slug）")
    p_init.add_argument("--domain", required=True, help="领域包 ID")
    p_init.add_argument("--project-dir", default=None, help="项目工作目录（可选，默认使用受控工作区）")
    p_init.add_argument("--brief", default="", help="用户初始白话需求说明（可选）")
    p_init.add_argument("--adapter", default=None, help="覆盖初始引擎配置的默认适配器 ID（可选）")
    _add_studio_root_args(p_init, include_extra_domains=True)
    p_init.set_defaults(handler=_handle_init)

    # 2. validate
    p_val = subparsers.add_parser("validate", help="校验项目双契约与安全边界")
    p_val.add_argument("--project-dir", required=True, help="项目目录")
    _add_studio_root_args(p_val, include_extra_domains=True)
    p_val.set_defaults(handler=_handle_validate)

    # 3. handoff-intake
    p_handoff = subparsers.add_parser("handoff-intake", help="原子移交待处理 work/intake.json")
    p_handoff.add_argument("--project-dir", required=True, help="项目目录")
    p_handoff.set_defaults(handler=_handle_handoff_intake)

    # 4. commit
    p_commit = subparsers.add_parser("commit", help="按作用域提交变更提案")
    p_commit.add_argument("--project-dir", required=True, help="项目目录")
    p_commit.add_argument("--proposal-file", required=True, help="变更提案 JSON 文件路径")
    p_commit.set_defaults(handler=_handle_commit)

    # 5. mark-stale
    p_stale = subparsers.add_parser("mark-stale", help="执行项目级精准标脏")
    p_stale.add_argument("--project-dir", required=True, help="项目目录")
    p_stale.set_defaults(handler=_handle_mark_stale)

    # 6. compile
    p_compile = subparsers.add_parser("compile", help="编译不可变执行批次快照")
    p_compile.add_argument("--project-dir", required=True, help="项目目录")
    p_compile.add_argument("--stage", default=None, help="目标阶段 ID（默认当前阶段）")
    p_compile.add_argument("--units", default=None, help="逗号分隔的指定单元 ID 列表")
    p_compile.add_argument("--inherit-auth", default=None, help="继承既有预算授权 ID")
    _add_studio_root_args(p_compile, include_extra_domains=True)
    p_compile.set_defaults(handler=_handle_compile)

    # 7. authorize
    p_auth = subparsers.add_parser("authorize", help="为 prepared 批次签发预算授权")
    p_auth.add_argument("--project-dir", required=True, help="项目目录")
    p_auth.add_argument("--run-id", required=True, help="批次 ID")
    p_auth.add_argument("--max-dispatches", type=int, required=True, help="最大派发次数配额")
    p_auth.add_argument("--note", default="", help="授权备注（可选）")
    p_auth.set_defaults(handler=_handle_authorize)

    # 8. run
    p_run = subparsers.add_parser("run", help="执行已编译批次")
    p_run.add_argument("--project-dir", required=True, help="项目目录")
    p_run.add_argument("--run-id", required=True, help="批次 ID")
    p_run.add_argument("--dry-run", action="store_true", help="无副作用预览模式")
    _add_studio_root_args(p_run, include_extra_domains=False)
    p_run.set_defaults(handler=_handle_run)

    # 9. cancel-run
    p_cancel = subparsers.add_parser("cancel-run", help="取消尚未执行的 prepared 批次")
    p_cancel.add_argument("--project-dir", required=True, help="项目目录")
    p_cancel.add_argument("--run-id", required=True, help="批次 ID")
    p_cancel.set_defaults(handler=_handle_cancel_run)

    # 10. register-output
    p_reg = subparsers.add_parser("register-output", help="登记 host_native 批次外部产物")
    p_reg.add_argument("--project-dir", required=True, help="项目目录")
    p_reg.add_argument("--run-id", required=True, help="批次 ID")
    p_reg.add_argument("--unit-id", required=True, help="单元 ID")
    p_reg.add_argument("--artifact-id", required=True, help="产物 ID")
    p_reg.add_argument("--file", required=True, help="产物文件路径")
    p_reg.add_argument("--seed", type=int, default=None, help="随机种子（可选）")
    p_reg.add_argument("--model", default=None, help="模型标识（可选）")
    p_reg.add_argument("--provider", default="host", help="提供方标识（默认 host）")
    p_reg.set_defaults(handler=_handle_register_output)

    # 11. sync
    p_sync = subparsers.add_parser("sync", help="幂等同步批次产物至正式版本目录")
    p_sync.add_argument("--project-dir", required=True, help="项目目录")
    p_sync.add_argument("--run-id", required=True, help="批次 ID")
    _add_studio_root_args(p_sync, include_extra_domains=True)
    p_sync.set_defaults(handler=_handle_sync)

    # 12. critic
    p_critic = subparsers.add_parser("critic", help="应用 Critic 质检报告")
    p_critic.add_argument("--project-dir", required=True, help="项目目录")
    p_critic.add_argument("--unit-id", required=True, help="单元 ID")
    p_critic.add_argument("--report-file", required=True, help="质检报告 JSON 文件路径")
    p_critic.add_argument("--critic-disabled", action="store_true", help="关闭 Critic 并直接进入 awaiting_human")
    p_critic.set_defaults(handler=_handle_critic)

    # 13. apply-review
    p_rev = subparsers.add_parser("apply-review", help="应用人类审批记录")
    p_rev.add_argument("--project-dir", required=True, help="项目目录")
    p_rev.add_argument("--review-file", required=True, help="审批记录 JSON 文件路径")
    _add_studio_root_args(p_rev, include_extra_domains=True)
    p_rev.set_defaults(handler=_handle_apply_review)

    # 14. serve
    p_serve = subparsers.add_parser("serve", help="管理或启动本地被动 Web 预览面板")
    p_serve.add_argument("--project-dir", required=True, help="项目目录")
    serve_mode = p_serve.add_mutually_exclusive_group()
    serve_mode.add_argument("--status", action="store_true", help="查询当前 Web 服务状态")
    serve_mode.add_argument("--stop", action="store_true", help="停止运行中的 Web 服务")
    p_serve.add_argument(
        "--idle-timeout",
        type=float,
        default=3600.0,
        help="空闲自动关闭超时秒数（默认 3600 秒）",
    )
    _add_studio_root_args(p_serve, include_extra_domains=True)
    p_serve.set_defaults(handler=_handle_serve)

    # 15. init-engine
    p_init_eng = subparsers.add_parser("init-engine", help="初始化并冻结 Colab GPU 引擎与双 SHA-256 指纹")
    p_init_eng.add_argument("--project-dir", required=True, help="项目目录")
    p_init_eng.add_argument(
        "--capabilities",
        default=None,
        help="逗号分隔的能力列表（默认 image_generation,single_image_edit）",
    )
    p_init_eng.add_argument(
        "--gpu",
        choices=["l4", "a100"],
        default="l4",
        help="目标 GPU 规格（默认 l4，严禁 T4 与 high-mem）",
    )
    p_init_eng.add_argument(
        "--model-override",
        action="append",
        default=[],
        help="覆盖模板 MODEL_ID，格式 KEY=VALUE（可重复，KEY 为能力或 script_id）",
    )
    _add_studio_root_args(p_init_eng, include_extra_domains=False)
    p_init_eng.set_defaults(handler=_handle_init_engine)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口函数：解析参数、分发执行并统一格式化 JSON 输出与错误。"""
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    handler: Callable[[argparse.Namespace], tuple[dict[str, Any], int]] = args.handler

    try:
        payload, exit_code = handler(args)
    except (StudioError, OSError, json.JSONDecodeError, ValueError) as exc:
        _emit_json(
            sys.stderr,
            {
                "error": str(exc),
                "error_type": type(exc).__name__,
            },
        )
        return 1

    _emit_json(sys.stdout, payload)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
