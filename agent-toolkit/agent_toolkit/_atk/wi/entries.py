import dataclasses
import datetime
import heapq
import pathlib
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.wi import archive
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_STATES,
    WI_TYPES,
    normalized_wi_type,
    unrepairable_entry_next_action,
)
from agent_toolkit._atk.wi.entry_text import EntryText, EntryTexts, parse_frontmatter
from agent_toolkit._atk.wi.formatters import parse_source, parse_target_repo
from agent_toolkit._atk.wi.frontmatter import write_entry_text
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of, iter_entry_paths, unique_dated_entry_path
from agent_toolkit._common import wi_archive
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as _git_remote

__all__ = [
    "CommitMetadata",
    "EntryRecord",
    "canonical_repo",
    "entry_path",
    "entry_state_of",
    "entry_type_from_metadata",
    "entry_type_of",
    "is_active",
    "iter_entries",
    "iter_entry_paths",
    "read_named_entries",
    "select_entries",
    "stamp_result",
    "subdir",
    "validate_named_filenames",
]


@dataclasses.dataclass(frozen=True)
class CommitMetadata:
    short_oid: str
    subject: str


def subdir(private_notes: pathlib.Path, name: str) -> pathlib.Path:
    path = private_notes / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _split_thread_tail(body: str) -> tuple[str, str] | None:
    """スレッド形式のUWIの本文を、終わりの標識までと、その後ろ（`## 処理結果`の置き場所）に分ける。  pyfltr: allow-comment"""
    marker = f"\n{_uwi_thread.THREAD_END_MARKER}\n"
    index = body.rfind(marker)
    if index < 0:
        if body.endswith(f"\n{_uwi_thread.THREAD_END_MARKER}"):
            return body, ""
        return None
    return body[: index + len(marker)], body[index + len(marker) :]


def append_result_lines(body: str, additions: list[str]) -> str:
    if (split := _split_thread_tail(body)) is not None:
        head, tail = split
        if not tail.strip():
            return head + "\n## 処理結果\n\n" + "\n".join(additions) + "\n"
        return head + "\n" + append_result_lines(tail.lstrip("\n"), additions).lstrip("\n")
    headings = top_level_atx_headings(body, 2)
    for index in range(len(headings) - 1, -1, -1):
        if headings[index][1] == "処理結果":
            lines = body.split("\n")
            following = headings[index + 1][0].map if index + 1 < len(headings) else None
            boundary = following[0] if following else len(lines)
            first = "\n".join(lines[:boundary]).rstrip("\n")
            rest = "\n".join(lines[boundary:])
            return first + "\n" + "\n".join(additions) + "\n" + ("\n" + rest if rest else "")
    return body.rstrip("\n") + "\n\n## 処理結果\n\n" + "\n".join(additions) + "\n"


def without_last_result_section(body: str) -> str:
    """最後の`## 処理結果`から採否の記録を除き、その前の担当の記録は残す。  pyfltr: allow-comment"""
    if (split := _split_thread_tail(body)) is not None:
        head, tail = split
        rest = without_last_result_section(tail.lstrip("\n")) if tail.strip() else ""
        return head + ("\n" + rest if rest.strip() else "")
    headings = top_level_atx_headings(body, 2)
    for index in range(len(headings) - 1, -1, -1):
        token, title = headings[index]
        if title == "処理結果" and token.map:
            lines = body.split("\n")
            following = headings[index + 1][0].map if index + 1 < len(headings) else None
            section = lines[token.map[1] : following[0] if following else len(lines)]
            recorded = max((offset for offset, line in enumerate(section) if line.startswith("- 採否:")), default=0)
            kept = token.map[1] + recorded if any(line.strip() for line in section[:recorded]) else token.map[0]
            first = "\n".join(lines[:kept]).rstrip("\n")
            return first + "\n\n" + "\n".join(lines[following[0] :]) if following else first + "\n"
    return body


