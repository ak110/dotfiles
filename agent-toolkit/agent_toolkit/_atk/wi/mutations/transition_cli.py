from __future__ import annotations

import argparse
import datetime
import pathlib
import shlex
import sys
import typing

from agent_toolkit._atk import git_sync as _git_sync
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop_state import drain as _drain
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import bulk as _bulk
from agent_toolkit._atk.wi import defect_origin, prevention, unattended_returns
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import restore as _restore
from agent_toolkit._atk.wi import show as _wi_show
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    WI_NEXT_STEP_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_STATE_ADOPTED,
    WI_STATE_INBOX,
    WI_STATE_REJECTED,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.mutations.targets import candidate_local_worktree
from agent_toolkit._atk.wi.mutations.transitions import Cooldown, transition_entries, transition_paths
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import user_utterance
from agent_toolkit._common.rejection import Check


def _warn_skipped_processing(filenames: list[str]) -> None:
    for filename in filenames:
        _outcome.report_warning(
            f"{filename}は作業を示すコミットがあるのに処理中（processing）を経ずにinboxから終了した",
            next_action="次回から項目の作業に着手する時点で`atk wi start-processing <ファイル名>`を実行してください",
        )


def _cooldown(args: argparse.Namespace) -> Cooldown:
    raw = getattr(args, "cooldown_until", None)
    until = raw or None
    recheck = bool(getattr(args, "recheck", False))
    releases = _waits.normalize_releases(getattr(args, "wait_release", None))
    reason = _waits.validate_cooldown_options(
        until, getattr(args, "cooldown_reason", None), recheck, deadline_option="--cooldown-until", releases=releases
    )
    clear = raw == ""
    if clear and (recheck or releases):
        raise WebInputError(
            Check.MISTAKE.explain("--recheck・--wait-releaseと空文字列の--cooldown-untilは同時に指定できません"),
            next_action="待ちを外すなら--cooldown-until ''だけを、待ち直すなら--recheckか--wait-releaseだけを指定する",
        )
    return Cooldown(_add.normalize_cooldown_until(until) if until else None, reason, recheck, clear, releases)


def _next_step(args: argparse.Namespace) -> str | None:
    return " ".join((getattr(args, "next_step", None) or "").split()) or None


def _report_next_step(private_notes: pathlib.Path, filenames: list[str]) -> None:
    missing = []
    for filename in filenames:
        parsed = _frontmatter.parse_frontmatter(_wi_entries.entry_path(private_notes, filename).read_text(encoding="utf-8"))
        data = parsed[0] if parsed is not None else {}
        if data.get(WI_NEXT_STEP_MISSING_KEY) and data.get("type") == "awi":
            missing.append(filename)
        elif kept := data.get(WI_NEXT_STEP_KEY):
            print(f"{filename}に残る次の一手: {kept}")
    if missing:
        _outcome.report_warning(
            f"次の一手も待ちもないまま戻した: {'、'.join(missing)}", next_action=unattended_returns.RECORD_NEXT_STEP
        )


def _single_target_repo(target_repo: str | typing.Iterable[str] | None) -> str | None:
    if target_repo is None or isinstance(target_repo, str):
        return target_repo
    values = tuple(target_repo)
    return values[0] if len(values) == 1 else None


