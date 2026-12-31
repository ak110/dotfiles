from __future__ import annotations

import json
import os
lazy import dataclasses

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.completion_correction import HOLD_NEXT_ACTION, HOLD_REASON, claim_unresolved_correction_hold
lazy from agent_toolkit._atk.send_to_user_recovery import load_body_reference, resend_guidance
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import (
    commit_hook_environment,
    config_confirmations,
    delegated_session,
    message_format,
    operation_approvals,
)
lazy from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
lazy from agent_toolkit._common.send_to_user import COMPLETION_KIND
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import (
    delivered_repost_gate,
    permission_denial_notice,
    provisional,
    redacted_value_writes,
    repository_protection,
)
lazy from agent_toolkit._hooks import (
    tool_input as _hook_tool_input,
)
lazy from agent_toolkit._hooks.background_tasks import observe_repl_bash
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._hooks.notice import (
    _WARN_TAG,
    NoticeText,
    begin_delivery,
    emit_response,
    new_notices,
    notice_cycle,
    set_warning_session_id,
)
lazy from agent_toolkit._hooks.notice_render import (
    bash_completion_record_failed,
    review_receipt_materials,
    setting_change_question,
    shell_not_executed,
    user_output_invalid_reference,
)
lazy from agent_toolkit._hooks.notice_text import (
    APPROVED_SETTING_CHANGE,
    FREQUENT_RUN_WATCH,
    PRIVATE_TERM_FIX,
    USER_OUTPUT_CONFLICTING_BODY,
    USER_OUTPUT_MAIN_ONLY,
)
lazy from agent_toolkit._hooks.posttooluse import record_delivered_bash_completion
lazy from agent_toolkit._hooks.pretooluse import gh_content, setting_changes, user_facing_checks
lazy from agent_toolkit._hooks.pretooluse.agent_checks import (
    AGENT_TOOL_NAMES,
    _check_generic_agent_launch,
    _check_subagent_kill,
)
lazy from agent_toolkit._hooks.pretooluse.content_checks import (
    _collect_edit_operation_warnings,
)
lazy from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks import (
    _check_bash_atk_output_loss,
    _check_bash_ignored_errexit,
    _check_bash_option_after_terminator,
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
    _check_bash_unquoted_heredoc_substitution,
    _check_bash_waits_on_newest_output,
    _check_bash_whole_scan,
    _git_commit_messages,
    _git_commit_warning,
    _warn_container_root_bind_mount,
    _warn_windows_drive_letter_path,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_backup import _warn_backup_copy_outside_temp
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    check_shared_stash_creation,
    duplicate_autosquash_subject,
)
lazy from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._hooks.response_language_advisor import deferred_language_notice

