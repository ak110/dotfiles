"""WI画面の一覧・詳細・変更をprivate-notesの同期ファイル操作として提供する`Operations`と、その表示用の整形。"""

import base64
import collections.abc
import datetime
import functools
import html
import json
import math
import os
import pathlib
import re
import shlex
import subprocess
import threading
import typing

import markdown_it
import mdit_py_plugins.footnote

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import entry_index, uwi_thread_view
from agent_toolkit._atk.wi import add as awi_add
from agent_toolkit._atk.wi import archive, frontmatter
from agent_toolkit._atk.wi import background_sync as wi_background_sync
from agent_toolkit._atk.wi import batch as awi_batch
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import mutations as awi_mutations
from agent_toolkit._atk.wi import observation_record as wi_observation_record
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import repo as awi_repo
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi import user_comment as user_comment_mutations
from agent_toolkit._atk.wi import uwi as uwi_mutations
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as wi_uwi_thread
from agent_toolkit._atk.wi import web_input as wi_web_input
from agent_toolkit._atk.wi.formatters import uwi_question_line
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths, unique_dated_entry_path
from agent_toolkit._atk.wi.mutations.when_idle import set_when_idle
from agent_toolkit._common import wi_archive
from agent_toolkit._common.markdown_headings import normalize_newlines, top_level_atx_headings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import remote as _git_remote
lazy from agent_toolkit._atk.wi import listing as wi_listing
lazy from agent_toolkit._atk.wi import listing_candidates

type JsonObject = dict[str, typing.Any]

_ENTRY_STATES = set(wi_constants.WI_STATES)


PERIOD_WEEKS = {"2w": 2, "4w": 4, "8w": 8}
"""一覧の期間の指定と週数。`all`は期間で限定しない。"""


_CREATED_AT_RE = re.compile(r"(\d{8}-\d{6})-")
"""WIファイル名の先頭にある作成日時。`atk wi add`がローカル時刻で付ける。"""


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


MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False}).use(mdit_py_plugins.footnote.footnote_plugin)


_WINDOWS = os.name == "nt"
"""案内するコマンドをWindowsのコマンドライン規則で引用するか。"""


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


class WebApiInputError(ValueError):
    pass


def _terminal_processing_time(text: str) -> datetime.datetime | None:
    lines = normalize_newlines(text).split("\n")
    headings = top_level_atx_headings(text, 2)
    matching = [index for index, (_, title) in enumerate(headings) if title == "処理結果"]
    if not matching:
        return None
    position = matching[-1]
    token = headings[position][0]
    assert token.map is not None
    following = headings[position + 1][0] if position + 1 < len(headings) else None
    end = following.map[0] if following is not None and following.map is not None else len(lines)
    prefix = "- 処理日時: "
    section = lines[token.map[1] : end]
    timestamps = [line.removeprefix(prefix) for line in section if line.startswith(prefix)]
    if len(timestamps) != 1:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(timestamps[0])
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.UTC)


def _without_source_frontmatter(message: str) -> str:
    parsed = frontmatter.parse_frontmatter(message)
    if parsed is None:
        return message
    metadata, body = parsed
    normalized_metadata = dict(metadata)
    normalized_metadata.pop("source", None)
    if not normalized_metadata:
        return body
    return frontmatter.serialize_frontmatter(normalized_metadata, body)


def _summary(body: str, kind: str) -> str:
    if kind == wi_constants.WI_TYPE_UWI:
        return uwi_question_line(body).removeprefix("# ").strip()[:160]
    lines = [line.strip() for line in body.splitlines() if line.strip() and not line.startswith("## ")]
    return lines[0][:160] if lines else ""


def _created_at(filename: str) -> datetime.datetime | None:
    """WIファイル名の先頭の作成日時をローカル時刻として返す。読めない名前は`None`を返す。

    一覧の期間の起点に更新時刻を使わないのは、Gitの取得や同期で変わり、作成からの経過を表さないためである。
    """
    match = _CREATED_AT_RE.match(filename)
    if match is None:
        return None
    try:
        return datetime.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _notification_fields(kind: str, body: str, thread: wi_uwi_thread.Thread | None) -> dict[str, object]:
    if thread is None:
        return (
            {"notify_posts": [], "notice_unreadable": True}
            if kind == wi_constants.WI_TYPE_UWI and wi_uwi_thread.is_thread(body)
            else {}
        )
    return {
        "notify_posts": [post.id for post in thread.notifiable_agent_posts()],
        "question_posts": [post.id for post in thread.posts if post.is_agent and post.kind == wi_uwi_thread.KIND_QUESTION],
        "first_post": thread.posts[0].id,
    }


