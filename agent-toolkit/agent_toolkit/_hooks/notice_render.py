from collections.abc import Mapping, Sequence
lazy import shlex
lazy from typing import Literal

from agent_toolkit._hooks import notice_text as templates
from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._atk.config_descriptions import setting_description
lazy from agent_toolkit._atk.config_keys import PAYG_BUDGET_KEYS
lazy from agent_toolkit._common.next_action import recover_from_failure
lazy from agent_toolkit._common.persisted_output_reference import CODEX_NOTICE_REFERENCE_PREFIX
lazy from agent_toolkit._common.response_language_check import WARNING_FIX


def _excerpt(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length] + templates.ASSEMBLY["EXCERPT_BODY"]


def language_completion(*, plain_text: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["LANGUAGE_COMPLETION_BODY"].format(plain_text=plain_text[:80]),
        templates.ASSEMBLY["LANGUAGE_COMPLETION_FIX"],
    )


def _setting_change(change: Mapping[str, object]) -> str:
    text = templates.ASSEMBLY
    operation = change.get("operation")
    if isinstance(operation, dict):
        fields = operation
        action = fields.get("action")
        temporary = action in ("temporary", "temporary-value", "temporary-clear", "temporary-remove")
        clear = action in ("clear", "temporary-clear", "temporary-remove")
    else:
        fields = change
        temporary = change.get("config_subcommand") == "temporary"
        clear = change.get("temporary_action") == "clear" if temporary else change.get("clear") is True
    key = fields.get("key")
    if temporary and clear and (not key or fields.get("action") == "temporary-clear"):
        return text["SETTING_CLEAR_ALL"]
    if not isinstance(key, str):
        return text["SETTING_UNKNOWN"]
    item = setting_description(key)
    if clear:
        return text["SETTING_CLEAR" if temporary else "SETTING_RESET"].format(item=item)
    value = str(fields.get("value", ""))
    if key == "claude_code_mode" and value in ("true", "false"):
        item = text["CODE_MODE_ON" if value == "true" else "CODE_MODE_OFF"]
    elif key in PAYG_BUDGET_KEYS and (value.replace(".", "", 1).isdecimal() or value == "unlimited"):
        item += f" → {value}"
    if temporary:
        until = fields.get("until")
        result = text["SETTING_TEMPORARY"].format(item=item) + (text["SETTING_UNTIL"].format(until=until) if until else "")
        if isinstance(budgets := change.get("shared_budgets"), dict):
            for name, amount in budgets.items():
                result += "\n" + text["SETTING_BUDGET_DEADLINE"].format(
                    item=setting_description(name),
                    amount=amount,
                    before=change.get("previous_until") or text["SETTING_INDEFINITE"],
                    after=until or text["SETTING_INDEFINITE"],
                )
        return result
    return text["SETTING_SAVED"].format(item=item)


def setting_change_question(changes: Sequence[Mapping[str, object]]) -> str:
    return "\n".join([templates.ASSEMBLY["SETTING_ASK"], *map(_setting_change, changes)])


def shell_not_executed(*, chained: bool, file_output: bool) -> str:
    body = templates.SHELL_NOT_EXECUTED
    if file_output:
        body += templates.SHELL_NO_OUTPUT
    if chained:
        body += "\n" + templates.SHELL_CHAIN_NOT_EXECUTED
    return body


def private_term(location: str, term: str) -> str:
    return templates.ASSEMBLY["PRIVATE_TERM"].format(location=location, term=term)


def posted_content_not_checked(locations: Sequence[str]) -> NoticeText:
    notice = templates.POSTED_CONTENT_NOT_CHECKED
    return notice._replace(body=notice.body.format(locations="、".join(f"`{location}`" for location in locations[:8])))


_LISTED = 5


def _listed(items: Sequence[str]) -> str:
    rest = len(items) - _LISTED
    return "、".join(items[:_LISTED]) + (templates.ASSEMBLY["LISTED_REST"].format(count=rest) if rest > 0 else "")


def repeated_test_failures(*, failures: Mapping[str, int]) -> str:
    ordered = sorted(failures.items(), key=lambda item: (-item[1], item[0]))
    tests = [templates.ASSEMBLY["REPEATED_TEST_FAILURE"].format(test=test, count=count) for test, count in ordered]
    return templates.ASSEMBLY["REPEATED_TEST_FAILURES"].format(tests=_listed(tests))


