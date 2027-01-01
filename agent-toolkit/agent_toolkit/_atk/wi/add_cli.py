import argparse
import contextlib
import datetime
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable

from agent_toolkit._atk import managed_temp, run_skill_state
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import (
    add,
    defect_origin,
    high_reason,
    notices,
    origins,
    prevention,
    provisional,
    related_questions,
)
from agent_toolkit._atk.wi import add_drafts as _add_drafts
from agent_toolkit._atk.wi import attachment_references as _attachment_references
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.add_correction import warn_missing_analysis
from agent_toolkit._atk.wi.add_question_review import review_question, review_record_from_args
from agent_toolkit._atk.wi.add_reports import (
    print_body_length,
    print_deferral_candidates,
    print_draft_openings,
    report_dry_run_result,
    saving_dry_run_output,
)
from agent_toolkit._atk.wi.add_validation import (
    _EMPTY_AWI_ERROR,
    _EMPTY_AWI_NEXT_ACTION,
    agent_source,
    parse_entry_message,
)
from agent_toolkit._atk.wi.constants import (
    NOTICE_CHANGE,
    NOTICE_FINDINGS,
    NOTICE_NOW,
    POST_APPROVAL_CHOICES,
    QUESTION_TYPE_CHOICE,
    QUESTION_TYPE_POST_APPROVAL,
    QUESTION_TYPE_REPORT,
    WI_KINDS,
    WI_PRIORITY_KEY,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.filenames import MISSING_DEPENDENCY_NEXT_ACTION, timestamp_prefix
from agent_toolkit._atk.wi.formatters import shorten_home
from agent_toolkit._atk.wi.frontmatter import normalize_newlines, parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.mutations.transition_preflight import reject_agent_hold
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import delegated_session, session_review
from agent_toolkit._common.rejection import Check

_DEFAULT_TIMING_INFO = "--process-wi-timingを省略したため、この単回実行の対象に加えずキューに残します（next-run）。"


def _agent_author() -> bool:
    return (
        is_agent_environment()
        or delegated_session.is_delegated(os.environ)
        or bool(os.environ.get(delegated_session.WI_SOURCE_ENV))
    )


def _resolve_process_wi_timing(
    args: argparse.Namespace,
    data: dict[str, object],
    draft: str | None = None,
) -> str | None:
    timing = getattr(args, "process_wi_timing", None)
    if args.type != WI_TYPE_AWI:
        return None
    source = agent_source(data, args.source) if _agent_author() else data.get("source", args.source)
    in_process_wi = source == "process-wi"
    if in_process_wi and timing is None and getattr(args, "hold", False):
        _outcome.report_warning(
            "process-wiの単回実行中のAWIを保留として保存するため、この実行の対象には加えない。"
            + (f"（{draft}）" if draft else ""),
            next_action="この実行の対象に加える場合は--holdの代わりに--process-wi-timing this-runを指定する",
        )
        return None
    return "next-run" if in_process_wi and timing is None else timing


def _warn_awi_kind(kind: object, name: str, *, dry_run: bool) -> None:
    if kind in WI_KINDS:
        return
    detail = f"原稿を確認: {name}" if dry_run else f"{name}を未分類として保存した"
    _outcome.report_warning(
        f"AWIのkindが未指定か不正。{detail}",
        next_action="起草時に要望はkind: feature、不具合はkind: bugを指定する",
        to_stderr=not dry_run,
        source="wi-add-kind",
    )


def _draft_sources(body_files: list[str]) -> list[str]:
    return [str(pathlib.Path(path).expanduser().resolve()) for path in body_files]


def _validate_initial_state(args: argparse.Namespace, *, hold: bool, start: bool) -> None:
    if not (hold or start):
        return
    immediate_report = args.question_type == QUESTION_TYPE_REPORT and getattr(args, "notice", None) == NOTICE_NOW
    accepted = args.type == WI_TYPE_AWI or (start and immediate_report)
    if not accepted or getattr(args, "batch", None) or (hold and start):
        raise WebInputError(
            Check.MISTAKE.explain(
                "--holdと--start-processingはAWIの通常投入でだけ、どちらか一方を指定できる"
                "（--start-processingは、--question-type=reportに--notice=nowを付けたUWIでも使える）"
            ),
            next_action="AWIでは一方だけを指定し、報告のUWIでは--notice=nowを付け、ほかのUWIでは両方を外して再投入する",
        )
    if hold:
        reject_agent_hold(
            [],
            action="hold",
            actor_is_agent=is_agent_environment(),
            user_instruction=getattr(args, "user_instruction", False),
        )


def read_question_files(args: argparse.Namespace, paths: list[str], now: datetime.datetime) -> list[str]:
    messages = []
    question_types = set()
    for path, text in zip(paths, add.read_body_files(paths, option="--question-file"), strict=True):
        question, frontmatter, question_type = _uwi_thread.question_input_from_json(text, source_name=path)
        resolved_type = question_type or args.question_type or QUESTION_TYPE_CHOICE
        question_types.add(resolved_type)
        question = _uwi_thread.validate_question(
            question,
            fixed_choices=POST_APPROVAL_CHOICES if resolved_type == QUESTION_TYPE_POST_APPROVAL else None,
        )
        messages.append(_uwi_thread.question_message(question, frontmatter=frontmatter, now=now))
    if len(question_types) != 1 or (args.question_type is not None and question_types != {args.question_type}):
        raise WebInputError(
            Check.MISTAKE.explain("質問の入力のquestion_typeが--question-typeか他の入力と一致しない"),
            next_action="question_typeを省くか、全ての入力と--question-typeで同じ値にする",
        )
    resolved = question_types.pop()
    if resolved not in (QUESTION_TYPE_CHOICE, QUESTION_TYPE_POST_APPROVAL):
        raise WebInputError(
            Check.MISTAKE.explain(f"質問の入力で使えない回答形式: {resolved}"),
            next_action="question_typeはchoice（既定）かpost-approvalにする。報告は--body-fileで投入する",
        )
    args.question_type = resolved
    return messages


def _attachment_changes(bodies: list[str], body_files: list[str] | None) -> _attachments.Changes | None:
    paths = [pathlib.Path(path).expanduser().absolute().parent for path in body_files or []] or [pathlib.Path.cwd()]
    found = [
        _attachment_references.changes(_attachment_references.entry_text(body), directory)
        for body, directory in zip(bodies, paths, strict=True)
    ]
    if len(found) > 1 and any(found):
        raise WebInputError(
            Check.MISTAKE.explain("添付を参照する原稿は、ほかの原稿とまとめて投入できない"),
            next_action="`attachment:`を含む原稿を、`--body-file`か`--question-file`で1件ずつ投入する",
        )
    return found[0]


def _draft_namespace() -> str | None:
    session = add.resolve_submitter_session()
    temp = managed_temp.find_session_temp(session) if session is not None else None
    return temp.name if temp is not None and (temp / "work-contract.md").is_file() else None


def cmd_add(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    home: pathlib.Path,
    *,
    prepare_storage: Callable[[], pathlib.Path] | None = None,
) -> None:
    with saving_dry_run_output() if args.dry_run else contextlib.nullcontext() as output_directory:
        _cmd_add(
            args,
            private_notes,
            now,
            home,
            prepare_storage=prepare_storage,
            output_directory=output_directory,
        )


def _warn_basis_mismatch(error: _add_drafts.BasisMismatch) -> _add_drafts.BasisMismatch:
    _outcome.report_warning(f"保存時は拒否される: {error.reason}", next_action=error.next_action)
    return error


def _holds_notice(args: argparse.Namespace) -> bool:
    return (
        args.question_type == QUESTION_TYPE_REPORT
        and getattr(args, "notice", None) != NOTICE_NOW
        and is_agent_environment()
        and (
            not any(os.environ.get(name) for name in (run_skill_state.RUN_ID_ENV, session_review.BATCH_ENV))
            or (getattr(args, "notice", None) == NOTICE_FINDINGS and bool(os.environ.get(session_review.BATCH_ENV)))
        )
        and notices.held_here()
    )


def _hold_notices(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    messages: list[str],
    *,
    target_repo: str | None,
    sources: list[str],
    now: datetime.datetime,
    home: pathlib.Path,
    attachment_changes: _attachments.Changes | None,
) -> bool:
    prepared = add.prepare_entries(
        private_notes,
        messages=messages,
        target_repo=target_repo,
        entry_type=args.type,
        question_type=args.question_type,
        scope=args.scope,
        source=args.source,
        target_branch=getattr(args, "target_branch", None),
        agent_cli=True,
        home=home,
        draft_sources=sources,
        now=now,
    )
    with add.track_batch_report_save(
        private_notes, args.type, prepared.source, prepared.messages, args.question_type
    ) as run_id:
        if os.environ.get(session_review.BATCH_ENV) and (not run_id or len(messages) != 1):
            return False
        if not notices.hold(
            private_notes,
            [
                (str(data.get("target_repo", prepared.target_repo)), parse_entry_message(message, entry_type=args.type)[1])
                for (data, _), message in zip(prepared.messages, messages, strict=True)
            ],
            origin_awi=getattr(args, "origin_awi", None),
            kind=args.notice or NOTICE_CHANGE,
            now=now,
            attachment_changes=attachment_changes,
            batch_run_id=run_id,
        ):
            return False
    _outcome.report_success(
        f"{len(messages)}件を、1日1件の通知に載せる分として保存した（次の{notices.DELIVERY_HOUR}:00の後に届く。それまでWIの一覧には出ない）"
    )
    return True


def _write_classification(args: argparse.Namespace, messages: list[str]) -> None:
    given = {key: value for key in ("kind", WI_PRIORITY_KEY) if (value := getattr(args, key, None)) is not None}
    if values := getattr(args, "origin_awi", None):
        given[origins.KEY] = values
    if not given:
        return
    classified = []
    for message in messages:
        parsed = parse_frontmatter(normalize_newlines(message))
        if parsed is None and message.removeprefix("\ufeff").startswith("---"):
            classified.append(message)
            continue
        data, body = parsed or ({}, message)
        for key, value in given.items():
            if data.get(key, value) != value:
                raise WebInputError(
                    Check.MISTAKE.explain(f"--{key}={value}と原稿のfrontmatterの{key}: {data[key]}が違う"),
                    next_action=f"正しい方にそろえるか、--{key}を外して再実行する",
                )
        classified.append(serialize_frontmatter({**data, **given}, body))
    messages[:] = classified


def _take_dependencies_from_bodies(args: argparse.Namespace, messages: list[str]) -> None:
    parsed = [parse_frontmatter(message) for message in messages]
    rows = [item for item in parsed if item is not None]
    if args.type != WI_TYPE_AWI or not rows or len(rows) != len(parsed):
        return
    dependencies = [data.get("depends_on") for data, _ in rows]
    first = dependencies[0]
    if (
        isinstance(first, list)
        and all(isinstance(name, str) for name in first)
        and all(value == first for value in dependencies)
        and (not args.depends_on or list(args.depends_on) == first)
    ):
        args.depends_on = first
        messages[:] = [
            serialize_frontmatter({key: value for key, value in data.items() if key != "depends_on"}, body)
            for data, body in rows
        ]


def _cmd_add(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    home: pathlib.Path,
    *,
    prepare_storage: Callable[[], pathlib.Path] | None,
    output_directory: Callable[[], pathlib.Path] | None = None,
) -> None:
    body_files = getattr(args, "body_file", None)
    hold = bool(getattr(args, "hold", False))
    start = bool(getattr(args, "start_processing", False))
    recheck = bool(getattr(args, "recheck", False))
    try:
        wait_releases = _waits.normalize_releases(getattr(args, "wait_release", None))
        _validate_initial_state(args, hold=hold, start=start)
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    question_files = getattr(args, "question_file", None)
    try:
        if question_files:
            if body_files or args.type != WI_TYPE_UWI:
                raise WebInputError(
                    Check.MISTAKE.explain("--question-fileは--type=uwiで、--body-fileと併用せずに指定する"),
                    next_action="質問は--question-file、報告は--body-fileで、それぞれ別に投入する",
                )
            messages = read_question_files(args, question_files, now)
            body_files = question_files
        elif body_files:
            messages = add.read_body_files(body_files)
        else:
            messages = []
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    report = args.question_type == QUESTION_TYPE_REPORT
    repo_path_override = args.repo_path_override
    _wi_cli_input.reject_bare_repo_path_override(repo_path_override, messages, args.subparser)
    target_value = repo_path_override if repo_path_override is not None else args.target_repo
    target_repo, local_worktree = add.resolve_add_target(target_value)
    if not messages:
        message = _wi_cli_input.collect_message_via_editor()
        if message is None:
            sys.exit(1)
        messages = [message]
    try:
        parents = getattr(args, "from_wi", None)
        if parents and parents != ["none"]:
            args.origin_awi = origins.resolve(private_notes, parents)
        elif not parents and is_agent_environment():
            print("注意: 派生元が未指定。元の依頼があれば--from-wi WI名、なければ--from-wi noneを指定する。", file=sys.stderr)
        for message in messages:
            if origins.KEY in (parse_frontmatter(message) or ({}, ""))[0]:
                raise WebInputError(
                    Check.MISTAKE.explain("origin_awiは登録処理が記録する"), next_action="原稿から除き--from-wiで元を指定する"
                )
        _write_classification(args, messages)
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    _take_dependencies_from_bodies(args, messages)
    validation_errors: list[WebInputError] = []
    timings: set[str] = set()
    bodies: list[str] = []
    drafts: list[str | None] = [*_draft_sources(body_files)] if body_files and len(messages) > 1 else [None] * len(messages)
    review_override = None
    try:
        review_override = review_record_from_args(
            getattr(args, "review_session", None), getattr(args, "review_unavailable_reason", None)
        )
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    for message, draft in zip(messages, drafts, strict=True):
        try:
            if is_agent_environment() and _user_comment.has_reserved_heading(message):
                raise WebInputError(
                    Check.AUTHORITY.explain(_user_comment.AGENT_USER_COMMENT_ADD_ERROR),
                    next_action=provisional.comment_guidance(message, _user_comment.AGENT_USER_COMMENT_ADD_NEXT_ACTION),
                )
            frontmatter, body = parse_entry_message(message, entry_type=args.type)
            review_question(
                frontmatter,
                entry_type=args.type,
                question_type=args.question_type,
                notice=getattr(args, "notice", None),
                body=body,
                override_record=review_override,
            )
            if (timing := _resolve_process_wi_timing(args, frontmatter, draft)) is not None:
                timings.add(timing)
            print_body_length(body, draft)
            bodies.append(body)
        except WebInputError as error:
            if error.reason == _EMPTY_AWI_ERROR:
                preview = message.strip().splitlines()[0] if message.strip() else "(空文字列)"
                validation_errors.append(
                    WebInputError(
                        Check.MISTAKE.explain(
                            "投入を拒否した: 本文が実質空である"
                            "（空文字・空白のみ・箇条書きマーカー単独文字のいずれか）。"
                            f"該当メッセージの先頭: {preview}"
                        ),
                        next_action=_EMPTY_AWI_NEXT_ACTION,
                    )
                )
            else:
                validation_errors.append(error)
    if validation_errors:
        next_actions = dict.fromkeys(error.next_action for error in validation_errors)
        _outcome.report_failure(
            "投入を拒否した: " + "\n".join(error.reason for error in validation_errors),
            next_action="\n".join(next_actions),
        )
        sys.exit(1)
    try:
        attachment_changes = _attachment_changes(bodies, body_files)
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    if args.type == WI_TYPE_UWI and args.depends_on:
        _outcome.report_failure(
            "投入を拒否した: --depends-onは--type=awiでのみ指定できる",
            next_action="--depends-onを外すか、--type=awiで投入し直す",
            check=Check.MISTAKE,
        )
        sys.exit(1)
    target_branch = getattr(args, "target_branch", None)
    try:
        destinations: list[tuple[dict[str, object], str]] = [
            parse_frontmatter(message) or ({}, message) for message in messages
        ]
        commit_branch = add.resolve_item_branches(destinations, target_repo, target_branch)[1] if target_repo else None
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    draft_basis = None
    basis_mismatch: _add_drafts.BasisMismatch | None = None
    try:
        draft = getattr(args, "draft_base", None)
        if draft is not None:
            if args.type != WI_TYPE_AWI or local_worktree is None or not isinstance(target_repo, str):
                raise WebInputError(
                    Check.MISTAKE.explain("起草の基点は宛先worktreeを指定したAWIで使う"),
                    next_action="--target-repoに宛先のworktreeを指定して、同じ原稿と基点で再実行する",
                )
            draft_basis = _add_drafts.DraftBasis(
                target_repo, local_worktree, draft[0], draft[1], force=getattr(args, "force", False)
            )
            _add_drafts.reject_unspecified_branch(draft_basis, destinations, target_branch)
            try:
                draft_basis.verify(commit_branch)
            except _add_drafts.BasisMismatch as error:
                if not args.dry_run:
                    raise WebInputError(Check.MISTAKE.explain(error.reason), next_action=error.next_action) from error
                basis_mismatch = _warn_basis_mismatch(error)
            target_commit = draft_basis.oid
        else:
            target_commit = (
                None
                if args.type != WI_TYPE_AWI or local_worktree is None
                else add.resolve_head_commit(local_worktree)
                if commit_branch is None
                else add.resolve_head_commit(local_worktree, revision=f"refs/remotes/origin/{commit_branch}")
            )
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    dependency_dir = private_notes / WI_STATE_INBOX
    canonical_dependencies = add.normalize_dependencies(args.depends_on, dependency_dir)
    choices = None
    saved_details: dict[str, dict[str, object | None]] = {}
    namespace = _draft_namespace()
    initial_state = WI_STATE_HOLD if hold else WI_STATE_PROCESSING if start else WI_STATE_INBOX
    owner = _lease.acquire(now) if start and not args.dry_run else None
    detailed = bool(getattr(args, "detailed", False))
    confirm_plan = bool(getattr(args, "confirm_plan", False))
    asks_choice = bool(question_files) and args.question_type == QUESTION_TYPE_CHOICE
    distinct_from = tuple(getattr(args, "distinct_from", None) or ()) if asks_choice else None
    default_timing = "next-run" in timings and getattr(args, "process_wi_timing", None) is None
    sources = _draft_sources(body_files) if body_files else ["エディター入力"]
    try:
        if args.dry_run:
            _, parsed_messages, normalized_target_repo, cooldown, item_branches, resolved_branch = add.prepare_entries(
                private_notes,
                messages=messages,
                target_repo=target_repo,
                entry_type=args.type,
                question_type=args.question_type,
                choices=choices,
                scope=args.scope,
                target_commit=target_commit,
                source=args.source,
                cooldown_until=getattr(args, "cooldown_until", None),
                cooldown_reason=getattr(args, "cooldown_reason", None),
                target_branch=target_branch,
                draft_basis=draft_basis,
                agent_cli=_agent_author(),
                home=home,
                recheck=recheck,
                wait_releases=wait_releases,
                detailed=detailed,
                confirm_plan=confirm_plan,
                draft_sources=sources,
                draft_namespace=namespace,
                initial_state=initial_state,
                depends_on=canonical_dependencies,
                now=now,
            )
            if distinct_from is not None:
                related_questions.check(private_notes, parsed_messages, distinct_from=distinct_from)
            if draft_basis is not None and basis_mismatch is None:
                try:
                    draft_basis.verify(resolved_branch, [body for _, body in parsed_messages])
                except _add_drafts.BasisMismatch as error:
                    basis_mismatch = _warn_basis_mismatch(error)
            preview_retries = (
                namespace is not None
                and args.type == WI_TYPE_AWI
                and any(_add_drafts.KEY not in data and _add_drafts.PROPOSAL_ID_KEY not in data for data, _ in parsed_messages)
            )
            with _wi_sync.repo_lock(private_notes) if preview_retries else contextlib.nullcontext():
                insertions, key_names = _add_drafts.prepare(
                    private_notes,
                    parsed_messages,
                    entry_type=args.type,
                    timestamp=timestamp_prefix(now) if preview_retries else None,
                    depends_on=canonical_dependencies,
                )
                if preview_retries:
                    add.add_entries_locked(
                        private_notes,
                        parsed_messages=[item.message for item in insertions],
                        target_repo=normalized_target_repo,
                        source=args.source,
                        now=now,
                        entry_type=args.type,
                        scope=args.scope,
                        question_type=None,
                        choices=None,
                        item_branches=[item_branches[item.position] for item in insertions],
                        cooldown_until=cooldown,
                        cooldown_reason=_waits.normalize_reason(
                            getattr(args, "cooldown_reason", None), option="--cooldown-reason"
                        ),
                        initial_state=initial_state,
                        insertions=insertions,
                        detailed=detailed,
                        confirm_plan=confirm_plan,
                        draft_namespace=namespace,
                        dry_run=True,
                    )
                    prospective = {item.filename for item in insertions}
                    key_names = {key: "保存時に決まる" if name in prospective else name for key, name in key_names.items()}
            print_draft_openings(
                messages,
                sources,
                output_paths=args.opening_output,
                output_directory=output_directory,
                is_uwi=args.type == WI_TYPE_UWI,
            )
            for key, name in key_names.items():
                print(f"  原稿キー: {key} → {name}")
            base_label = draft_basis.label() if draft_basis is not None and basis_mismatch is None else ""
            if args.type == WI_TYPE_AWI:
                for (metadata, body), name in zip(parsed_messages, sources, strict=True):
                    prevention.warn(name, {"source": args.source, **metadata}, body, starting=start)
                    defect_origin.warn(name, {"source": args.source, **metadata}, body)
                    high_reason.warn(name, metadata, body)
            report_dry_run_result("投入前の検証", base_label)
            if default_timing:
                _outcome.report_info(_DEFAULT_TIMING_INFO)
            if args.type == WI_TYPE_AWI:
                for (metadata, _), source in zip(parsed_messages, sources, strict=True):
                    _warn_awi_kind(metadata.get("kind"), source, dry_run=True)
                print_deferral_candidates(messages, sources)
            return
        if (
            _holds_notice(args)
            and not any(_uwi_thread.is_thread(body) for body in bodies)
            and _hold_notices(
                args,
                prepare_storage() if prepare_storage is not None else private_notes,
                messages,
                target_repo=target_repo,
                sources=sources,
                now=now,
                home=home,
                attachment_changes=attachment_changes,
            )
        ):
            return
        if asks_choice and getattr(args, "origin_awi", None):
            related_questions.refresh(private_notes)
        generated = add.add_entries(
            private_notes,
            messages=messages,
            target_repo=target_repo,
            source=args.source,
            now=now,
            entry_type=args.type,
            scope=args.scope,
            question_type=args.question_type,
            choices=choices,
            target_commit=target_commit,
            depends_on=canonical_dependencies,
            cooldown_until=getattr(args, "cooldown_until", None),
            cooldown_reason=getattr(args, "cooldown_reason", None),
            saved_details=saved_details,
            submitter_session=add.resolve_submitter_session() if args.type == WI_TYPE_UWI else None,
            target_branch=target_branch,
            initial_state=initial_state,
            draft_basis=draft_basis,
            draft_namespace=namespace,
            detailed=detailed,
            confirm_plan=confirm_plan,
            agent_cli=_agent_author(),
            prepare_storage=prepare_storage,
            home=home,
            recheck=recheck,
            wait_releases=wait_releases,
            owner=owner,
            draft_sources=sources,
            diagnose_commit_identity=True,
            attachment_changes=attachment_changes,
            distinct_from=distinct_from,
        )
    except add.AddCommitError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        sys.exit(1)
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except subprocess.CalledProcessError:
        _outcome.report_failure(
            "リモート同期に失敗した。確定済みの本文を以下に再表示する",
            next_action=_wi_cli_input.unsynced_next_action(private_notes),
        )
        for message in messages:
            print("---", file=sys.stderr)
            print(message, file=sys.stderr)
        sys.exit(1)
    _wi_cli_input.discard_draft()
    count = len(generated)
    inbox_dir = private_notes
    for warning in add.missing_dependency_warnings(private_notes, inbox_dir, generated, canonical_dependencies):
        _outcome.report_warning(warning, next_action=MISSING_DEPENDENCY_NEXT_ACTION, source="wi-missing-dependency")
    if owner is not None and generated:
        _lease.remember(private_notes, generated, owner.id)
    summary = (
        f"{count}件をholdへ保存した"
        if hold
        else f"{count}件を保存して着手（processing）した"
        if start
        else f"{count}件を報告として保存した（ユーザーが確認するまでinboxに残る）"
        if report
        else f"{count}件をinboxへ投入した"
    )
    if draft_basis is not None:
        summary = f"{summary}（{draft_basis.label()}）"
    _outcome.report_success(summary)
    for filename in generated:
        print(f"  {shorten_home(_wi_entries.entry_path(private_notes, filename), home)}")
        add.print_entry_details(saved_details[filename])
        extra = saved_details[filename]["extra_frontmatter"]
        if args.type == WI_TYPE_AWI and isinstance(extra, dict):
            _warn_awi_kind(extra.get("kind"), filename, dry_run=False)
    if args.type == WI_TYPE_AWI and is_agent_environment():
        warn_missing_analysis(
            add.resolve_submitter_session(), [name for name in generated if saved_details[name]["missing_analysis"]]
        )
    if default_timing:
        _outcome.report_info(_DEFAULT_TIMING_INFO)
    if args.type == WI_TYPE_AWI:
        print_deferral_candidates(messages, sources)
    if "this-run" in timings:
        print(
            "次の操作: `agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」に従い、"
            "atk lane create --wiで担当のレーンの割当へ加え（着手も行う）、"
            "同じ担当へ追送する。",
            file=sys.stderr,
        )