def _entry(
    path: pathlib.Path,
    kind: str,
    state: str,
    text: str,
    metadata: dict[str, typing.Any],
    body: str,
    updated_at: str | None = None,
) -> dict[str, object]:
    report = kind == wi_constants.WI_TYPE_UWI and wi_uwi_scan.is_report(text)
    answered = wi_uwi_scan.is_uwi_answered(text) if kind == wi_constants.WI_TYPE_UWI and not report else None
    thread = wi_uwi_thread.parse_or_none(body) if kind == wi_constants.WI_TYPE_UWI else None
    # 画面用の期限は着手可否判定と同じ適用条件で返す。保存値は詳細の`frontmatter_entries`が別に返す。
    cooldown = wi_readiness.applicable_cooldown_until(kind, metadata.get("cooldown_until"))
    merge_branch = wi_filters.merge_branch(kind, metadata)
    return {
        "kind": kind,
        "state": state,
        "filename": path.name,
        "merge_branch": merge_branch,
        "merge_pending": wi_filters.is_merge_pending(state, merge_branch),
        **({"when_idle": True} if kind == wi_constants.WI_TYPE_AWI and wi_constants.is_when_idle(metadata) else {}),
        "answered": answered,
        "report": report,
        "awaiting_observation": _awaiting_observation(kind, state, body),
        "cooldown_until": cooldown.astimezone().isoformat() if cooldown is not None else None,
        "plan": kind == wi_constants.WI_TYPE_AWI and isinstance(metadata.get("plan_file"), str),
        "target_repo": _json_compatible(metadata.get("target_repo")),
        "source": _json_compatible(metadata.get("source")),
        "summary": _summary(body, kind),
        **_notification_fields(kind, body, thread),
        "updated_at": updated_at
        if updated_at is not None
        else datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(),
    }


def _target_branch(metadata: dict[str, typing.Any], repo_id: object, registry: wi_branches.Registry) -> str | None:
    stored = metadata.get(wi_branches.KEY)
    if isinstance(stored, str) and stored:
        return stored
    settings = registry.get(repo_id) if isinstance(repo_id, str) else None
    return settings.default_branch if settings is not None else None


def _branch_field(branch: str | None) -> dict[str, str]:
    return {} if branch is None else {wi_branches.KEY: branch}


def _cooling_down(kind: str | None, state: str, metadata: dict[str, typing.Any], now: datetime.datetime) -> bool:
    until = wi_readiness.applicable_cooldown_until(kind, metadata.get("cooldown_until"))
    return state == wi_constants.WI_STATE_INBOX and until is not None and until > now


def _awaiting_observation(kind: str, state: str, text: str) -> bool:
    if kind != wi_constants.WI_TYPE_AWI or state not in wi_constants.WI_PROCESSABLE_STATES:
        return False
    lines = wi_observation_record.latest_lines(text) or ()
    resume = next((line.rstrip() for line in lines if line.strip()), "")
    return resume == wi_constants.OBSERVATION_ONLY_RESUME_LINE


def _json_sort_key(value: typing.Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_compatible(value: typing.Any, active_ids: set[int] | None = None) -> typing.Any:
    active = set() if active_ids is None else active_ids
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, collections.abc.Mapping):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            if all(isinstance(key, str) for key in value):
                return {key: _json_compatible(item, active) for key, item in value.items()}
            return {
                "__mapping__": [
                    {
                        "key": {
                            "type": type(key).__name__,
                            "value": _json_compatible(key, active),
                        },
                        "value": _json_compatible(item, active),
                    }
                    for key, item in value.items()
                ]
            }
        finally:
            active.remove(value_id)
    if isinstance(value, (list, tuple)):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            return [_json_compatible(item, active) for item in value]
        finally:
            active.remove(value_id)
    if isinstance(value, (set, frozenset)):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            normalized = [_json_compatible(item, active) for item in value]
        finally:
            active.remove(value_id)
        return sorted(normalized, key=_json_sort_key)
    return str(value)