def answered_uwis(*, names: Sequence[str]) -> str:
    return templates.ASSEMBLY["ANSWERED_UWIS"].format(names="、".join(names))


def answered_uwis_unknown(*, error: str) -> str:
    return templates.ASSEMBLY["ANSWERED_UWIS_UNKNOWN"].format(error=error)


def orphan_worktrees(*, removable: Sequence[str], retained: Sequence[str]) -> str:
    lines = [
        templates.ASSEMBLY[key].format(paths=_listed([f"`{path}`" for path in paths]))
        for key, paths in (("ORPHAN_WORKTREES_REMOVABLE", removable), ("ORPHAN_WORKTREES_RETAINED", retained))
        if paths
    ]
    return "\n".join(lines)


def orphan_worktrees_unknown(*, error: str) -> str:
    return templates.ASSEMBLY["ORPHAN_WORKTREES_UNKNOWN"].format(error=error)


def awaiting_result_summary(awaiting: dict[str, int]) -> str:
    return ", ".join(
        templates.ASSEMBLY["AWAITING_RESULT_SUMMARY_BODY"].format(identifier=identifier, seconds=seconds)
        for identifier, seconds in awaiting.items()
    )


def compact_wait(
    pending: Sequence[str], own_wait: Sequence[str], missing: Sequence[str], awaiting: dict[str, int], *, auto_resume: bool
) -> str:
    if missing and auto_resume:
        item = agents_server_pending_results(
            pending=missing, awaiting=awaiting, background_wait=False, recover_wait=False, auto_resume=True
        )
        return f"{item.body}\n{item.fix}"
    lines = []
    if pending:
        lines.append(templates.ASSEMBLY["PENDING_DELEGATES"].format(identifiers=", ".join(pending)))
        lines.append(
            templates.ASSEMBLY["COMPACT_OWN_WAIT"].format(identifiers=", ".join(own_wait))
            if own_wait
            else templates.ASSEMBLY["COMPACT_NO_OWN_WAIT"]
        )
    lines.append(
        templates.ASSEMBLY["COMPACT_RESTART_WAIT"].format(identifiers=", ".join(missing))
        if missing
        else templates.ASSEMBLY["COMPACT_KEEP_WAIT"]
    )
    if awaiting:
        lines.append(templates.ASSEMBLY["COMPACT_AWAITING_DELEGATES"].format(summary=awaiting_result_summary(awaiting)))
    return "\n".join(lines)


def agents_server_pending_results(
    *, pending: Sequence[str], awaiting: dict[str, int], background_wait: bool, recover_wait: bool, auto_resume: bool
) -> NoticeText:
    lines: list[str] = []
    actions: list[str] = []
    if pending:
        if auto_resume and not recover_wait:
            lines.append(templates.ASSEMBLY["AGENTS_SERVER_WAIT_ALL_BODY"])
        else:
            lines.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART"].format(pending=", ".join(pending)))
        if recover_wait:
            actions.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_2"])
        elif auto_resume:
            actions.append(templates.ASSEMBLY["AGENTS_SERVER_WAIT_ALL"].format(pending=", ".join(pending)))
        elif background_wait:
            actions.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_3"])
        else:
            actions.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_4"])
    if awaiting:
        lines.append(
            templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_5"].format(
                awaiting_result_summary=awaiting_result_summary(awaiting)
            )
        )
        actions.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_6"])
    return NoticeText("\n".join(lines), "".join(actions))


def repeated_tool_outcome(
    *, family: str, operation: str, previous_operation: str | None, outcome: str, last_progress: str | None
) -> NoticeText:
    scope = (
        templates.ASSEMBLY["REPEATED_TOOL_OUTCOME_SCOPE"]
        if previous_operation is None
        else templates.ASSEMBLY["REPEATED_TOOL_OUTCOME_SCOPE_2"].format(
            previous_operation=previous_operation, operation=operation
        )
    )
    progress = (
        templates.ASSEMBLY["REPEATED_TOOL_OUTCOME_PROGRESS"].format(last_progress=last_progress)
        if last_progress
        else templates.ASSEMBLY["REPEATED_TOOL_OUTCOME_PROGRESS_2"]
    )
    return NoticeText(
        templates.ASSEMBLY["REPEATED_TOOL_OUTCOME_BODY"].format(family=family, scope=scope, outcome=outcome, progress=progress)
    )


