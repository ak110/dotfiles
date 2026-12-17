"""共通の文言へ通知ごとの値を差し込み、必要に応じて表示範囲を制限する。  pyfltr: allow-comment"""

from collections.abc import Mapping, Sequence
lazy import shlex
lazy from typing import Literal

from agent_toolkit._hooks import notice_text as templates
from agent_toolkit._hooks.notice import NoticeText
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


def completion_retained(*, item_count: int, first_item: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["COMPLETION_RETAINED_BODY"].format(item_count=item_count, first_item=first_item[:160]),
        templates.ASSEMBLY["COMPLETION_RETAINED_FIX"],
    )


def completion_ending_missing(*, ending: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["COMPLETION_ENDING_BODY"].format(ending=ending),
        templates.ASSEMBLY["COMPLETION_ENDING_FIX"],
    )


def completion_outstanding(*, pending: str) -> NoticeText:
    # 一覧の全文を共通の出力制限で保存するため、ここでは一部を切り出さない。 pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["COMPLETION_OUTSTANDING_BODY"].format(pending=pending),
        templates.ASSEMBLY["COMPLETION_OUTSTANDING_FIX"],
    )


def completion_unresolved_understanding(*, lines: Sequence[str]) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["COMPLETION_UNDERSTANDING_BODY"].format(count=len(lines), first=lines[0][:160]),
        templates.ASSEMBLY["COMPLETION_UNDERSTANDING_FIX"],
    )


def completion_unresolved_correction(*, lines: Sequence[str]) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["COMPLETION_UNRESOLVED_CORRECTION_BODY"].format(count=len(lines), first=lines[0][:160]),
        templates.ASSEMBLY["COMPLETION_UNRESOLVED_CORRECTION_FIX"],
    )


def progress_self_check(*, elapsed: str | None, previous: str | None, substance: str, answered: str) -> NoticeText:
    # 未回収・回答済み項目の案内は共通の出力制限で全文を保存できるようにする。  pyfltr: allow-comment
    elapsed_text = (
        templates.ASSEMBLY["PROGRESS_SELF_CHECK_ELAPSED_TEXT"].format(elapsed=elapsed)
        if elapsed is not None
        else templates.ASSEMBLY["PROGRESS_SELF_CHECK_ELAPSED_TEXT_2"]
    )
    previous_text = (
        templates.ASSEMBLY["PROGRESS_SELF_CHECK_PREVIOUS_TEXT"].format(previous=previous) if previous is not None else ""
    )
    return NoticeText(elapsed_text + previous_text + substance + answered)


def awaiting_result_summary(awaiting: dict[str, int]) -> str:
    return ", ".join(
        templates.ASSEMBLY["AWAITING_RESULT_SUMMARY_BODY"].format(identifier=identifier, seconds=seconds)
        for identifier, seconds in awaiting.items()
    )


def outstanding_delegates(pending: Sequence[str], awaiting: dict[str, int]) -> str:
    lines = [templates.ASSEMBLY["PENDING_DELEGATES"].format(identifiers=", ".join(pending))] if pending else []
    if awaiting:
        lines.append(templates.ASSEMBLY["AWAITING_DELEGATES"].format(summary=awaiting_result_summary(awaiting)))
    return "、".join(lines)


def compact_wait(pending: Sequence[str], own_wait: Sequence[str], missing: Sequence[str], awaiting: dict[str, int]) -> str:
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
    *, pending: Sequence[str], awaiting: dict[str, int], continued: bool, background_wait: bool, recover_wait: bool
) -> NoticeText:
    # 全識別子を保ち、一覧が長いときは共通の出力制限で全文を保存する。  pyfltr: allow-comment
    lines: list[str] = []
    actions: list[str] = []
    if pending:
        description = (
            templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_DESCRIPTION"]
            if continued
            else templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_DESCRIPTION_2"]
        )
        lines.append(
            templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART"].format(description=description, pending=", ".join(pending))
        )
        if recover_wait:
            actions.append(templates.ASSEMBLY["AGENTS_SERVER_PENDING_RESULTS_PART_2"])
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


