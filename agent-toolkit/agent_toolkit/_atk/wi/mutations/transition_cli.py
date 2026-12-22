from __future__ import annotations

import argparse
import datetime
import pathlib
import shlex
import sys
import typing

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import drain as _drain
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import bulk as _bulk
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import show as _wi_show
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, normalized_wi_type
from agent_toolkit._atk.wi.mutations.targets import candidate_local_worktree
from agent_toolkit._atk.wi.mutations.transitions import Cooldown, apply_bulk_transition, transition_entries
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import user_utterance
from agent_toolkit._common.rejection import Check


def _warn_skipped_processing(filenames: list[str]) -> None:
    for filename in filenames:
        _outcome.report_warning(
            f"{filename}は作業を示すcommitがあるのに処理中（processing）を経ずにinboxから終了した",
            next_action="次回から項目の作業に着手する時点で`atk wi start-processing <ファイル名>`を実行してください",
        )


def _cooldown(args: argparse.Namespace) -> Cooldown:
    """空文字列の`--cooldown-until`は`atk wi edit`と同じく保存済みの待ちの解除を表す。  pyfltr: allow-comment"""
    raw = getattr(args, "cooldown_until", None)
    until = raw or None
    recheck = bool(getattr(args, "recheck", False))
    reason = _waits.validate_cooldown_options(
        until, getattr(args, "cooldown_reason", None), recheck, deadline_option="--cooldown-until"
    )
    clear = raw == ""
    if clear and recheck:
        raise WebInputError(
            Check.MISTAKE.explain("--recheckと空文字列の--cooldown-untilは同時に指定できません"),
            next_action="待ちを外すなら--cooldown-until ''だけを、再確認で待ち直すなら--recheckだけを指定する",
        )
    return Cooldown(_add.normalize_cooldown_until(until) if until else None, reason, recheck, clear)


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
        return apply_bulk_transition(
            notes,
            candidates,
            action=action,
            target_repo=args.target_repo,
            now=now,
            note=note,
            commit=commit,
            cooldown=cooldown,
            local_worktree=local_worktree,
            skip_push=skip_push,
            lease=lease,
            inbox_with_commit=inbox_with_commit,
            actor_is_agent=actor_is_agent,
            answer_dispositions=getattr(args, "answer_dispositions", None),
            user_instruction=getattr(args, "user_instruction", False),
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


def _report_user_fields(private_notes: pathlib.Path, filenames: list[str], *, starting: bool = False) -> None:
    if not is_agent_environment():
        return
    found = False
    for filename in filenames:
        path = _wi_entries.entry_path(private_notes, filename)
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        kind = normalized_wi_type(parsed[0].get("type")) if parsed is not None else None
        field = _wi_show.user_field_location(text, kind)
        if field is not None:
            section, line = field
            found = True
            if section == _wi_show.THREAD_USER_FIELD:
                command = shlex.join(["atk", "wi", "show", filename, "--section", "回答"])
                print(f"記入欄: {filename} {section} あり 開始行: {line}（保存本文上の1始まり） 読取: {command}")
                continue
            command = shlex.join(["atk", "wi", "show", filename, "--section", section])
            print(f"記入欄: {filename} ## {section} あり 開始行: {line}（保存本文上の1始まり） 読取: {command}")
    if found and starting:
        print(f"受領時の操作: {user_utterance.CORRECTION_GUIDANCE}")


def cmd_adopt(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="adopt")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をadoptedへ移した")
            for filename in filenames:
                print(_wi_entries.entry_path(private_notes, filename))
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "adopt")
    local_worktree = candidate_local_worktree(_single_target_repo(args.target_repo))
    inbox_with_commit: list[str] = []
    filenames = transition_entries(
        private_notes,
        action="adopt",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        note=args.note,
        commit=args.commit,
        local_worktree=local_worktree,
        skip_push=args.skip_push,
        inbox_with_commit=inbox_with_commit,
        answer_dispositions=getattr(args, "answer_dispositions", None),
        closing_reply=getattr(args, "reply", None),
        force_lease_reason=getattr(args, "force_lease", None),
    )
    _warn_skipped_processing(inbox_with_commit)
    _outcome.report_success(f"{len(filenames)}件をadoptedへ移した")
    for filename in filenames:
        print(_wi_entries.entry_path(private_notes, filename))
    _report_user_fields(private_notes, filenames)


