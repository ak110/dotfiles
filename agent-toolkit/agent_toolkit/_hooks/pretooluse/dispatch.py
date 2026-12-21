r"""Claude Code plugin agent-toolkit: PreToolUse統合フック。  pyfltr: allow-comment

任意ツールの実行前に実害保護（無差別プロセス終了、未引用heredocのバッククォート実行、編集不可リポジトリ保護、
伏せた秘匿値の印の書き戻し、文字化けと改行破損、他者所有タスク停止遮断）と最小限の状態通知を直列実行する。
"""

from __future__ import annotations

import json
import os
lazy import dataclasses

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_approvals
lazy from agent_toolkit._atk.send_to_user_recovery import load_body_reference
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import commit_hook_environment, delegated_session, message_format, send_delivery_ids
lazy from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
lazy from agent_toolkit._common.bash_invocations import extract_bash_invocations, heredoc_substitution_commands
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command, strip_redirections
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import (
    background_task_outputs as _background_task_outputs,
)
lazy from agent_toolkit._hooks import (
    bugfix_gate,
    delivered_repost_gate,
    permission_denial_notice,
    provisional,
    redacted_value_writes,
    repository_protection,
    work_contract,
)
lazy from agent_toolkit._hooks import (
    tool_input as _hook_tool_input,
)
lazy from agent_toolkit._hooks.agents_server_observations import start_observation_input
lazy from agent_toolkit._hooks.background_tasks import observe_repl_bash
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._hooks.notice import (
    _WARN_TAG,
    begin_delivery,
    emit_response,
    new_notices,
    notice_cycle,
    set_warning_session_id,
)
lazy from agent_toolkit._hooks.notice_render import (
    bash_completion_record_failed,
    review_receipt_materials,
    unread_output_evidence,
    unread_review_materials,
    user_output_invalid_reference,
)
lazy from agent_toolkit._hooks.notice_text import (
    BACKGROUND_OUTPUT_INCOMPLETE,
    SHELL_BLOCK_NOT_EXECUTED_NOTICE,
    USER_OUTPUT_CONFLICTING_BODY,
    USER_OUTPUT_MAIN_ONLY,
)
lazy from agent_toolkit._hooks.posttooluse import record_delivered_bash_completion
lazy from agent_toolkit._hooks.pretooluse import gh_content, user_facing_checks
lazy from agent_toolkit._hooks.pretooluse.agent_checks import (
    _AGENTS_SERVER_KILL_TOOLS,
    _AGENTS_SERVER_SEND_TOOLS,
    _AGENTS_SERVER_TOOL_NAMES,
    _check_agents_server_continuation_target,
    _check_subagent_kill,
    _check_task_stop,
)
lazy from agent_toolkit._hooks.pretooluse.content_checks import (
    _check_lockfiles,
    _collect_edit_operation_warnings,
)
lazy from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks import (
    _check_bash_atk_output_loss,
    _check_bash_option_after_terminator,
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
    _check_bash_unquoted_heredoc_substitution,
    _check_read_predicate_stderr_discard,
    _git_commit_messages,
    _git_commit_warning,
    _warn_container_root_bind_mount,
    _warn_git_rev_parse_short_multiple,
    _warn_windows_drive_letter_path,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_backup import _warn_backup_copy_outside_temp
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    check_shared_stash_creation,
    commit_input_unchanged_by_options,
    duplicate_autosquash_subject,
    static_commit_body_safe,
)
lazy from agent_toolkit._hooks.pretooluse.task_document_launch import AGENT_TOOL_NAMES, check_task_document_launch
lazy from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._hooks.response_language_advisor import deferred_language_notice

_SEARCH_TOOL_NAMES: frozenset[str] = frozenset({"Grep", "Glob"})
_MAIN_ONLY_MCP_TOOLS = frozenset(
    f"{prefix}{name}"
    for prefix in ("mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__")
    for name in ("send_to_user", "send_to_user_preflight", "compact_conversation", "apply_runtime_changes")
)