def agents_server_missing_response(*, operation: str, missing: Sequence[str]) -> NoticeText:
    fields = ", ".join(missing)
    if operation == "list":
        return NoticeText(
            templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_BODY"].format(fields=fields),
            recover_from_failure(
                component=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_COMPONENT"],
                evidence=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_EVIDENCE"],
                first_step=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_FIRST_STEP"],
                retry=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_RETRY"],
            ),
        )
    return NoticeText(
        templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_BODY_2"].format(operation=operation, fields=fields),
        recover_from_failure(
            component=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_COMPONENT_2"],
            evidence=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_EVIDENCE_2"],
            first_step=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_FIRST_STEP_2"],
            retry=templates.ASSEMBLY["AGENTS_SERVER_MISSING_RESPONSE_RETRY_2"],
        ),
    )


def agents_server_wait_registration_failed(*, error: str) -> NoticeText:
    # 診断の全文が長いときは、共通の出力制限で保存する。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["AGENTS_SERVER_WAIT_REGISTRATION_FAILED_BODY"].format(error=error),
        templates.ASSEMBLY["AGENTS_SERVER_WAIT_REGISTRATION_FAILED_FIX"],
    )


def truncated_output(*, tokens: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TRUNCATED_OUTPUT_BODY"].format(
            tokens=tokens, truncated_output_guidance=templates.TRUNCATED_OUTPUT_GUIDANCE
        )
    )


def completion_guidance(*, released: Sequence[str] = (), saved: Sequence[str] = (), short: bool = False) -> NoticeText:
    # WI名は全件を示し、長い通知は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    subjects = []
    if released:
        subjects.append(templates.ASSEMBLY["COMPLETION_GUIDANCE_RELEASED"].format(names="、".join(released)))
    if saved:
        subjects.append(templates.ASSEMBLY["COMPLETION_GUIDANCE_SAVED"].format(names="、".join(saved)))
    template = "COMPLETION_GUIDANCE_SHORT_BODY" if short else "COMPLETION_GUIDANCE_BODY"
    return NoticeText(templates.ASSEMBLY[template].format(subject="。".join(subjects)))


def wi_queue_changes(*, changes: Sequence[Sequence[str] | str], guidance: str) -> NoticeText:
    # 種類と対象repoが同じ項目は件数を添えてまとめる。長いときは共通の出力制限で全文を保存する。  pyfltr: allow-comment
    groups: dict[tuple[str, ...], list[str]] = {}
    for change in changes:
        if isinstance(change, str):
            # 旧形式で保留した回答の1行は、そのまま1つの群として示す。  pyfltr: allow-comment
            groups.setdefault((change,), [])
            continue
        label, repo, item = change
        groups.setdefault((label, repo), []).append(item)
    parts = [
        key[0] if not items else f"{key[0]} {len(items)}件（{key[1]}）: " + "、".join(items) for key, items in groups.items()
    ]
    return NoticeText(templates.ASSEMBLY["WI_QUEUE_CHANGES_BODY"] + "。".join(parts) + "。" + guidance)


def improvement_missing_status(*, lines: Sequence[str]) -> NoticeText:
    shown = _excerpt(" / ".join(lines).replace("<", "&lt;"), 1200)
    return NoticeText(
        templates.ASSEMBLY["IMPROVEMENT_MISSING_BODY"].format(lines=shown), templates.ASSEMBLY["IMPROVEMENT_MISSING_FIX"]
    )


def improvement_category(*, status: str, categories: Sequence[str]) -> NoticeText:
    value = (
        templates.ASSEMBLY["IMPROVEMENT_CATEGORY_VALUE_2"]
        if status == templates.ASSEMBLY["IMPROVEMENT_CATEGORY_VALUE"]
        else templates.ASSEMBLY["IMPROVEMENT_CATEGORY_VALUE_3"]
    )
    names = "・".join(f"`{name}`" for name in categories)
    return NoticeText(
        templates.ASSEMBLY["IMPROVEMENT_CATEGORY_BODY"],
        templates.ASSEMBLY["IMPROVEMENT_CATEGORY_FIX"].format(status=status, value=value, names=names),
    )


