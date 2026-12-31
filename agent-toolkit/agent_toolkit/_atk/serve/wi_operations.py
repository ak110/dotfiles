import collections.abc
import datetime
import itertools
import math
import os
import pathlib
import shlex
import subprocess
import threading
import typing

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import queue_progress
from agent_toolkit._atk.serve.wi_presentation import _ENTRY_STATES as _ENTRY_STATES
from agent_toolkit._atk.serve.wi_presentation import MARKDOWN as MARKDOWN
from agent_toolkit._atk.serve.wi_presentation import PERIOD_WEEKS as PERIOD_WEEKS
from agent_toolkit._atk.serve.wi_presentation import BatchResult as BatchResult
from agent_toolkit._atk.serve.wi_presentation import Detail as Detail
from agent_toolkit._atk.serve.wi_presentation import JsonObject as JsonObject
from agent_toolkit._atk.serve.wi_presentation import ListEntry as ListEntry
from agent_toolkit._atk.serve.wi_presentation import NotificationEntry as NotificationEntry
from agent_toolkit._atk.serve.wi_presentation import WebApiInputError as WebApiInputError
from agent_toolkit._atk.serve.wi_presentation import _branch_field as _branch_field
from agent_toolkit._atk.serve.wi_presentation import _cooling_down as _cooling_down
from agent_toolkit._atk.serve.wi_presentation import _created_at as _created_at
from agent_toolkit._atk.serve.wi_presentation import _Entry as _Entry
from agent_toolkit._atk.serve.wi_presentation import _entry as _entry
from agent_toolkit._atk.serve.wi_presentation import _json_compatible, read_detail
from agent_toolkit._atk.serve.wi_presentation import _without_source_frontmatter as _without_source_frontmatter
from agent_toolkit._atk.serve.wi_presentation import render_content as render_content
from agent_toolkit._atk.wi import add as awi_add
from agent_toolkit._atk.wi import add_drafts, attachments, entry_index, frontmatter
from agent_toolkit._atk.wi import background_sync as wi_background_sync
from agent_toolkit._atk.wi import batch as awi_batch
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import mutations as awi_mutations
from agent_toolkit._atk.wi import rating as wi_rating
from agent_toolkit._atk.wi import repo as awi_repo
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi import user_comment as user_comment_mutations
from agent_toolkit._atk.wi import uwi as uwi_mutations
from agent_toolkit._atk.wi import uwi_thread as wi_uwi_thread
from agent_toolkit._atk.wi import web_input as wi_web_input
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._atk.wi.mutations import awi_settings
from agent_toolkit._common import wi_archive
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import remote as _git_remote
lazy from agent_toolkit._atk.wi import listing as wi_listing

_WEB_LOCK_TIMEOUT = 30.0
"""定期同期のフェッチ・プッシュや他の`atk`プロセスが保持する区間は、低速な環境では数秒から十数秒に及ぶ。
待機を短くすると、競合しただけの保存が「別の操作が進行中です」で失敗するため長めに取る。
pyfltr: allow-comment(判断の理由)
"""


_RECENT_REPO_RETENTION = datetime.timedelta(days=7)


_PROCESSED_TIME_CLOCK_MARGIN = datetime.timedelta(days=1)


_PROCESSED_AT_KEY = "terminal_processing_time"


_LIST_ENTRY_KEY = "list_entry"


EDIT_CONFLICT_MESSAGE = "編集中に他プロセスが対象を変更しました"

_WINDOWS = os.name == "nt"

type _ReadArchived = collections.abc.Callable[[list[ListEntry | wi_archive.Record]], list[ListEntry]]


def _git_status_command(repository: pathlib.Path) -> str:
    argv = ["git", "-C", str(repository), "status"]
    return subprocess.list2cmdline(argv) if _WINDOWS else shlex.join(argv)


class EntryPage(typing.NamedTuple):
    entries: list[ListEntry]
    warnings: list[dict[str, str]]
    page: int
    page_count: int
    total_count: int
    state_counts: dict[str, int]