def _json_compatible_mapping_entries(
    value: collections.abc.Mapping[typing.Any, typing.Any],
) -> list[dict[str, typing.Any]]:
    """マッピングの挿入順とキー型を保持したJSON互換のentry列へ変換する。"""
    active = {id(value)}
    try:
        return [
            {
                "key": {
                    "type": type(key).__name__,
                    "value": _json_compatible(key, active),
                },
                "value": _json_compatible(item, active),
            }
            for key, item in value.items()
        ]
    finally:
        active.remove(id(value))


def _render_frontmatter_table(metadata: dict[str, typing.Any]) -> str:
    if not metadata:
        return ""
    rows: list[str] = []
    for key, value in metadata.items():
        normalized = _json_compatible(value)
        if isinstance(normalized, (dict, list)):
            formatted = json.dumps(normalized, ensure_ascii=False, indent=2, allow_nan=False)
            cell = f"<pre>{html.escape(formatted)}</pre>"
        else:
            cell = html.escape("" if normalized is None else str(normalized))
        rows.append(f"<tr><th>{html.escape(str(key))}</th><td>{cell}</td></tr>")
    return '<table class="frontmatter">' + "".join(rows) + "</table>"


@functools.lru_cache(maxsize=128)
def _render_content(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    if parsed is None:
        return MARKDOWN.render(text)
    metadata, body = parsed
    table = _render_frontmatter_table(metadata)
    return table + MARKDOWN.render(body)


@functools.lru_cache(maxsize=128)
def _render_body(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    return MARKDOWN.render(text if parsed is None else parsed[1])


def _question_metadata(metadata: dict[str, typing.Any], kind: str) -> tuple[str, list[str]]:
    if kind != wi_constants.WI_TYPE_UWI:
        return wi_constants.QUESTION_TYPE_FREE_FORM, []
    raw_type = metadata.get("question_type")
    question_type = (
        raw_type
        if isinstance(raw_type, str) and raw_type in wi_constants.STORED_QUESTION_TYPES
        else wi_constants.QUESTION_TYPE_FREE_FORM
    )
    if question_type == wi_constants.QUESTION_TYPE_POST_APPROVAL:
        return question_type, list(wi_constants.POST_APPROVAL_CHOICES)
    if question_type != wi_constants.QUESTION_TYPE_CHOICE:
        return question_type, []
    raw_choices = metadata.get("choices")
    if isinstance(raw_choices, str):
        return question_type, [choice.strip() for choice in raw_choices.split(",") if choice.strip()]
    if isinstance(raw_choices, list) and all(isinstance(choice, str) and choice.strip() for choice in raw_choices):
        return question_type, [choice.strip() for choice in raw_choices]
    return question_type, []


def _uwi_answer(text: str, kind: str) -> str | None:
    if kind != wi_constants.WI_TYPE_UWI or uwi_mutations.ANSWER_MARKER not in text:
        return None
    return text.rsplit(uwi_mutations.ANSWER_MARKER, maxsplit=1)[1].strip() or None


class Operations:
    """同期ファイル操作をWeb API向けに提供する。"""

    def __init__(self, private_notes: pathlib.Path, *, index_cache_path: pathlib.Path | None = None) -> None:
        self.private_notes = private_notes
        self._storage = wi_sync.Storage(local_only=True, lock_timeout=_WEB_LOCK_TIMEOUT)
        self._entry_index = entry_index.EntryIndex(private_notes, cache_path=index_cache_path)

    def reference_names(self) -> list[str]:
        return sorted({path.name for path in iter_entry_paths(self.private_notes) if not DATED_NAME.fullmatch(path.name)})

    def _entries(self, filters: dict[str, str]) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
        result: list[dict[str, object]] = []
        # 所有者の判定はプロセスと登録簿の観測で変わるため、項目のキャッシュに含めず照会ごとに出す。  # pyfltr: allow-comment
        owners = wi_listing.OwnerView()
        waiting = filters.get("view") == "waiting"
        if waiting:
            filters = {key: value for key, value in filters.items() if key in {"view", "page", "target_repo"}}
            filters.update(type="uwi", status="active", period="all")
        kind_filter = filters.get("type", "all")
        status_filter = filters.get("status", "all")
        answered_filter = filters.get("answered", "all")
        plan_filter = filters.get("plan", "all")
        target_repo_filter = filters.get("target_repo")
        target_branch_filter = filters.get(wi_branches.KEY)
        query_terms = [term for term in filters.get("q", "").casefold().split(" ") if term]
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
        candidates = listing_candidates.selection_names(snapshot, readiness) if needs_readiness else set()

        def matches(name: str, state: str, kind: str | None, metadata: JsonObject) -> bool:
            if state not in selected_states:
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
            idle_filter = filters.get("when_idle", "all")
            marked = kind == wi_constants.WI_TYPE_AWI and wi_constants.is_when_idle(metadata)
            if idle_filter != "all" and marked != (idle_filter == "yes"):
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
        records = self._entry_index.archived_records(selected_states, scanned)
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

            entry_key = (indexed.state, indexed.path.name, indexed.updated_at)
            cached_entry = indexed.derived.get(_LIST_ENTRY_KEY)
            if cached_entry is None or cached_entry[0] != entry_key:
                cached_entry = (
                    entry_key,
                    _entry(
                        indexed.path,
                        indexed.kind or "unknown",
                        indexed.state,
                        indexed.text,
                        metadata,
                        indexed.body,
                        indexed.updated_at,
                    ),
                )
                indexed.derived[_LIST_ENTRY_KEY] = cached_entry
            if filters.get("view") == "normal" and cached_entry[1]["awaiting_observation"] is True:
                continue
            # 判断待ちは回答を待つUWIと、ユーザーが確認するまで残す報告を出す。  pyfltr: allow-comment
            if waiting and cached_entry[1]["answered"] is None and not cached_entry[1]["report"]:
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
                    **cached_entry[1],
                    **(
                        {"notice_path": indexed.path.relative_to(self.private_notes).as_posix()}
                        if indexed.kind == wi_constants.WI_TYPE_UWI
                        else {}
                    ),
                    **({"target_repo_name": short_name} if short_name else {}),
                    **({"target_repo_id": repo_id} if repo_id and repo_id != item_target_repo else {}),
                    "ready": processable and filename in ready,
                    "candidate": processable and filename in candidates,
                    "blocked": reason is not None or (processable and answered and filename in readiness.unconfirmed_branches),
                    "blocked_reason": reason,
                    "waiting_for_answer": reason is not None and filename in readiness.unanswered_uwi_waits,
                    "owner": owners.describe(filename, metadata) if indexed.state == wi_constants.WI_STATE_PROCESSING else None,
                    **_branch_field(item_branch),
                }
            )
        if waiting:
            return sorted(result, key=lambda item: str(item["filename"])), warnings
        return sorted(
            result, key=lambda item: (item.get("when_idle") is not True, str(item["filename"])), reverse=True
        ), warnings

    def process_loop_queue(self) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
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
        return [
            {
                "filename": row.path.name,
                "kind": row.kind or "unknown",
                "state": row.state,
                "ready": row.path.name in ready,
                "merge_branch": bool(row.metadata.get("merge_branch")),
                "depends_on": row.metadata.get("depends_on"),
                "cooldown_until": row.metadata.get("cooldown_until"),
                "answered": wi_uwi_scan.is_uwi_answered(row.text)
                if row.kind == wi_constants.WI_TYPE_UWI and not wi_uwi_scan.is_report(row.text)
                else None,
            }
            for row in entries
            if row.state in wi_constants.WI_ACTIVE_STATES
        ], warnings

    def entries_with_warnings(
        self,
        filters: dict[str, str],
    ) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
        return self._entries(filters)

    def notification_entries(self) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
        entries, warnings = self.entries_with_warnings({"type": "all", "status": "active", "answered": "all"})
        warnings = [
            {**warning, "notice_path": pathlib.Path(warning["path"]).relative_to(self.private_notes).as_posix()}
            if "unreadable_directory" not in warning
            else warning
            for warning in warnings
        ]
        return entries, warnings

    def detail(self, state: str, filename: str) -> dict[str, object]:
        if state not in _ENTRY_STATES:
            raise WebApiInputError("stateが不正です")
        normalized = wi_web_input.validate_filename(filename, self.private_notes).name
        path = self._entry_file(normalized)
        try:
            updated_at = None
            if path is None:
                records = wi_archive.records(self.private_notes, [normalized])
                if normalized not in records:
                    raise FileNotFoundError(filename)
                record = records[normalized]
                path = self.private_notes / record.path
                text = archive.bodies(self.private_notes, records)[normalized]
                updated_at = record.closed_at or ""
            else:
                text = path.read_text(encoding="utf-8")
            try:
                state = entry_state_of(path, text)
            except ActionableError:
                state = "unknown"
            parsed = frontmatter.parse_frontmatter(text)
            metadata = parsed[0] if parsed is not None else {}
            body = parsed[1] if parsed is not None else text.removeprefix("\ufeff")
            kind = wi_constants.normalized_wi_type(metadata.get("type"))
            question_type, choices = _question_metadata(metadata, kind or "unknown")
            detail_entry = {
                **_entry(path, kind or "unknown", state, text, metadata, body, updated_at),
                **_branch_field(_target_branch(metadata, metadata.get("target_repo"), wi_branches.registry())),
                "owner": wi_listing.OwnerView().describe(path.name, metadata)
                if state == wi_constants.WI_STATE_PROCESSING
                else None,
            }
            display_text = wi_observation_record.for_display(text)
            if kind == wi_constants.WI_TYPE_UWI and uwi_mutations.ANSWER_MARKER in text:
                before_answer, answer = text.rsplit(uwi_mutations.ANSWER_MARKER, 1)
                display_text = before_answer + answer
            try:
                extracted_comment = user_comment_mutations.extract_user_comment(text)
            except user_comment_mutations.UserCommentError:
                extracted_comment = None
                comment_editable = False
            else:
                comment_editable = (
                    state in {wi_constants.WI_STATE_INBOX, wi_constants.WI_STATE_HOLD}
                    and kind == wi_constants.WI_TYPE_AWI
                    and metadata.get("source") is not None
                )
            other_names_possible = ".md" in DATED_NAME.sub("", display_text)
            names = (
                {
                    candidate.name
                    for candidate in iter_entry_paths(self.private_notes)
                    if candidate.name != normalized
                    and candidate.name in display_text
                    and not DATED_NAME.fullmatch(candidate.name)
                }
                if other_names_possible
                else set()
            )
            thread_fields = (
                uwi_thread_view.detail_fields(
                    body,
                    MARKDOWN.render,
                    closed=state in {wi_constants.WI_STATE_ADOPTED, wi_constants.WI_STATE_REJECTED},
                )
                if kind == wi_constants.WI_TYPE_UWI
                else None
            )
            if thread_fields is not None:
                thread_choices = thread_fields["choices"]
                if question_type != wi_constants.QUESTION_TYPE_POST_APPROVAL:
                    question_type = wi_constants.QUESTION_TYPE_CHOICE if thread_choices else question_type
                choices = thread_choices if isinstance(thread_choices, list) else []
            return {
                **detail_entry,
                "referenced_wi_names": sorted(names),
                "content": text,
                "content_html": (
                    _render_frontmatter_table(metadata) + str(thread_fields["body_html"])
                    if thread_fields is not None and "body_html" in thread_fields
                    else _render_content(display_text)
                ),
                "body_html": _render_body(display_text),
                "frontmatter_entries": (
                    _json_compatible_mapping_entries(metadata) if isinstance(metadata, collections.abc.Mapping) else []
                ),
                "question_type": question_type,
                "choices": choices,
                "answer": _uwi_answer(text, kind or "unknown"),
                "user_comment": extracted_comment,
                "user_comment_editable": comment_editable,
                "thread": False,
                **(thread_fields or {}),
            }
        except FileNotFoundError as error:
            raise FileNotFoundError(filename) from error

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
            )
        except SystemExit as error:
            raise WebApiInputError("指定したエントリを操作できません") from error

    def set_when_idle(self, state: str, filename: str, enabled: bool, expected_content: str) -> bool:
        return set_when_idle(self.private_notes, state, filename, enabled, expected_content, storage=self._storage)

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
        )

    def add_batch(self, text: str) -> dict[str, object]:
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
    ) -> bool:
        return uwi_mutations.answer_uwi(
            self.private_notes,
            filename=filename,
            answer=answer,
            state=state,
            storage=self._storage,
            expected_content=expected_content,
            allow_clear=True,
            edit_latest=True,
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