def truncated_output(*, tokens: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TRUNCATED_OUTPUT_BODY"].format(
            tokens=tokens, truncated_output_guidance=templates.TRUNCATED_OUTPUT_GUIDANCE
        )
    )


def wi_queue_changes(*, changes: Sequence[Sequence[str] | str], guidance: str) -> NoticeText:
    groups: dict[tuple[str, ...], list[str]] = {}
    for change in changes:
        if isinstance(change, str):
            groups.setdefault((change,), [])
            continue
        label, repo, item = change
        groups.setdefault((label, repo), []).append(item)
    parts = [
        key[0] if not items else f"{key[0]} {len(items)}件（{key[1]}）: " + "、".join(items) for key, items in groups.items()
    ]
    return NoticeText(templates.ASSEMBLY["WI_QUEUE_CHANGES_BODY"] + "。".join(parts) + "。" + guidance)


def review_receipt_materials(*, paths: Sequence[str]) -> NoticeText:
    topic = templates.ASSEMBLY["REVIEW_RECEIPT_MATERIALS_TOPIC"]
    return NoticeText(topic + "、".join(paths))


def bash_completion_record_failed() -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["BASH_COMPLETION_RECORD_FAILED_BODY"],
        recover_from_failure(
            component=templates.ASSEMBLY["BASH_COMPLETION_RECORD_FAILED_COMPONENT"],
            evidence=templates.ASSEMBLY["BASH_COMPLETION_RECORD_FAILED_EVIDENCE"],
            first_step=templates.ASSEMBLY["HOOK_RECORD_FAILURE_FIRST_STEP"],
            retry=templates.ASSEMBLY["HOOK_RECORD_FAILURE_RETRY"],
        ),
    )


def trailing_tool_boundary(*, path: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TRAILING_TOOL_BOUNDARY_BODY"].format(name=path),
        templates.ASSEMBLY["TRAILING_TOOL_BOUNDARY_FIX"],
    )


def powershell_missing_bom(*, path: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["POWERSHELL_MISSING_BOM_BODY"].format(name=path),
        templates.ASSEMBLY["POWERSHELL_MISSING_BOM_FIX"],
    )


def _heredoc_substitutions(substitutions: Sequence[str]) -> str:
    return templates.ASSEMBLY["UNQUOTED_HEREDOC_TOPIC"] + "、".join(f"「{text}」" for text in substitutions)


def blocked_unquoted_heredoc(*, substitutions: Sequence[str]) -> tuple[NoticeText, str]:
    reason = NoticeText(templates.ASSEMBLY["UNQUOTED_HEREDOC_BLOCK"], templates.ASSEMBLY["UNQUOTED_HEREDOC_FIX"])
    return reason, _heredoc_substitutions(substitutions)


def git_bash_path(*, entries: Sequence[str]) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["GIT_BASH_PATH_BODY"].format(display="、".join(entries)),
        templates.ASSEMBLY["GIT_BASH_PATH_FIX"],
    )


def user_facing_language(*, field_name: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["USER_FACING_LANGUAGE_BODY"].format(field_name=field_name),
        WARNING_FIX,
    )


def entry_work(*, work: str, mode: str | None) -> NoticeText:
    mode_notice = templates.ASSEMBLY["ENTRY_WORK_MODE_NOTICE"].format(mode=mode) if mode else ""
    return NoticeText(templates.ASSEMBLY["ENTRY_WORK_BODY"].format(work=work, work_other=work, mode_notice=mode_notice))


def example_scope(*, sentences: Sequence[str], urls: Sequence[int], materials: Sequence[int]) -> NoticeText:
    candidates = []
    for key, lines in (("EXAMPLE_SCOPE_URL", urls), ("EXAMPLE_SCOPE_MATERIAL", materials)):
        if lines:
            span = str(lines[0]) if len(lines) == 1 else f"{lines[0]}〜{lines[-1]}"
            candidates.append(templates.ASSEMBLY[key].format(span=span))
    body = templates.ASSEMBLY["EXAMPLE_SCOPE_BODY"].format(sentences="\n".join(sentences))
    if candidates:
        body += templates.ASSEMBLY["EXAMPLE_SCOPE_CANDIDATES"].format(candidates="、".join(candidates))
    return NoticeText(body)