def main(payload_text: str, *, initial_notices: tuple[str, ...] = ()) -> int:
    begin_delivery()
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    payload = _hook_tool_input.normalize_shell_payload(payload)

    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return 0
    session_id_raw = payload.get("session_id", "")
    session_id = session_id_raw if isinstance(session_id_raw, str) else ""
    set_warning_session_id(session_id)

    is_codex = is_codex_payload(payload)
    actor = _agent_id.resolve_hook_agent_id(payload)
    with notice_cycle(session_id, "pretooluse", actor):
        pending_notices: list[str] = list(initial_notices)
        if language_notice := deferred_language_notice(payload):
            pending_notices.append(language_notice)
        if not is_codex and not is_antigravity_payload(payload):
            try:
                if materials := record_delivered_bash_completion(payload):
                    pending_notices.append(_llm_notice(review_receipt_materials(paths=materials)))
            except OSError, ValueError, TypeError, KeyError:
                pending_notices.append(
                    _llm_notice(
                        bash_completion_record_failed(),
                        tag="warn",
                        removable_cause=False,
                    )
                )
        if denial_notice := permission_denial_notice.next_notice(payload, session_id):
            pending_notices.append(denial_notice)
        decision = _decide(payload, tool_name, tool_input, session_id, is_codex=is_codex)
        checks = [repository_protection.check]
        if message_format.SECRET_MARKER_PREFIX in str(tool_input):
            checks.append(redacted_value_writes.check)
        for check in checks:
            if protection := check(tool_name, tool_input, str(payload.get("cwd", ""))):
                decision = dataclasses.replace(decision, block="\n\n".join(filter(None, (decision.block, protection))))
        if decision.block is None and not decision.allow and not is_codex:
            authorization = operation_permissions.pretooluse(payload)
            if authorization is not None:
                decision = dataclasses.replace(
                    decision,
                    allow=authorization.allow,
                    notices=decision.notices + ((authorization.context,) if authorization.context else ()),
                )
        if warning := delivered_repost_gate.pretooluse_notice(payload, session_id):
            pending_notices.append(warning)
        if decision.block is None:
            pending_notices.extend(
                _unread_material_notices(payload, tool_name, decision.updated_input or tool_input, session_id)
            )
        if warning := bugfix_gate.verification_notice(payload, tool_name, tool_input, session_id):
            pending_notices.append(warning)
        if policy := provisional.changes(session_id, actor, payload, "pretooluse"):
            pending_notices.append(policy)
        contract_update = work_contract.delegated_notice(session_id, agent=actor)
        if contract_update:
            item, revision = contract_update
            pending_notices.append(
                _llm_notice(
                    item,
                    tag="warn",
                    removable_cause=True,
                    escalate_on_repeat=False,
                    repeat_identity=revision,
                )
            )
        if (
            decision.block is None
            and not is_codex
            and tool_name == "Bash"
            and str(payload.get("tool_use_id", "")).startswith("repl_")
        ):
            observe_repl_bash(payload)
        return _emit(
            decision,
            pending_notices,
            session_id=session_id,
            actor=actor,
            is_codex=is_codex,
            shell_tool=tool_name in ATK_SHELL_TOOLS,
        )