def improvement_deferral(*, missing_fields: Sequence[str]) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["IMPROVEMENT_DEFERRAL_BODY"] + "、".join(missing_fields) + "。",
        templates.ASSEMBLY["IMPROVEMENT_DEFERRAL_FIX"],
    )


def improvement_uninvestigated(*, lines: Sequence[str]) -> NoticeText:
    topic = templates.ASSEMBLY["IMPROVEMENT_UNINVESTIGATED_TOPIC"]
    joined = " / ".join(lines)
    shown = _excerpt(joined, 1200)
    return NoticeText(
        topic + shown,
        templates.ASSEMBLY["IMPROVEMENT_UNINVESTIGATED_FIX"],
        topic + joined if shown != joined else None,
    )


def review_receipt_materials(*, paths: Sequence[str]) -> NoticeText:
    topic = templates.ASSEMBLY["REVIEW_RECEIPT_MATERIALS_TOPIC"]
    # すべての資料名を共有の出力制限による保存・参照の対象にする。 pyfltr: allow-comment
    return NoticeText(topic + "、".join(paths))


def unread_review_materials(*, paths: Sequence[str]) -> NoticeText:
    # 読む資料を特定できるよう、長い一覧は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["UNREAD_REVIEW_MATERIALS_BODY"],
        templates.ASSEMBLY["UNREAD_REVIEW_MATERIALS_FIX"].format(paths="、".join(paths)),
    )


def unread_output_evidence(*, path: str) -> NoticeText:
    # 回収先のパスは省略せず、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["UNREAD_OUTPUT_EVIDENCE_BODY"],
        templates.ASSEMBLY["UNREAD_OUTPUT_EVIDENCE_FIX"].format(path=path),
    )


def delegated_work_contract_notice(*, path: str, readable: bool) -> NoticeText:
    # 契約の所在を省略せず、必要なら共通の出力制限で全文を保存する。  pyfltr: allow-comment
    if not readable:
        return NoticeText(
            templates.ASSEMBLY["DELEGATED_WORK_CONTRACT_NOTICE_BODY"].format(path=path),
            templates.ASSEMBLY["DELEGATED_WORK_CONTRACT_NOTICE_FIX"],
        )
    return NoticeText(
        templates.ASSEMBLY["DELEGATED_WORK_CONTRACT_NOTICE_BODY_2"].format(path=path),
        templates.ASSEMBLY["DELEGATED_WORK_CONTRACT_NOTICE_FIX_2"],
    )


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


def tool_start_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TOOL_START_RECORD_FAILED_BODY"].format(error=error),
        recover_from_failure(
            component=templates.ASSEMBLY["TOOL_START_RECORD_FAILED_COMPONENT"],
            evidence=templates.ASSEMBLY["TOOL_START_RECORD_FAILED_EVIDENCE"],
            first_step=templates.ASSEMBLY["TOOL_START_RECORD_FAILED_FIRST_STEP"],
            retry=templates.ASSEMBLY["HOOK_RECORD_FAILURE_RETRY"],
        ),
    )


def tool_result_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TOOL_RESULT_RECORD_FAILED_BODY"].format(error=error),
        recover_from_failure(
            component=templates.ASSEMBLY["TOOL_RESULT_RECORD_FAILED_COMPONENT"],
            evidence=templates.ASSEMBLY["TOOL_RESULT_RECORD_FAILED_EVIDENCE"],
            first_step=templates.ASSEMBLY["HOOK_RECORD_FAILURE_FIRST_STEP"],
            retry=templates.ASSEMBLY["HOOK_RECORD_FAILURE_RETRY"],
        ),
    )


def norm_excuse(*, phrase: str) -> NoticeText:
    next_action = templates.ASSEMBLY["NORM_EXCUSE_NEXT_ACTION"]
    return NoticeText(
        templates.ASSEMBLY["NORM_EXCUSE_BODY"].format(phrase=_excerpt(phrase, 120), next_action=next_action),
        templates.ASSEMBLY["NORM_EXCUSE_FIX"],
        templates.ASSEMBLY["NORM_EXCUSE_BODY"].format(phrase=phrase, next_action=next_action) if len(phrase) > 120 else None,
    )


