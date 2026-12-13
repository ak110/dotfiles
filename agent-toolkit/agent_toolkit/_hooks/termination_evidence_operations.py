"""成果作業と非同期対象の操作の抽出。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING
lazy import subprocess
lazy from typing import Any

if TYPE_CHECKING:
    from agent_toolkit._hooks.termination_evidence_state import InvocationRecord

lazy from agent_toolkit._agents_server import tool_names
lazy from agent_toolkit._atk.managed_temp import temp_root_path
lazy from agent_toolkit._atk.wi import frontmatter, layout, uwi_body, uwi_scan
lazy from agent_toolkit._common import agents_server_tools, full_reads, git_invocation, shell_cwd, skill_modes
lazy from agent_toolkit._common.bash_invocations import extract_bash_invocations
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command, join_words
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._hooks import bugfix_gate, completion_guidance
lazy from agent_toolkit._hooks import tool_input as _hook_tool_input
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.pretooluse.operation_skills import written_paths
lazy from agent_toolkit._hooks.pretooluse.shell_checks import _git_subcommand_tokens, git_commit_options
lazy from agent_toolkit._hooks.termination_evidence_state import (
    _GIT_PUSH_VALUE_OPTIONS,
    TARGET_ENTRY_WORKS,
)
lazy from agent_toolkit._plan.path_kinds import is_plan_main_file

_WI_PROCESSING_LIST_SAVED = "処理対象WI一覧の保存"


def _skill_name(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.removeprefix("agent-toolkit:")


def published_git_operations(command: str) -> list[str]:
    operations: list[str] = []
    for invocation in extract_bash_invocations(command):
        parsed = _git_subcommand_tokens(invocation.segment)
        if invocation.background or parsed is None or parsed[0] not in {"commit", "push"}:
            continue
        arguments = parsed[1]
        if any("\x00" in argument for argument in arguments):
            continue
        excluded = False
        if parsed[0] == "commit":
            excluded = any(option in {"--dry-run", "--help", "-h"} for option, _value in git_commit_options(arguments))
        else:
            options = iter(arguments)
            for option in options:
                if option == "--":
                    break
                if option in _GIT_PUSH_VALUE_OPTIONS:
                    next(options, None)
                elif option in {"--dry-run", "--help", "-h", "-n"}:
                    excluded = True
                    break
        prefix = invocation.segment.tokens[: len(invocation.segment.tokens) - len(arguments)]
        if not excluded and "--help" not in prefix:
            operations.append(parsed[0])
    return operations


def _saved_operations(command: str) -> list[str]:
    saved: list[str] = []
    for segment in extract_execution_segments(command):
        if not segment.resolved or not segment.tokens:
            continue
        tokens = list(segment.tokens)
        name = pathlib.PurePosixPath(tokens[0].replace("\\", "/")).name
        if name.startswith("python") and len(tokens) > 1 and not tokens[1].startswith("-"):
            tokens.pop(0)
            name = pathlib.PurePosixPath(tokens[0].replace("\\", "/")).name
        if {"--help", "-h", "--dry-run"} & set(tokens):
            continue
        if is_atk_command(tokens):
            if tokens[1:2] == ["wi"] and tokens[2:3] in (["add"], ["edit"]):
                saved.append("WIの保存")
            elif len(tokens) >= 3 and tokens[1] == "run-script" and tokens[2] in {"wi-processing-list-create", "plan-create"}:
                saved.append(_WI_PROCESSING_LIST_SAVED)
        elif name == "create_plan_files.py":
            saved.append(_WI_PROCESSING_LIST_SAVED)
    return saved


# 読取の`tool_response`の形とStopの出力契約の監査記録は`docs/development/audit-records.md`の
# 「agent-toolkit/agent_toolkit/_hooks/termination_evidence.py：終了工程の証拠のStop判定：2026年10月3日」にある。
def _started_work(skill: object, arguments: object) -> str | None:
    if _skill_name(skill) in TARGET_ENTRY_WORKS:
        return _skill_name(skill)
    if _skill_name(skill) == skill_modes.ENTRY_SKILL:
        work = (arguments.split() or [""])[0] if isinstance(arguments, str) else ""
        return work if work in TARGET_ENTRY_WORKS else None
    return None


def _start_label(work: str) -> str:
    name = f"{skill_modes.ENTRY_SKILL} {work}" if work in TARGET_ENTRY_WORKS else work
    return f"agent-toolkit:{name}の開始"


def _read_work(path: pathlib.Path) -> str | None:
    parts = path.parts
    if len(parts) < 3 or parts[-3] != "skills" or parts[-1] != "SKILL.md" or not path.is_file():
        return None
    return parts[-2] if parts[-2] in TARGET_ENTRY_WORKS else None


def _read_works(invocation: shell_cwd.BashInvocation, cwd: shell_cwd.CwdResolution, response: str) -> list[str]:
    return [
        work
        for path in full_reads.invocation_full_reads(invocation, cwd, response, lambda path: _read_work(path) is not None)
        if (work := _read_work(path)) is not None
    ]


def _saved_report(payload: dict[str, Any], command: str) -> str:
    names = completion_guidance._added_names(payload)
    for _, items in completion_guidance._wi_operations(command, frozenset({"edit"})):
        names.extend(items)
    root = uwi_scan.private_notes_root() if names else None
    if root is None:
        return ""
    for name in names:
        if not (path := layout.unique_dated_entry_path(root, name)):
            continue
        try:
            parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError:
            continue
        if parsed:
            meta, body = parsed
            if (
                meta.get("type") == "uwi"
                and meta.get("submitter_session") == payload["session_id"]
                and uwi_body.is_work_report(body, question_type=meta.get("question_type"), metadata=meta)
            ):
                return name
    return ""


def confirmed_operation(payload: dict[str, Any], records: list[InvocationRecord]) -> tuple[str, int | None]:
    """起動や編集中の記録と区別し、単独で結果を観測できた呼び出しだけを扱う。  pyfltr: allow-comment"""
    arguments = payload.get("tool_input")
    if not isinstance(arguments, dict):
        return "", None
    if payload.get("tool_name") not in ATK_SHELL_TOOLS:
        if payload.get("hook_event_name") == "PostToolUse" and any(
            _WI_PROCESSING_LIST_SAVED in item.get("labels", []) for item in records
        ):
            return "plan", 0
        return "", None
    command = arguments.get("command")
    if not isinstance(command, str):
        return "", None
    labels = {label for item in records for label in item.get("labels", [])}
    if not (labels & {"WIの保存", "commit", _WI_PROCESSING_LIST_SAVED}) and "tell" not in command:
        return "", None
    calls = list(extract_bash_invocations(command))
    if (
        len(calls) != 1
        or calls[0].background
        or not calls[0].arguments_known
        or calls[0].output_pipe
        or calls[0].captured
        or calls[0].cwd_scope
        or len(extract_execution_segments(command)) != 1
    ):
        return "", None
    tokens = list(calls[0].segment.tokens)
    if not tokens or {"--help", "-h", "--dry-run"} & set(tokens):
        return "", None
    code = bugfix_gate._shell_exit_code(payload)
    response = payload.get("tool_response")
    if (
        code is None
        and not is_codex_payload(payload)
        and isinstance(response, dict)
        and isinstance(response.get("stdout"), str)
        and response.get("interrupted") is False
    ):
        code = 0 if payload.get("hook_event_name") == "PostToolUse" else None
    if (
        is_atk_command(tokens)
        and tokens[1:4] == ["wi", "process-loop", "tell"]
        and not any(t == "--status" or t.startswith("--status=") for t in tokens)
    ):
        if payload.get("hook_event_name") == "PostToolUseFailure" and str(payload.get("error", "")).startswith("Exit code 2\n"):
            code = 2
        return "tell", code
    if "WIの保存" in labels:
        if code == 0 and (filename := _saved_report(payload, command)):
            return "report:" + filename, code
        return "wi", code
    return ("commit" if "commit" in labels else "plan"), code


def _invocations(payload: dict[str, Any], *, after: bool, failed: bool) -> list[InvocationRecord]:
    """ツール呼び出しから、成果作業・起動証拠・非同期の待機対象の記録を返す。

    成果作業と起動証拠は成功した応答の後だけで返す。非同期の待機対象は開始時点の作業へ対応付けるため、
    開始前にも返す。
    """
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    if tool_name in {
        namespace + operation for namespace in tool_names.MCP_NAMESPACES for operation in tool_names.RECORDED_START_OPERATIONS
    }:
        return [{"kind": "async"}]
    if tool_name in {
        namespace + operation
        for namespace in tool_names.MCP_NAMESPACES
        for operation in agents_server_tools.ASYNC_START_RESULT_OPERATIONS
    }:
        return [{"kind": "async", "started_response_only": True}] if after and not failed else []
    if not after or failed:
        return []
    codex = is_codex_payload(payload)
    if tool_name == "Skill" and not codex:
        skill = _started_work(tool_input.get("skill"), tool_input.get("args"))
        if skill is not None:
            record: InvocationRecord = {"kind": "deliverable", "labels": [_start_label(skill)]}
            if isinstance(payload.get("cwd"), str) and (repository := _git_root(payload["cwd"])) is not None:
                record["repository"] = str(repository)
            return [record]
        return []
    labels: list[str] = []
    records: list[InvocationRecord] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str):
        paths = written_paths(tool_name, tool_input, cwd)
        grouped: dict[pathlib.Path, list[str]] = {}
        private = uwi_scan.private_notes_root() if paths else None
        for value in paths:
            path = pathlib.Path(value)
            if not path.is_absolute() or private is not None and path.is_relative_to(private):
                continue
            repository = _git_root(str(path.parent))
            if repository is not None and not _temporary_git_repository(repository):
                grouped.setdefault(repository, []).append(path.relative_to(repository).as_posix())
        for repository, relative in grouped.items():
            if relative:
                records.append(
                    {"kind": "deliverable", "labels": ["リポジトリの編集"], "repository": str(repository), "paths": relative}
                )
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd if isinstance(cwd, str) else "")
    if any(operation.exists_after_apply and is_plan_main_file(operation.display_path) for operation in operations or []):
        labels.append(_WI_PROCESSING_LIST_SAVED)
    command = tool_input.get("command")
    if tool_name in ATK_SHELL_TOOLS and isinstance(command, str):
        # Codex・Antigravityはスキルを読取で始めるため、手順書の全文を受け取った読取を起動証拠にする。
        response = payload.get("tool_response")
        shared_read = codex or is_antigravity_payload(payload)
        text = full_reads.response_text(response) if shared_read else ""
        for invocation, current in shell_cwd.bash_invocation_cwds(command, cwd if isinstance(cwd, str) else "", effects=True):
            if not invocation.execution_known:
                continue
            single = join_words(invocation.segment.tokens)
            item_labels = [*_saved_operations(single), *([] if invocation.background else published_git_operations(single))]
            repository = _invocation_repository(invocation, current) if item_labels else None
            if text and current.resolved and shared_read:
                for work in _read_works(invocation, current, text):
                    item_labels.append(_start_label(work))
                    repository = _git_root(current.path)
            if item_labels:
                records.append(
                    {"kind": "deliverable", "labels": item_labels, "repository": str(repository) if repository else None}
                )
    if labels:
        repository = _git_root(cwd) if isinstance(cwd, str) else None
        extra_record: InvocationRecord = {
            "kind": "deliverable",
            "labels": list(dict.fromkeys(labels)),
            "repository": str(repository) if repository is not None else None,
        }
        records.append(extra_record)
    return records


def _invocation_repository(invocation: shell_cwd.BashInvocation, cwd: shell_cwd.CwdResolution) -> pathlib.Path | None:
    if not cwd.resolved or not invocation.arguments_known:
        return None
    options = git_invocation.git_global_options(invocation.segment) or ()
    return _git_root(cwd.path, options=options)


def _git_root(cwd: str, *, options: tuple[str, ...] = ()) -> pathlib.Path | None:
    try:
        result = git_command.run(
            [*options, "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return pathlib.Path(result.stdout.strip()).resolve() if result.returncode == 0 and result.stdout.strip() else None


def _temporary_git_repository(root: pathlib.Path) -> bool:
    try:
        temporary = temp_root_path()
        if not root.is_relative_to(temporary):
            return False
        result = git_command.run(
            ["rev-parse", "--git-common-dir"], cwd=root, capture_output=True, text=True, check=False, timeout=5
        )
        common = result.stdout.strip()
        return result.returncode == 0 and bool(common) and (root / common).resolve().is_relative_to(temporary)
    except OSError, subprocess.TimeoutExpired:
        return False
