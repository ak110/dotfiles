from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import datetime
import pathlib
import time
import typing

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import restore
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    WI_MERGE_KEYS,
    WI_NEXT_STEP_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_OBSERVED_BY_KEY,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
)
from agent_toolkit._atk.wi.entries import CommitMetadata
from agent_toolkit._atk.wi.mutations import transition_preflight as _preflight
from agent_toolkit._atk.wi.mutations.targets import (
    atomic_write_text,
    changed_components,
    commit_values_by_path,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


@dataclasses.dataclass(frozen=True)
class Cooldown:
    """return-to-inboxで変える冷却期限。`until`は既知の時刻（正規化済み）、`recheck`は再確認、`clear`は解除。

    どれも指定しなければ保存済みの待ちを変えない。  pyfltr: allow-comment
    """

    until: str | None = None
    reason: str | None = None
    recheck: bool = False
    clear: bool = False

    @property
    def specified(self) -> bool:
        return self.until is not None or self.recheck or self.clear


def _update_transition_metadata(
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    cooldown: Cooldown,
    actor_is_agent: bool,
) -> None:
    """待ちは明示したときだけ変え、着手と差し戻しでは保つ。終了（採否）では役目を終えた待ちを外す。

    着手で待ちを外すと、本文だけ直して戻した項目が期限より前に選定へ戻り、再確認の回数も失うためである。
    着手した項目を既知の時刻の期限付きで戻す見送りを数え、採否とユーザーの差し戻し・保留解除で数え直す。
    pyfltr: allow-comment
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
        if action in {"adopt", "reject"} or (not actor_is_agent and not cooldown.recheck and cooldown.until is None):
            _waits.reset_deferrals(data)
        if action in {"adopt", "reject"} or cooldown.clear:
            _waits.clear_deadline(data)
        elif cooldown.recheck:
            _waits.set_recheck(data, body, path.name, now)
        elif cooldown.until is not None and cooldown.reason is not None:
            _waits.set_known_deadline(data, cooldown.until, cooldown.reason)
            if _wi_entries.entry_state_of(path, text) == WI_STATE_PROCESSING:
                _waits.count_deferral(data, path.name)
        updated = _frontmatter.serialize_frontmatter(data, body)
        if updated != text:
            updates[path] = updated
    for path, updated in updates.items():
        atomic_write_text(path, updated)


def _unchecked(private_notes: pathlib.Path, path: pathlib.Path) -> str | None:
    """元のAWIだけを読んだ人にも、確かめ終えていないと分かる文を返す。  pyfltr: allow-comment"""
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
    now: datetime.datetime,
    note: str | None,
    local_worktree: pathlib.Path | None,
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
    cooldown: Cooldown,
    answer_notes: dict[pathlib.Path, str],
    lease: _lease.Owner | None,
    actor_is_agent: bool,
    closing_reply: str | None = None,
    handoff: dict[str, tuple[str, str]] | None = None,
    next_step: str | None = None,
    unassigned: bool = False,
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
    if action == "adopt" and not actor_is_agent:
        _reject_report_with_pending_reply(paths)
    _update_transition_metadata(paths, action=action, now=now, cooldown=cooldown, actor_is_agent=actor_is_agent)
    for path in paths:
        if action in {"adopt", "reject"} and closing_reply is not None:
            _frontmatter.write_entry_text(
                path, _uwi_thread.add_closing_post(path.read_text(encoding="utf-8"), closing_reply, now=now)
            )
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
        parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        data, body = parsed
        if action in {"return-to-inbox", "hold"} and _wi_entries.entry_state_of(path) in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            body = _wi_entries.without_last_result_section(body)
            if _wi_entries.entry_state_of(path) == WI_STATE_ADOPTED:
                # 入った枝の指定を残すと、取り込む担当が、直していないWIをまた採用する。  # pyfltr: allow-comment
                for key in WI_MERGE_KEYS:
                    data.pop(key, None)
        if handoff and path.name in handoff:
            data["merge_branch"], result = handoff[path.name]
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
        elif action in {"adopt", "reject"} and _uwi_thread.leaves_user_post_unanswered(body):
            # 返事を書かずに閉じた時も、処理結果をユーザーが確かめるまで判断待ちに残す。  # pyfltr: allow-comment
            data["unconfirmed_reply"] = True
        if action == "adopt" and data.get("type") == "awi":
            data["adopted_at"] = now.astimezone().isoformat(timespec="seconds")
            data["adopted_components"] = changed_components(local_worktree, commit_values[path])
        else:
            data.pop("adopted_at", None)
            data.pop("adopted_components", None)
        if lease is not None:
            data.pop(_lease.LEGACY_KEY, None)
            data[_lease.KEY] = lease.to_frontmatter()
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
        "unassign": f"chore: unassign {count} {item_word}",
        "hold": f"chore: hold {count} {item_word}",
        "unhold": f"chore: unhold {count} {item_word}",
        "adopt": f"chore: process {count} {item_word} (adopted)",
        "reject": f"chore: process {count} {item_word} (rejected)",
        "remove": f"chore: remove {count} {item_word}{note_suffix}",
    }[action]


def _returned_from_processing(action: str, states: dict[pathlib.Path, str]) -> list[str]:
    """レーンからの返却に当たる差し戻し（processingからinbox）の項目名。再オープンは数えない。  pyfltr: allow-comment"""
    if action != "return-to-inbox":
        return []
    return [path.name for path, state in states.items() if state == WI_STATE_PROCESSING]


def _record_lane_returns(names: list[str]) -> None:
    """processingから差し戻したWIを、そのWIを割り当てたレーンの登録へ返却として残す。

    最終化したレーンを`atk lane delete`が強制なしで回収できるよう、返却をレーンの処置に数える根拠にする。
    CLI・Web・一括のどの差し戻しもここを通る。残せなくても差し戻しは成立しているため、警告だけを出す。 pyfltr: allow-comment
    """
    if not names:
        return
    from agent_toolkit._atk import lane_records  # noqa: PLC0415

    try:
        lane_records.record_returns(set(names), time.time())
    except (OSError, ValueError) as error:
        _outcome.report_warning(
            f"差し戻しは成立したが、レーンの登録へ返却として残せなかった（{', '.join(names)}: {error}）",
            next_action=(
                "そのWIを割り当てたレーンは`atk lane delete`で未処置として保持される。"
                "`atk lane list`で割当識別子を確かめ、レーンの成果が不要と確定したら"
                "`atk lane delete --lane <割当識別子> --discard`で回収する"
            ),
            source="lane-return-record",
        )


def _reject_report_with_pending_reply(paths: typing.Iterable[pathlib.Path]) -> None:
    """ユーザーの確認で、エージェントが未処理の返信を持つスレッド形式の報告を閉じさせない。

    閉じると返信がエージェントの処理候補から外れるため。エージェントが閉じる経路（`--reply`）は対象外。
    pyfltr: allow-comment
    """
    for path in paths:
        text = path.read_text(encoding="utf-8")
        body = _uwi_thread.body_of(text)
        thread = _uwi_thread.parse_or_none(body) if _uwi_thread.is_thread(body) else None
        if thread is None or not _uwi_scan.is_report(text) or not thread.pending_user_posts():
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
    unassigned: bool = False,
    handoff: dict[str, tuple[str, str]] | None = None,
    validate_start: collections.abc.Callable[[], bool] | None = None,
    next_step: str | None = None,
) -> list[str]:
    """項目の状態を移す。

    `closing_reply`は、閉じるスレッド形式のUWIへ残すユーザーへの最後の一言とする（adopt・rejectだけ）。
    `unassigned`は、担当が引き継ぐ前に割り当てをやめた差し戻しを表す。
    試して戻した項目として次の一手を求められないよう未記録の印を付けず、レーンの登録にも返却を残さない。
    pyfltr: allow-comment
    """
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
    # ローカル保存は上流の着手し直しを確かめずに保存するため、所有のある項目は同期して変える。  # pyfltr: allow-comment
    synchronous = actor_is_agent and not skip_push and _lease.leased(private_notes, filenames)
    with (
        _wi_sync.local_save(False) if synchronous else contextlib.nullcontext(),
        storage.mutation(private_notes, push_pending=True, skip_push=skip_push) as mutation,
        restore.restored(
            private_notes, filenames if state in {WI_STATE_ADOPTED, WI_STATE_REJECTED} or action == "remove" else ()
        ) as restoration,
    ):
        # 同期で所有や依存が変わった時は、待ちを無視して着手せず割り当てからやり直す。  # pyfltr: allow-comment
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
            # エージェントが削除できるprocessingは所有を持つ項目だけで、  # pyfltr: allow-comment
            # 解決の時点で確かめているため`--force`を求めない。  # pyfltr: allow-comment
            force=force or (actor_is_agent and action == "remove"),
        )
        if actor_is_agent and normalized_force_lease is not None:
            _outcome.report_warning(
                "自分が所有しないWIを拒否する検査（リース不一致）を--force-leaseにより飛ばした"
                f"（理由: {normalized_force_lease}）",
                next_action="飛ばした理由と、コマンド・所有の記録の不具合を報告に残し、必要なら再発防止のAWIを起票してください",
            )
            lease_check = None
        else:
            lease_check = _lease.guard(private_notes, paths, claiming=action == "start-processing") if actor_is_agent else None
        answer_notes = _preflight.answer_disposition_notes(
            paths, action=action, actor_is_agent=actor_is_agent, raw=answer_dispositions
        )
        if closing_reply is not None:
            for path in paths:
                _uwi_thread.add_closing_post(path.read_text(encoding="utf-8"), closing_reply)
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
        returned = _returned_from_processing(action, {path: _wi_entries.entry_state_of(path) for path in paths})
        _apply_transition(
            private_notes,
            paths,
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
            handoff=handoff,
            next_step=next_step,
            unassigned=unassigned,
        )
        for path in attachment_paths:
            path.unlink()
        message = _transition_commit_message("unassign" if unassigned else action, len(paths), note)
        changed = restoration.changes((*paths, *attachment_paths))
        if action == "start-processing":
            mutation.commit(message, changed, exclusive_claim=True, claim_originals=originals)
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
        originals = _wi_sync.claim_snapshot(notes, paths) if action == "start-processing" else None
        _apply_transition(
            notes,
            paths,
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
            _wi_sync.commit_and_push(
                notes, message, changed, skip_push=skip_push, exclusive_claim=True, claim_originals=originals
            )
        elif lease_check is not None and not skip_push:
            _wi_sync.commit_guarded(notes, message, changed, lease_check)
        else:
            _wi_sync.commit_and_push(notes, message, changed, skip_push=skip_push)
    _record_lane_returns(_returned_from_processing(action, {entry[0]: entry[3] for entry in candidates}))
    return [path.name for path in paths]
