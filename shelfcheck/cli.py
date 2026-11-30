"""Command-line interface for the Shelfcheck assistant plugin.

Every command prints one JSON object.  The CLI is intentionally small so an
assistant can call the workflow steps one at a time and report progress.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, confirmation, rubric, screening
from .sources import DEFAULT_TIMEOUT as SOURCE_TIMEOUT
from .sources import DEFAULT_TOTAL_TIMEOUT as SOURCE_TOTAL_TIMEOUT
from .errors import ShelfcheckPluginError, TableReadError, WorkflowError
from .state import Workspace, timestamp_slug
from .table import read_sku_table
from .workflow import Batch

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _ok(payload: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    result = {"ok": True}
    if payload:
        result.update(payload)
    result.update(extra)
    return result


def _read_json_arg(value: str | None, *, what: str) -> Any:
    if value is None:
        return None
    if value == "-":
        text = sys.stdin.read()
        source = "stdin"
    elif value.startswith("@"):
        source = value[1:]
        text = Path(source).read_text(encoding="utf-8")
    else:
        candidate = Path(value)
        if candidate.is_file():
            source = value
            text = candidate.read_text(encoding="utf-8")
        else:
            source = "inline"
            text = value
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowError(
            f"{what} 不是有效 JSON（来源：{source}）：{exc}",
            details={"source": source},
        ) from exc


def _parse_rows(value: str) -> list[int]:
    rows: list[int] = []
    for part in str(value or "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            rows.append(int(part))
        except ValueError as exc:
            raise WorkflowError(f"行号不是整数: {part!r}") from exc
    if not rows:
        raise WorkflowError("请用 --rows 指定至少一行，例如 --rows 2,3。")
    return rows


def _default_workspace(source_file: str | Path) -> Path:
    stem = Path(source_file).stem or "batch"
    safe = "".join(char if char.isalnum() or char in "-_" else "-" for char in stem)
    return Path(".shelfcheck-runs") / f"{safe}-{timestamp_slug()}"


def _require_batch(args: argparse.Namespace) -> Batch:
    return Batch.load(args.workspace)


def _spawn_server(
    workspace: Workspace,
    stage: str,
    *,
    port: int,
    open_browser: bool,
) -> dict[str, Any]:
    """Start a detached local page and wait until its health endpoint answers."""
    descriptor = workspace.confirmation_file(stage, "server")
    pending = confirmation.read_json(workspace.confirmation_file(stage, "pending"), {})
    pending_token = pending.get("page_token") if isinstance(pending, dict) else None
    existing = confirmation.wait_for_server(workspace, stage, timeout=0.4)
    if (
        existing
        and existing.get("opened")
        and pending_token
        and existing.get("page_token") == pending_token
    ):
        # Only reuse a server that knows the current one-time token.  A page
        # prepared again gets a fresh token and must start a fresh server.
        return {**existing, "reused": True}
    descriptor.unlink(missing_ok=True)
    log_path = workspace.confirmation_file(stage, "server", "log")
    command = [
        sys.executable,
        "-m",
        "shelfcheck",
        "confirm-serve",
        "--workspace",
        str(workspace.root),
        "--stage",
        stage,
        "--port",
        str(port),
    ]
    if not open_browser:
        command.append("--no-browser")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONUNBUFFERED"] = "1"
    log = log_path.open("ab")
    try:
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    except OSError as exc:
        log.close()
        return {
            "opened": False,
            "fallback": "conversation",
            "reason": f"无法启动确认页进程: {exc}",
            "log": str(log_path),
        }
    finally:
        try:
            log.close()
        except OSError:
            pass
    payload = confirmation.wait_for_server(workspace, stage, timeout=8.0)
    if payload is None:
        if process.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                else:  # pragma: no cover - Windows
                    process.terminate()
            except OSError:
                process.terminate()
        return {
            "opened": False,
            "fallback": "conversation",
            "reason": "确认页进程没有在 8 秒内就绪。",
            "log": str(log_path),
        }
    if not payload.get("opened"):
        return {
            "opened": False,
            "fallback": "conversation",
            "reason": payload.get("error") or "确认页进程启动失败。",
            "log": str(log_path),
        }
    return {
        **payload,
        "log": str(log_path),
    }


def _open_stage(
    batch: Batch,
    stage: str,
    *,
    port: int,
    no_browser: bool,
) -> dict[str, Any]:
    workspace = batch.workspace
    if stage == "setup":
        payload = batch.prepare_setup()
    elif stage == "review":
        payload = batch.prepare_review()
        if not payload.get("rows"):
            return {
                "opened": False,
                "reason": "no_review_rows",
                "fallback": None,
                "note": "没有需要人工确认的行，不需要打开确认页。",
                "next": batch.next_action(),
            }
    else:
        raise WorkflowError(f"未知确认页阶段: {stage}")
    confirmation.prepare_page(workspace, stage, payload)
    started = _spawn_server(
        workspace, stage, port=port, open_browser=not no_browser
    )
    started["stage"] = stage
    if started.get("opened"):
        started["instruction"] = (
            "已在对话中给出真实 URL 和简短说明；请等待用户提交，或明确跳过。"
            "沉默不等于同意。提交后在对话中继续，插件会读取并重新校验结果。"
        )
        started["after_submit"] = (
            f"python -m shelfcheck apply-confirmation --workspace {workspace.root} --stage {stage}"
        )
        started["conversation_fallback"] = (
            "如果页面打不开，把下面 pending 内容摘要发到对话里请用户明确确认，"
            "再用 apply-confirmation --from-file 提交。"
        )
        started["pending"] = payload
    else:
        started["instruction"] = (
            "本地确认页启动失败。请在对话里列出待确认内容并请用户明确回复；"
            "沉默不等于同意。收到明确回复后用 apply-confirmation --from-file 提交。"
        )
        started["pending"] = payload
    return started


def _cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    mapping = None
    if args.mapping:
        mapping = _read_json_arg(args.mapping, what="列映射")
        if not isinstance(mapping, dict):
            raise TableReadError("--mapping 必须是 JSON 对象。")
    table = read_sku_table(
        args.file,
        mapping=mapping,
        default_country=args.country,
        sheet=args.sheet,
    )
    workspace_path = Path(args.workspace) if args.workspace else _default_workspace(args.file)
    workspace = Workspace(workspace_path)
    if (workspace.root / "batch.json").exists():
        raise WorkflowError(
            "目标 workspace 已有批次状态；请换一个目录，避免覆盖旧批次。",
            details={"workspace": str(workspace.root)},
        )
    if workspace.root.exists() and any(workspace.root.iterdir()):
        raise WorkflowError(
            "目标 workspace 非空；请换一个空目录。",
            details={"workspace": str(workspace.root)},
        )
    batch = Batch.create(
        workspace.root,
        table,
        threshold=args.threshold,
        max_retries=args.max_retries,
        auto_queue=args.auto_queue,
        export_format=args.format,
        candidate_top_n=args.top_n,
    )
    result: dict[str, Any] = {
        "batch_id": batch.state["batch_id"],
        "workspace": str(batch.workspace.root),
        "table": table.summary(),
        "config": batch.config_summary(),
        "next": batch.next_action(),
    }
    if args.skip_setup:
        skipped = batch.skip_setup(reason="user explicitly skipped at init")
        result["setup"] = skipped
        result["next"] = batch.next_action()
    elif args.open_setup:
        opened = _open_stage(
            batch, "setup", port=args.port, no_browser=args.no_browser
        )
        result["setup_page"] = opened
        result["next"] = batch.next_action()
    return _ok(result)


def _cmd_setup_page(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    opened = _open_stage(
        batch, "setup", port=args.port, no_browser=args.no_browser
    )
    return _ok({"page": opened, "next": batch.next_action()})


def _cmd_review_page(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    opened = _open_stage(
        batch, "review", port=args.port, no_browser=args.no_browser
    )
    return _ok({"page": opened, "next": batch.next_action()})


def _cmd_confirm_serve(args: argparse.Namespace) -> int:
    return confirmation.serve_forever(
        args.workspace,
        args.stage,
        port=args.port,
        open_browser=not args.no_browser,
    )


def _cmd_apply_confirmation(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    stage = args.stage
    if args.from_file:
        result = _read_json_arg(args.from_file, what="确认结果")
    else:
        result = confirmation.read_json(confirmation.result_path(batch.workspace, stage))
    if not isinstance(result, dict):
        raise WorkflowError(
            "还没有可应用的确认结果。",
            details={"result_path": str(confirmation.result_path(batch.workspace, stage))},
        )
    if stage == "setup":
        applied = batch.apply_setup_result(result)
    else:
        applied = batch.apply_review_result(result)
    return _ok({"stage": stage, "applied": applied, "next": batch.next_action()})


def _cmd_skip_setup(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    result = batch.skip_setup(reason=args.reason)
    return _ok({"skipped": result, "next": batch.next_action()})


def _cmd_skip_review(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    result = batch.skip_review_confirmation(reason=args.reason)
    return _ok({"skipped": result, "next": batch.next_action()})


def _cmd_progress(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    return _ok({"progress": batch.progress()})


def _cmd_next(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    return _ok({"next": batch.next_action(), "progress": batch.progress()})


def _cmd_resume(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    return _ok({"resume": batch.resume(), "next": batch.next_action()})


def _cmd_competitors(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    if args.failed:
        result = batch.record_competitors(
            args.row, [], status="failed", warning=args.warning or "竞品检索失败"
        )
        return _ok({"row": result})
    payload = _read_json_arg(args.file, what="竞品文件")
    if isinstance(payload, dict):
        payload = payload.get("competitors") or payload.get("items") or payload.get("rows")
    if not isinstance(payload, list):
        raise WorkflowError("竞品文件必须是 JSON 数组，或带 competitors 数组的对象。")
    result = batch.record_competitors(
        args.row, payload, status="ok", warning=args.warning
    )
    return _ok({"row": result})


def _cmd_sources(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    if args.candidates_file:
        payload = _read_json_arg(args.candidates_file, what="候选词文件")
        if isinstance(payload, dict):
            payload = payload.get("candidates") or payload.get("words") or payload.get("rows")
        if not isinstance(payload, list):
            raise WorkflowError("候选词文件必须是 JSON 数组，或带 candidates 数组的对象。")
        result = batch.record_word_sources(
            args.row,
            payload,
            source_report={"status": "ok", "sources": [{"source": "agent", "count": len(payload)}]},
        )
        return _ok({"row": result, "next": batch.next_action()})
    seeds = [part.strip() for part in (args.seeds or "").split(",") if part.strip()]
    result = batch.query_word_sources(
        args.row,
        seeds=seeds or None,
        source_names=args.source or None,
        timeout=args.timeout,
        total_timeout=args.total_timeout,
    )
    return _ok({"row": result, "next": batch.next_action()})


def _cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    seeds = [part.strip() for part in (args.seeds or "").split(",") if part.strip()]
    result = batch.run(
        max_steps=args.max_steps,
        auto_sources=not args.no_auto_sources,
        export=args.export,
        seeds=seeds or None,
        timeout=args.timeout,
        total_timeout=args.total_timeout,
    )
    return _ok({"run": result})


def _cmd_draft(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    findings = None
    if args.model_findings_file:
        payload = _read_json_arg(args.model_findings_file, what="模型判断文件")
        if isinstance(payload, dict):
            payload = payload.get("findings") or payload.get("model_findings")
        findings = payload if isinstance(payload, list) else None
    result = batch.submit_draft(
        args.row, args.title, args.tags, model_findings=findings
    )
    return _ok({"row": result, "next": batch.next_action()})


def _cmd_export(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    result = batch.export(export_format=args.format)
    return _ok({"export": result})


def _cmd_rerun(args: argparse.Namespace) -> dict[str, Any]:
    batch = _require_batch(args)
    result = batch.rerun(_parse_rows(args.rows), from_step=args.from_step)
    return _ok({"rerun": result, "next": batch.next_action()})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shelfcheck",
        description="Shelfcheck 助手插件：读 SKU 表、筛选词、检查上架信息、程序评分、本地确认、带时间戳导出。",
    )
    parser.add_argument("--version", action="version", version=f"shelfcheck-plugin {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="读取并校验 SKU 表，创建批次；不读表成功不会创建状态")
    init.add_argument("--file", required=True, help="SKU 表 .xlsx/.xlsm/.csv")
    init.add_argument("--workspace", help="批次状态目录（默认 .shelfcheck-runs/<文件>-<时间戳>）")
    init.add_argument("--mapping", help="列映射 JSON（字符串、@文件 或文件路径）")
    init.add_argument("--country", help="整表默认目标市场（表内国家列优先）")
    init.add_argument("--sheet", help="Excel 工作表名")
    init.add_argument("--threshold", type=int, default=rubric.DEFAULT_THRESHOLD)
    init.add_argument("--max-retries", type=int, default=2)
    init.add_argument(
        "--top-n", type=int, default=screening.DEFAULT_TOP_N,
        help="词池按与商品描述重合度排序后保留的候选数（默认 20）",
    )
    init.add_argument("--auto-queue", action=argparse.BooleanOptionalAction, default=True)
    init.add_argument("--format", choices=("xlsx", "csv"), help="导出格式（默认跟输入格式）")
    setup_mode = init.add_mutually_exclusive_group()
    setup_mode.add_argument("--open-setup", action="store_true", help="创建后立刻准备并打开设置确认页")
    setup_mode.add_argument("--skip-setup", action="store_true", help="用户已明确跳过设置确认，采用默认值")
    init.add_argument("--port", type=int, default=confirmation.DEFAULT_PORT)
    init.add_argument("--no-browser", action="store_true")
    init.set_defaults(func=_cmd_init)

    setup = sub.add_parser("setup-page", help="准备批次设置内容并启动本地确认页")
    setup.add_argument("--workspace", required=True)
    setup.add_argument("--port", type=int, default=confirmation.DEFAULT_PORT)
    setup.add_argument("--no-browser", action="store_true")
    setup.set_defaults(func=_cmd_setup_page)

    review = sub.add_parser("review-page", help="准备待确认行内容并启动本地确认页")
    review.add_argument("--workspace", required=True)
    review.add_argument("--port", type=int, default=confirmation.DEFAULT_PORT)
    review.add_argument("--no-browser", action="store_true")
    review.set_defaults(func=_cmd_review_page)

    serve = sub.add_parser("confirm-serve", help=argparse.SUPPRESS)
    serve.add_argument("--workspace", required=True)
    serve.add_argument("--stage", required=True, choices=("setup", "review"))
    serve.add_argument("--port", type=int, default=confirmation.DEFAULT_PORT)
    serve.add_argument("--no-browser", action="store_true")
    serve.set_defaults(func=_cmd_confirm_serve, _raw=True)

    apply_cmd = sub.add_parser("apply-confirmation", help="读取已提交的页面结果或对话结果并应用到批次")
    apply_cmd.add_argument("--workspace", required=True)
    apply_cmd.add_argument("--stage", choices=("setup", "review"), default="review")
    apply_cmd.add_argument("--from-file", help="对话确认结果 JSON；省略时读页面结果文件")
    apply_cmd.set_defaults(func=_cmd_apply_confirmation)

    skip_setup = sub.add_parser("skip-setup", help="用户明确跳过批次设置确认（未指定项用默认值）")
    skip_setup.add_argument("--workspace", required=True)
    skip_setup.add_argument("--reason")
    skip_setup.set_defaults(func=_cmd_skip_setup)

    skip_review = sub.add_parser("skip-review", help="用户明确跳过人工确认；硬规则失败行仍不导出")
    skip_review.add_argument("--workspace", required=True)
    skip_review.add_argument("--reason")
    skip_review.set_defaults(func=_cmd_skip_review)

    progress = sub.add_parser("progress", help="查看批次进度、每行状态/分数/重试/缺项")
    progress.add_argument("--workspace", required=True)
    progress.set_defaults(func=_cmd_progress)

    status = sub.add_parser("status", help="同 progress")
    status.add_argument("--workspace", required=True)
    status.set_defaults(func=_cmd_progress)

    next_cmd = sub.add_parser("next", help="返回下一步应执行的动作")
    next_cmd.add_argument("--workspace", required=True)
    next_cmd.set_defaults(func=_cmd_next)

    resume = sub.add_parser("resume", help="从中断的失败步骤恢复，不重跑整批")
    resume.add_argument("--workspace", required=True)
    resume.set_defaults(func=_cmd_resume)

    competitors = sub.add_parser("competitors", help="记录本行竞品参考；失败用 --failed 记 warning 后继续")
    competitors.add_argument("--workspace", required=True)
    competitors.add_argument("--row", type=int, required=True)
    competitors.add_argument("--file", help="竞品 JSON 数组，或带 competitors 数组的对象；- 表示 stdin")
    competitors.add_argument("--failed", action="store_true")
    competitors.add_argument("--warning")
    competitors.set_defaults(func=_cmd_competitors)

    sources = sub.add_parser("sources", help="查询指定外部词源，或导入 agent 拿到的候选词")
    sources.add_argument("--workspace", required=True)
    sources.add_argument("--row", type=int, required=True)
    sources.add_argument("--seeds", help="目标市场种子词，逗号分隔")
    sources.add_argument("--candidates-file", help="候选词 JSON；提供时不再发网络请求")
    sources.add_argument("--source", action="append", choices=("amazon_suggest", "ebay_suggest"))
    sources.add_argument("--timeout", type=float, default=SOURCE_TIMEOUT, help="单次源请求超时秒数（默认 5）")
    sources.add_argument("--total-timeout", type=float, default=SOURCE_TOTAL_TIMEOUT, help="整行词源查询总超时秒数（默认 20）")
    sources.set_defaults(func=_cmd_sources)

    run = sub.add_parser("run", help="一键推进确定性步骤；竞品检索/写草稿/人工确认会停下")
    run.add_argument("--workspace", required=True)
    run.add_argument("--seeds", help="目标市场种子词，逗号分隔")
    run.add_argument("--max-steps", type=int, default=20)
    run.add_argument("--no-auto-sources", action="store_true", help="不自动查询外部词源，仅返回下一步")
    run.add_argument("--export", action="store_true", help="所有门槛已满足时自动导出")
    run.add_argument("--timeout", type=float, default=SOURCE_TIMEOUT)
    run.add_argument("--total-timeout", type=float, default=SOURCE_TOTAL_TIMEOUT)
    run.set_defaults(func=_cmd_run)

    draft = sub.add_parser("draft", help="提交基础模型草稿；插件重新筛选、检查上架信息并程序评分")
    draft.add_argument("--workspace", required=True)
    draft.add_argument("--row", type=int, required=True)
    draft.add_argument("--title", required=True)
    draft.add_argument("--tags", required=True, help="逗号分隔标签")
    draft.add_argument("--model-findings-file", help="模型判断 JSON，单独记录，不覆盖规则结论")
    draft.set_defaults(func=_cmd_draft)

    export = sub.add_parser("export", help="导出带时间戳的 SKU 表；旧导出保留")
    export.add_argument("--workspace", required=True)
    export.add_argument("--format", choices=("xlsx", "csv"))
    export.set_defaults(func=_cmd_export)

    rerun = sub.add_parser("rerun", help="只重跑指定行，再导出一个新时间戳文件")
    rerun.add_argument("--workspace", required=True)
    rerun.add_argument("--rows", required=True, help="例如 2,3")
    rerun.add_argument("--from-step", choices=("competitors", "word_sources", "draft"), default="draft")
    rerun.set_defaults(func=_cmd_rerun)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        if getattr(args, "_raw", False):
            return int(result) if isinstance(result, int) else 0
        _print(result)
        return 0
    except TableReadError as exc:
        _print(exc.to_dict())
        return 2
    except ShelfcheckPluginError as exc:
        _print(exc.to_dict())
        return 3
    except (OSError, ValueError) as exc:
        _print({
            "ok": False,
            "code": "plugin_error",
            "error": str(exc),
            "details": {},
        })
        return 3
    except Exception as exc:  # noqa: BLE001 - report without a traceback or secrets
        _print({
            "ok": False,
            "code": "internal_error",
            "error": f"插件内部错误: {exc}",
            "details": {},
        })
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