def cmd_reject(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="reject")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をrejectedへ移した")
            for filename in filenames:
                print(_wi_entries.entry_path(private_notes, filename))
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "reject")
    local_worktree = candidate_local_worktree(_single_target_repo(args.target_repo)) if args.commit is not None else None
    filenames = transition_entries(
        private_notes,
        action="reject",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        note=args.note,
        commit=args.commit,
        state=WI_STATE_INBOX if args.if_inbox else None,
        local_worktree=local_worktree,
        skip_push=args.skip_push,
        answer_dispositions=getattr(args, "answer_dispositions", None),
        closing_reply=getattr(args, "reply", None),
        force_lease_reason=getattr(args, "force_lease", None),
    )
    _outcome.report_success(f"{len(filenames)}件をrejectedへ移した")
    for filename in filenames:
        print(_wi_entries.entry_path(private_notes, filename))
    _report_user_fields(private_notes, filenames)


def cmd_start_processing(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    lease = _lease.acquire(now)
    if args.all:
        if _drain.refusing() is not None:
            raise ValueError(Check.AUTHORITY.explain("process-loopの終了待ちの間は、着手済みのWIだけを名前で指定する"))
        filenames = _bulk_transition(args, private_notes, now, action="start-processing", lease=lease)
        if filenames:
            _lease.remember(private_notes, filenames, lease.id)
            _outcome.report_success(f"{len(filenames)}件をprocessingへ移した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames, starting=True)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "start-processing")

    def startable() -> bool:
        _drain.require_startable(private_notes, args.filenames)
        return True

    filenames = transition_entries(
        private_notes,
        action="start-processing",
        lease=lease,
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        user_instruction=getattr(args, "user_instruction", False),
        validate_start=startable,
    )
    _lease.remember(private_notes, filenames, lease.id)
    _outcome.report_success(f"{len(filenames)}件をprocessingへ移した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames, starting=True)


def cmd_hold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="hold")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をholdへ移した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "hold")
    filenames = transition_entries(
        private_notes,
        action="hold",
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        state=args.state,
        actor_is_agent=is_agent_environment(),
        user_instruction=getattr(args, "user_instruction", False),
        force_lease_reason=getattr(args, "force_lease", None),
    )
    _outcome.report_success(f"{len(filenames)}件をholdへ移した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_unhold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="unhold")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をholdからinboxへ戻した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "unhold")
    filenames = transition_entries(
        private_notes,
        action="unhold",
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        actor_is_agent=is_agent_environment(),
        user_instruction=getattr(args, "user_instruction", False),
    )
    _outcome.report_success(f"{len(filenames)}件をholdからinboxへ戻した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_return_to_inbox(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    """return-to-inboxサブコマンド: processingからinbox/へ戻しcommit・push。  pyfltr: allow-comment

    保留判定でprocessing化済みの対象を未処理状態へ戻す用途で使う
    （`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」参照）。
    位置引数の重複は`_wi_filenames.dedup_positional_filenames`で除去し、除去件数が0より大きい場合は警告する。
    """
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="return-to-inbox")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をinboxへ差し戻した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "return-to-inbox")
    filenames = transition_entries(
        private_notes,
        action="return-to-inbox",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        state=args.state,
        cooldown=_cooldown(args),
        force_lease_reason=getattr(args, "force_lease", None),
    )
    _outcome.report_success(f"{len(filenames)}件をinboxへ差し戻した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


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