class SyncIncompleteError(Exception):
    pass


def saved_commit_failure_message(root: pathlib.Path, operation: str) -> str:
    if operation == "remove":
        saved = "このホストでは削除済み"
    elif operation in {"entries", "batch"}:
        saved = "このホストには登録済みです。再登録すると重複します"
    else:
        saved = "変更はこのホストのファイルへ保存済み"
    return (
        f"{saved}。コミットに失敗したため他ホストへは反映していない。"
        f"`{_git_status_command(root.resolve())}`で差分を確認し、"
        "失敗原因を解消してから`atk wi commit`でコミットとプッシュを完了してください。"
    )


def git_failure_next_action(root: pathlib.Path, host: str) -> str:
    """CLI向けの原因分類（`git_sync`）は受信側をエージェントとする案内のため転用せず、保存先で実行できる確認と、画面から
    行える再試行を示す。 pyfltr: allow-comment(判断の理由)
    """
    return f"{host}で`{_git_status_command(root.resolve())}`を実行して原因を直し、WI画面の「今すぐ同期」を押す"


class _NoticePath(typing.TypedDict, total=False):
    notice_path: str


def _cached_entry(indexed: entry_index.IndexedEntry) -> _Entry:
    key = (indexed.state, indexed.path.name, indexed.updated_at)
    cached: tuple[tuple[str, str, str], _Entry] | None = indexed.derived.get(_LIST_ENTRY_KEY)
    if cached is None or cached[0] != key:
        cached = (
            key,
            _entry(
                indexed.path,
                indexed.kind or "unknown",
                indexed.state,
                indexed.text,
                indexed.metadata,
                indexed.body,
                indexed.updated_at,
            ),
        )
        indexed.derived[_LIST_ENTRY_KEY] = cached
    return cached[1]


def _github_source(path: pathlib.Path) -> object:
    try:
        parsed = frontmatter.parse_frontmatter(frontmatter.decode_entry_text(path.read_bytes()))
    except OSError, UnicodeError:
        return None
    return parsed[0].get("github_source") if parsed is not None else None