def wi_filename_lookup(*, names: Sequence[str]) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["WI_FILENAME_LOOKUP_BODY"].format(names=" ".join(names)))


def queued_utterance(*, prompt: str) -> NoticeText:
    head = _excerpt(" ".join(prompt.split()), 120)
    return NoticeText(templates.ASSEMBLY["QUEUED_UTTERANCE_BODY"].format(head=head))


def upstream_notice_summary(*, arrivals: Sequence[str]) -> str:
    visible = "、".join(_excerpt(arrival, 160) for arrival in arrivals[:5])
    omitted = len(arrivals) - 5
    if omitted > 0:
        visible += templates._UPSTREAM_NOTICE_OMITTED_BODY.format(omitted=omitted)
    return templates._UPSTREAM_NOTICE_BODY.format(visible=visible)


def hook_output_save_failed(*, error_type: str) -> str:
    return templates._HOOK_OUTPUT_SAVE_FAILED_BODY.format(error_type=error_type)


def hook_output_reference(*, path: str) -> str:
    return templates._HOOK_OUTPUT_REFERENCE_BODY.format(path=path)


def uwi_answered(*, answered: Mapping[str, Sequence[str]]) -> str:
    found = "".join(
        templates._UWI_ANSWERED_REPOSITORY_BODY.format(target_repo=target_repo, filenames=", ".join(filenames))
        for target_repo, filenames in sorted(answered.items())
    )
    return templates._UWI_ANSWERED_NOTICE.format(found=found)


def user_output_invalid_reference(*, diagnostic: str) -> NoticeText:
    return NoticeText(diagnostic, templates.ASSEMBLY["USER_OUTPUT_INVALID_REFERENCE_FIX"])


def git_commit_guidance(*, violations: Sequence[NoticeText]) -> NoticeText:
    return NoticeText(
        "\n".join(item.body for item in violations),
        " ".join(item.fix for item in violations if item.fix is not None),
    )


def git_autosquash_ambiguous(*, flag: str, oid: str, revise: bool) -> NoticeText:
    action = (
        templates.ASSEMBLY["GIT_AUTOSQUASH_AMBIGUOUS_ACTION"]
        if revise
        else (
            templates.ASSEMBLY["GIT_AUTOSQUASH_AMBIGUOUS_ACTION_2"].format(
                flag=flag, value="fixup" if flag == "--fixup" else "squash", oid=oid
            )
        )
    )
    return NoticeText(
        templates.ASSEMBLY["GIT_AUTOSQUASH_AMBIGUOUS_BODY"],
        action + templates.ASSEMBLY["GIT_AUTOSQUASH_AMBIGUOUS_FIX"],
    )


def replacement_character(*, tool_name: str, field: str, value: str, position: int) -> NoticeText:
    sample = value[max(0, position - 10) : position + 11]
    return NoticeText(
        templates.ASSEMBLY["REPLACEMENT_CHARACTER_BODY"].format(tool_name=tool_name, field=field, sample=sample),
        templates.ASSEMBLY["REPLACEMENT_CHARACTER_FIX"],
    )