def correction_prevention(*, kinds_guidance: str, review_started: bool = True) -> NoticeText:
    fix_key = "CORRECTION_PREVENTION_FIX" if review_started else "CORRECTION_PREVENTION_REVIEW_FIRST_FIX"
    return NoticeText(
        templates.ASSEMBLY["CORRECTION_PREVENTION_BODY"].format(kinds_guidance=kinds_guidance),
        templates.ASSEMBLY[fix_key],
    )


def clock_notation(*, display_time: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["CLOCK_NOTATION_BODY"].format(display_time=display_time),
        templates.ASSEMBLY["CLOCK_NOTATION_FIX"],
    )


def _generic_agent_mode(agent_type: str) -> str:
    return "`explore`" if agent_type == "Explore" else templates.ASSEMBLY["GENERIC_AGENT_LAUNCH_MODE"]


def generic_agent_launch(*, agent_type: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["GENERIC_AGENT_LAUNCH_BODY"].format(agent_type=agent_type),
        templates.ASSEMBLY["GENERIC_AGENT_LAUNCH_FIX"].format(mode=_generic_agent_mode(agent_type)),
    )


def generic_agent_block(*, agent_type: str, tool_name: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["GENERIC_AGENT_BLOCK_BODY"].format(agent_type=agent_type, tool_name=tool_name),
        templates.ASSEMBLY["GENERIC_AGENT_BLOCK_FIX"].format(mode=_generic_agent_mode(agent_type), tool_name=tool_name),
    )


def trailing_tool_boundary(*, path: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["TRAILING_TOOL_BOUNDARY_BODY"].format(name=path),
        templates.ASSEMBLY["TRAILING_TOOL_BOUNDARY_FIX"],
    )


def powershell_line_endings(*, tool_name: str, field: str, path: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["POWERSHELL_LINE_ENDINGS_BODY"].format(tool_name=tool_name, field=field, name=path),
        templates.ASSEMBLY["POWERSHELL_LINE_ENDINGS_FIX"],
    )


def _heredoc_substitutions(substitutions: Sequence[str]) -> str:
    return templates.ASSEMBLY["UNQUOTED_HEREDOC_TOPIC"] + "、".join(f"「{text}」" for text in substitutions)


def unquoted_heredoc(*, substitutions: Sequence[str]) -> NoticeText:
    return NoticeText(_heredoc_substitutions(substitutions), templates.ASSEMBLY["UNQUOTED_HEREDOC_FIX"])


def blocked_unquoted_heredoc(*, substitutions: Sequence[str]) -> tuple[NoticeText, str]:
    reason = NoticeText(templates.ASSEMBLY["UNQUOTED_HEREDOC_BLOCK"], templates.ASSEMBLY["UNQUOTED_HEREDOC_FIX"])
    return reason, _heredoc_substitutions(substitutions)


def git_bash_path(*, entries: Sequence[str]) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["GIT_BASH_PATH_BODY"].format(display="、".join(entries)),
        templates.ASSEMBLY["GIT_BASH_PATH_FIX"],
    )


def confirmation_without_subject(*, indexes: Sequence[int]) -> NoticeText:
    questions = "、".join(templates.ASSEMBLY["CONFIRMATION_WITHOUT_SUBJECT_QUESTIONS"].format(index=index) for index in indexes)
    return NoticeText(
        templates.ASSEMBLY["CONFIRMATION_WITHOUT_SUBJECT_BODY"].format(display=questions),
        templates.ASSEMBLY["CONFIRMATION_WITHOUT_SUBJECT_FIX"],
    )


def decision_fact_question(*, index: int, subject: str, value: str, source: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["DECISION_FACT_QUESTION_BODY"].format(
            index=index, subject=_excerpt(subject, 120), value=_excerpt(value, 300), source=_excerpt(source, 200)
        ),
        templates.ASSEMBLY["DECISION_FACT_QUESTION_FIX"],
    )


