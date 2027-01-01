import contextlib
import datetime
import json
import os
import pathlib
from collections.abc import Callable, Generator, Iterable
from typing import NamedTuple

from agent_toolkit._atk import git_sync as _git_sync
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import run_skill_isolation, run_skill_state
from agent_toolkit._atk.wi import add_drafts as _add_drafts
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import defect_origin, high_reason, origins, prevention, related_questions
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_body as _uwi
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.add_reports import (
    check_run_report_sync,
    has_committed_run_report,
    print_deferral_candidates,
    print_draft_openings,
    report_dry_run_result,
    saving_dry_run_output,
)
from agent_toolkit._atk.wi.add_validation import (
    _RESERVED_FRONTMATTER_KEYS,
    _parse_leading_frontmatter,
    _target_repo_error,
    _validate_add_entries,
    body_is_effectively_empty,
    item_source,
    normalize_choices,
    normalize_cooldown_until,
    parse_entry_message,
)
from agent_toolkit._atk.wi.constants import (
    CONFIRM_PLAN_KEY,
    DETAILED_KEY,
    QUESTION_TYPE_CHOICE,
    QUESTION_TYPE_REPORT,
    UNDECIDED_REPO,
    WI_COOLDOWN_REASON_KEY,
    WI_COOLDOWN_RECHECK_KEY,
    WI_PRIORITY_KEY,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_UPSTREAM_RELEASES_KEY,
)
from agent_toolkit._atk.wi.repo import resolve_add_target, resolve_head_commit, resolve_repo_id_or_raise
from agent_toolkit._atk.wi.web_input import MissingTargetRepoError, WebInputError
from agent_toolkit._common import body_match as _body_match
from agent_toolkit._common import display_time, markdown_headings, session_review, weekly_work
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common import uwi_watch as _uwi_watch
from agent_toolkit._common.delegated_session import resolve_conversation_session_id
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan.structure import REQUEST_H2_CAUSE
lazy from agent_toolkit._atk import research_sources

_WEEKLY_SLOT = weekly_work.SLOT_PATTERN
_AUTO_REPORT_MARK_DETAIL = "run_skill_report_auto"


class AddCommitError(WebInputError):
    def __init__(self, private_notes: pathlib.Path, paths: list[str]) -> None:
        targets = "、".join(f"`{path}`" for path in paths)
        super().__init__(
            f"Gitの著者設定を解決できず、ローカルコミットに失敗した。"
            f"作成済みのWIはステージ済みで、未コミット・未同期: {targets}",
            next_action=(
                f"`{private_notes}`でGitの著者設定を直し、`git status --short`で対象を確認して、"
                '`git commit -m "chore: save existing WI" -- <対象パス>`で上記の対象だけを確定する'
                "（重複登録を防ぐため再投入しない）。"
                "送信が認可済みで、他の変更や送信予定をまとめてもよいと確認した場合だけ、`atk wi commit`で同期する"
            ),
        )


def _active_batch() -> tuple[session_review.BatchWriter, session_review.ReviewBatch] | None:
    raw = os.environ.get(session_review.BATCH_ENV)
    if not raw:
        return None
    try:
        path = pathlib.Path(raw).resolve()
        if path.parent != (session_review.directory() / "runs").resolve():
            return None
        writer = session_review.BatchWriter(path)
        batch = writer.load()
    except OSError, ValueError:
        return None
    if batch.run_id != path.stem or batch.status not in {session_review.BatchStatus.RUNNING, session_review.BatchStatus.FAILED}:
        return None
    return writer, batch


@contextlib.contextmanager
def track_batch_report_save(
    private_notes: pathlib.Path,
    entry_type: str,
    source: str | None,
    parsed_messages: list[tuple[dict[str, object], str]],
    question_type: str | None = None,
) -> Generator[str | None]:
    active = None
    if entry_type == WI_TYPE_UWI:
        for data, body in parsed_messages:
            if (
                data.get("source", source) == "run-skill"
                and (
                    data.get("run_skill_report") == "true"
                    or needs_run_skill_report_mark(data, source=source, question_type=question_type, body=body)
                )
                and (active := _active_batch()) is not None
            ):
                break
    if active is None:
        yield
        return
    writer, batch = active
    details = {"notes": str(private_notes)}
    writer.record_report_step("save-start", {**details, "status": "attempted"})
    status = "failed"
    try:
        expected_notes = session_review.resolve_report_notes(batch.report_notes)
        if private_notes.resolve() != expected_notes.resolve():
            status = "wrong-destination"
            raise WebInputError(
                Check.MISTAKE.explain("振り返りの報告は起動元と同じprivate-notesへ保存する"),
                next_action="保存先の上書きを外し、振り返りバッチ内で保存し直す",
            )
        yield batch.run_id
        status = "returned"
    finally:
        writer.record_report_step("save-result", {**details, "status": status})