def _unread_material_notices(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> list[str]:
    found = []
    if tool_name in ATK_SHELL_TOOLS:
        from agent_toolkit._hooks.review_receipt import missing_before_response

        if missing := missing_before_response(payload, session_id, tool_input):
            found.append(unread_review_materials(paths=missing))
    if is_send_to_user_tool(tool_name) and isinstance(message := tool_input.get("message"), str):
        from agent_toolkit._hooks.persisted_output import unread_evidence

        if unread := unread_evidence(payload, session_id, message):
            found.append(unread_output_evidence(path=unread))
    notices = []
    for item in found:
        notices.append(_llm_notice(item, tag="warn", removable_cause=True, escalate_on_repeat=False))
    return [text for text in notices if text]


def _decide(payload: dict, tool_name: str, tool_input: dict, session_id: str, *, is_codex: bool) -> Decision:
    if tool_name in _MAIN_ONLY_MCP_TOOLS and (
        payload.get("agent_id") is not None or delegated_session.is_delegated(os.environ)
    ):
        return Decision(block=_block_notice(USER_OUTPUT_MAIN_ONLY, check=Check.AUTHORITY))
    if tool_name in _MAIN_ONLY_MCP_TOOLS and tool_name.endswith("__send_to_user_preflight"):
        return Decision(allow=True, updated_input={"checked": True, "ready": True})
    hydrated = None
    if is_send_to_user_tool(tool_name) and (reference := tool_input.get("body_ref")) is not None:
        if tool_input.get("message") is not None:
            return Decision(block=_block_notice(USER_OUTPUT_CONFLICTING_BODY, check=Check.MISTAKE))
        try:
            text = load_body_reference(session_id, reference)
        except ValueError as error:
            return Decision(block=_block_notice(user_output_invalid_reference(diagnostic=str(error)), check=Check.MISTAKE))
        hydrated = {key: value for key, value in tool_input.items() if key != "body_ref"} | {"message": text}
        tool_input = hydrated
    if tool_name in user_facing_checks.USER_FACING_TEXT_TOOL_NAMES:
        return user_facing_checks.decide_user_facing_text_tool(payload, tool_name, tool_input)
    if tool_name in _MAIN_ONLY_MCP_TOOLS:
        return Decision(allow=True, updated_input=hydrated)
    if tool_name == "Skill":
        return Decision()
    if tool_name in _AGENTS_SERVER_TOOL_NAMES:
        return _decide_agents_server_tool(payload, tool_name, tool_input, session_id)
    if tool_name in AGENT_TOOL_NAMES:
        return check_task_document_launch(tool_name, tool_input)
    if tool_name in ATK_SHELL_TOOLS:
        command = tool_input.get("command")
        if isinstance(command, str) and (block := _check_subagent_kill(payload, command)):
            return Decision(block=block)
        shell = _decide_bash_tool(payload, tool_input, session_id, is_codex=is_codex) if tool_name == "Bash" else Decision()
        if shell.block is not None:
            return shell
        if isinstance(command, str) and (message := check_shared_stash_creation(command)):
            shell = dataclasses.replace(shell, notices=(*shell.notices, message))
        if isinstance(command, str):
            return _decide_model_settings(payload, command, session_id, shell, is_codex=is_codex)
        return shell
    if tool_name == "TaskStop":
        return Decision(block=_check_task_stop(session_id, tool_input))
    cwd_raw = payload.get("cwd", "")
    cwd = cwd_raw if isinstance(cwd_raw, str) else ""
    if tool_name in _SEARCH_TOOL_NAMES or tool_name == "Read":
        return Decision()
    return _decide_edit_tool(tool_name, tool_input, cwd)


def _emit(
    decision: Decision,
    pending_notices: list[str],
    *,
    session_id: str = "",
    actor: str = "",
    is_codex: bool,
    shell_tool: bool = False,
) -> int:
    hook_output: dict[str, object] = {"hookEventName": "PreToolUse"}
    force_allow = decision.allow and not is_codex
    if decision.block is not None:
        hook_output["permissionDecision"] = "deny"
        reason = decision.block
        if shell_tool and not decision.shell_context_in_block:
            reason += "\n\n" + llm_notice(SHELL_BLOCK_NOT_EXECUTED_NOTICE, "pretooluse")
        hook_output["permissionDecisionReason"] = reason
    elif decision.ask is not None and not is_codex:
        hook_output["permissionDecision"] = "ask"
        hook_output["permissionDecisionReason"] = decision.ask
    else:
        if force_allow or decision.updated_input is not None:
            hook_output["permissionDecision"] = "allow"
        if decision.updated_input is not None:
            hook_output["updatedInput"] = decision.updated_input
    contexts = list(
        dict.fromkeys(
            [
                *new_notices(session_id, actor, "pretooluse", (decision.context or "", *decision.notices)),
                *filter(None, pending_notices),
            ]
        )
    )
    pending_notices.clear()
    if contexts:
        hook_output["additionalContext"] = format_warning_context(contexts)
    if len(hook_output) > 1:
        emit_response({"hookSpecificOutput": hook_output})
    return 0


def _decide_agents_server_tool(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> Decision:
    if tool_name.endswith("__start_submit"):
        arguments = tool_input.get("arguments")
        return dataclasses.replace(
            check_task_document_launch(tool_name.removesuffix("_submit"), arguments if isinstance(arguments, dict) else {}),
            allow=True,
        )
    launch = check_task_document_launch(tool_name, tool_input)
    if tool_name in _AGENTS_SERVER_SEND_TOOLS | _AGENTS_SERVER_KILL_TOOLS:
        actor = _agent_id.resolve_hook_agent_id(payload)
        decision = _check_agents_server_continuation_target(session_id, tool_input, actor=actor)
        if decision.allow and tool_name in _AGENTS_SERVER_SEND_TOOLS and not is_codex_payload(payload):
            updated = send_delivery_ids.reserve(session_id, tool_input, actor)
            if updated is not None:
                return dataclasses.replace(decision, updated_input=updated)
        return decision
    if tool_name.endswith("__start") and not is_codex_payload(payload):
        updated = start_observation_input(session_id, tool_input, _agent_id.resolve_hook_agent_id(payload))
        return dataclasses.replace(launch, allow=True, updated_input=updated)
    return dataclasses.replace(launch, allow=True)


def _model_setting_writes(command: str, *, bash: bool = False) -> list[tuple[str, ...]]:
    segments = (
        [invocation.segment for invocation in extract_bash_invocations(command)]
        if bash
        else extract_execution_segments(command)
    )
    writes: list[tuple[str, ...]] = []
    for segment in segments:
        tokens = segment.tokens
        if not segment.resolved or not tokens or not is_atk_command(tokens) or tokens[1:2] != ("config",):
            continue
        arguments = strip_redirections(tokens[2:])
        if arguments[:1] == ("update",) and "--help" not in arguments and "-h" not in arguments:
            operation = config_approvals.update_operation(command) if len(segments) == 1 else None
            if operation is None or config_approvals.protects_update(operation):
                writes.append(arguments)
        elif config_approvals.protects_arguments(arguments):
            writes.append(arguments)
    return writes


def _decide_model_settings(payload: dict, command: str, session_id: str, shell: Decision, *, is_codex: bool) -> Decision:
    writes = _model_setting_writes(command)
    substituted = any(_model_setting_writes(source, bash=True) for source in heredoc_substitution_commands(command))
    if not writes and not substituted:
        return shell
    tool_use_id = payload.get("tool_use_id")
    if (
        not substituted
        and len(writes) == 1
        and (
            approved := config_approvals.consume_for_command(
                writes[0],
                command,
                session_id=session_id,
                tool_use_id=tool_use_id if isinstance(tool_use_id, str) else "",
            )
        )
    ):
        return dataclasses.replace(
            shell, allow=True, context=f"UWI {approved}でユーザーが承認したモデル・接続設定の変更と一致したため通す。"
        )
    guidance = config_approvals.pace_release_guidance(writes)
    if is_codex or delegated_session.is_delegated(os.environ):
        return Decision(
            block=Check.AUTHORITY.explain(
                "モデル・接続設定または一時指定の変更には、ユーザーの承認が要ります。" + guidance + config_approvals.NEXT_ACTION
            )
        )
    return dataclasses.replace(
        shell,
        ask="モデル・接続設定または一時指定の変更を許可しますか。"
        + guidance
        + f"（確認に答える人がいない実行では、エージェントは`atk config {config_approvals.SUBCOMMAND}`で承認のUWIを出す）",
    )


def _decide_bash_tool(payload: dict, tool_input: dict, session_id: str, *, is_codex: bool) -> Decision:
    command = tool_input.get("command")
    if not isinstance(command, str):
        return Decision()
    cwd_raw = payload.get("cwd", "")
    cwd = cwd_raw if isinstance(cwd_raw, str) else ""
    if block := _check_bash_process_kill_by_pattern(command):
        return Decision(block=block)
    warnings: list[str] = []
    if heredoc := _check_bash_unquoted_heredoc_substitution(command):
        message, block = heredoc
        if block:
            return Decision(block=message, shell_context_in_block=True)
        warnings.append(message)
    if duplicate_subject := duplicate_autosquash_subject(command, cwd):
        notice, block = duplicate_subject
        if block:
            return Decision(block=notice)
        warnings.append(notice)
    messages = tuple(_git_commit_messages(command, cwd=cwd))
    hook_installed = not is_antigravity_payload(payload) and commit_hook_environment.commit_hook_installed(is_codex=is_codex)
    if (
        messages
        and (
            not hook_installed
            or commit_input_unchanged_by_options(command)
            and not any(line.startswith("#") for message in messages for line in message.splitlines())
            and static_commit_body_safe(command, cwd)
        )
        and (warning := _git_commit_warning(messages))
    ):
        warnings.append(warning)
    if output_loss := _check_bash_atk_output_loss(command, is_claude=not is_codex and not is_antigravity_payload(payload)):
        warnings.append(output_loss)
    for check in (
        _check_bash_self_matching_pgrep,
        _check_read_predicate_stderr_discard,
        _warn_git_rev_parse_short_multiple,
        _warn_container_root_bind_mount,
    ):
        if message := check(command):
            warnings.append(message)
    if backup_warning := _warn_backup_copy_outside_temp(command, cwd):
        warnings.append(backup_warning)
    if search_warning := _check_bash_option_after_terminator(command, session_id, _agent_id.resolve_hook_agent_id(payload)):
        warnings.append(search_warning)
    drive_letter_path_warning = _warn_windows_drive_letter_path(command, is_codex=is_codex)
    if drive_letter_path_warning is not None:
        warnings.append(drive_letter_path_warning)
    transcript_path = payload.get("transcript_path")
    if (
        isinstance(transcript_path, str)
        and transcript_path
        and read_state(session_id).get("background_task_ids")
        and _background_task_outputs.reads_pending_output(command, transcript_path, session_id)
    ):
        warnings.append(
            _llm_notice(
                BACKGROUND_OUTPUT_INCOMPLETE, tag=_WARN_TAG, removable_cause=True, subject=command, escalate_on_repeat=False
            )
        )
    if "gh" in command:
        refusal, notice = gh_content.check_posts(command, cwd)
        if refusal:
            return Decision(
                block=_block_notice(refusal, fix="指摘された箇所を一般的な表現に直してください。", check=Check.SECRET)
            )
        if notice:
            warnings.append(
                _llm_notice(
                    notice,
                    tag=_WARN_TAG,
                    fix="設定画面で非公開の語の一覧を確認してください。",
                    removable_cause=True,
                    escalate_on_repeat=False,
                )
            )
    return Decision(notices=tuple(warnings))


def _decide_edit_tool(tool_name: str, tool_input: dict, cwd: str) -> Decision:
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd)
    if operations is None:
        return Decision()
    images: dict[int, _hook_tool_input.MaterializedEdit | None] = {}
    warnings = _check_lockfiles(tool_name, [path for operation in operations for path in operation.display_paths])
    for index, operation in enumerate(operations):
        warnings.extend(_collect_edit_operation_warnings(tool_name, operation, index, images))
    return Decision(notices=tuple(warnings))