def _bulk_transition(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    *,
    action: str,
    lease: _lease.Owner | None = None,
) -> list[str]:
    if getattr(args, "force_lease", None) is not None:
        raise ValueError(Check.MISTAKE.explain("--force-leaseは--allと併用できない（個別指定のファイル名で実行する）"))
    note = getattr(args, "note", None)
    commit = getattr(args, "commit", None)
    skip_push = getattr(args, "skip_push", False)
    cooldown = _cooldown(args)
    if getattr(args, "reply", None) is not None:
        _outcome.report_failure(
            "--replyは--allと併用できない", next_action="閉じる一言は対象のUWIを個別に指定して書く", check=Check.MISTAKE
        )
        sys.exit(2)
    local_worktree = (
        candidate_local_worktree(_single_target_repo(args.target_repo)) if action == "adopt" or commit is not None else None
    )
    inbox_with_commit: list[str] = []
    actor_is_agent = is_agent_environment()

    def apply_fn(notes: pathlib.Path, candidates: list[_wi_entries.EntryRecord]) -> list[str]:
        if action == "start-processing":
            _refuse_bulk_start_while_draining()
        closed = [path.name for path, _, _, state, _ in candidates if state in {WI_STATE_ADOPTED, WI_STATE_REJECTED}]
        with _restore.restored(notes, closed) as restoration:
            return transition_paths(
                _wi_sync.Mutation(notes, skip_push=skip_push),
                restoration,
                [path for path, *_ in candidates],
                action=action,
                target_repo=args.target_repo,
                now=now,
                note=note,
                commit=commit,
                cooldown=cooldown,
                local_worktree=local_worktree,
                lease=lease,
                inbox_with_commit=inbox_with_commit,
                actor_is_agent=actor_is_agent,
                answer_dispositions=getattr(args, "answer_dispositions", None),
                user_instruction=getattr(args, "user_instruction", False),
                next_step=_next_step(args),
            )

    filenames = _bulk.bulk_apply_entries(
        private_notes,
        action=action,
        target_repo=args.target_repo,
        assume_yes=args.yes,
        force=getattr(args, "force", False),
        skip_pull=args.skip_pull,
        status=args.status,
        entry_type=args.type,
        answered=args.answered,
        source=args.source,
        actor_is_agent=actor_is_agent,
        apply_fn=apply_fn,
        user_instruction=getattr(args, "user_instruction", False),
    )
    if action == "adopt":
        _warn_skipped_processing(inbox_with_commit)
    return filenames


def _report_user_fields(
    private_notes: pathlib.Path, filenames: list[str], *, starting: bool = False, adopting: bool = False
) -> None:
    agent = is_agent_environment()
    if not agent and not starting:
        return
    for filename in filenames:
        path = _wi_entries.entry_path(private_notes, filename)
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        if starting and parsed is not None:
            prevention.warn(filename, *parsed, starting=True)
        if (starting or adopting) and parsed is not None:
            defect_origin.warn(filename, *parsed, settling=adopting)
        if not agent:
            continue
        kind = normalized_wi_type(parsed[0].get("type")) if parsed is not None else None
        field = _wi_show.user_field_location(text, kind)
        if field is not None:
            section, line = field
            if section == _wi_show.THREAD_USER_FIELD:
                command = shlex.join(["atk", "wi", "show", filename, "--section", "回答"])
                print(f"記入欄: {filename} {section} あり 開始行: {line}（保存本文上の1始まり） 読取: {command}")
                continue
            command = shlex.join(["atk", "wi", "show", filename, "--section", section])
            print(f"記入欄: {filename} ## {section} あり 開始行: {line}（保存本文上の1始まり） 読取: {command}")
    if agent and filenames and starting:
        print(f"受領時の操作: {user_utterance.CORRECTION_GUIDANCE}")


def _transition(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    *,
    action: str,
    completed: str,
    named_options: typing.Callable[[], dict[str, typing.Any]],
    list_paths: bool = False,
    lease: _lease.Owner | None = None,
) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action=action, lease=lease)
        if not filenames:
            return
    else:
        args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, action)
        inbox_with_commit: list[str] = []
        options = named_options()
        if state := getattr(args, "state", None):
            options["state"] = state
        filenames = _git_sync.retry_claim(
            lambda: transition_entries(
                private_notes,
                action=action,
                actor_is_agent=is_agent_environment(),
                filenames=args.filenames,
                now=now,
                target_repo=args.target_repo,
                lease=lease,
                inbox_with_commit=inbox_with_commit if action == "adopt" else None,
                **options,
            )
        )
        _warn_skipped_processing(inbox_with_commit)
    if lease is not None:
        _lease.remember(private_notes, filenames, lease.id)
    _outcome.report_success(f"{len(filenames)}件を{completed}" + ("" if list_paths else f": {', '.join(filenames)}"))
    if list_paths:
        for filename in filenames:
            print(_wi_entries.entry_path(private_notes, filename))
    if action == "return-to-inbox":
        _report_next_step(private_notes, filenames)
    _report_user_fields(private_notes, filenames, starting=action == "start-processing", adopting=action == "adopt")