def item_scope(data: dict[str, object], scope: str | None) -> str | None:
    body_scope = data.get("scope")
    return scope if scope is not None else body_scope if isinstance(body_scope, str) else None


def _runs_for_one_report() -> bool:
    return bool(os.environ.get(session_review.BATCH_ENV)) or bool(
        os.environ.get(run_skill_state.RUN_ID_ENV) and os.environ.get(session_review.WEEKLY_SLOT_ENV)
    )


def resolve_run_skill_source(entry_type: str, source: str | None) -> str | None:
    if entry_type == WI_TYPE_UWI and (
        _runs_for_one_report()
        or (source in (None, "", "human", "user", "agent", "all") and os.environ.get(run_skill_state.RUN_ID_ENV))
    ):
        return "run-skill"
    return source


def _result_scope(data: dict[str, object], scope: str | None, *, source: str | None) -> str | None:
    explicit = item_scope(data, scope)
    if explicit is not None or not os.environ.get(run_skill_state.RUN_ID_ENV) or item_source(data, source) != "run-skill":
        return explicit
    return session_review.launched_scope()


def validate_report_destination(
    private_notes: pathlib.Path,
    reports: Iterable[tuple[object, object]],
    *,
    home: pathlib.Path | None = None,
) -> None:
    report_targets = [target for source, target in reports if source == "run-skill"]
    if not report_targets:
        return
    try:
        run_skill_isolation.report_destination(private_notes)
    except (OSError, ValueError) as error:
        raise WebInputError(
            Check.AUTHORITY.explain("観測用run-skillの報告先を確認できない"),
            next_action=for_error(error, hint="直した後は、元の実行から保存し直す"),
        ) from error
    for target in report_targets:
        if not isinstance(target, str):
            continue
        host = resolve_repo_id_or_raise(target).partition("/")[0].partition(":")[0].casefold().rstrip(".")
        if (host == "invalid" or host.endswith(".invalid")) and run_skill_isolation.same_queue(
            private_notes, _private_notes.implicit_private_notes(home)
        ):
            raise WebInputError(
                Check.AUTHORITY.explain(".invalid宛てのrun-skill報告は通常のprivate-notesへ保存できない"),
                next_action="観測用run-skillを別のローカルGitキューで実行して報告を保存する",
            )


def needs_run_skill_report_mark(
    data: dict[str, object], *, source: str | None, question_type: str | None, body: str = ""
) -> bool:
    kind = question_type if question_type is not None else data.get("question_type")
    return (
        "run_skill_report" not in data
        and (bool(os.environ.get(run_skill_state.RUN_ID_ENV)) or _active_batch() is not None)
        and item_source(data, source) == "run-skill"
        and _uwi.is_work_report(body, question_type=kind, metadata=data)
    )


