from __future__ import annotations

import contextlib
import datetime
import pathlib
import typing

from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import effect_check as _effect_check
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    WI_COOLDOWN_REASON_KEY,
    WI_HOLD_RECORD_KEY,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
)
from agent_toolkit._atk.wi.entries import CommitMetadata
from agent_toolkit._atk.wi.mutations import transition_preflight as _preflight
from agent_toolkit._atk.wi.mutations.targets import (
    atomic_write_text,
    commit_values_by_path,
)
lazy from agent_toolkit._atk.wi import revision as _revision


def _update_transition_metadata(
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    cooldown_days: int | None,
    cooldown_reason: str | None,
) -> None:
    if action not in {"start-processing", "return-to-inbox"}:
        return
    for path in paths:
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        if parsed is None:
            continue
        data, body = parsed
        if action == "return-to-inbox" and cooldown_days is not None:
            deadline = now.astimezone(datetime.UTC) + datetime.timedelta(days=cooldown_days)
            data.pop(WI_COOLDOWN_REASON_KEY, None)
            data.pop("cooldown_until", None)
            data["cooldown_until"] = deadline.isoformat()
            data[WI_COOLDOWN_REASON_KEY] = cooldown_reason
        else:
            data.pop("cooldown_until", None)
        updated = _frontmatter.serialize_frontmatter(data, body)
        if updated != text:
            atomic_write_text(path, updated)