def stamp_result(
    path: pathlib.Path,
    *,
    outcome: str,
    now: datetime.datetime,
    commit: CommitMetadata | list[CommitMetadata] | None = None,
    note: str | None = None,
    answer_note: str | None = None,
) -> None:
    """採否の記録を1つの一覧として足す。

    メモの2行目以降は字下げして同じ項目に収め、メモの中の見出しで節が切れないようにする。  pyfltr: allow-comment
    """
    body = path.read_text(encoding="utf-8")
    lines = [
        f"- 採否: {outcome}",
        f"- 処理日時: {now.astimezone().isoformat(timespec='seconds')}",
    ]
    commits = [commit] if isinstance(commit, CommitMetadata) else commit or []
    for item in commits:
        lines.extend(
            (
                f"- 対応commit: {item.short_oid}",
                f"- 対応commit件名: {item.subject}",
            )
        )
    if note:
        lines.append("- メモ: " + "\n".join(f"  {line}" if line else line for line in note.splitlines()).removeprefix("  "))
    if answer_note:
        lines.append(f"- {answer_note}" if note else f"- メモ: {answer_note}")
    write_entry_text(path, append_result_lines(body, lines))


def is_active(private_notes: pathlib.Path, name: str) -> bool:
    """名前のWIが、終わっておらず、削除もされていないかを返す。  pyfltr: allow-comment"""
    return any(path.name == name and entry_state_of(path) in WI_ACTIVE_STATES for path in iter_entry_paths(private_notes))


def canonical_repo(value: str, cache: dict[str, str | None]) -> str | None:
    return _git_remote.canonical_repo(value, cache)


def entry_type_of(path: pathlib.Path, text: str) -> str | None:
    parsed = parse_frontmatter(text)
    if parsed is None:
        return None
    return entry_type_from_metadata(path, parsed[0])


def entry_type_from_metadata(path: pathlib.Path, metadata: Mapping[str, object]) -> str:
    """解析済みfrontmatterの種別を検証して返す。

    保存値は読み取り互換として正規化する。旧値を持つ項目は現行の種別として扱う。
    """
    entry_type = normalized_wi_type(metadata.get("type"))
    if entry_type is None:
        _outcome.report_failure(
            f"frontmatterのtypeが不正または欠落している（{'・'.join(WI_TYPES)}のいずれかが必要）: {path}",
            next_action=unrepairable_entry_next_action(path.name),
            check=Check.MISTAKE,
        )
        sys.exit(2)
    return entry_type