def run_report_metadata(
    data: dict[str, object],
    *,
    question_type: str | None = None,
    new_report: bool = False,
    body: str = "",
) -> dict[str, object]:
    if new_report and needs_run_skill_report_mark(data, source=None, question_type=question_type, body=body):
        data = {**data, "run_skill_report": "true"}
    if (
        new_report
        and data.get("source") == "run-skill"
        and data.get("run_skill_report") == "true"
        and (active := _active_batch())
    ):
        return {**data, "run_skill_run_id": active[1].run_id}
    if data.get("run_skill_run_id"):
        return data
    run_id = os.environ.get(run_skill_state.RUN_ID_ENV)
    if not run_id:
        return data
    if data.get("run_skill_report") == "true":
        data = {**data, "run_skill_run_id": run_id}
    slot = os.environ.get(session_review.WEEKLY_SLOT_ENV, "")
    kind = question_type if question_type is not None else data.get("question_type")
    if (
        (match := _WEEKLY_SLOT.fullmatch(slot)) is not None
        and data.get("source") == "run-skill"
        and (data.get("run_skill_report") == "true" or kind == QUESTION_TYPE_REPORT)
    ):
        if match["work"] == "research" and (unread := research_sources.unread_sources(slot)):
            raise WebInputError(
                Check.MISTAKE.explain(
                    f"取得できた情報源が未読のまま残り、外部情報の調査の回を完了できない: {', '.join(unread)}"
                ),
                next_action=(
                    "残りを読んで評価し、`atk run-script research-sources -- --mark-read <source>...`で記録する。"
                    "試しても読めないものは`--mark-unreadable <source> <試した操作と結果>`で記録して報告にも書き、保存し直す"
                ),
            )
        data = {**data, "run_skill_run_id": run_id, "weekly_slot": slot}
    return data


def _saved_mismatch_next_action(filename: str) -> str:
    return f"保存は済んでいる。`atk wi show {filename}`で確認し、`atk wi edit {filename} --body-file <本文ファイル>`で直す"


def read_saved_entry_details(path: pathlib.Path, *, expected_body: str) -> dict[str, object | None]:
    saved_body = _frontmatter.decode_entry_text(path.read_bytes())
    parsed = _frontmatter.parse_frontmatter(saved_body)
    if parsed is None:
        raise WebInputError(
            f"保存済みエントリのfrontmatterを読み込めません: {path.name}", next_action=_saved_mismatch_next_action(path.name)
        )
    data, _body = parsed
    raw_dependencies = data.get("depends_on")
    depends_on = [value for value in raw_dependencies if isinstance(value, str)] if isinstance(raw_dependencies, list) else []
    if _body_match.verdict(expected_body, saved_body) != "一致":
        position = _body_match.first_difference(expected_body, saved_body)
        raise WebInputError(
            Check.DATA.explain(
                f"保存本文が送信元本文と一致しない: {path.name}\n"
                f"最初の差異: {position}文字目\n"
                f"送信元本文:\n{expected_body}\n"
                f"保存本文:\n{saved_body}"
            ),
            next_action=_saved_mismatch_next_action(path.name),
        )
    return {
        "target_repo": data.get("target_repo"),
        "missing_analysis": data.get("type") == WI_TYPE_AWI
        and not _frontmatter.has_merge_branch(data)
        and REQUEST_H2_CAUSE not in dict(markdown_headings.h2_section_bodies(_body)),
        **({_wi_branches.KEY: data[_wi_branches.KEY]} if _wi_branches.KEY in data else {}),
        "target_commit": data.get("target_commit"),
        "depends_on": depends_on,
        "cooldown_until": data.get("cooldown_until"),
        "cooldown_reason": data.get(WI_COOLDOWN_REASON_KEY),
        "cooldown_recheck": data.get(WI_COOLDOWN_RECHECK_KEY),
        WI_UPSTREAM_RELEASES_KEY: data.get(WI_UPSTREAM_RELEASES_KEY),
        "source": data.get("source"),
        "extra_frontmatter": {key: value for key, value in data.items() if key not in _RESERVED_FRONTMATTER_KEYS},
    }


def print_entry_details(details: dict[str, object | None]) -> None:
    for key in ("target_repo", "target_branch", "target_commit"):
        value = details.get(key)
        if key == "target_branch" and value is None:
            continue
        print(f"    {key}: {value if value is not None else 'なし'}")
    depends_on = details["depends_on"]
    rendered_dependencies = (
        "、".join(str(value) for value in depends_on) if isinstance(depends_on, (list, tuple)) and depends_on else "なし"
    )
    print(f"    depends_on: {rendered_dependencies}")
    cooldown_until = details.get("cooldown_until")
    print(f"    cooldown_until: {display_time.local_iso(cooldown_until) if isinstance(cooldown_until, str) else 'なし'}")
    basis = _waits.basis_line(details)
    if basis is not None:
        print(f"    {basis}")
    source = details["source"]
    print(f"    source: {source if source is not None else 'なし'}")
    extra_frontmatter = details["extra_frontmatter"]
    rendered_extra_frontmatter = (
        json.dumps(extra_frontmatter, ensure_ascii=False, default=str)
        if isinstance(extra_frontmatter, dict) and extra_frontmatter
        else "なし"
    )
    print(f"    extra_frontmatter: {rendered_extra_frontmatter}")
    if details.get(_AUTO_REPORT_MARK_DETAIL):
        print("    run_skill_report: 本文に無いため、run-skillの実行中の報告として自動で付けた")