def decision_pending_edit(*, path: str, subject: str, unverified_quote: bool) -> NoticeText:
    state = "DECISION_PENDING_UNVERIFIED_QUOTE" if unverified_quote else "DECISION_PENDING_NO_ANSWER"
    return NoticeText(
        templates.ASSEMBLY["DECISION_PENDING_EDIT_BODY"].format(
            path=path, subject=_excerpt(subject, 120), state=templates.ASSEMBLY[state]
        ),
        templates.ASSEMBLY["DECISION_PENDING_EDIT_FIX"],
    )


def user_facing_language(*, field_name: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["USER_FACING_LANGUAGE_BODY"].format(field_name=field_name),
        WARNING_FIX,
    )


def plan_file_check(*, file_path: str, cwd: str) -> NoticeText:
    work_dir = f" --work-dir {shlex.quote(cwd)}" if cwd else ""
    return NoticeText(
        templates.ASSEMBLY["PLAN_FILE_CHECK_BODY"].format(
            file_path=file_path, file_path_other=shlex.quote(file_path), work_dir=work_dir
        ),
    )


def entry_work(*, work: str, mode: str | None) -> NoticeText:
    # 作業とモードは起動時に登録済みの名前から選ぶため、任意長の入力ではない。  pyfltr: allow-comment
    mode_notice = templates.ASSEMBLY["ENTRY_WORK_MODE_NOTICE"].format(mode=mode) if mode else ""
    return NoticeText(templates.ASSEMBLY["ENTRY_WORK_BODY"].format(work=work, work_other=work, mode_notice=mode_notice))


def free_text_task_launch(*, mode: str, document: str, role_name: str) -> NoticeText:
    # 次回の起動に使う役割名・パスは省略せず、長いときは共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["FREE_TEXT_TASK_LAUNCH_BODY"].format(mode=mode, document=document),
        templates.ASSEMBLY["FREE_TEXT_TASK_LAUNCH_FIX"].format(role_name=role_name, document=document),
    )


def task_launch_missing_inputs(*, error: str, expected_first: str, accepted: Sequence[str]) -> NoticeText:
    # 再起動に使う命令行と入力名は省略せず、長いときは共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        error,
        templates.ASSEMBLY["TASK_LAUNCH_MISSING_INPUTS_FIX"].format(
            expected_first=expected_first, accepted=", ".join(accepted)
        ),
    )


def task_launch_extra_lines(
    *, document: str, expected_first: str, accepted: Sequence[str], violations: Sequence[str]
) -> NoticeText:
    shown = "\n".join(f"  {line}" for line in violations[:5])
    return NoticeText(
        templates.ASSEMBLY["TASK_LAUNCH_EXTRA_LINES_BODY"].format(document=document, shown=shown),
        templates.ASSEMBLY["TASK_LAUNCH_EXTRA_LINES_FIX"].format(expected_first=expected_first, accepted=", ".join(accepted)),
    )


def _recover_utterance_record(*, component: str) -> str:
    return recover_from_failure(
        component=component,
        evidence=templates.ASSEMBLY["RECOVER_UTTERANCE_RECORD_EVIDENCE"],
        first_step=templates.ASSEMBLY["RECOVER_UTTERANCE_RECORD_FIRST_STEP"],
        retry=templates.ASSEMBLY["RECOVER_UTTERANCE_RECORD_RETRY"],
    )


def utterance_record_failed(*, error: str) -> NoticeText:
    # どちらの記録も診断の詳細は復旧に必要なため、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["UTTERANCE_RECORD_FAILED_BODY"].format(error=error),
        _recover_utterance_record(component=templates.ASSEMBLY["UTTERANCE_RECORD_FAILED_COMPONENT"]),
    )


def utterance_work_contract_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["UTTERANCE_WORK_CONTRACT_RECORD_FAILED_BODY"].format(error=error),
        _recover_utterance_record(component=templates.ASSEMBLY["UTTERANCE_WORK_CONTRACT_RECORD_FAILED_COMPONENT"]),
    )


