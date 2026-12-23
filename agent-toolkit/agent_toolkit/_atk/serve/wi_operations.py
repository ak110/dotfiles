"""WI画面の一覧・詳細・変更をprivate-notesの同期ファイル操作として提供する`Operations`と、その表示用の整形。"""

import collections.abc
import datetime
import os
import pathlib
import shlex
import subprocess
import threading
import typing

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.serve.wi_presentation import _ENTRY_STATES as _ENTRY_STATES
from agent_toolkit._atk.serve.wi_presentation import MARKDOWN as MARKDOWN
from agent_toolkit._atk.serve.wi_presentation import PERIOD_WEEKS as PERIOD_WEEKS
from agent_toolkit._atk.serve.wi_presentation import BatchResult as BatchResult
from agent_toolkit._atk.serve.wi_presentation import Detail as Detail
from agent_toolkit._atk.serve.wi_presentation import JsonObject as JsonObject
from agent_toolkit._atk.serve.wi_presentation import ListEntry as ListEntry
from agent_toolkit._atk.serve.wi_presentation import NotificationEntry as NotificationEntry
from agent_toolkit._atk.serve.wi_presentation import QueueRow as QueueRow
from agent_toolkit._atk.serve.wi_presentation import WebApiInputError as WebApiInputError
from agent_toolkit._atk.serve.wi_presentation import _awaiting_observation as _awaiting_observation
from agent_toolkit._atk.serve.wi_presentation import _branch_field as _branch_field
from agent_toolkit._atk.serve.wi_presentation import _cooling_down as _cooling_down
from agent_toolkit._atk.serve.wi_presentation import _created_at as _created_at
from agent_toolkit._atk.serve.wi_presentation import _Entry as _Entry
from agent_toolkit._atk.serve.wi_presentation import _entry as _entry
from agent_toolkit._atk.serve.wi_presentation import _json_compatible, read_detail
from agent_toolkit._atk.serve.wi_presentation import _json_compatible_mapping_entries as _json_compatible_mapping_entries
from agent_toolkit._atk.serve.wi_presentation import _notification_fields as _notification_fields
from agent_toolkit._atk.serve.wi_presentation import _OwnedEntry as _OwnedEntry
from agent_toolkit._atk.serve.wi_presentation import _question_metadata as _question_metadata
from agent_toolkit._atk.serve.wi_presentation import _render_body as _render_body
from agent_toolkit._atk.serve.wi_presentation import _render_frontmatter_table as _render_frontmatter_table
from agent_toolkit._atk.serve.wi_presentation import _target_branch as _target_branch
from agent_toolkit._atk.serve.wi_presentation import _terminal_processing_time as _terminal_processing_time
from agent_toolkit._atk.serve.wi_presentation import _uwi_answer as _uwi_answer
from agent_toolkit._atk.serve.wi_presentation import _without_source_frontmatter as _without_source_frontmatter
from agent_toolkit._atk.wi import add as awi_add
from agent_toolkit._atk.wi import attachments, frontmatter
from agent_toolkit._atk.wi import background_sync as wi_background_sync
from agent_toolkit._atk.wi import batch as awi_batch
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import deferred_merge as wi_deferred_merge
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import lease_owner as wi_lease_owner
from agent_toolkit._atk.wi import mutations as awi_mutations
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import repo as awi_repo
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi import user_comment as user_comment_mutations
from agent_toolkit._atk.wi import uwi as uwi_mutations
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as wi_uwi_thread
from agent_toolkit._atk.wi import web_input as wi_web_input
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._atk.wi.mutations.priority import set_priority
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import remote as _git_remote
lazy from agent_toolkit._atk.wi import listing as wi_listing
lazy from agent_toolkit._atk.wi import listing_candidates

_WEB_LOCK_TIMEOUT = 30.0
"""画面の操作（変更・明示的な同期）がprivate-notesのロックを待つ上限秒数。

定期同期のfetch・pushや他の`atk`プロセスが保持する区間は、低速な環境では数秒から十数秒に及ぶ。
待機を短くすると、競合しただけの保存が「別の操作が進行中です」で失敗するため長めに取る。
"""


_RECENT_REPO_RETENTION = datetime.timedelta(days=7)
"""状態を省略した対象リポジトリの候補へ、処理済みの終了エントリを含める期間。"""