def atk_output_loss(
    *, is_wait: bool, shell_background: bool, output_pipe: bool, redirected: bool, host_background: bool, claude_bash: bool
) -> NoticeText:
    label = "atk agents wait" if is_wait else "atk"
    causes = []
    if shell_background:
        causes.append(templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART"])
    if output_pipe:
        causes.append(templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART_2"])
    if redirected:
        causes.append(templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART_3"])
    action = templates.ASSEMBLY["ATK_OUTPUT_LOSS_ACTION"].format(causes="と".join(causes))
    if output_pipe or redirected:
        action += templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART_6"]
    if shell_background:
        action += (
            templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART_7"] if host_background else templates.ASSEMBLY["ATK_OUTPUT_LOSS_PART_8"]
        )
        if claude_bash and not host_background:
            action += templates.ASSEMBLY["ATK_OUTPUT_LOSS_TIMEOUT"]
    return NoticeText(
        templates.ASSEMBLY["ATK_OUTPUT_LOSS_BODY"].format(label=label, causes="、".join(causes)),
        action,
    )


def repository_edit_restriction(*, repo_id: str, edit: str | None) -> NoticeText:
    if edit == "awi":
        fix = templates.ASSEMBLY["REPOSITORY_EDIT_RESTRICTION_FIX"].format(repo_id=repo_id)
    elif edit == "deny":
        fix = templates.ASSEMBLY["REPOSITORY_EDIT_RESTRICTION_FIX_2"]
    else:
        fix = templates.ASSEMBLY["REPOSITORY_EDIT_RESTRICTION_FIX_3"].format(repo_id=shlex.quote(repo_id))
    return NoticeText(
        templates.ASSEMBLY["REPOSITORY_EDIT_RESTRICTION_BODY"].format(
            repo_id=repo_id, value=edit or templates.ASSEMBLY["REPOSITORY_EDIT_REGISTRATION_DEFAULT"]
        ),
        fix,
    )


def subagent_entry(*, playbook: str) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["SUBAGENT_ENTRY_BODY"].format(playbook=playbook))


def delegated_compaction(
    *, playbook: str, own_records: Sequence[str], whole_contract: str | None, handoff: str | None
) -> NoticeText:
    targets = [
        templates.ASSEMBLY["DELEGATED_COMPACTION_TARGETS"].format(playbook=playbook),
        templates.ASSEMBLY["DELEGATED_COMPACTION_TARGETS_2"],
    ]
    targets[:0] = [templates.ASSEMBLY["DELEGATED_COMPACTION_PART"].format(record=record) for record in own_records]
    if whole_contract is not None:
        targets.append(templates.ASSEMBLY["DELEGATED_COMPACTION_PART_2"].format(whole_contract=whole_contract))
    if handoff is not None:
        targets.append(templates.ASSEMBLY["DELEGATED_COMPACTION_PART_3"].format(handoff=handoff))
    return NoticeText(templates.DELEGATED_COMPACT_NOTICE + "、".join(targets) + "。")


def claude_conversation_source(*, command: str | None) -> NoticeText:
    if command is None:
        return NoticeText(templates.ASSEMBLY["CLAUDE_CONVERSATION_SOURCE_BODY"])
    return NoticeText(templates.ASSEMBLY["CLAUDE_CONVERSATION_SOURCE_BODY_2"].format(command=command))


def batch_analysis_record(*, path: str, missing: Sequence[str] | None) -> NoticeText:
    if missing is None:
        return NoticeText(templates.ASSEMBLY["BATCH_ANALYSIS_RECORD_BODY"].format(path=path))
    return NoticeText(
        templates.ASSEMBLY["BATCH_ANALYSIS_RECORD_BODY_2"].format(
            path=path, missing=", ".join(missing) if missing else templates.ASSEMBLY["NO_MISSING_BATCH_ANALYSIS_ITEMS"]
        )
    )


def startup_repository_failure(*, error: str) -> str:
    return templates._STARTUP_REPOSITORY_FAILURE_BODY.format(error=_excerpt(error, 400))


def compact_wait_unreadable(*, error: str) -> str:
    return templates._COMPACT_WAIT_UNREADABLE_BODY.format(error=_excerpt(error, 400))


def startup_input_reference(*, escaped_path: str) -> str:
    return templates._STARTUP_INPUT_REFERENCE_BODY.format(escaped_path=escaped_path)


def session_temp(*, path: str) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["SESSION_TEMP_BODY"].format(path=path))


def subagent_temp(*, path: str, session_path: str) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["SUBAGENT_TEMP_BODY"].format(path=path, session_path=session_path))


def claude_code_mode_synced(*, path: str, variable: str, value: str) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["CLAUDE_CODE_MODE_SYNCED_BODY"].format(path=path, variable=variable, value=value))


def codex_notice_reference(*, path: str) -> NoticeText:
    return NoticeText(f"{CODEX_NOTICE_REFERENCE_PREFIX}{path}", templates.ASSEMBLY["CODEX_NOTICE_REFERENCE_FIX"])