def normalize_dependencies(values: list[str] | None, inbox_dir: pathlib.Path) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_wi_filenames.validate_filename(value, inbox_dir).name for value in (values or ())))


def missing_dependency_warnings(
    private_notes: pathlib.Path,
    inbox_dir: pathlib.Path,
    generated: list[str],
    dependencies: tuple[str, ...],
) -> list[str]:
    if not dependencies:
        return []
    return _wi_filenames.missing_dependency_warnings(
        [(filename, dependency) for filename in generated for dependency in dependencies],
        resolvable=_wi_filenames.existing_entry_filenames(private_notes),
        case_sensitive=_wi_filenames.is_case_sensitive(inbox_dir),
    )


def resolve_submitter_session() -> str | None:
    return resolve_conversation_session_id()


def add_entries_locked(
    private_notes: pathlib.Path,
    *,
    parsed_messages: list[tuple[dict[str, object], str]],
    target_repo: str | None,
    source: str | None,
    now: datetime.datetime,
    entry_type: str,
    scope: str | None,
    question_type: str | None,
    choices: tuple[str, ...] | None,
    target_commit: str | None = None,
    depends_on: tuple[str, ...] = (),
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
    submitter_session: str | None = None,
    item_branches: list[str | None] | None = None,
    target_commit_branch: str | None = None,
    initial_state: str = WI_STATE_INBOX,
    insertions: list[_add_drafts.Insertion] | None = None,
    detailed: bool = False,
    confirm_plan: bool = False,
    draft_namespace: str | None = None,
    dry_run: bool = False,
    auto_marked: set[str] | None = None,
    recheck: bool = False,
    wait_releases: tuple[str, ...] = (),
    owner: _lease.Owner | None = None,
    attachment_changes: _attachments.Changes | None = None,
) -> list[tuple[str, str]]:
    if attachment_changes is not None and len(parsed_messages) != 1:
        raise ValueError("添付は1件だけの追加に指定してください")
    effective_branches: list[str | None] = [None for _ in parsed_messages] if item_branches is None else item_branches
    timestamp = _wi_filenames.timestamp_prefix(now)
    counter = _wi_filenames.next_seq(private_notes, timestamp) if insertions is None else 0
    generated: list[tuple[str, str]] = []
    registered_retries = (
        _add_drafts.registered_retries(private_notes)
        if draft_namespace is not None
        and entry_type == WI_TYPE_AWI
        and any(_add_drafts.PROPOSAL_ID_KEY not in metadata for metadata, _ in parsed_messages)
        else {}
    )
    for index, ((frontmatter, body), item_branch) in enumerate(
        zip(
            parsed_messages,
            effective_branches,
            strict=True,
        )
    ):
        raw_target_repo = frontmatter.get("target_repo", target_repo)
        try:
            item_target_repo = (
                resolve_repo_id_or_raise(raw_target_repo, warn_non_origin=True)
                if isinstance(raw_target_repo, str)
                else target_repo
            )
        except WebInputError as error:
            raise _target_repo_error(raw_target_repo, error) from error
        effective_source = item_source(frontmatter, source)
        if insertions is not None:
            filename = insertions[index].filename
            item_dependencies = insertions[index].depends_on
        else:
            filename = f"{timestamp}-{counter:03d}.md"
            item_dependencies = depends_on
        frontmatter_data: dict[str, object] = {"target_repo": item_target_repo}
        if item_branch is not None:
            frontmatter_data[_wi_branches.KEY] = item_branch
        frontmatter_data.update(type=entry_type, state=initial_state)
        if owner is not None and initial_state == WI_STATE_PROCESSING:
            frontmatter_data[_lease.KEY] = owner.to_frontmatter()
        if (
            entry_type == WI_TYPE_AWI
            and target_commit is not None
            and item_target_repo == target_repo
            and item_branch == target_commit_branch
        ):
            frontmatter_data["target_commit"] = target_commit
        if effective_source:
            frontmatter_data["source"] = effective_source
        frontmatter_data.update((key, value) for key, value in frontmatter.items() if key not in _RESERVED_FRONTMATTER_KEYS)
        for key in (_add_drafts.FINGERPRINT, "github_source", "batch_run_ids"):
            if key in frontmatter:
                frontmatter_data[key] = frontmatter[key]
        effective_scope = item_scope(frontmatter, scope)
        if entry_type == WI_TYPE_UWI:
            effective_scope = _result_scope(frontmatter, scope, source=source)
            if auto_marked is not None and needs_run_skill_report_mark(
                frontmatter_data, source=None, question_type=question_type, body=body
            ):
                auto_marked.add(filename)
            frontmatter_data = run_report_metadata(frontmatter_data, question_type=question_type, new_report=True, body=body)
        if entry_type != WI_TYPE_AWI:
            if effective_scope:
                frontmatter_data["scope"] = effective_scope
            frontmatter_data["question_type"] = question_type
            if submitter_session is not None:
                frontmatter_data["submitter_session"] = submitter_session
            logical_body = body if body.startswith("\n") else f"\n{body}"
        else:
            logical_body = body if body.startswith("\n") else f"\n{body.rstrip()}\n"
            if item_dependencies:
                frontmatter_data["depends_on"] = list(item_dependencies)
            if cooldown_until is not None:
                frontmatter_data["cooldown_until"] = cooldown_until
                if cooldown_reason is not None:
                    frontmatter_data[WI_COOLDOWN_REASON_KEY] = cooldown_reason
            elif recheck:
                _waits.set_recheck(frontmatter_data, logical_body, filename, now)
            elif wait_releases:
                _waits.set_release_wait(frontmatter_data, wait_releases, logical_body, filename, now)
            if detailed:
                frontmatter_data[DETAILED_KEY] = True
            if confirm_plan:
                frontmatter_data[CONFIRM_PLAN_KEY] = True
            if draft_namespace is not None and _add_drafts.PROPOSAL_ID_KEY not in frontmatter_data:
                fingerprint = _add_drafts.retry_fingerprint(draft_namespace, frontmatter_data, logical_body)
                if (registered := registered_retries.get(fingerprint)) is not None:
                    _add_drafts.warn_already_registered(registered)
                    continue
                registered_retries[fingerprint] = filename
                frontmatter_data[_add_drafts.RETRY_FINGERPRINT] = fingerprint
        if dry_run:
            continue
        content = _frontmatter.normalize_newlines(_frontmatter.serialize_frontmatter(frontmatter_data, logical_body))
        path = _wi_entries.entry_path(private_notes, filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        if attachment_changes is None:
            _frontmatter.write_entry_text(path, content)
        else:
            with attachment_changes.applied(private_notes, filename):
                _frontmatter.write_entry_text(path, content)
        if entry_type != WI_TYPE_AWI and question_type != QUESTION_TYPE_REPORT:
            _uwi.warn_question_quality(filename, body)
        if entry_type == WI_TYPE_AWI:
            prevention.warn(filename, frontmatter_data, logical_body, starting=initial_state == WI_STATE_PROCESSING)
            defect_origin.warn(filename, frontmatter_data, logical_body)
            high_reason.warn(filename, frontmatter_data, logical_body)
        generated.append((filename, content))
        counter += 1
    return generated


class PreparedEntries(NamedTuple):
    source: str | None
    messages: list[tuple[dict[str, object], str]]
    target_repo: str | None
    cooldown_until: str | None
    item_branches: list[str | None]
    target_commit_branch: str | None


def prepare_entries(
    private_notes: pathlib.Path,
    *,
    messages: list[str],
    target_repo: str | None,
    source: str | None,
    now: datetime.datetime,
    entry_type: str,
    scope: str | None = None,
    question_type: str | None = None,
    choices: tuple[str, ...] | None = None,
    target_commit: str | None = None,
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
    target_branch: str | None = None,
    draft_basis: _add_drafts.DraftBasis | None = None,
    detailed: bool = False,
    confirm_plan: bool = False,
    agent_cli: bool = False,
    home: pathlib.Path | None = None,
    recheck: bool = False,
    wait_releases: tuple[str, ...] = (),
    draft_sources: list[str] | None = None,
    allow_undecided: bool = False,
    draft_namespace: str | None = None,
    initial_state: str = WI_STATE_INBOX,
    depends_on: tuple[str, ...] = (),
) -> PreparedEntries:
    """保存と`--dry-run`で同じ入力を同じ理由で断るため、保存先を変える前の検証を全てここで行う。
    pyfltr: allow-comment(判断の理由)
    """
    if confirm_plan and entry_type != WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain("confirm_planはAWIでのみ指定できます"), next_action="--confirm-planを外して再実行する"
        )
    if confirm_plan and detailed:
        raise WebInputError(
            Check.MISTAKE.explain("confirm_planはdetailedと併用できません"),
            next_action="--confirm-planと--detailedのどちらか一方だけを指定して再実行する",
        )
    dedicated = entry_type == WI_TYPE_UWI and _runs_for_one_report()
    source = resolve_run_skill_source(entry_type, source)
    parsed_messages, normalized_target_repo, normalized_cooldown = _validate_add_entries(
        messages=messages,
        target_repo=target_repo,
        entry_type=entry_type,
        question_type=question_type,
        choices=choices,
        scope=scope,
        target_commit=target_commit,
        source=source,
        cooldown_until=cooldown_until,
        cooldown_reason=cooldown_reason,
        agent_cli=agent_cli,
        recheck=recheck,
        wait_releases=wait_releases,
        detailed=detailed,
        draft_sources=draft_sources,
        now=now,
    )
    if not (allow_undecided and entry_type == WI_TYPE_AWI) and any(
        data.get("target_repo", normalized_target_repo) == UNDECIDED_REPO for data, _body in parsed_messages
    ):
        raise MissingTargetRepoError(
            Check.MISTAKE.explain("行き先が未定のまま追加できるのは、`atk serve`の画面から追加するAWIだけです"),
            next_action="`--target-repo`か各メッセージのfrontmatterで対象リポジトリを指定する",
        )
    if dedicated:
        for data, _body in parsed_messages:
            data.pop("source", None)
    if entry_type == WI_TYPE_UWI:
        validate_report_destination(
            private_notes,
            (
                (item_source(data, source), data.get("target_repo", normalized_target_repo))
                for data, body in parsed_messages
                if _uwi.is_report_entry(body, question_type=question_type, metadata=data)
            ),
            home=home,
        )
    item_branches, target_commit_branch = resolve_item_branches(parsed_messages, normalized_target_repo, target_branch)
    if draft_basis is not None:
        if target_commit != draft_basis.oid or normalized_target_repo != draft_basis.repo:
            raise WebInputError(
                Check.MISTAKE.explain("起草の基点が保存対象と一致しない"), next_action=_add_drafts.DRAFT_BASIS_NEXT
            )
        _add_drafts.ensure_destinations(draft_basis, parsed_messages, item_branches, target_commit_branch)
    if draft_namespace:
        for (data, _), branch in zip(parsed_messages, item_branches, strict=True):
            key = data.get(_add_drafts.KEY)
            if isinstance(key, str) and _add_drafts.PROPOSAL_ID_KEY not in data:
                options = {
                    "target_repo": data.get("target_repo", normalized_target_repo),
                    "target_branch": branch,
                    "type": entry_type,
                    "state": initial_state,
                    "source": item_source(data, source),
                    "scope": item_scope(data, scope),
                    "question_type": question_type,
                    "depends_on": list(depends_on),
                    "cooldown_until": normalized_cooldown,
                    "cooldown_reason": _waits.normalize_reason(cooldown_reason, option="--cooldown-reason"),
                    "recheck": recheck,
                    "wait_releases": list(wait_releases),
                    "detailed": detailed,
                    "confirm_plan": confirm_plan,
                }
                options.update({name: data[name] for name in ("kind", WI_PRIORITY_KEY, origins.KEY) if name in data})
                identity = _add_drafts.retry_fingerprint(draft_namespace, options, "")
                data[_add_drafts.PROPOSAL_ID_KEY] = f"{identity}/{key}"
    return PreparedEntries(
        source, parsed_messages, normalized_target_repo, normalized_cooldown, item_branches, target_commit_branch
    )