_PROCESSED_TIME_CLOCK_MARGIN = datetime.timedelta(days=1)


_PROCESSED_AT_KEY = "terminal_processing_time"


_LIST_ENTRY_KEY = "list_entry"


EDIT_CONFLICT_MESSAGE = "編集中に他プロセスが対象を変更しました"

_WINDOWS = os.name == "nt"
"""案内するコマンドをWindowsのコマンドライン規則で引用するか。"""


def _display_order(item: _Entry) -> tuple[int, str]:
    """新しい順の一覧で、終わっていないhighを先頭、lowを末尾に置く。  pyfltr: allow-comment"""
    priority = item.get("priority")
    if priority == "high" and item["state"] in wi_constants.WI_ACTIVE_STATES:
        return 2, str(item["filename"])
    return 0 if priority == "low" else 1, str(item["filename"])


def _git_status_command(repository: pathlib.Path) -> str:
    argv = ["git", "-C", str(repository), "status"]
    return subprocess.list2cmdline(argv) if _WINDOWS else shlex.join(argv)


class SyncIncompleteError(Exception):
    pass


def saved_commit_failure_message(root: pathlib.Path, operation: str) -> str:
    """書き込み後のcommit失敗に対して、操作別の保存状態と復旧手順を返す。"""
    if operation == "remove":
        saved = "このホストでは削除済み"
    elif operation in {"entries", "batch"}:
        saved = "このホストには登録済みです。再登録すると重複します"
    else:
        saved = "変更はこのホストのファイルへ保存済み"
    return (
        f"{saved}。commitに失敗したため他ホストへは反映していない。"
        f"`{_git_status_command(root.resolve())}`で差分を確認し、"
        "失敗原因を解消してから`atk wi commit`でcommitとpushを完了してください。"
    )


def git_failure_next_action(root: pathlib.Path) -> str:
    """原因を一意に判別できないGitコマンドの失敗に対して、画面のユーザーが行う確認と再試行の操作を返す。

    CLI向けの原因分類（`git_sync`）は受信側をエージェントとする案内のため転用せず、
    保存先で実行できる確認と、画面から行える再試行を示す。
    """
    return (
        f"WIを保存しているホストで`{_git_status_command(root.resolve())}`を実行して保存リポジトリの状態を確認し、"
        "原因を解消してからWI画面の「今すぐ同期」で再試行する。"
        "解決できない場合は、表示内容・対象・確認結果をdotfilesの作者へ報告する"
    )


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


def queue_row(row: entry_index.IndexedEntry, ready: collections.abc.Collection[str]) -> QueueRow:
    """`status`と`snapshot`が積み残しを同じ行から数えるため1か所に置く。  pyfltr: allow-comment"""
    return {
        "filename": row.path.name,
        "kind": row.kind or "unknown",
        "state": row.state,
        "ready": row.path.name in ready,
        "merge_branch": bool(row.metadata.get("merge_branch")),
        "depends_on": row.metadata.get("depends_on"),
        "cooldown_until": row.metadata.get("cooldown_until"),
        "in_process_loop": row.state == wi_constants.WI_STATE_PROCESSING and wi_lease_owner.held_by_process_loop(row.metadata),
        "observation_only": frontmatter.is_observation(row.metadata) or wi_deferred_merge.observation_only(row.text),
        "answered": wi_uwi_scan.is_uwi_answered(row.text)
        if row.kind == wi_constants.WI_TYPE_UWI and not wi_uwi_scan.is_report(row.text)
        else None,
    }


def state_counts(rows: list[ListEntry]) -> dict[str, int]:
    """終わっていないWIを、処理中・未着手（今すぐ始められる）・待ちのどれか1つにだけ数える。

    ユーザーの対応を待つ未回答のUWIと、ユーザーが止めた保留は数えない。
    待ちの判定は行の`blocked`と、先行と一緒に始められる`startable_together`、公開担当だけが扱える区分に合わせる。

    pyfltr: allow-comment
    """
    counts = {"unstarted": 0, "waiting": 0, "processing": 0}
    for row in rows:
        if row["kind"] == "uwi" and row.get("answered") is not True:
            continue
        if row["state"] == "processing":
            counts["processing"] += 1
        elif row["state"] == "inbox" and row["kind"] in {"awi", "uwi"}:
            waiting = (row["blocked"] and not row["startable_together"]) or row["division"] == listing_candidates.PUBLISHER_WAIT
            counts["waiting" if waiting else "unstarted"] += 1
    return counts