def _apply_transition(
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    note: str | None,
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
    cooldown_days: int | None,
    effect_check: str | None,
    effect_check_reason: str | None,
    answer_notes: dict[pathlib.Path, str],
    lease: _lease.Lease | None,
    cooldown_reason: str | None = None,
    hold_reason: str | None = None,
) -> None:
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
            path.unlink()
        return
    tracked_awis = {
        path
        for path in paths
        if effect_check is not None
        and action == "adopt"
        and commit_values[path]
        and _wi_entries.entry_type_of(path, path.read_text(encoding="utf-8")) == WI_TYPE_AWI
    }
    _effect_check.validate_adoption_effect(effect_check, effect_check_reason)
    _update_transition_metadata(paths, action=action, now=now, cooldown_days=cooldown_days, cooldown_reason=cooldown_reason)
    held = _waits.hold_record(now, hold_reason) if action == "hold" else None
    for path in paths:
        if action in {"adopt", "reject"}:
            _wi_entries.stamp_result(
                path,
                outcome=destination_name,
                now=now,
                commit=commit_values[path],
                note="\n- ".join(value for value in (note, answer_notes.get(path)) if value) or None,
                effect_check=effect_check if path in tracked_awis else None,
                effect_check_reason=effect_check_reason.strip() if path in tracked_awis and effect_check_reason else None,
            )
        parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        data, body = parsed
        if action in {"return-to-inbox", "hold"} and _wi_entries.entry_state_of(path) in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            body = _wi_entries.without_last_result_section(body)
        data["state"] = destination_name
        if held is not None:
            data[WI_HOLD_RECORD_KEY] = held
        if lease is not None:
            data[_lease.KEY] = lease.to_frontmatter()
        if path in tracked_awis:
            data["effect_check"] = effect_check
        atomic_write_text(path, _frontmatter.serialize_frontmatter(data, body))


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
        "hold": f"chore: hold {count} {item_word}",
        "unhold": f"chore: unhold {count} {item_word}",
        "adopt": f"chore: process {count} {item_word} (adopted)",
        "reject": f"chore: process {count} {item_word} (rejected)",
        "remove": f"chore: remove {count} {item_word}{note_suffix}",
    }[action]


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
    expected_revision: str | None = None,
    cooldown_days: int | None = None,
    local_worktree: pathlib.Path | None = None,
    skip_push: bool = False,
    actor_is_agent: bool = False,
    inbox_with_commit: list[str] | None = None,
    effect_check: str | None = None,
    effect_check_reason: str | None = None,
    lease: _lease.Lease | None = None,
    answer_dispositions: str | None = None,
    cooldown_reason: str | None = None,
    hold_reason: str | None = None,
) -> list[str]:
    _preflight.validate_transition_options(
        action,
        filenames,
        state=state,
        expected_content=expected_content,
        cooldown_days=cooldown_days,
    )
    cooldown_reason, hold_reason = _preflight.validate_wait_options(
        action, cooldown_days=cooldown_days, cooldown_reason=cooldown_reason, hold_reason=hold_reason
    )
    if expected_revision is not None and (
        action not in {"adopt", "reject"} or storage.local_only or skip_push or len(filenames) != 1
    ):
        raise ValueError("更新版の照合は同期を省略しない1件の採否で使用してください")
    inbox_dir = private_notes / WI_STATE_INBOX
    _wi_filenames.validate_filenames_only(filenames, inbox_dir)
    # ローカル保存は上流の着手し直しを確かめずに保存するため、リースのある項目は同期して変える。  # pyfltr: allow-comment
    synchronous = actor_is_agent and action != "start-processing" and not skip_push and _lease.leased(private_notes, filenames)
    with (
        _wi_sync.local_save(False) if synchronous else contextlib.nullcontext(),
        storage.mutation(private_notes, push_pending=True, skip_push=skip_push) as mutation,
    ):
        missing_is_conflict = action == "remove" and expected_content is not None
        paths = _preflight.resolve_transition_paths(
            private_notes,
            action,
            filenames,
            state,
            missing_is_conflict=missing_is_conflict,
            actor_is_agent=actor_is_agent,
        )
        _preflight.validate_transition_targets(
            paths,
            action=action,
            target_repo=target_repo,
            expected_content=expected_content,
            cooldown_days=cooldown_days,
            force=force,
        )
        if expected_revision is not None:
            _wi_sync.ensure_guarded_update_clean(private_notes)
            _revision.verify(private_notes, paths[0], expected_revision)
        lease_check = _lease.guard(private_notes, paths) if actor_is_agent and action != "start-processing" else None
        answer_notes = _preflight.answer_disposition_notes(
            paths, action=action, actor_is_agent=actor_is_agent, raw=answer_dispositions
        )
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
        originals = _wi_sync.claim_snapshot(private_notes, paths) if action == "start-processing" else None
        _apply_transition(
            paths,
            action=action,
            now=now,
            note=note,
            commit_values=commit_values,
            cooldown_days=cooldown_days,
            effect_check=effect_check,
            effect_check_reason=effect_check_reason,
            answer_notes=answer_notes,
            lease=(lease or _lease.acquire(now)) if action == "start-processing" else None,
            cooldown_reason=cooldown_reason,
            hold_reason=hold_reason,
        )
        for path in attachment_paths:
            path.unlink()
        message = _transition_commit_message(action, len(paths), note)
        changed = [str(path.relative_to(private_notes)) for path in (*paths, *attachment_paths)]
        if action == "start-processing":
            mutation.commit(message, changed, exclusive_claim=True, claim_originals=originals)
        elif (expected_revision is not None or lease_check is not None) and not mutation.skip_push:

            def verify_upstream() -> None:
                if expected_revision is not None:
                    _revision.verify(private_notes, paths[0], expected_revision, upstream=True)
                if lease_check is not None:
                    lease_check()

            mutation.commit_guarded(message, changed, verify_upstream)
        else:
            mutation.commit(message, changed)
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
    cooldown_days: int | None,
    local_worktree: pathlib.Path | None,
    skip_push: bool,
    inbox_with_commit: list[str],
    effect_check: str | None,
    effect_check_reason: str | None,
    lease: _lease.Lease | None = None,
    actor_is_agent: bool = False,
    answer_dispositions: str | None = None,
    cooldown_reason: str | None = None,
    hold_reason: str | None = None,
) -> list[str]:
    cooldown_reason, hold_reason = _preflight.validate_wait_options(
        action, cooldown_days=cooldown_days, cooldown_reason=cooldown_reason, hold_reason=hold_reason
    )
    paths = [entry[0] for entry in candidates]
    _preflight.validate_transition_targets(
        paths,
        action=action,
        target_repo=target_repo,
        expected_content=None,
        cooldown_days=cooldown_days,
        force=True,
    )
    commit_values = commit_values_by_path(paths, commit, local_worktree, discover=action == "adopt")
    answer_notes = _preflight.answer_disposition_notes(
        paths, action=action, actor_is_agent=actor_is_agent, raw=answer_dispositions
    )
    inbox_with_commit.extend(_inbox_names_with_commit({entry[0]: entry[3] for entry in candidates}, commit_values))
    lease_check = _lease.guard(notes, paths) if actor_is_agent and action != "start-processing" else None
    originals = _wi_sync.claim_snapshot(notes, paths) if action == "start-processing" else None
    _apply_transition(
        paths,
        action=action,
        now=now,
        lease=(lease or _lease.acquire(now)) if action == "start-processing" else None,
        note=note,
        commit_values=commit_values,
        cooldown_days=cooldown_days,
        effect_check=effect_check,
        effect_check_reason=effect_check_reason,
        answer_notes=answer_notes,
        cooldown_reason=cooldown_reason,
        hold_reason=hold_reason,
    )
    message = _transition_commit_message(action, len(paths), note)
    changed = [str(path.relative_to(notes)) for path in paths]
    if lease_check is not None and not skip_push:
        _wi_sync.commit_guarded(notes, message, changed, lease_check)
    else:
        _wi_sync.commit_and_push(
            notes,
            message,
            changed,
            skip_push=skip_push,
            exclusive_claim=action == "start-processing",
            claim_originals=originals,
        )
    return [path.name for path in paths]