def codex_notice_unavailable(
    *, problem: Literal["session", "path", "storage"], operation_denied: bool, error_type: str = ""
) -> NoticeText:
    reasons = {
        "session": (
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS"],
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS_2"],
        ),
        "path": (
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS_3"],
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS_4"],
        ),
        "storage": (
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS_5"].format(error_type=error_type),
            templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_REASONS_6"],
        ),
    }
    cause, check = reasons[problem]
    retry = (
        templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_RETRY"]
        if operation_denied
        else templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_RETRY_2"]
    )
    return NoticeText(
        templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_BODY"].format(cause=cause),
        templates.ASSEMBLY["CODEX_NOTICE_UNAVAILABLE_FIX"].format(check=check, retry=retry),
    )


def skill_report_unsaved(*, playbook: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["SKILL_REPORT_UNSAVED_BODY"],
        templates.ASSEMBLY["SKILL_REPORT_UNSAVED_FIX"].format(playbook=playbook),
    )


def queued_task_results(*, items: Sequence[tuple[str, str | None]], agent_tasks: bool) -> NoticeText:
    listed = "\n".join(
        f"- task-id: {task_id}"
        if path is None
        else templates.ASSEMBLY["QUEUED_TASK_RESULTS_LISTED"].format(task_id=task_id, path=path)
        for task_id, path in items
    )
    if agent_tasks:
        return NoticeText(
            templates.ASSEMBLY["QUEUED_TASK_RESULTS_BODY"].format(listed=listed),
            templates.ASSEMBLY["QUEUED_TASK_RESULTS_FIX"],
        )
    fix = recover_from_failure(
        component=templates.ASSEMBLY["QUEUED_TASK_RESULTS_COMPONENT"],
        evidence=templates.ASSEMBLY["QUEUED_TASK_RESULTS_EVIDENCE"],
        first_step=templates.ASSEMBLY["QUEUED_TASK_RESULTS_FIRST_STEP"],
        retry=templates.ASSEMBLY["QUEUED_TASK_RESULTS_RETRY"],
    )
    return NoticeText(
        templates.ASSEMBLY["QUEUED_TASK_RESULTS_BODY_2"].format(listed=listed),
        templates.ASSEMBLY["QUEUED_TASK_RESULTS_FIX_2"] + fix,
    )


def permission_denial(
    *, main_agent: bool, retry: Literal["cancelled", "reissue"] | None = None, tool_name: str = ""
) -> NoticeText:
    if retry == "reissue":
        return NoticeText(
            templates.ASSEMBLY["PERMISSION_DENIAL_REISSUE_BODY"].format(tool_name=tool_name),
            templates._PERMISSION_DENIAL_COMMON + templates.ASSEMBLY["PERMISSION_DENIAL_REISSUE_GUIDANCE"],
        )
    if retry == "cancelled":
        body = (
            templates.ASSEMBLY["PERMISSION_DENIAL_CANCELLED_BODY_WITH_TOOL"].format(tool_name=tool_name)
            if tool_name
            else templates.ASSEMBLY["PERMISSION_DENIAL_CANCELLED_BODY"]
        )
        return NoticeText(
            body,
            templates._PERMISSION_DENIAL_COMMON + templates.ASSEMBLY["PERMISSION_DENIAL_CANCELLED_GUIDANCE"],
        )
    guidance = templates.ASSEMBLY["PERMISSION_DENIAL_GUIDANCE" if main_agent else "PERMISSION_DENIAL_GUIDANCE_2"]
    body = (
        templates.ASSEMBLY["PERMISSION_DENIAL_BODY_WITH_TOOL"].format(tool_name=tool_name)
        if tool_name
        else templates.ASSEMBLY["PERMISSION_DENIAL_BODY"]
    )
    return NoticeText(body, templates._PERMISSION_DENIAL_COMMON + guidance)


def provisional_inline(*, rows: str, full: bool) -> str:
    return templates.PROVISIONAL_INLINE.format(rows=rows, scope="全件" if full else "差分")


def provisional_changes(*, path: str, full: bool) -> str:
    return templates.PROVISIONAL_CHANGES.format(path=path, scope="全件" if full else "差分")