def iter_entries(
    private_notes: pathlib.Path,
    states: Iterable[str],
    filter_repo: str | Iterable[str] | None,
    entry_type: str | Iterable[str] = "all",
    *,
    texts: EntryTexts | None = None,
    indexed: bool = False,
    on_undecodable: Callable[[pathlib.Path], None] | None = None,
    archive_states: Iterable[str] = (),
    archive_filter: Callable[[str, wi_archive.Record], bool] | None = None,
    since: datetime.datetime | None = None,
    until: datetime.datetime | None = None,
) -> Iterator[tuple[pathlib.Path, str, str, str, str | None]]:
    """作業項目を状態・対象repo・種別で限定して返す。  pyfltr: allow-comment

    `on_undecodable`を渡すと、UTF-8として読めない項目はその呼び出しへ渡して除外する。渡さなければ例外を送出する。
    """
    matcher = _wi_filters.TargetRepoMatcher(filter_repo)
    entry_types = {entry_type} if isinstance(entry_type, str) else set(entry_type)
    texts = texts if texts is not None else EntryTexts()
    selected_states = set(states)
    if indexed:
        index = entry_index.EntryIndex(private_notes, cache_path=entry_index.default_cache_path(), verify_content=True)
        verified = index.verified_texts()
        if verified is not None:
            rows = (
                (path, EntryText.from_parsed(text, None if broken else (metadata, text[offset:])))
                for path, text, metadata, offset, broken in verified
            )
        else:
            cached, warnings = index.scan(selected_states)
            rows = (
                (
                    (
                        entry.path,
                        EntryText.from_parsed(
                            entry.text, None if entry.parsed.frontmatter_broken else (entry.metadata, entry.body)
                        ),
                    )
                    for entry in cached
                )
                if not warnings
                else _read_entries(private_notes, texts, on_undecodable)
            )
    else:
        rows = _read_entries(private_notes, texts, on_undecodable)
    historical = selected_states.intersection(archive_states, ("adopted", "rejected"))
    if historical:
        items = {
            name: record
            for name, record in wi_archive.records(private_notes).items()
            if record.metadata["state"] in historical
            and ("all" in entry_types or record.metadata["type"] in entry_types)
            and matcher.matches(record.metadata["target_repo"])
            and archive.in_range(record, since, until)
            and (archive_filter is None or archive_filter(name, record))
            and not (private_notes / record.path).exists()
        }
        archived = (
            (private_notes / items[name].path, EntryText(text)) for name, text in archive.bodies(private_notes, items).items()
        )
        rows = heapq.merge(rows, archived, key=lambda row: row[0])
    for path, text in rows:
        state = "inbox" if parse_frontmatter(text) is None else entry_state_of(path, text)
        if state not in selected_states:
            continue
        target_repo = parse_target_repo(text)
        actual_type = entry_type_of(path, text)
        if actual_type is not None and not matcher.matches(target_repo):
            continue
        if "all" not in entry_types and actual_type not in entry_types:
            continue
        yield path, target_repo, text, state, actual_type


def _read_entries(
    private_notes: pathlib.Path, texts: EntryTexts, on_undecodable: Callable[[pathlib.Path], None] | None
) -> Iterator[tuple[pathlib.Path, EntryText]]:
    for path in iter_entry_paths(private_notes):
        try:
            text = texts.read(path)
        except UnicodeDecodeError as error:
            if on_undecodable is None:
                raise ActionableError(
                    Check.DATA.explain(f"UTF-8として読み取れないWIがある: {path}"), next_action=_undecodable_next_action(path)
                ) from error
            on_undecodable(path)
            continue
        yield path, text


def _undecodable_next_action(path: pathlib.Path) -> str:
    return f"{path}を別名で複製して元の内容を保全し、内容をUTF-8として保存し直す"


def warn_undecodable(paths: Iterable[pathlib.Path]) -> None:
    """一覧から除外した読めない項目を、atk serveの一覧と同じ理由と次の操作で警告する。  pyfltr: allow-comment"""
    for path in paths:
        _outcome.report_warning(
            f"一覧から除外したファイル: UTF-8として読み取れません: {path}",
            next_action=_undecodable_next_action(path),
        )


type EntryRecord = tuple[pathlib.Path, str, str, str, str | None]
"""`iter_entries`が返す1件（パス、対象repo、本文、状態、種別）。"""


def validate_named_filenames(private_notes: pathlib.Path, filenames: list[str]) -> list[tuple[str, str]]:
    for filename in filenames:
        parts = filename.replace("\\", "/").split("/")
        if len(parts) == 2 and parts[0] in WI_STATES and parts[1] not in ("", ".", ".."):
            _outcome.report_failure(
                f"状態名付きのファイル名は受理しない: {filename}",
                next_action=f"状態名を除いたファイル名を指定する: {parts[1]}（showは年月配置を探索する）",
                check=Check.MISTAKE,
            )
            sys.exit(2)
    names = _wi_filenames.dedup_positional_filenames(filenames, "show")
    return [(name, _wi_filenames.validate_filename(name, private_notes / WI_STATES[0]).name) for name in names]