class Operations:
    def __init__(self, private_notes: pathlib.Path, *, index_cache_path: pathlib.Path | None = None) -> None:
        self.private_notes = private_notes
        self._storage = wi_sync.Storage(local_only=True, lock_timeout=_WEB_LOCK_TIMEOUT)
        self._entry_index = entry_index.EntryIndex(private_notes, cache_path=index_cache_path)

    def reference_names(self) -> list[str]:
        return sorted({path.name for path in iter_entry_paths(self.private_notes) if not DATED_NAME.fullmatch(path.name)})

    def _entries(
        self, filters: dict[str, str]
    ) -> tuple[list[ListEntry | wi_archive.Record], list[dict[str, str]], _ReadArchived]:
        """Gitの履歴へ移したWIのうち、台帳だけで一致が決まる項目は、本文を読まずに台帳の記録のまま返す。
        pyfltr: allow-comment(判断の理由)
        """
        result: list[tuple[str, ListEntry | wi_archive.Record]] = []
        owners = wi_listing.OwnerView()
        waiting = filters.get("view") == "waiting"
        if waiting:
            filters = {key: value for key, value in filters.items() if key in {"view", "page", "target_repo"}}
            filters.update(type="uwi", status="all", period="all")
        kind_filter = filters.get("type", "all")
        status_filter = filters.get("status", "all")
        answered_filter = filters.get("answered", "all")
        plan_filter = filters.get("plan", "all")
        target_repo_filter = filters.get("target_repo")
        target_branch_filter = filters.get(wi_branches.KEY)
        query_terms = filters.get("q", "").casefold().split()
        period_weeks = PERIOD_WEEKS.get(filters.get("period", "all"))
        created_after = datetime.datetime.now() - datetime.timedelta(weeks=period_weeks) if period_weeks is not None else None
        now = datetime.datetime.now(datetime.UTC)
        states = wi_filters.resolve_states(status_filter)
        resolver_cache: dict[str, str | None] = {}
        target_repo_matcher = wi_filters.TargetRepoMatcher(target_repo_filter, resolver_cache=resolver_cache)
        selected_states = set(states)
        needs_readiness = not waiting and not selected_states.isdisjoint(wi_constants.WI_PROCESSABLE_STATES)
        scanned, warnings = self._entry_index.scan(wi_constants.WI_STATES if needs_readiness else selected_states)
        branch_registry = wi_branches.registry()
        repo_names = self.repository_short_names()
        queue = (
            queue_progress.observe(
                self.private_notes,
                scanned,
                branch_registry,
                target_repo=target_repo_filter,
                target_branch=target_branch_filter,
                resolver_cache=resolver_cache,
            )
            if needs_readiness
            else queue_progress.Queue()
        )

        def matches(name: str, state: str, kind: str | None, metadata: JsonObject) -> bool:
            if state not in selected_states:
                return False
            if waiting and state not in wi_constants.WI_ACTIVE_STATES and not wi_uwi_thread.has_unconfirmed_reply(metadata):
                return False
            if kind_filter not in ("all", kind):
                return False
            if created_after is not None:
                created_at = _created_at(name)

                if created_at is not None and created_at < created_after:
                    return False
            is_plan = kind == wi_constants.WI_TYPE_AWI and isinstance(metadata.get("plan_file"), str)
            if plan_filter != "all" and is_plan != (plan_filter == "plan"):
                return False
            merge_pending_filter = filters.get("merge_pending", "all")
            if merge_pending_filter != "all" and wi_filters.is_merge_pending(
                state, wi_filters.merge_branch(kind, metadata)
            ) != (merge_pending_filter == "yes"):
                return False
            priority_filter = filters.get("priority", "all")
            if priority_filter != "all" and (
                kind != wi_constants.WI_TYPE_AWI or wi_constants.priority_of(metadata) != priority_filter
            ):
                return False
            cooldown_filter = filters.get("cooldown", "all")
            if cooldown_filter != "all" and _cooling_down(kind, state, metadata, now) != (cooldown_filter == "yes"):
                return False
            item_target_repo = metadata.get("target_repo")
            return (
                target_repo_matcher.matches(item_target_repo)
                and wi_filters.source_matches_any(metadata.get("source"), filters.get("source") or None)
                and (
                    target_branch_filter is None
                    or wi_branches.target_branch(metadata, item_target_repo, branch_registry) == target_branch_filter
                )
                and (answered_filter == "all" or kind == wi_constants.WI_TYPE_UWI)
            )

        selected = [row for row in scanned if matches(row.path.name, row.state, row.kind, row.metadata)]
        records = {} if waiting else self._entry_index.archived_records(selected_states, scanned)
        body_needed: dict[str, wi_archive.Record] = {}
        for name, record in records.items():
            if not matches(name, record.metadata["state"], record.metadata["type"], record.metadata):
                continue
            if query_terms or (
                answered_filter != "all" and record.metadata.get("question_type") == wi_constants.QUESTION_TYPE_REPORT
            ):
                body_needed[name] = record
            elif answered_filter == "all" or record.answered == (answered_filter == "yes"):
                result.append((name, record))

        def listed(indexed: entry_index.IndexedEntry) -> ListEntry | None:
            if not wi_filters.answered_matches(indexed.kind, indexed.text, answered_filter):
                return None
            metadata = indexed.metadata
            source = _json_compatible(metadata.get("source"))
            item_target_repo = _json_compatible(metadata.get("target_repo"))
            item_branch = wi_branches.target_branch(metadata, item_target_repo, branch_registry)
            if query_terms:
                search_values = (
                    indexed.text_folded,
                    indexed.path.name.casefold(),
                    str(item_target_repo or "").casefold(),
                    str(source or "").casefold(),
                )
                if not all(any(term in value for value in search_values) for term in query_terms):
                    return None

            entry = _cached_entry(indexed)
            if filters.get("view") == "normal" and entry["awaiting_observation"] is True:
                return None
            if waiting and entry["answered"] is None and not entry["report"]:
                return None

            filename = indexed.path.name
            repo_id = short_name = None
            if repo_names and isinstance(item_target_repo, str) and item_target_repo:
                repo_id = _git_remote.canonical_repo(item_target_repo, resolver_cache)
                short_name = repo_names.get(repo_id or item_target_repo)
            return {
                **entry,
                **self._notice_path(indexed),
                **({"target_repo_name": short_name} if short_name else {}),
                **({"target_repo_id": repo_id} if repo_id and repo_id != item_target_repo else {}),
                **queue.of(indexed),
                "owner": owners.describe(filename, metadata) if indexed.state == wi_constants.WI_STATE_PROCESSING else None,
                **_branch_field(item_branch),
            }

        def read_archived(rows: list[ListEntry | wi_archive.Record]) -> list[ListEntry]:
            wanted = {pathlib.PurePosixPath(row.path).name: row for row in rows if isinstance(row, wi_archive.Record)}
            read = {indexed.path.name: listed(indexed) for indexed in self._entry_index.archived_entries(wanted)}
            found = [read[pathlib.PurePosixPath(row.path).name] if isinstance(row, wi_archive.Record) else row for row in rows]
            return [row for row in found if row is not None]

        for indexed in itertools.chain(selected, self._entry_index.archived_entries(body_needed)):
            if (row := listed(indexed)) is not None:
                result.append((indexed.path.name, row))
        result.sort(key=lambda item: item[0], reverse=not waiting)
        return [row for _name, row in result], warnings, read_archived

    def _notice_path(self, indexed: entry_index.IndexedEntry) -> _NoticePath:
        if indexed.kind != wi_constants.WI_TYPE_UWI:
            return {}
        return {"notice_path": indexed.path.relative_to(self.private_notes).as_posix()}

    def scan_entries(self) -> tuple[list[entry_index.IndexedEntry], list[dict[str, str]]]:
        return self._entry_index.scan(wi_constants.WI_STATES)

    def entries_with_warnings(
        self,
        filters: dict[str, str],
    ) -> tuple[list[ListEntry], list[dict[str, str]]]:
        rows, warnings, read_archived = self._entries(filters)
        return read_archived(rows), warnings

    def entry_page(self, filters: dict[str, str], page: int, page_size: int) -> EntryPage:
        rows, warnings, read_archived = self._entries(filters)
        page_count = max(1, math.ceil(len(rows) / page_size))
        page = min(page, page_count)
        # Gitの履歴へ移すのは処理を終えたWIだけなので、状態ごとの件数には数えない。 pyfltr: allow-comment(判断の理由)
        counts = queue_progress.state_counts(row for row in rows if not isinstance(row, wi_archive.Record))
        shown = read_archived(rows[(page - 1) * page_size : page * page_size])
        return EntryPage(shown, warnings, page, page_count, len(rows), counts)

    def notification_entries(self) -> tuple[list[NotificationEntry], list[dict[str, str]]]:
        scanned, warnings = self._entry_index.scan(wi_constants.WI_STATES)
        entries: list[NotificationEntry] = sorted(
            ({**_cached_entry(row), **self._notice_path(row)} for row in scanned if row.state in wi_constants.WI_ACTIVE_STATES),
            key=lambda item: str(item["filename"]),
            reverse=True,
        )
        warnings = [
            {**warning, "notice_path": pathlib.Path(warning["path"]).relative_to(self.private_notes).as_posix()}
            if "unreadable_directory" not in warning
            else warning
            for warning in warnings
        ]
        return entries, warnings

    def detail(self, state: str, filename: str) -> Detail:
        if state not in _ENTRY_STATES:
            raise WebApiInputError("stateが不正です")
        normalized = wi_web_input.validate_filename(filename, self.private_notes).name
        path = self._entry_file(normalized)
        return read_detail(self.private_notes, path, filename, normalized)

    def saved_detail(self, saved: uwi_mutations.SavedAnswer) -> Detail:
        assert saved.path is not None
        return read_detail(self.private_notes, saved.path, saved.path.name, saved.path.name, saved.text)

    def _entry_file(self, filename: str) -> pathlib.Path | None:
        dated = unique_dated_entry_path(self.private_notes, filename)
        if dated is not None:
            return dated
        return next((candidate for candidate in iter_entry_paths(self.private_notes) if candidate.name == filename), None)

    def track_index_changes(self) -> collections.abc.Callable[[tuple[pathlib.Path, ...]], None]:
        self._entry_index.enable_change_tracking()
        return self._entry_index.mark_changed

    def warm_index(self, stop: threading.Event | None = None) -> None:
        self._entry_index.scan(wi_constants.WI_STATES, stop=stop)

    def preload_entry_texts(self, stop: threading.Event | None = None) -> None:
        entries, _warnings = self._entry_index.scan(wi_constants.WI_STATES, stop=stop)
        for entry in entries:
            if stop is not None and stop.is_set():
                return
            _ = entry.text_folded

    def sync(self) -> bool:
        return wi_sync.synchronize(self.private_notes, lock_timeout=_WEB_LOCK_TIMEOUT)

    def background_sync(self, stop: threading.Event, *, archive: bool = False) -> bool | None:
        return wi_background_sync.follow_upstream(self.private_notes, stop, archive=archive)

    def branch_registry(self) -> dict[str, JsonObject]:
        return {
            repo_id: {"branches": list(settings.branches), "default_branch": settings.default_branch}
            for repo_id, settings in wi_branches.registry().items()
        }

    def repository_short_names(self) -> dict[str, str]:
        return self.repository_choices()[1]

    def repository_choices(self) -> tuple[list[str], dict[str, str]]:
        return config_settings.repository_choices()

    def target_repos(self, status: str = "active", *, now: datetime.datetime | None = None) -> list[str]:
        found: set[str] = set()
        resolver_cache: dict[str, str | None] = {}
        indexed_entries, _warnings = self._entry_index.scan(
            wi_constants.WI_STATES if status == "active" else wi_filters.resolve_states(status)
        )
        current_time = (now or datetime.datetime.now(datetime.UTC)).astimezone(datetime.UTC)
        cutoff = current_time - _RECENT_REPO_RETENTION
        records = self._entry_index.archived_records(set(wi_filters.resolve_states(status)), indexed_entries)
        for record in records.values():
            repo = record.metadata["target_repo"]
            if repo:
                found.add(_git_remote.canonical_repo(repo, resolver_cache) or repo)
        for indexed in sorted(indexed_entries, key=lambda entry: entry.state not in wi_constants.WI_ACTIVE_STATES):
            target_repo = indexed.metadata.get("target_repo")
            if not isinstance(target_repo, str) or not target_repo:
                continue
            name = _git_remote.canonical_repo(target_repo, resolver_cache) or target_repo
            if name in found:
                continue
            if status == "active" and indexed.state not in wi_constants.WI_ACTIVE_STATES:
                if datetime.datetime.fromisoformat(indexed.updated_at) < cutoff - _PROCESSED_TIME_CLOCK_MARGIN:
                    continue
                if _PROCESSED_AT_KEY not in indexed.derived:
                    indexed.derived[_PROCESSED_AT_KEY] = (
                        wi_filters.adopted_timestamp(indexed.metadata)
                        if wi_filters.records_adoption(indexed.metadata, indexed.state, indexed.kind)
                        else wi_filters.closed_timestamp(indexed.text, indexed.state, indexed.kind)
                    )
                processed_at = indexed.derived[_PROCESSED_AT_KEY]
                if processed_at is None or not cutoff <= processed_at <= current_time:
                    continue
            found.add(name)
        return sorted(found)

    def edit(
        self,
        state: str,
        filename: str,
        content: str,
        expected_content: str | None = None,
        attachment_changes: attachments.Changes | None = None,
    ) -> bool:
        try:
            return awi_mutations.edit_entry_content(
                self.private_notes,
                state=state,
                filename=filename,
                content=content,
                storage=self._storage,
                expected_content=expected_content,
                allow_terminal=True,
                draft=None,
                attachment_changes=attachment_changes,
            )
        except SystemExit as error:
            raise WebApiInputError("指定したエントリを操作できません") from error

    def change_settings(self, state: str, filename: str, changes: awi_settings.Changes, expected_content: str) -> bool:
        return awi_settings.change(self.private_notes, state, filename, changes, expected_content, storage=self._storage)

    def user_comment(self, state: str, filename: str, comment: str, expected_content: str) -> bool:
        if state not in {wi_constants.WI_STATE_INBOX, wi_constants.WI_STATE_HOLD}:
            raise WebApiInputError("ユーザーコメントを編集できる状態はinboxまたはholdだけです")
        if not isinstance(comment, str):
            raise WebApiInputError("commentは文字列で指定してください")
        if not isinstance(expected_content, str) or not expected_content.strip():
            raise WebApiInputError("expected_contentは空でない文字列で指定してください")

        parsed = frontmatter.parse_frontmatter(expected_content)
        if parsed is None:
            raise WebApiInputError("frontmatterを解析できません")
        metadata, _body = parsed
        kind = wi_constants.normalized_wi_type(metadata.get("type"))
        if kind == wi_constants.WI_TYPE_UWI:
            raise WebApiInputError("UWIにはユーザーコメントを保存できません。質問に答えるには回答欄を使ってください")
        if kind != wi_constants.WI_TYPE_AWI:
            raise WebApiInputError("ユーザーコメントはAWIにだけ保存できます。一覧から対象のAWIを開いてください")
        if wi_filters.normalized_source(metadata.get("source")) is None:
            raise WebApiInputError(
                "sourceが未設定のAWIにはユーザーコメントを保存できません。追記するには詳細画面で本文を編集してください"
            )
        try:
            updated = user_comment_mutations.update_user_comment(expected_content, comment)
        except user_comment_mutations.UserCommentError as error:
            raise WebApiInputError(str(error)) from error
        try:
            return awi_mutations.edit_entry_content(
                self.private_notes,
                state=state,
                filename=filename,
                content=updated,
                storage=self._storage,
                expected_content=expected_content,
                check_request_body=False,
                draft=None,
            )
        except SystemExit as error:
            raise WebApiInputError("指定したエントリを操作できません") from error

    def add(
        self,
        messages: list[str],
        *,
        entry_type: str,
        target_repo: str | None,
        scope: str | None = None,
        question_type: str | None = None,
        choices: list[str] | None = None,
        target_branch: str | None = None,
        confirm_plan: bool = False,
        attachment_changes: attachments.Changes | None = None,
    ) -> list[str]:
        if entry_type not in wi_constants.WI_TYPES:
            raise WebApiInputError("typeが不正です")
        if entry_type == wi_constants.WI_TYPE_AWI and (scope or question_type or choices):
            raise WebApiInputError(f"scope・question_type・choicesはtype={wi_constants.WI_TYPE_UWI}でのみ指定できます")
        if entry_type != wi_constants.WI_TYPE_AWI and confirm_plan:
            raise WebApiInputError(f"confirm_planはtype={wi_constants.WI_TYPE_AWI}でのみ指定できます")
        if entry_type == wi_constants.WI_TYPE_UWI:
            if question_type not in wi_constants.NEW_QUESTION_TYPES:
                raise WebApiInputError(
                    f"UWIの回答形式が不正か未指定です: {question_type}。"
                    "選択肢形式（choice）、はい／いいえ（yes-no）、事後承認（post-approval）を指定してください"
                )
            if question_type != "choice" and choices is not None:
                raise WebApiInputError("choicesはchoice形式でのみ指定できます")
        resolved_target_repo = awi_repo.resolve_repo_id_or_raise(target_repo) if target_repo is not None else None
        return awi_add.add_entries(
            self.private_notes,
            messages=[_without_source_frontmatter(message) for message in messages],
            target_repo=resolved_target_repo,
            source=None,
            now=datetime.datetime.now(),
            entry_type=entry_type,
            scope=scope,
            question_type=question_type,
            choices=choices or None,
            storage=self._storage,
            target_branch=target_branch,
            confirm_plan=confirm_plan,
            resolve_draft_links=False,
            attachment_changes=attachment_changes,
            allow_undecided=True,
        )

    def add_batch(self, text: str) -> BatchResult:
        mapping, skipped, warnings = awi_batch.add_batch_entries(
            self.private_notes,
            texts=[text],
            now=datetime.datetime.now(),
            storage=self._storage,
        )
        return {
            "filenames": [saved for _original, saved in mapping],
            "mapping": dict(mapping),
            "skipped": skipped,
            "warnings": warnings,
        }

    def answer_uwi(
        self,
        filename: str,
        answer: str,
        expected_content: str | None = None,
        state: str | None = None,
        *,
        edit_latest: bool = True,
        attachment_changes: attachments.Changes | None = None,
        new_post_id: str | None = None,
        saved: uwi_mutations.SavedAnswer | None = None,
    ) -> bool:
        return uwi_mutations.answer_uwi(
            self.private_notes,
            filename=filename,
            answer=answer,
            state=state,
            storage=self._storage,
            expected_content=expected_content,
            allow_clear=True,
            edit_latest=edit_latest,
            attachment_changes=attachment_changes,
            new_post_id=new_post_id,
            saved=saved,
        )

    def commit_saved(self, *, filename: str | None = None, proposal: str | None = None) -> None:
        """保存の後のコミットに失敗した項目を、書き直さずにコミットする。済んでいれば何もしない。 pyfltr: allow-comment(判断の理由)"""
        with self._storage.mutation(self.private_notes) as mutation:
            if proposal is not None:
                filename = add_drafts.registered_filename(self.private_notes, proposal, reject_duplicates=False)
            path = self._entry_file(filename) if filename is not None else None
            if path is None:
                return
            paths = [path.relative_to(self.private_notes).as_posix()]
            if (source := _github_source(path)) is not None:
                # GitHubの報告を承認する回答は、同じ報告を元にしたAWIも作る。 pyfltr: allow-comment(判断の理由)
                staged = _git_command.output(["diff", "--cached", "--name-only", "-z"], self.private_notes).split("\0")
                paths += [
                    name
                    for name in staged
                    if DATED_NAME.fullmatch(pathlib.PurePath(name).name) and _github_source(self.private_notes / name) == source
                ]
            mutation.commit("chore: commit saved mail item", paths)

    def confirm_reply(self, filename: str, expected_content: str) -> bool:
        return uwi_mutations.confirm_reply(
            self.private_notes, filename=filename, expected_content=expected_content, storage=self._storage
        )

    def rate(self, filename: str, rating: str | None, saved: uwi_mutations.SavedAnswer) -> bool:
        return wi_rating.rate(self.private_notes, filename, rating, storage=self._storage, saved=saved)

    def transition(
        self,
        action: str,
        filenames: list[str],
        *,
        note: str | None = None,
        commit: str | None = None,
        target_repo: str | None = None,
        force: bool = False,
        state: str | None = None,
        expected_content: str | None = None,
    ) -> list[str]:
        try:
            return awi_mutations.transition_entries(
                self.private_notes,
                action=action,
                filenames=filenames,
                now=datetime.datetime.now(),
                note=note,
                commit=commit,
                target_repo=target_repo,
                storage=self._storage,
                force=force,
                state=state,
                expected_content=expected_content,
            )
        except SystemExit as error:
            raise WebApiInputError("指定したエントリを操作できません") from error