class Operations:
    """同期ファイル操作をWeb API向けに提供する。"""

    def __init__(self, private_notes: pathlib.Path, *, index_cache_path: pathlib.Path | None = None) -> None:
        self.private_notes = private_notes
        self._storage = wi_sync.Storage(local_only=True, lock_timeout=_WEB_LOCK_TIMEOUT)
        self._entry_index = entry_index.EntryIndex(private_notes, cache_path=index_cache_path)

    def reference_names(self) -> list[str]:
        return sorted({path.name for path in iter_entry_paths(self.private_notes) if not DATED_NAME.fullmatch(path.name)})

    def _entries(self, filters: dict[str, str]) -> tuple[list[ListEntry], list[dict[str, str]]]:
        result: list[ListEntry] = []
        # 所有者の判定はプロセスと登録簿の観測で変わるため、項目のキャッシュに含めず照会ごとに出す。  # pyfltr: allow-comment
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
        snapshot = wi_readiness.snapshot_from_index(scanned, resolver_cache=resolver_cache) if needs_readiness else ()
        readiness = (
            wi_readiness.calculate_readiness(
                self.private_notes,
                _git_remote.canonical_repo(target_repo_filter, resolver_cache) if target_repo_filter else None,
                snapshot=snapshot,
                branch_settings=branch_registry,
                target_branch=target_branch_filter,
                resolver_cache=resolver_cache,
            )
            if needs_readiness
            else wi_readiness.ReadinessResult()
        )
        ready = set(readiness.ready)
        division_of = self._divisions(snapshot, branch_registry) if needs_readiness else {}

        def matches(name: str, state: str, kind: str | None, metadata: JsonObject) -> bool:
            if state not in selected_states:
                return False
            # 閉じたUWIは、ユーザーが未確認の返事を持つものだけを判断待ちに出す。  pyfltr: allow-comment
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
                and wi_filters.source_matches_any(
                    wi_filters.normalized_source(metadata.get("source")), filters.get("source") or None
                )
                and (
                    target_branch_filter is None
                    or _target_branch(metadata, item_target_repo, branch_registry) == target_branch_filter
                )
                and (answered_filter == "all" or kind == wi_constants.WI_TYPE_UWI)
            )

        selected = [row for row in scanned if matches(row.path.name, row.state, row.kind, row.metadata)]
        # 未確認の返事を持つUWIは退避しないため、判断待ちでは台帳を読まない。  pyfltr: allow-comment
        records = {} if waiting else self._entry_index.archived_records(selected_states, scanned)
        selected.extend(
            self._entry_index.archived_entries(
                {
                    name: record
                    for name, record in records.items()
                    if matches(name, record.metadata["state"], record.metadata["type"], record.metadata)
                }
            )
        )
        for indexed in selected:
            if not wi_filters.answered_matches(indexed.kind, indexed.text, answered_filter):
                continue
            metadata = indexed.metadata
            source = _json_compatible(metadata.get("source"))
            item_target_repo = _json_compatible(metadata.get("target_repo"))
            item_branch = _target_branch(metadata, item_target_repo, branch_registry)
            if query_terms:
                search_values = (
                    indexed.text_folded,
                    indexed.path.name.casefold(),
                    str(item_target_repo or "").casefold(),
                    str(source or "").casefold(),
                )
                if not all(any(term in value for value in search_values) for term in query_terms):
                    continue

            entry = _cached_entry(indexed)
            if filters.get("view") == "normal" and entry["awaiting_observation"] is True:
                continue
            # 判断待ちは回答を待つUWIと、ユーザーが確認するまで残す報告・返事を出す。  pyfltr: allow-comment
            if waiting and entry["answered"] is None and not entry["report"]:
                continue

            processable = indexed.state in wi_constants.WI_PROCESSABLE_STATES
            answered = indexed.kind != wi_constants.WI_TYPE_UWI or wi_uwi_scan.is_uwi_answered(indexed.text)
            filename = indexed.path.name
            reason = readiness.blocked_reasons.get(filename) if processable and answered else None
            repo_id = short_name = None
            if repo_names and isinstance(item_target_repo, str) and item_target_repo:
                repo_id = _git_remote.canonical_repo(item_target_repo, resolver_cache)
                short_name = repo_names.get(repo_id or item_target_repo)
            result.append(
                {
                    **entry,
                    **self._notice_path(indexed),
                    **({"target_repo_name": short_name} if short_name else {}),
                    **({"target_repo_id": repo_id} if repo_id and repo_id != item_target_repo else {}),
                    "ready": processable and filename in ready,
                    "division": division_of.get(filename),
                    "blocked": reason is not None or (processable and answered and filename in readiness.unconfirmed_branches),
                    "blocked_reason": reason,
                    "startable_together": reason is not None and filename in readiness.startable_together,
                    "waiting_for_answer": reason is not None and filename in readiness.unanswered_uwi_waits,
                    "owner": owners.describe(filename, metadata) if indexed.state == wi_constants.WI_STATE_PROCESSING else None,
                    **_branch_field(item_branch),
                }
            )
        if waiting:
            return sorted(result, key=lambda item: str(item["filename"])), warnings
        return sorted(result, key=_display_order, reverse=True), warnings

    def _notice_path(self, indexed: entry_index.IndexedEntry) -> _NoticePath:
        if indexed.kind != wi_constants.WI_TYPE_UWI:
            return {}
        return {"notice_path": indexed.path.relative_to(self.private_notes).as_posix()}

    def _divisions(self, snapshot: tuple[wi_entries.EntryRecord, ...], branch_registry: wi_branches.Registry) -> dict[str, str]:
        """登録した対象ごとの区分。一覧の件数は区分を数えるだけにし、同じ条件をここで組み立てない。  pyfltr: allow-comment"""
        from agent_toolkit._atk.loop import runner, selection  # noqa: PLC0415

        here = selection.observer(runner.root())
        scopes = listing_candidates.configured_repo_snapshot(
            self.private_notes, entries=snapshot, branch_settings=branch_registry, partial_results=True
        )
        return {
            name: division for scope in scopes if scope.problem is None for name, division in here.divisions(scope).of.items()
        }

    def scan_entries(self) -> tuple[list[entry_index.IndexedEntry], list[dict[str, str]]]:
        return self._entry_index.scan(wi_constants.WI_STATES)

    def process_loop_queue(self) -> tuple[list[QueueRow], list[dict[str, str]]]:
        entries, warnings = self._entry_index.scan(wi_constants.WI_STATES)
        resolver_cache: dict[str, str | None] = {}
        snapshot = wi_readiness.snapshot_from_index(entries, resolver_cache=resolver_cache)
        readiness = wi_readiness.calculate_readiness(
            self.private_notes,
            None,
            snapshot=snapshot,
            branch_settings=wi_branches.registry(),
            resolver_cache=resolver_cache,
        )
        ready = listing_candidates.selection_names(snapshot, readiness)
        return [queue_row(row, ready) for row in entries if row.state in wi_constants.WI_ACTIVE_STATES], warnings

    def entries_with_warnings(
        self,
        filters: dict[str, str],
    ) -> tuple[list[ListEntry], list[dict[str, str]]]:
        return self._entries(filters)

    def notification_entries(self) -> tuple[list[NotificationEntry], list[dict[str, str]]]:
        """数秒ごとに呼ばれるため、一覧と違い、着手できるかを計算しない。  pyfltr: allow-comment"""
        scanned, warnings = self._entry_index.scan(wi_constants.WI_STATES)
        entries: list[NotificationEntry] = sorted(
            ({**_cached_entry(row), **self._notice_path(row)} for row in scanned if row.state in wi_constants.WI_ACTIVE_STATES),
            key=_display_order,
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

    def _entry_file(self, filename: str) -> pathlib.Path | None:
        dated = unique_dated_entry_path(self.private_notes, filename)
        if dated is not None:
            return dated
        return next((candidate for candidate in iter_entry_paths(self.private_notes) if candidate.name == filename), None)

    def track_index_changes(self) -> collections.abc.Callable[[], None]:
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
        """未送信commitをpushし、リポジトリを明示的に同期する。

        ユーザーの操作によって呼ばれるため、直近のpullからの経過時間によらず毎回実行する。
        """
        return wi_sync.synchronize(self.private_notes, lock_timeout=_WEB_LOCK_TIMEOUT)

    def background_sync(self, begin: collections.abc.Callable[[], bool]) -> bool | None:
        """CLIと同じ裏の同期を実行し、既に稼働中の場合はその周期を見送る。  pyfltr: allow-comment"""
        if not begin():
            return None
        result = wi_background_sync.run(self.private_notes)
        if result is False:
            status = wi_background_sync.read_status(self.private_notes)
            if status.get("state") in {"failed", "recovery-required", "retry-pending"}:
                raise ValueError(status.get("reason") or "private-notesの同期を完了できない")
        return result

    def branch_registry(self) -> dict[str, JsonObject]:
        return {
            repo_id: {"branches": list(settings.branches), "default_branch": settings.default_branch}
            for repo_id, settings in wi_branches.registry().items()
        }

    def repository_short_names(self) -> dict[str, str]:
        return self.repository_choices()[1]

    def repository_choices(self) -> tuple[list[str], dict[str, str]]:
        try:
            repositories = config_settings.repository_settings(check_paths=False, read_only=True)
        except OSError, UnicodeError, ValueError, ActionableError:
            return [], {}
        return sorted(repositories), {
            repo_id: short_name
            for repo_id, item in repositories.items()
            if isinstance(short_name := item.get("short_name"), str) and short_name
        }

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
        for indexed in indexed_entries:
            if status == "active" and indexed.state not in wi_constants.WI_ACTIVE_STATES:
                if datetime.datetime.fromisoformat(indexed.updated_at) < cutoff - _PROCESSED_TIME_CLOCK_MARGIN:
                    continue
                if _PROCESSED_AT_KEY not in indexed.derived:
                    indexed.derived[_PROCESSED_AT_KEY] = _terminal_processing_time(indexed.text)
                processed_at = indexed.derived[_PROCESSED_AT_KEY]
                if processed_at is None or not cutoff <= processed_at <= current_time:
                    continue
            target_repo = indexed.metadata.get("target_repo")
            if isinstance(target_repo, str) and target_repo:
                canonical_target_repo = _git_remote.canonical_repo(target_repo, resolver_cache)

                found.add(canonical_target_repo if canonical_target_repo is not None else target_repo)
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
                check_layout=False,
                attachment_changes=attachment_changes,
            )
        except SystemExit as error:
            raise WebApiInputError("指定したエントリを操作できません") from error

    def set_priority(self, state: str, filename: str, priority: str, expected_content: str) -> bool:
        return set_priority(self.private_notes, state, filename, priority, expected_content, storage=self._storage)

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
        if metadata.get("source") is None:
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
        resolved_target_repo: str | None = None
        if target_repo is not None:
            try:
                resolved_target_repo = awi_repo.resolve_repo_id(target_repo)
            except SystemExit as error:
                raise WebApiInputError("target_repoを解決できません") from error
        return awi_add.add_entries(
            self.private_notes,
            messages=[_without_source_frontmatter(message) for message in messages],
            target_repo=resolved_target_repo,
            source=None,
            now=datetime.datetime.now(),
            entry_type=entry_type,
            scope=scope,
            question_type=question_type,
            choices=",".join(choices) if choices else None,
            storage=self._storage,
            target_branch=target_branch,
            confirm_plan=confirm_plan,
            resolve_draft_links=False,
            attachment_changes=attachment_changes,
        )

    def add_batch(self, text: str) -> BatchResult:
        """`atk wi show --all`の出力形式のテキストからエントリを一括で取り込む。

        原文保持の契約はCLIと共通の`batch.add_batch_entries`が担う。
        """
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
        )

    def confirm_reply(self, filename: str, expected_content: str) -> bool:
        return uwi_mutations.confirm_reply(
            self.private_notes, filename=filename, expected_content=expected_content, storage=self._storage
        )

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

    def commit(self) -> bool:
        return awi_mutations.commit_entries(self.private_notes, lock_timeout=_WEB_LOCK_TIMEOUT).changed