def add_entries(
    private_notes: pathlib.Path,
    *,
    messages: list[str],
    target_repo: str | None,
    source: str | None,
    now: datetime.datetime,
    entry_type: str = WI_TYPE_AWI,
    scope: str | None = None,
    question_type: str | None = None,
    choices: str | list[str] | None = None,
    target_commit: str | None = None,
    depends_on: tuple[str, ...] = (),
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    saved_details: dict[str, dict[str, object | None]] | None = None,
    submitter_session: str | None = None,
    target_branch: str | None = None,
    initial_state: str = WI_STATE_INBOX,
    draft_basis: _add_drafts.DraftBasis | None = None,
    draft_namespace: str | None = None,
    resolve_draft_links: bool = True,
    detailed: bool = False,
    confirm_plan: bool = False,
    agent_cli: bool = False,
    prepare_storage: Callable[[], pathlib.Path] | None = None,
    home: pathlib.Path | None = None,
    recheck: bool = False,
    wait_releases: tuple[str, ...] = (),
    owner: _lease.Owner | None = None,
    draft_sources: list[str] | None = None,
    diagnose_commit_identity: bool = False,
    attachment_changes: _attachments.Changes | None = None,
    allow_undecided: bool = False,
    distinct_from: tuple[str, ...] = (),
) -> list[str]:
    auto_marked: set[str] = set()
    normalized_choices = normalize_choices(choices)
    prepared = prepare_entries(
        private_notes,
        messages=messages,
        target_repo=target_repo,
        source=source,
        now=now,
        entry_type=entry_type,
        scope=scope,
        question_type=question_type,
        choices=normalized_choices,
        target_commit=target_commit,
        cooldown_until=cooldown_until,
        cooldown_reason=cooldown_reason,
        target_branch=target_branch,
        draft_basis=draft_basis,
        detailed=detailed,
        confirm_plan=confirm_plan,
        agent_cli=agent_cli,
        home=home,
        recheck=recheck,
        wait_releases=wait_releases,
        draft_sources=draft_sources,
        allow_undecided=allow_undecided,
        draft_namespace=draft_namespace if resolve_draft_links else None,
        initial_state=initial_state,
        depends_on=depends_on,
    )
    source, parsed_messages, normalized_target_repo, normalized_cooldown, item_branches, target_commit_branch = prepared
    if prepare_storage is not None:
        private_notes = prepare_storage()
    with (
        track_batch_report_save(private_notes, entry_type, source, parsed_messages, question_type),
        storage.mutation(private_notes) as mutation,
    ):
        if draft_basis is not None:
            draft_basis.verify(target_commit_branch, [body for _, body in parsed_messages])
        insertions = None
        if resolve_draft_links:
            insertions, _ = _add_drafts.prepare(
                private_notes,
                parsed_messages,
                entry_type=entry_type,
                timestamp=_wi_filenames.timestamp_prefix(now),
                depends_on=depends_on,
            )
            if not insertions:
                return []
            item_branches = [item_branches[item.position] for item in insertions]
            parsed_messages = [item.message for item in insertions]
        else:
            kept = _add_drafts.legacy_proposal_positions(private_notes, parsed_messages)
            if not kept:
                return []
            item_branches = [item_branches[index] for index in kept]
            parsed_messages = [parsed_messages[index] for index in kept]
        if entry_type == WI_TYPE_UWI and question_type == QUESTION_TYPE_CHOICE:
            related_questions.check(private_notes, parsed_messages, distinct_from=distinct_from)
        written = add_entries_locked(
            private_notes,
            parsed_messages=parsed_messages,
            target_repo=normalized_target_repo,
            source=source,
            now=now,
            entry_type=entry_type,
            scope=scope,
            question_type=question_type,
            choices=normalized_choices,
            target_commit=target_commit,
            depends_on=depends_on,
            cooldown_until=normalized_cooldown,
            cooldown_reason=_waits.normalize_reason(cooldown_reason, option="--cooldown-reason")
            if normalized_cooldown is not None
            else None,
            submitter_session=submitter_session,
            item_branches=item_branches,
            target_commit_branch=target_commit_branch,
            initial_state=initial_state,
            insertions=insertions,
            detailed=detailed,
            confirm_plan=confirm_plan,
            draft_namespace=draft_namespace if resolve_draft_links else None,
            auto_marked=auto_marked,
            recheck=recheck,
            wait_releases=wait_releases,
            owner=owner,
            attachment_changes=attachment_changes,
        )
        generated = [filename for filename, _content in written]
        if not generated:
            return []
        count = len(generated)
        rel_paths = [
            _wi_entries.entry_path(private_notes, filename).relative_to(private_notes).as_posix() for filename in generated
        ]
        if attachment_changes is not None:
            rel_paths += attachment_changes.relative_paths(private_notes)
        try:
            mutation.commit(
                f"chore: add {count} {entry_type} {'item' if count == 1 else 'items'}",
                rel_paths,
                diagnose_commit_identity=diagnose_commit_identity,
            )
        except _git_sync.CommitIdentityError:
            raise AddCommitError(private_notes, rel_paths) from None
        if saved_details is not None:
            saved_details.update(
                (
                    filename,
                    {
                        **read_saved_entry_details(_wi_entries.entry_path(private_notes, filename), expected_body=content),
                        _AUTO_REPORT_MARK_DETAIL: filename in auto_marked,
                    },
                )
                for filename, content in written
            )
    if submitter_session is not None and entry_type != WI_TYPE_AWI and not _uwi_watch.add(submitter_session, generated):
        _outcome.report_warning(
            f"回答の通知先を記録できなかった: {'、'.join(generated)}",
            next_action="回答の有無は`atk wi show <ファイル名>`で確かめる",
            source="wi-answer-watch",
        )
    return generated


