from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import datetime
import pathlib
import time
import typing

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wi_save
from agent_toolkit._atk.wi import attachment_references as _attachment_references
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import restore, rework
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.add_question_review import REVIEW_KEY, review_question, review_record_from_args
from agent_toolkit._atk.wi.constants import (
    WI_NEXT_STEP_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_OBSERVED_BY_KEY,
    WI_REWORK_KEY,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.entries import CommitMetadata
from agent_toolkit._atk.wi.mutations import transition_preflight as _preflight
from agent_toolkit._atk.wi.mutations.targets import (
    changed_components,
    commit_values_by_path,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.wi import assignments


@dataclasses.dataclass(frozen=True)
class Cooldown:
    until: str | None = None
    reason: str | None = None
    recheck: bool = False
    clear: bool = False
    releases: tuple[str, ...] = ()

    @property
    def awaits(self) -> bool:
        return self.until is not None or self.recheck or bool(self.releases)

    @property
    def specified(self) -> bool:
        return self.awaits or self.clear


def _update_transition_metadata(
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    cooldown: Cooldown,
    actor_is_agent: bool,
) -> None:
    """終了（採否）では役目を終えた待ちを外す。
    着手で待ちを外すと、本文だけ直して戻した項目が期限より前に選定へ戻り、再確認の回数も失うためである。
    pyfltr: allow-comment(判断の理由)
    """
    if action not in {"return-to-inbox", "adopt", "reject", "unhold"}:
        return
    updates: dict[pathlib.Path, str] = {}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        if parsed is None:
            continue
        data, body = parsed
        if action in {"adopt", "reject"} or (not actor_is_agent and not cooldown.awaits):
            _waits.reset_deferrals(data)
        if action in {"adopt", "reject"} or cooldown.clear:
            _waits.clear_deadline(data)
        elif cooldown.recheck:
            _waits.set_recheck(data, body, path.name, now)
        elif cooldown.releases:
            _waits.set_release_wait(data, cooldown.releases, body, path.name, now)
        elif cooldown.until is not None and cooldown.reason is not None:
            _waits.set_known_deadline(data, cooldown.until, cooldown.reason)
            if _wi_entries.entry_state_of(path, text) == WI_STATE_PROCESSING:
                _waits.count_deferral(data, path.name)
        updated = _frontmatter.serialize_frontmatter(data, body)
        if updated != text:
            updates[path] = updated
    for path, updated in updates.items():
        _frontmatter.write_entry_text(path, updated)


def _unchecked(private_notes: pathlib.Path, path: pathlib.Path) -> str | None:
    parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    observing = parsed[0].get(WI_OBSERVED_BY_KEY) if parsed is not None else None
    if not isinstance(observing, str):
        return None
    if _wi_entries.is_active(private_notes, observing):
        return f"公開後にしか確かめられない完成条件が未確認で残る。`{observing}`で確かめる"
    return f"前に分けた公開後の確認`{observing}`は終わっている。今回の採用では、公開後の確認を分けていない"


def _apply_transition(
    private_notes: pathlib.Path,
    paths: list[pathlib.Path],
    *,
    action: str,
    exclusive: bool,
    now: datetime.datetime,
    note: str | None,
    local_worktree: pathlib.Path | None,
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
    cooldown: Cooldown,
    answer_notes: dict[pathlib.Path, str],
    lease: _lease.Owner | None,
    actor_is_agent: bool,
    closing_reply: str | None = None,
    closing_review: dict[str, str] | None = None,
    handoff: dict[str, tuple[str, str]] | None = None,
    next_step: str | None = None,
    unassigned: bool = False,
) -> _wi_sync.Claims:
    destination_name = {
        "start-processing": WI_STATE_PROCESSING,
        "return-to-inbox": WI_STATE_INBOX,
        "hold": WI_STATE_HOLD,
        "unhold": WI_STATE_INBOX,
        "adopt": WI_STATE_ADOPTED,
        "reject": WI_STATE_REJECTED,
    }.get(action)
    if destination_name is None:
        for path in paths:
            wi_save.remove(path)
        return {}
    if action == "adopt" and not actor_is_agent:
        _reject_report_with_pending_reply(paths)
    index = _wi_sync.claim_index(private_notes, paths) if exclusive else {}
    components = {path: changed_components(local_worktree, commit_values[path]) for path in paths} if action == "adopt" else {}
    originals = {path: path.read_bytes() for path in index} if action == "reject" else {}
    claims: dict[pathlib.Path, _wi_sync.Claim] = {}
    _update_transition_metadata(paths, action=action, now=now, cooldown=cooldown, actor_is_agent=actor_is_agent)
    for path in paths:
        if action in {"adopt", "reject"} and closing_reply is not None:
            updated_text = _uwi_thread.add_closing_post(path.read_text(encoding="utf-8"), closing_reply, now=now)
            if closing_review is not None and (parsed_closing := _frontmatter.parse_frontmatter(updated_text)) is not None:
                updated_text = _frontmatter.serialize_frontmatter(
                    {**parsed_closing[0], REVIEW_KEY: closing_review}, parsed_closing[1]
                )
            _frontmatter.write_entry_text(path, updated_text)
        if action in {"adopt", "reject"}:
            _wi_entries.stamp_result(
                path,
                outcome=destination_name,
                now=now,
                commit=commit_values[path],
                note="\n".join(
                    value for value in (_unchecked(private_notes, path) if action == "adopt" else None, note) if value
                )
                or None,
                answer_note=answer_notes.get(path),
            )
        content = path.read_bytes()
        parsed = _frontmatter.parse_frontmatter(_frontmatter.decode_entry_text(content))
        assert parsed is not None
        data, body = parsed
        if action in {"return-to-inbox", "hold"} and _wi_entries.entry_state_of(path) in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            body = _wi_entries.without_last_result_section(body)
            # 閉じた時の、返事のない投稿の印を外す。読まれていないエージェントの返事の印は残す。 pyfltr: allow-comment(判断の理由)
            if _uwi_thread.leaves_user_post_unanswered(body):
                data.pop("unconfirmed_reply", None)
            if _wi_entries.entry_state_of(path) == WI_STATE_ADOPTED:
                _wi_entries.forget_landed_branch(data)
        if handoff and path.name in handoff:
            data["merge_branch"], result = handoff[path.name]
            data[WI_REWORK_KEY] = rework.handed_off()
            body = body.rstrip() + "\n\n" + result
        if action == "return-to-inbox":
            if next_step is not None:
                data[WI_NEXT_STEP_KEY] = next_step
                data.pop(WI_NEXT_STEP_MISSING_KEY, None)
            elif not unassigned and data.get("state") == WI_STATE_PROCESSING:
                _waits.flag_missing_next_step(data, private_notes, now)
        data["state"] = destination_name
        if action in {"adopt", "reject"} and not actor_is_agent:
            data.pop("unconfirmed_reply", None)
        elif action in {"adopt", "reject"} and (
            _uwi_thread.leaves_user_post_unanswered(body)
            # 伝言やWIへの返事は、ユーザーの投稿がない報告に書かれる。 pyfltr: allow-comment(判断の理由)
            or closing_reply is not None
            and _uwi_scan.is_report(path.read_text(encoding="utf-8"))
        ):
            data["unconfirmed_reply"] = True
        if action == "adopt" and data.get("type") == "awi":
            data["adopted_at"] = now.astimezone().isoformat(timespec="seconds")
            data["adopted_components"] = components[path]
        else:
            data.pop("adopted_at", None)
            data.pop("adopted_components", None)
        if lease is not None:
            data.pop(_lease.LEGACY_KEY, None)
            data[_lease.KEY] = lease.to_frontmatter()
        updated = _frontmatter.serialize_frontmatter(data, body)
        _frontmatter.write_entry_text(path, updated)
        if exclusive:
            claims[path] = _wi_sync.Claim(
                originals.get(path, content), index[path], _frontmatter.normalize_newlines(updated).encode()
            )
    return claims


def _inbox_names_with_commit(
    states: dict[pathlib.Path, str],
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
) -> list[str]:
    return [path.name for path, state in states.items() if state == WI_STATE_INBOX and commit_values[path]]


def _transition_commit_message(action: str, count: int, note: str | None) -> str:
    item_word = "entry" if count == 1 else "entries"
    note_suffix = f" (理由: {note})" if action == "remove" and note else ""
    return {
        "start-processing": f"chore: start processing {count} {item_word}",
        "return-to-inbox": f"chore: return {count} {item_word} to inbox",
        "unassign": f"chore: unassign {count} {item_word}",
        "hold": f"chore: hold {count} {item_word}",
        "unhold": f"chore: unhold {count} {item_word}",
        "adopt": f"chore: process {count} {item_word} (adopted)",
        "reject": f"chore: process {count} {item_word} (rejected)",
        "remove": f"chore: remove {count} {item_word}{note_suffix}",
    }[action]


def _returned_from_processing(action: str, states: dict[pathlib.Path, str]) -> list[str]:
    if action != "return-to-inbox":
        return []
    return [path.name for path, state in states.items() if state == WI_STATE_PROCESSING]


def _record_lane_returns(names: list[str]) -> None:
    if not names:
        return
    try:
        assignments.record_returns(set(names), time.time())
    except (OSError, ValueError) as error:
        _outcome.report_warning(
            f"差し戻しは成立したが、レーンの登録へ返却として残せなかった（{', '.join(names)}: {error}）",
            next_action=(
                for_error(
                    error,
                    known="そのWIを割り当てたレーンは`atk lane delete`で未処置として保持される。"
                    "`atk lane list`で割当識別子を確かめ、レーンの成果が不要と確定したら"
                    "`atk lane delete --lane <割当識別子> --discard`で回収する",
                )
            ),
            source="lane-return-record",
        )


def _reject_report_with_pending_reply(paths: typing.Iterable[pathlib.Path]) -> None:
    for path in paths:
        text = path.read_text(encoding="utf-8")
        body = _uwi_thread.body_of(text)
        thread = _uwi_thread.parse_or_none(body) if _uwi_thread.is_thread(body) else None
        if thread is None or not _uwi_scan.is_report(text):
            continue
        metadata = (_frontmatter.parse_frontmatter(text) or ({}, ""))[0]
        if not thread.pending_user_posts() and not _uwi_scan.reply_unfinished(
            _wi_entries.entry_state_of(path, text), metadata, text
        ):
            continue
        raise WebInputError(
            Check.MISTAKE.explain(f"返信への返事を待っている報告は確認できない: {path.name}"),
            next_action=(
                "エージェントの返事を待ってから確認する。返信を取り消して確認するときは、"
                "`atk serve`の詳細で返信を空にして保存してから確認する"
            ),
        )


def transition_entries(
    private_notes: pathlib.Path,
    *,
    action: str,
    filenames: list[str],
    now: datetime.datetime,
    target_repo: str | typing.Iterable[str] | None = None,
    note: str | None = None,
    commit: str | list[str] | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    force: bool = False,
    state: str | None = None,
    expected_content: str | None = None,
    cooldown: Cooldown | None = None,
    local_worktree: pathlib.Path | None = None,
    skip_push: bool = False,
    actor_is_agent: bool = False,
    inbox_with_commit: list[str] | None = None,
    lease: _lease.Owner | None = None,
    answer_dispositions: str | None = None,
    user_instruction: bool = False,
    force_lease_reason: str | None = None,
    closing_reply: str | None = None,
    closing_attachment_directory: pathlib.Path | None = None,
    review_session: str | None = None,
    review_unavailable_reason: str | None = None,
    unassigned: bool = False,
    handoff: dict[str, tuple[str, str]] | None = None,
    validate_start: collections.abc.Callable[[], bool] | None = None,
    next_step: str | None = None,
) -> list[str]:
    cooldown = cooldown or Cooldown()
    if closing_reply is not None and (action not in {"adopt", "reject"} or not closing_reply.strip()):
        raise WebInputError(
            Check.MISTAKE.explain("閉じる一言はadopt・rejectで空でない本文を指定する"),
            next_action="--replyへユーザーへの一言を書く",
        )
    normalized_force_lease: str | None = None
    if force_lease_reason is not None:
        normalized_force_lease = force_lease_reason.strip()
        if not normalized_force_lease:
            raise ValueError(Check.MISTAKE.explain("--force-leaseには空でない理由を指定する"))
    _preflight.validate_transition_options(
        action,
        filenames,
        state=state,
        expected_content=expected_content,
        cooldown=cooldown,
    )
    inbox_dir = private_notes / WI_STATE_INBOX
    _wi_filenames.validate_filenames_only(filenames, inbox_dir)
    # `inbox`のままであることを条件に終える操作は、着手と同じく、先に着手した担当と競う。 pyfltr: allow-comment(判断の理由)
    exclusive = action == "start-processing" or (action == "reject" and state == WI_STATE_INBOX)
    synchronous = exclusive or (actor_is_agent and not skip_push and _lease.leased(private_notes, filenames))
    with (
        _wi_sync.local_save(False) if synchronous else contextlib.nullcontext(),
        storage.mutation(private_notes, push_pending=True, skip_push=skip_push) as mutation,
        restore.restored(
            private_notes, filenames if state in {WI_STATE_ADOPTED, WI_STATE_REJECTED} or action == "remove" else ()
        ) as restoration,
    ):
        if validate_start is not None and not validate_start():
            raise ValueError("割り当ての条件が変わったため、着手するWIを選び直す")
        missing_is_conflict = expected_content is not None
        paths = _preflight.resolve_transition_paths(
            private_notes,
            action,
            filenames,
            state,
            missing_is_conflict=missing_is_conflict,
            actor_is_agent=actor_is_agent,
        )
        _preflight.reject_agent_hold(paths, action=action, actor_is_agent=actor_is_agent, user_instruction=user_instruction)
        _preflight.validate_transition_targets(
            paths,
            action=action,
            target_repo=target_repo,
            expected_content=expected_content,
            cooldown=cooldown,
            force=force or (actor_is_agent and action == "remove"),
        )
        if actor_is_agent and normalized_force_lease is not None:
            _outcome.report_warning(
                "自分が所有しないWIを拒否する検査（所有の不一致）を--force-leaseにより飛ばした"
                f"（理由: {normalized_force_lease}）",
                next_action="飛ばした理由と、コマンド・所有の記録の不具合を報告に残し、必要なら再発防止のAWIを起票してください",
            )
            lease_check = None
        else:
            lease_check = _lease.guard(private_notes, paths, claiming=action == "start-processing") if actor_is_agent else None
        answer_notes = _preflight.answer_disposition_notes(
            paths, action=action, actor_is_agent=actor_is_agent, raw=answer_dispositions
        )
        closing_review: dict[str, str] | None = None
        closing_attachments: dict[pathlib.Path, _attachments.Changes] = {}
        if closing_reply is not None:
            review_override = review_record_from_args(review_session, review_unavailable_reason)
            attachment_dir = closing_attachment_directory if closing_attachment_directory is not None else pathlib.Path.cwd()
            for path in paths:
                entry_text = path.read_text(encoding="utf-8")
                _uwi_thread.add_closing_post(entry_text, closing_reply)
                if actor_is_agent:
                    parsed_entry = _frontmatter.parse_frontmatter(entry_text)
                    entry_meta = parsed_entry[0] if parsed_entry is not None else {}
                    if entry_meta.get("type") == WI_TYPE_UWI:
                        closing_review = review_question(
                            entry_meta,
                            entry_type=WI_TYPE_UWI,
                            question_type=None,
                            asking_again=False,
                            body=closing_reply,
                            is_reply=True,
                            closing=True,
                            thread_text=entry_text,
                            override_record=review_override,
                        )
                attached = _attachment_references.changes(
                    closing_reply, attachment_dir, saved=_attachments.paths(private_notes, path.name)
                )
                if attached is not None:
                    closing_attachments[path] = attached
        commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None] = (
            commit_values_by_path(paths, commit, local_worktree, discover=action == "adopt")
            if action in {"adopt", "reject"}
            else {path: None for path in paths}
        )
        if inbox_with_commit is not None:
            inbox_with_commit.extend(
                _inbox_names_with_commit({path: _wi_entries.entry_state_of(path) for path in paths}, commit_values)
            )
        attachment_paths = _attachments.paths_for_removal(private_notes, paths) if action == "remove" else []
        returned = _returned_from_processing(action, {path: _wi_entries.entry_state_of(path) for path in paths})
        with contextlib.ExitStack() as attachment_stack:
            for path, attached in closing_attachments.items():
                attachment_stack.enter_context(attached.applied(private_notes, path.name))
            claims = _apply_transition(
                private_notes,
                paths,
                exclusive=exclusive,
                action=action,
                now=now,
                note=note,
                commit_values=commit_values,
                local_worktree=local_worktree,
                cooldown=cooldown,
                answer_notes=answer_notes,
                lease=(lease or _lease.acquire(now)) if action == "start-processing" else None,
                actor_is_agent=actor_is_agent,
                closing_reply=closing_reply,
                closing_review=closing_review,
                handoff=handoff,
                next_step=next_step,
                unassigned=unassigned,
            )
        for path in attachment_paths:
            wi_save.remove(path)
        message = _transition_commit_message("unassign" if unassigned else action, len(paths), note)
        changed = restoration.changes((*paths, *attachment_paths))
        for attached in closing_attachments.values():
            changed += attached.relative_paths(private_notes)
        if exclusive:
            mutation.commit(message, changed, exclusive_claim=True, claims=claims)
        elif lease_check is not None and not mutation.skip_push:
            mutation.commit_guarded(message, changed, lease_check)
        else:
            mutation.commit(message, changed)
    if not unassigned and not handoff:
        _record_lane_returns(returned)
    return [path.name for path in paths]


def apply_bulk_transition(
    notes: pathlib.Path,
    candidates: list[_wi_entries.EntryRecord],
    *,
    action: str,
    target_repo: typing.Iterable[str],
    now: datetime.datetime,
    note: str | None,
    commit: str | list[str] | None,
    cooldown: Cooldown | None,
    local_worktree: pathlib.Path | None,
    skip_push: bool,
    inbox_with_commit: list[str],
    lease: _lease.Owner | None = None,
    actor_is_agent: bool = False,
    answer_dispositions: str | None = None,
    user_instruction: bool = False,
    next_step: str | None = None,
) -> list[str]:
    cooldown = cooldown or Cooldown()
    paths = [entry[0] for entry in candidates]
    names = [path.name for path, _, _, state, _ in candidates if state in {WI_STATE_ADOPTED, WI_STATE_REJECTED}]
    with restore.restored(notes, names) as restoration:
        _preflight.reject_agent_hold(paths, action=action, actor_is_agent=actor_is_agent, user_instruction=user_instruction)
        _preflight.validate_transition_targets(
            paths,
            action=action,
            target_repo=target_repo,
            expected_content=None,
            cooldown=cooldown,
            force=True,
        )
        commit_values = commit_values_by_path(paths, commit, local_worktree, discover=action == "adopt")
        answer_notes = _preflight.answer_disposition_notes(
            paths, action=action, actor_is_agent=actor_is_agent, raw=answer_dispositions
        )
        inbox_with_commit.extend(_inbox_names_with_commit({entry[0]: entry[3] for entry in candidates}, commit_values))
        lease_check = _lease.guard(notes, paths, claiming=action == "start-processing") if actor_is_agent else None
        claims = _apply_transition(
            notes,
            paths,
            exclusive=action == "start-processing",
            action=action,
            now=now,
            lease=(lease or _lease.acquire(now)) if action == "start-processing" else None,
            note=note,
            commit_values=commit_values,
            local_worktree=local_worktree,
            cooldown=cooldown,
            answer_notes=answer_notes,
            actor_is_agent=actor_is_agent,
            next_step=next_step,
        )
        message = _transition_commit_message(action, len(paths), note)
        changed = restoration.changes(paths)
        if action == "start-processing":
            _wi_sync.commit_and_push(notes, message, changed, skip_push=skip_push, exclusive_claim=True, claims=claims)
        elif lease_check is not None and not skip_push:
            _wi_sync.commit_guarded(notes, message, changed, lease_check)
        else:
            _wi_sync.commit_and_push(notes, message, changed, skip_push=skip_push)
    _record_lane_returns(_returned_from_processing(action, {entry[0]: entry[3] for entry in candidates}))
    return [path.name for path in paths]