def _closing_options(args: argparse.Namespace, *, resolve_worktree: bool) -> dict[str, typing.Any]:
    reply_file = getattr(args, "reply_file", None)
    return {
        "note": args.note,
        "commit": args.commit,
        "local_worktree": candidate_local_worktree(_single_target_repo(args.target_repo)) if resolve_worktree else None,
        "skip_push": args.skip_push,
        "answer_dispositions": getattr(args, "answer_dispositions", None),
        "closing_reply": getattr(args, "reply", None),
        "closing_attachment_directory": reply_file.expanduser().absolute().parent
        if reply_file is not None
        else pathlib.Path.cwd(),
        "review_session": getattr(args, "review_session", None),
        "review_unavailable_reason": getattr(args, "review_unavailable_reason", None),
        "force_lease_reason": getattr(args, "force_lease", None),
    }


def cmd_adopt(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    _transition(
        args,
        private_notes,
        now,
        action="adopt",
        completed="adoptedへ移した",
        list_paths=True,
        named_options=lambda: _closing_options(args, resolve_worktree=True),
    )


def cmd_reject(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    _transition(
        args,
        private_notes,
        now,
        action="reject",
        completed="rejectedへ移した",
        list_paths=True,
        named_options=lambda: {
            **_closing_options(args, resolve_worktree=args.commit is not None),
            "state": WI_STATE_INBOX if args.if_inbox else None,
            "initial_reject_states": {},
        },
    )


def _refuse_bulk_start_while_draining() -> None:
    if _drain.refusing() is not None:
        raise ValueError(Check.AUTHORITY.explain("process-loopの終了待ちの間は、着手済みのWIだけを名前で指定する"))


def cmd_start_processing(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    lease = _lease.acquire(now)
    if args.all:
        _refuse_bulk_start_while_draining()

    observed: list[dict[str, str]] = []

    def startable() -> bool:
        _drain.require_startable(private_notes, args.filenames)
        names = [_wi_filenames.normalize_md_filename(name) for name in args.filenames]
        owners = {name: holder.id for name, holder in _lease.current_leases(private_notes, names).items()}
        observed.append(owners)
        # 端末からの着手は処理中の項目も引き取れるため、やり直す間に着手した担当から奪わないようにする。
        # pyfltr: allow-comment(判断の理由)
        taken = [_wi_entries.entry_path(private_notes, name) for name in owners if owners[name] != observed[0].get(name)]
        _lease.guard(private_notes, taken, claiming=True)
        return True

    _transition(
        args,
        private_notes,
        now,
        action="start-processing",
        completed="processingへ移した",
        lease=lease,
        named_options=lambda: {"user_instruction": getattr(args, "user_instruction", False), "validate_start": startable},
    )


def cmd_hold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    _transition(
        args,
        private_notes,
        now,
        action="hold",
        completed="holdへ移した",
        named_options=lambda: {
            "user_instruction": getattr(args, "user_instruction", False),
            "force_lease_reason": getattr(args, "force_lease", None),
        },
    )


def cmd_unhold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    _transition(
        args,
        private_notes,
        now,
        action="unhold",
        completed="holdからinboxへ戻した",
        named_options=lambda: {"user_instruction": getattr(args, "user_instruction", False)},
    )


def cmd_return_to_inbox(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    _transition(
        args,
        private_notes,
        now,
        action="return-to-inbox",
        completed="inboxへ差し戻した",
        named_options=lambda: {
            "cooldown": _cooldown(args),
            "next_step": _next_step(args),
            "force_lease_reason": getattr(args, "force_lease", None),
        },
    )


def cmd_rm(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    if args.all:
        filenames = _bulk.remove_all_entries(
            private_notes,
            target_repo=args.target_repo,
            assume_yes=args.yes,
            force=args.force,
            note=args.note,
            skip_pull=args.skip_pull,
            status=args.status,
            entry_type=args.type,
            answered=args.answered,
            source=args.source,
            actor_is_agent=is_agent_environment(),
        )
        if filenames:
            _outcome.report_success(f"{len(filenames)}件を削除した: {', '.join(filenames)}")
        return

    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "rm")
    filenames = transition_entries(
        private_notes,
        action="remove",
        filenames=args.filenames,
        now=datetime.datetime.now(),
        target_repo=args.target_repo,
        force=args.force,
        note=args.note,
        state=args.state,
        actor_is_agent=is_agent_environment(),
    )
    _outcome.report_success(f"{len(filenames)}件を削除した: {', '.join(filenames)}")