_SEARCH_TOOL_NAMES: frozenset[str] = frozenset({"Grep", "Glob"})
_MAIN_ONLY_MCP_TOOLS = frozenset(
    f"{prefix}{name}"
    for prefix in ("mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__")
    for name in ("send_to_user", "compact_conversation", "apply_runtime_changes")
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
        if policy := provisional.changes(session_id, actor, payload, "pretooluse"):
            pending_notices.append(policy)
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


def _decide(payload: dict, tool_name: str, tool_input: dict, session_id: str, *, is_codex: bool) -> Decision:
    if tool_name in _MAIN_ONLY_MCP_TOOLS and (
        payload.get("agent_id") is not None or delegated_session.is_delegated(os.environ)
    ):
        return Decision(block=_block_notice(USER_OUTPUT_MAIN_ONLY, check=Check.OWNER))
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
    if (
        is_send_to_user_tool(tool_name)
        and tool_input.get("kind") == COMPLETION_KIND
        and claim_unresolved_correction_hold(session_id, payload.get("transcript_path"))
    ):
        guidance = resend_guidance(
            session_id,
            tool_input.get("message"),
            tool_name=tool_name,
            tool_use_id=payload.get("tool_use_id"),
            kind=COMPLETION_KIND,
        )
        return Decision(block=f"{_block_notice(NoticeText(HOLD_REASON, HOLD_NEXT_ACTION), check=Check.MISTAKE)}\n{guidance}")
    if tool_name in user_facing_checks.USER_FACING_TEXT_TOOL_NAMES:
        return user_facing_checks.decide_user_facing_text_tool(payload, tool_name, tool_input)
    if tool_name in _MAIN_ONLY_MCP_TOOLS:
        return Decision(allow=True, updated_input=hydrated)
    if tool_name == "Skill":
        return Decision()
    if tool_name in AGENT_TOOL_NAMES:
        return Decision(block=_check_generic_agent_launch(payload, tool_input))
    if tool_name in ATK_SHELL_TOOLS:
        command = tool_input.get("command")
        if isinstance(command, str) and (block := _check_subagent_kill(payload, command)):
            return Decision(block=block)
        if tool_name == "Bash":
            shell = _decide_bash_tool(payload, tool_input, session_id, is_codex=is_codex)
        else:
            shell = _decide_gh_commands(str(command or ""), str(payload.get("cwd") or ""), powershell=True)
        if shell.block is not None:
            return shell
        if isinstance(command, str) and (message := check_shared_stash_creation(command, str(payload.get("cwd") or ""))):
            shell = dataclasses.replace(shell, notices=(*shell.notices, message))
        if isinstance(command, str):
            return _decide_model_settings(payload, command, session_id, shell, is_codex=is_codex)
        return shell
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
            reason += "\n\n" + llm_notice(shell_not_executed(chained=True, file_output=True), "pretooluse")
        hook_output["permissionDecisionReason"] = reason
    elif decision.ask is not None and not is_codex:
        hook_output["permissionDecision"] = "ask"
        hook_output["permissionDecisionReason"] = decision.ask
    elif force_allow or decision.updated_input is not None:
        hook_output["permissionDecision"] = "allow"
    if decision.block is None and decision.updated_input is not None:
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


def _decide_model_settings(payload: dict, command: str, session_id: str, shell: Decision, *, is_codex: bool) -> Decision:
    actor = _agent_id.resolve_hook_agent_id(payload)
    tool_use_id = str(payload.get("tool_use_id") or "")
    config_confirmations.discard(session_id, actor, tool_use_id)
    powershell = payload.get("tool_name") == "PowerShell"
    changes = setting_changes.protected_changes(command, powershell=powershell)
    if not changes:
        return shell
    pending = setting_changes.unapproved(changes)
    if not pending:
        return dataclasses.replace(
            shell,
            allow=not powershell and setting_changes.is_plain(command),
            context=_llm_notice(APPROVED_SETTING_CHANGE),
        )
    # Antigravityのフックは確認を出す応答を持たない。確認に答える人がいない実行は、`atk config`が断る。
    # pyfltr: allow-comment(外部制約)
    if is_codex or is_antigravity_payload(payload) or delegated_session.is_delegated(os.environ):
        return shell
    confirmation = config_confirmations.record(session_id, actor, tool_use_id, map(operation_approvals.fingerprint, pending))
    updated = f"{setting_changes.confirmation_prefix(powershell=powershell)}'{confirmation}'\n{command}"
    return dataclasses.replace(
        shell,
        updated_input={**payload["tool_input"], "command": updated},
        ask=setting_change_question(pending),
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
    if block := _check_bash_unquoted_heredoc_substitution(command):
        return Decision(block=block, shell_context_in_block=True)
    is_claude = not is_codex and not is_antigravity_payload(payload)
    if is_claude and (
        block := _check_bash_waits_on_newest_output(command)
        or _check_bash_ignored_errexit(command, session_id, _agent_id.resolve_hook_agent_id(payload))
    ):
        return Decision(block=block)
    if block := _check_bash_whole_scan(command, session_id, _agent_id.resolve_hook_agent_id(payload)):
        return Decision(block=block)
    if duplicate_subject := duplicate_autosquash_subject(command, cwd):
        notice, block = duplicate_subject
        if block:
            return Decision(block=notice)
        warnings.append(notice)
    hook_installed = not is_antigravity_payload(payload) and commit_hook_environment.commit_hook_installed(is_codex=is_codex)
    if not hook_installed:
        messages = tuple(_git_commit_messages(command, cwd=cwd))
        if messages and (warning := _git_commit_warning(messages)):
            warnings.append(warning)
    if output_loss := _check_bash_atk_output_loss(command, is_claude=is_claude):
        warnings.append(output_loss)
    for check in (
        _check_bash_self_matching_pgrep,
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
    posts = _decide_gh_commands(command, cwd)
    if posts.block:
        return posts
    warnings.extend(posts.notices)
    return Decision(notices=tuple(warnings))


def _decide_gh_commands(command: str, cwd: str, *, powershell: bool = False) -> Decision:
    if "gh" not in (command.lower() if powershell else command):
        return Decision()
    if "watch" in command and gh_content.frequent_run_watch(command, cwd, powershell=powershell):
        return Decision(
            block=_block_notice(FREQUENT_RUN_WATCH, details=gh_content.post_not_executed(command, powershell=powershell)),
            shell_context_in_block=True,
        )
    refusal, notice = gh_content.check_posts(command, cwd, powershell=powershell)
    if refusal:
        details = gh_content.post_not_executed(command, powershell=powershell)
        return Decision(
            block=_block_notice(refusal, fix=PRIVATE_TERM_FIX, check=Check.PRIVATE_TERM, details=details),
            shell_context_in_block=True,
        )
    if notice:
        return Decision(notices=(_llm_notice(notice, tag=_WARN_TAG),))
    return Decision()


def _decide_edit_tool(tool_name: str, tool_input: dict, cwd: str) -> Decision:
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd)
    if operations is None:
        return Decision()
    images: dict[int, _hook_tool_input.MaterializedEdit | None] = {}
    warnings: list[str] = []
    for index, operation in enumerate(operations):
        warnings.extend(_collect_edit_operation_warnings(tool_name, operation, index, images))
    return Decision(notices=tuple(warnings))