def resolve_item_branches(
    parsed_messages: list[tuple[dict[str, object], str]],
    target_repo: str | None,
    target_branch: str | None,
) -> tuple[list[str | None], str | None]:
    branch_settings = _wi_branches.registry()
    commit_branch = (
        _wi_branches.resolve_for_save(target_repo, target_branch, branch_settings) if target_repo is not None else None
    )
    resolved: list[str | None] = []
    destinations: set[str | None] = set()
    for frontmatter, _body in parsed_messages:
        raw_target_repo = frontmatter.get("target_repo")
        item_repo = resolve_repo_id_or_raise(raw_target_repo) if isinstance(raw_target_repo, str) else target_repo
        raw_branch = frontmatter.get(_wi_branches.KEY)
        if raw_branch is not None and (not isinstance(raw_branch, str) or not raw_branch):
            raise WebInputError(
                Check.MISTAKE.explain("target_branchは空でない文字列で指定してください"),
                next_action="frontmatterのtarget_branchへ登録したブランチの名前を指定する",
            )
        requested = raw_branch if isinstance(raw_branch, str) else target_branch if item_repo == target_repo else None
        assert item_repo is not None
        resolved.append(_wi_branches.resolve_for_save(item_repo, requested, branch_settings))
        if item_repo == target_repo:
            destinations.add(resolved[-1])
    return resolved, destinations.pop() if len(destinations) == 1 else commit_branch


def read_body_files(paths: list[str], *, option: str = "--body-file") -> list[str]:
    bodies: list[str] = []
    for raw in paths:
        path = pathlib.Path(raw).expanduser()
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                bodies.append(stream.read())
        except OSError as error:
            raise WebInputError(
                f"{option}の読み込みに失敗しました: {raw}（{error}）",
                next_action=f"{option}のパスと読み取り権限を確認して再実行する",
            ) from error
        except UnicodeDecodeError as error:
            raise WebInputError(
                f"{option}をUTF-8として読めません: {raw}",
                next_action="本文ファイルをUTF-8で保存し直して再実行する",
            ) from error
    return bodies


__all__ = [
    "resolve_head_commit",
    "resolve_add_target",
    "parse_entry_message",
    "print_draft_openings",
    "saving_dry_run_output",
    "report_dry_run_result",
    "print_deferral_candidates",
    "_parse_leading_frontmatter",
    "body_is_effectively_empty",
    "check_run_report_sync",
    "has_committed_run_report",
    "normalize_cooldown_until",
]