def read_named_entries(
    private_notes: pathlib.Path,
    filenames: list[tuple[str, str]],
    *,
    target_repo: str | Iterable[str] | None,
    entry_type: Iterable[str] = ("all",),
    source: str | Iterable[str] | None = None,
) -> tuple[list[EntryRecord], list[str]]:
    """検証済みの指定名を状態の優先順で読み、該当項目と見つからない要求名を返す。

    明示名の照会では状態と回答有無を検索条件にしない。同期と表示は呼出側が担う。
    """
    matcher = _wi_filters.TargetRepoMatcher(target_repo)
    kinds = set(entry_type)
    selected: list[EntryRecord] = []
    missing: list[str] = []
    texts = EntryTexts()
    candidates: dict[str, pathlib.Path] = {}

    dated = {normalized: unique_dated_entry_path(private_notes, normalized) for _, normalized in filenames}
    items = wi_archive.records(private_notes, (name for name, path in dated.items() if path is None))
    archived = archive.bodies(private_notes, items)
    if all(path is not None or name in archived for name, path in dated.items()):
        candidates = {name: path for name, path in dated.items() if path is not None}
    else:
        for path in iter_entry_paths(private_notes):
            candidates.setdefault(path.name, path)
    candidates.update({name: private_notes / item.path for name, item in items.items()})
    for requested, normalized in filenames:
        path = candidates.get(normalized)
        if path is not None:
            text = EntryText(archived[normalized]) if normalized in archived else texts.read(path)
            parsed = parse_frontmatter(text)
            kind = normalized_wi_type(parsed[0].get("type")) if parsed is not None else None
            if "all" not in kinds and kind not in kinds:
                missing.append(requested)
                continue
            repo = parse_target_repo(text)
            if not matcher.matches(repo) or not _wi_filters.source_matches_any(parse_source(text), source):
                missing.append(requested)
                continue
            try:
                state = entry_state_of(path, text)
            except ActionableError:
                state = "unknown"
            selected.append((path, repo, text, state, kind))
        else:
            missing.append(requested)
    return selected, missing


def select_entries(
    private_notes: pathlib.Path,
    *,
    status: str | Iterable[str],
    target_repo: str | Iterable[str] | None,
    entry_type: str | Iterable[str],
    answered: str | Iterable[str],
    source: str | Iterable[str] | None,
    texts: EntryTexts | None = None,
    snapshot: Iterable[EntryRecord] | None = None,
    target_branch: str | None = None,
    branch_settings: _wi_branches.Registry | None = None,
    user_comment: str = "all",
    indexed: bool = False,
    merge_branch: str = "all",
    submitted_since: datetime.date | None = None,
) -> list[EntryRecord]:
    selected: list[EntryRecord] = []
    states = _wi_filters.resolve_states(status)
    kinds = {entry_type} if isinstance(entry_type, str) else set(entry_type)
    matcher = _wi_filters.TargetRepoMatcher(target_repo)

    def included(name: str, item: wi_archive.Record) -> bool:
        if submitted_since is not None and datetime.date.fromisoformat(name[:8]) < submitted_since:
            return False
        return _wi_filters.source_matches_any(item.metadata.get("source"), source)

    entries = (
        snapshot
        if snapshot is not None
        else iter_entries(
            private_notes,
            states,
            target_repo,
            entry_type,
            texts=texts,
            indexed=indexed,
            archive_states=states,
            archive_filter=included,
        )
    )
    for entry in entries:
        _, _, text, _, actual_type = entry
        if entry[3] not in states or not _wi_filters.selection_matches(
            kind=actual_type,
            kinds=kinds,
            text=text,
            target_repo=entry[1],
            repository=matcher,
            answered=answered,
            source=parse_source(text),
            sources=source,
            allow_missing_repo_for_unknown_kind=True,
        ):
            continue
        if not _wi_filters.user_comment_matches(text, user_comment):
            continue
        if merge_branch != "all" and not _wi_filters.merge_branch_matches(
            _wi_filters.merge_branch_of_text(actual_type, text), merge_branch
        ):
            continue
        if target_branch is not None and not _wi_branches.matches(text, entry[1], target_branch, branch_settings or {}):
            continue
        selected.append(entry)
    return selected