def example_scope(
    *, sentences: Sequence[str], urls: Sequence[int], materials: Sequence[int], is_investigation: bool
) -> NoticeText:
    candidates = []
    for key, lines in (("EXAMPLE_SCOPE_URL", urls), ("EXAMPLE_SCOPE_MATERIAL", materials)):
        if lines:
            span = str(lines[0]) if len(lines) == 1 else f"{lines[0]}〜{lines[-1]}"
            candidates.append(templates.ASSEMBLY[key].format(span=span))
    body = templates.ASSEMBLY["EXAMPLE_SCOPE_BODY"].format(sentences="\n".join(sentences))
    if candidates:
        body += templates.ASSEMBLY["EXAMPLE_SCOPE_CANDIDATES"].format(candidates="、".join(candidates))
    if is_investigation:
        body += templates.ASSEMBLY["EXAMPLE_SCOPE_PART"]
    return NoticeText(body)


def wi_filename_lookup(*, names: Sequence[str]) -> NoticeText:
    return NoticeText(templates.ASSEMBLY["WI_FILENAME_LOOKUP_BODY"].format(names=" ".join(names)))


def queued_utterance(*, prompt: str) -> NoticeText:
    head = _excerpt(" ".join(prompt.split()), 120)
    return NoticeText(templates.ASSEMBLY["QUEUED_UTTERANCE_BODY"].format(head=head))


def x_post_fetch(*, post_id: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["X_POST_FETCH_BODY"].format(post_id=post_id),
        templates.ASSEMBLY["X_POST_FETCH_FIX"].format(post_id=post_id),
    )


def intake_edit_target(*, path: str) -> NoticeText:
    # 編集対象のパスは省略せず、長い通知は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(templates.ASSEMBLY["INTAKE_EDIT_TARGET_BODY"].format(path=path) + templates._INTAKE_BOUNDARY)


def task_stop_targets(*, targets: Sequence[str]) -> str:
    return templates._TASK_STOP_TARGETS_BODY.format(targets=_excerpt(", ".join(targets), 800))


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
    # 回答済みの全UWIを対象にするため、共通の出力制限で一覧の全文を退避する。 pyfltr: allow-comment
    found = "".join(
        templates._UWI_ANSWERED_REPOSITORY_BODY.format(target_repo=target_repo, filenames=", ".join(filenames))
        for target_repo, filenames in sorted(answered.items())
    )
    return templates._UWI_ANSWERED_NOTICE.format(found=found)


def user_output_invalid_reference(*, diagnostic: str) -> NoticeText:
    return NoticeText(diagnostic, templates.ASSEMBLY["USER_OUTPUT_INVALID_REFERENCE_FIX"])


def git_commit_guidance(*, violations: Sequence[NoticeText]) -> NoticeText:
    # 修正箇所を特定するには全項目が要る。長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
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


def git_multiple_revisions(*, revisions: Sequence[str]) -> NoticeText:
    # 再実行するリビジョンを省略せず、長い場合は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["GIT_MULTIPLE_REVISIONS_BODY"].format(
            revisions_count=len(revisions), revisions="、".join(revisions)
        ),
        templates.ASSEMBLY["GIT_MULTIPLE_REVISIONS_FIX"],
    )


def lockfile_edit(*, tool_name: str, label: str, paths: Sequence[str]) -> NoticeText:
    # 再生成の対象を特定できるよう、長い一覧も共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    quoted_paths = "、".join(f"`{path}`" for path in paths)
    return NoticeText(
        templates.ASSEMBLY["LOCKFILE_EDIT_BODY"].format(tool_name=tool_name, quoted_paths=quoted_paths),
        templates._LOCKFILE_EDIT_FIX[label],
    )


def manifest_edit(*, tool_name: str, label: str) -> NoticeText:
    return NoticeText(
        templates.ASSEMBLY["MANIFEST_EDIT_BODY"].format(tool_name=tool_name, label=label), templates._MANIFEST_EDIT_FIX[label]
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
    *, playbook: str, contract: str | None, whole_contract: str | None, handoff: str | None, warning: str = ""
) -> NoticeText:
    # すべてのパスを示し、通知が長いときは共通の出力制限で全文を保存する。  pyfltr: allow-comment
    targets = [
        templates.ASSEMBLY["DELEGATED_COMPACTION_TARGETS"].format(playbook=playbook),
        templates.ASSEMBLY["DELEGATED_COMPACTION_TARGETS_2"],
    ]
    if contract is not None:
        targets.insert(0, templates.ASSEMBLY["DELEGATED_COMPACTION_PART"].format(contract=contract))
    if whole_contract is not None:
        targets.append(templates.ASSEMBLY["DELEGATED_COMPACTION_PART_2"].format(whole_contract=whole_contract))
    if handoff is not None:
        targets.append(templates.ASSEMBLY["DELEGATED_COMPACTION_PART_3"].format(handoff=handoff))
    body = templates.DELEGATED_COMPACT_NOTICE + "、".join(targets) + "。"
    return NoticeText(f"{body}\n{warning}" if warning else body)


def claude_conversation_source(*, command: str | None) -> NoticeText:
    if command is None:
        return NoticeText(templates.ASSEMBLY["CLAUDE_CONVERSATION_SOURCE_BODY"])
    return NoticeText(templates.ASSEMBLY["CLAUDE_CONVERSATION_SOURCE_BODY_2"].format(command=command))


def batch_analysis_record(*, path: str, missing: Sequence[str] | None) -> NoticeText:
    # 未完了の対象を伝える一覧が長いときは、共通の出力制限で全文を保存する。  pyfltr: allow-comment
    if missing is None:
        return NoticeText(templates.ASSEMBLY["BATCH_ANALYSIS_RECORD_BODY"].format(path=path))
    return NoticeText(
        templates.ASSEMBLY["BATCH_ANALYSIS_RECORD_BODY_2"].format(
            path=path, missing=", ".join(missing) if missing else templates.ASSEMBLY["NO_MISSING_BATCH_ANALYSIS_ITEMS"]
        )
    )


def startup_repository_failure(*, error: str) -> str:
    return templates._STARTUP_REPOSITORY_FAILURE_BODY.format(error=_excerpt(error, 400))


def startup_input_reference(*, escaped_path: str) -> str:
    return templates._STARTUP_INPUT_REFERENCE_BODY.format(escaped_path=escaped_path)


def session_temp(*, path: str) -> NoticeText:
    # 案内どおりに操作するには完全なパスが要るため、共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(templates.ASSEMBLY["SESSION_TEMP_BODY"].format(path=path))


def subagent_temp(*, path: str, session_path: str) -> NoticeText:
    # 両方のパスが必要なため、長い通知は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(templates.ASSEMBLY["SUBAGENT_TEMP_BODY"].format(path=path, session_path=session_path))


def claude_code_mode_synced(*, path: str, variable: str, value: str) -> NoticeText:
    # 変更した設定を特定できるようパスを省略せず、長いときは共通の出力制限に任せる。  pyfltr: allow-comment
    return NoticeText(templates.ASSEMBLY["CLAUDE_CODE_MODE_SYNCED_BODY"].format(path=path, variable=variable, value=value))


def codex_notice_reference(*, path: str) -> NoticeText:
    # 完全なパスが通知枠に収まらない場合は呼び出し側で保存を見送り、その理由を案内する。  pyfltr: allow-comment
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
    # 読む資料を一意に特定するため、長いパスは共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        templates.ASSEMBLY["SKILL_REPORT_UNSAVED_BODY"],
        templates.ASSEMBLY["SKILL_REPORT_UNSAVED_FIX"].format(playbook=playbook),
    )


def queued_task_results(*, items: Sequence[tuple[str, str | None]], agent_tasks: bool) -> NoticeText:
    # 結果回収に必要な識別子とパスは省略せず、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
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


def permission_denial(*, main_agent: bool, review_cancelled: bool = False, tool_name: str = "") -> NoticeText:
    if review_cancelled:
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


def provisional_changes(*, path: str, skill: str, full: bool) -> str:
    return templates.PROVISIONAL_CHANGES.format(path=path, skill=skill, scope="全件" if full else "差分")
