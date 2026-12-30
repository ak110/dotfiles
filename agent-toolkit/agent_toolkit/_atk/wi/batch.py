import argparse
import collections
import contextlib
import dataclasses
import datetime
import functools
import pathlib
import re
import subprocess
import sys
import typing
from collections.abc import Callable

import markdown_it

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wi_save
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import archive, attachment_references, attachments
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import provisional as _provisional
from agent_toolkit._atk.wi import repo as _wi_repo
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.add import (
    body_is_effectively_empty,
    read_body_files,
    validate_report_destination,
)
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_INBOX, WI_TYPE_AWI, WI_TYPE_UWI, WI_TYPES
from agent_toolkit._atk.wi.filenames import MISSING_DEPENDENCY_NEXT_ACTION
from agent_toolkit._atk.wi.formatters import shorten_home
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths
from agent_toolkit._atk.wi.show import COMPACT_PREFIX
from agent_toolkit._atk.wi.uwi_body import is_report_entry
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._common import wi_show_attachments as _show_attachments
from agent_toolkit._common.next_action import ActionableError, with_next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as _git_remote

_ENTRY_HEADING_RE = re.compile(
    r"### (?P<name>\S+\.md)(?: \[[^\]]*\])?(?: target_branch=\S+)?" + _show_attachments.HEADING_SUFFIX_PATTERN
)

_TYPE_HEADING_RE = re.compile("# (?:" + "|".join(WI_TYPES) + ")")
_REPO_HEADING_RE = re.compile(r"## target_repo: .*")
_DEPENDS_ON_ELEMENT_RE = re.compile(r"(?P<indent>[ \t]*)- (?P<value>.*)")
_DEPENDS_ON_VALUE_RE = re.compile(r"(?P<scalar>.*?)(?P<trailing>\s+#.*|\s*)")
"""YAMLでは空白に続く`#`だけがコメントの開始となるため、最初の「空白＋`#`」以降と末尾の空白を`trailing`へ分離する。
pyfltr: allow-comment(外部制約)
"""


@dataclasses.dataclass(frozen=True)
class BatchEntry:
    original_name: str
    raw_text: str
    frontmatter: dict[str, typing.Any]
    body: str
    directory: pathlib.Path | None = None
    attachment_count: int = 0


def _is_structural_line(line: str) -> bool:
    return not line or _TYPE_HEADING_RE.fullmatch(line) is not None or _REPO_HEADING_RE.fullmatch(line) is not None


def _entry_candidates(lines: list[str]) -> set[int]:
    return {
        index
        for index, line in enumerate(lines[:-1])
        if _ENTRY_HEADING_RE.fullmatch(line) and lines[index + 1].removeprefix("\ufeff") == "---"
    }


def _entry_boundaries(lines: list[str]) -> list[int]:
    candidates = _entry_candidates(lines)
    for token in markdown_it.MarkdownIt().parse("\n".join(lines) + "\n"):
        if token.type != "fence" or token.map is None:
            continue
        start, end = token.map
        hidden = candidates.intersection(range(start, end))
        if hidden and token.content.count("\n") + 2 != end - start:
            raise WebInputError(
                Check.MISTAKE.explain(f"{start + 1}行目からのコードブロックが閉じておらず、WIの境界を判定できません"),
                next_action="コードブロックを閉じてから再投入してください",
            )
        candidates.difference_update(hidden)
    return sorted(candidates)


def _validate_entry(name: str, raw_text: str) -> BatchEntry:
    if raw_text.startswith(COMPACT_PREFIX):
        raise WebInputError(
            Check.MISTAKE.explain(f"frontmatterの一部を省いた表示は取り込めない: {name}"),
            next_action="`atk wi show --full <ファイル名>`か`atk wi show --all`で取得し直す",
        )
    parsed = _frontmatter.parse_frontmatter(raw_text)
    if parsed is None:
        raise WebInputError(Check.MISTAKE.explain(f"frontmatterを解析できません: {name}"), next_action=_SHOW_FORMAT_NEXT_ACTION)
    frontmatter, body = parsed
    entry_type = frontmatter.get("type")
    if entry_type not in WI_TYPES:
        raise WebInputError(
            Check.MISTAKE.explain(f"frontmatterのtypeがawi・uwiのいずれかではありません: {name}"),
            next_action="frontmatterのtypeへawiかuwiを書いて再投入する",
        )
    target_repo = frontmatter.get("target_repo")
    if not isinstance(target_repo, str) or not target_repo.strip():
        raise WebInputError(
            Check.MISTAKE.explain(f"frontmatterのtarget_repoが空または文字列ではない: {name}"),
            next_action="frontmatterのtarget_repoへローカルworktreeのパスかリモートURLを書いて再投入する",
        )
    try:
        _git_remote.normalize_remote_url(target_repo)
    except ValueError:
        pass
    else:
        _wi_repo.resolve_repo_id_or_raise(target_repo, warn_non_origin=True)
    if entry_type == WI_TYPE_AWI and body_is_effectively_empty(body):
        raise WebInputError(Check.MISTAKE.explain(f"AWI本文が実質空です: {name}"), next_action="本文を記入して再投入する")
    return BatchEntry(original_name=name, raw_text=raw_text, frontmatter=frontmatter, body=body)


_SHOW_FORMAT_NEXT_ACTION = (
    "`atk wi show --all`の出力と同じく、`### <ファイル名>`の行の直後にfrontmatterと本文を置く形へ直して再投入する"
    "（最小例: `### 20260101-000000-001.md`、`---`、`type: awi`、`target_repo: github.com/owner/repo`、`---`、"
    "本文の各行）"
)
_REDO_HINT = "処理済みの項目をやり直すなら`atk wi return-to-inbox`で既存項目を戻す"
_SKIPPED_AS_DISTINCT_HINT = (
    "別の項目として残すなら、入力全体は再投入しない（取り込み済みの他の見出しが重複する）。"
    "その見出し1件だけを未使用の新しいファイル名へ変え、そのdepends_onも前回の取り込み結果の保存名へ直したファイルを"
    "`atk wi add --batch --body-file <ファイル>`で投入する。"
    "前回保存された項目のdepends_onは書き換わらないため、新しい名前へ依存させる項目は"
    "`atk wi set-dependencies <その項目> --depends-on <依存先>`で、残す依存と新しい名前を全て指定して直す。"
)
_DEPENDS_ON_BLOCK_NEXT_ACTION = "depends_onを`- <ファイル名>`を1行ずつ並べたブロック形式で書き直して再投入する"


def _normalized_lines(text: str) -> list[str]:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _structure_error(lines: list[str], boundaries: list[int]) -> tuple[str, str] | None:
    if not boundaries:
        return (
            "show形式のエントリ見出し（`### <ファイル名>`とその直後のfrontmatter）が見つかりません",
            _SHOW_FORMAT_NEXT_ACTION,
        )
    for line in lines[: boundaries[0]]:
        if not _is_structural_line(line):
            return (
                f"show形式として解析できない行が先頭エントリより前にあります: {line}",
                f"先頭エントリより前の行を削除し、{_SHOW_FORMAT_NEXT_ACTION}",
            )
    return None


def is_show_batch_format(text: str) -> bool:
    lines = _normalized_lines(text)
    return _structure_error(lines, sorted(_entry_candidates(lines))) is None


def parse_show_batch(text: str, directory: pathlib.Path | None = None) -> list[BatchEntry]:
    lines = _normalized_lines(text)
    boundaries = _entry_boundaries(lines)
    structure_error = _structure_error(lines, boundaries)
    if structure_error is not None:
        reason, next_action = structure_error
        raise WebInputError(Check.MISTAKE.explain(reason), next_action=next_action)
    entries: list[BatchEntry] = []
    for position, start in enumerate(boundaries):
        end = boundaries[position + 1] if position + 1 < len(boundaries) else len(lines)
        if end < len(lines) and _REPO_HEADING_RE.fullmatch(lines[end - 1]):
            end -= 1
            if _TYPE_HEADING_RE.fullmatch(lines[end - 1]):
                end -= 1
        heading = _ENTRY_HEADING_RE.fullmatch(lines[start])
        assert heading is not None
        entry_lines = lines[start + 1 : end]
        entry_lines[0] = entry_lines[0].removeprefix("\ufeff")
        while entry_lines and not entry_lines[-1]:
            entry_lines.pop()
        count = int(heading.group("attachments") or 0)
        if heading.group("attachments") is not None:
            entry_lines = _without_attachment_list(heading.group("name"), entry_lines, count)
        entry = _validate_entry(heading.group("name"), "\n".join(entry_lines) + "\n")
        entries.append(dataclasses.replace(entry, directory=directory, attachment_count=count))
    return entries


def _without_attachment_list(name: str, entry_lines: list[str], count: int) -> list[str]:
    remaining = _show_attachments.without_list(entry_lines, count)
    if remaining is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"エントリ見出しの添付の件数（{count}件）と、本文の後の添付一覧の行が一致しない: {name}"),
            next_action=(
                "`atk wi show --full <ファイル名>`か`atk wi show --all`の出力を編集せずに渡すか、"
                f"エントリ見出しの` {_show_attachments.COUNT_KEY}=<件数>`と本文の後の添付一覧の行を一緒に削除して再実行する"
            ),
        )
    while remaining and not remaining[-1]:
        remaining.pop()
    return remaining


def _inbox_content(content: str) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    metadata, body = parsed
    if "state" not in metadata:
        return "---\nstate: inbox\n" + content[4:]
    if metadata["state"] == WI_STATE_INBOX:
        return content
    if metadata["state"] == WI_STATE_ADOPTED:
        _wi_entries.forget_landed_branch(metadata)
    metadata["state"] = WI_STATE_INBOX
    return _frontmatter.serialize_frontmatter(metadata, body)


def _comparable_repo(value: typing.Any) -> typing.Any:
    try:
        return _git_remote.normalize_remote_url(value)
    except TypeError, ValueError:
        return value


def _same_origin(imported: dict[str, typing.Any], stored: tuple[dict[str, typing.Any], str] | None) -> bool:
    if stored is None:
        return False
    metadata = stored[0]
    return (
        imported.get("type") == metadata.get("type")
        and imported.get("source") == metadata.get("source")
        and _comparable_repo(imported.get("target_repo")) == _comparable_repo(metadata.get("target_repo"))
    )


RESOLUTION_SAME = "same"
RESOLUTION_DISTINCT = "distinct"

_RESOLVE_NEXT_ACTION = (
    "既存項目と入力を見比べ、同じ項目なら`--batch-same <名前>`、別の項目なら`--batch-distinct <名前>`を"
    "`atk wi add --batch`へ付けて再投入する（別の項目は再採番し、同じ入力内のdepends_onも書き換える）"
)


def _skipped_original_names(
    private_notes: pathlib.Path,
    entries: list[BatchEntry],
    *,
    existing: set[str],
    archived: dict[str, wi_archive.Record],
    paths: dict[str, pathlib.Path],
    case_sensitive: bool,
    resolutions: typing.Mapping[str, str],
) -> set[str]:
    key = functools.partial(_wi_filenames.comparison_key, case_sensitive=case_sensitive)
    existing_by_key = {key(name): name for name in existing}
    matches = {existing_by_key.get(key(entry.original_name)) for entry in entries}
    texts = archive.bodies(private_notes, {name: record for name, record in archived.items() if name in matches})
    skipped: set[str] = set()
    unresolved: list[str] = []
    misapplied: dict[str, str] = {}
    for entry in entries:
        resolution = resolutions.get(entry.original_name)
        stored_name = existing_by_key.get(key(entry.original_name))
        if stored_name is None:
            if resolution is not None:
                misapplied[entry.original_name] = "同名の既存項目が無い"
            continue
        if stored_name in archived:
            stored_path = private_notes / archived[stored_name].path
            stored_text = texts[stored_name]
        else:
            stored_path = paths[stored_name]
            stored_text = _frontmatter.decode_entry_text(stored_path.read_bytes())
        normalized = _frontmatter.normalize_newlines(entry.raw_text)
        if stored_text in (normalized, _inbox_content(normalized)):
            if resolution is not None:
                misapplied[entry.original_name] = "既存項目と保存内容が一致し、指定なしで同じ項目として省く"
            skipped.add(entry.original_name)
        elif not _same_origin(entry.frontmatter, _frontmatter.parse_frontmatter(stored_text)):
            if resolution is not None:
                misapplied[entry.original_name] = "既存項目と対象・種類・作成元が違い、指定なしで別の項目として再採番する"
        elif resolution == RESOLUTION_SAME:
            skipped.add(entry.original_name)
        elif resolution is None:
            unresolved.append(f"{entry.original_name}（既存: {entry_state_of(stored_path, stored_text)}）")
    input_names = {entry.original_name for entry in entries}
    misapplied |= {name: "入力に同名の見出しが無い" for name in resolutions if name not in input_names}
    if misapplied:
        raise WebInputError(
            Check.MISTAKE.explain(
                "解消の指定を受け付けない名前があります: "
                + "、".join(f"{name}（{reason}）" for name, reason in sorted(misapplied.items()))
            ),
            next_action=(
                "`--batch-same`・`--batch-distinct`には、同名の既存項目と対象・種類・作成元が一致し"
                "内容が違うとして拒否された見出しのファイル名だけを指定する"
            ),
        )
    if unresolved:
        raise WebInputError(
            Check.MISTAKE.explain(
                "同名の既存項目と対象・種類・作成元が一致し内容が違うため、同じ項目か別の項目かを決められません: "
                + "、".join(unresolved)
            ),
            next_action=_RESOLVE_NEXT_ACTION,
        )
    return skipped


def _assign_filenames(
    private_notes: pathlib.Path,
    entries: list[BatchEntry],
    *,
    existing: set[str],
    now: datetime.datetime,
    case_sensitive: bool,
) -> dict[str, str]:
    timestamp = _wi_filenames.timestamp_prefix(now)
    key = functools.partial(_wi_filenames.comparison_key, case_sensitive=case_sensitive)
    reserved = {key(name) for name in existing}
    assignments = {entry.original_name: entry.original_name for entry in entries if key(entry.original_name) not in reserved}
    reserved |= {key(name) for name in assignments}
    counter = _wi_filenames.next_seq(private_notes, timestamp)
    for entry in entries:
        if entry.original_name in assignments:
            continue
        candidate = f"{timestamp}-{counter:03d}.md"
        while key(candidate) in reserved:
            counter += 1
            candidate = f"{timestamp}-{counter:03d}.md"
        assignments[entry.original_name] = candidate
        reserved.add(key(candidate))
        counter += 1
    return assignments


def _has_inline_value(inline: str) -> bool:
    split = _DEPENDS_ON_VALUE_RE.fullmatch(inline)
    assert split is not None
    return bool(split.group("scalar").strip())


def _transfer_sources(entry: BatchEntry, supplied: set[str], renames: dict[str, str], warnings: list[str]) -> BatchEntry:
    from agent_toolkit._atk.wi import origins

    data = entry.frontmatter.copy()
    removed: set[str] = set()
    if roots := origins.names(data):
        removed.update(set(roots) - supplied)
        if retained := [name for name in roots if name in supplied]:
            data[origins.KEY] = retained
        else:
            del data[origins.KEY]
    for field in ("observes", "observed_by", "proposal_id"):
        value = data.get(field)
        if not isinstance(value, str):
            continue
        if field == "proposal_id" and not value.startswith("answer/"):
            continue
        name = value.split("/", 2)[1] if field == "proposal_id" else value
        if name not in supplied:
            removed.add(name)
            del data[field]
        elif name in renames:
            data[field] = value.replace(name, renames[name], 1)
    if removed:
        warnings.append(f"{entry.original_name}: 一緒に移さないWIへの参照を外しました: {'、'.join(sorted(removed))}")
    if data == entry.frontmatter:
        return entry
    return dataclasses.replace(entry, frontmatter=data, raw_text=_frontmatter.serialize_frontmatter(data, entry.body))


def _rewrite_depends_on(entry: BatchEntry, renames: dict[str, str], *, case_sensitive: bool) -> str:
    content = entry.raw_text
    for field in ("depends_on", "origin_awi"):
        content = _rewrite_references(
            dataclasses.replace(entry, raw_text=content), renames, case_sensitive=case_sensitive, field=field
        )
    return content


def _rewrite_references(entry: BatchEntry, renames: dict[str, str], *, case_sensitive: bool, field: str) -> str:
    key = functools.partial(_wi_filenames.comparison_key, case_sensitive=case_sensitive)
    renames_by_key = {key(original): saved for original, saved in renames.items()}
    raw_dependencies = entry.frontmatter.get(field)
    dependencies: list[typing.Any] = raw_dependencies if isinstance(raw_dependencies, list) else []
    renamed = [value for value in dependencies if isinstance(value, str) and key(value) in renames_by_key]
    if not renamed:
        if isinstance(raw_dependencies, str) and key(raw_dependencies) in renames_by_key:
            raise WebInputError(
                Check.MISTAKE.explain(f"{field}がブロック形式シーケンスではないため読み替えできません: {entry.original_name}"),
                next_action=_DEPENDS_ON_BLOCK_NEXT_ACTION,
            )
        return entry.raw_text
    lines = entry.raw_text.split("\n")
    frontmatter_end = lines.index("---", 1)
    heading_index: int | None = None
    for index in range(1, frontmatter_end):
        heading = re.fullmatch(field + r":(?P<inline>.*)", lines[index])
        if heading is None:
            continue
        if _has_inline_value(heading.group("inline")):
            raise WebInputError(
                Check.MISTAKE.explain(f"{field}がブロック形式シーケンスではないため読み替えできません: {entry.original_name}"),
                next_action=_DEPENDS_ON_BLOCK_NEXT_ACTION,
            )
        heading_index = index
        break
    if heading_index is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{field}のブロックを特定できないため読み替えできません: {entry.original_name}"),
            next_action=_DEPENDS_ON_BLOCK_NEXT_ACTION,
        )
    elements: list[tuple[int, str, str]] = []
    for index in range(heading_index + 1, frontmatter_end):
        element = _DEPENDS_ON_ELEMENT_RE.fullmatch(lines[index])
        if element is None:
            break
        elements.append((index, element.group("indent"), element.group("value")))
    block = "---\n" + "\n".join(lines[heading_index : heading_index + 1 + len(elements)]) + "\n---\n"
    parsed_block = _frontmatter.parse_frontmatter(block)
    if parsed_block is None or parsed_block[0].get(field) != dependencies:
        raise WebInputError(
            Check.MISTAKE.explain(f"{field}の要素行を一意に特定できないため読み替えできません: {entry.original_name}"),
            next_action=_DEPENDS_ON_BLOCK_NEXT_ACTION,
        )
    for (index, indent, value), dependency in zip(elements, dependencies, strict=True):
        if not isinstance(dependency, str) or key(dependency) not in renames_by_key:
            continue
        split = _DEPENDS_ON_VALUE_RE.fullmatch(value)
        assert split is not None
        if split.group("scalar") != dependency:
            raise WebInputError(
                Check.MISTAKE.explain(
                    "depends_onの要素行で値とコメントの境界を特定できないため読み替えできません: "
                    f"{entry.original_name}（{value}）"
                ),
                next_action=f"{field}の要素行から行末のコメントを除き、{_DEPENDS_ON_BLOCK_NEXT_ACTION}",
            )

        lines[index] = f"{indent}- {renames_by_key[key(dependency)]}{split.group('trailing')}"
    return "\n".join(lines)


def _declared_dependencies(entry: BatchEntry) -> list[str]:
    declared = entry.frontmatter.get("depends_on")
    if isinstance(declared, str):
        return [declared]
    if isinstance(declared, list):
        return [value for value in declared if isinstance(value, str)]
    return []


def _dependency_warnings(
    entries: list[BatchEntry],
    *,
    assignments: dict[str, str],
    existing: set[str],
    case_sensitive: bool,
) -> list[str]:
    return _wi_filenames.missing_dependency_warnings(
        [(assignments[entry.original_name], dependency) for entry in entries for dependency in _declared_dependencies(entry)],
        resolvable=set(assignments) | set(assignments.values()) | existing,
        case_sensitive=case_sensitive,
    )


def _report_target(entry: BatchEntry) -> str | None:
    try:
        return _git_remote.normalize_remote_url(entry.frontmatter["target_repo"])
    except ValueError:
        return None


def _parse_batch_entries(
    private_notes: pathlib.Path,
    texts: list[str],
    *,
    home: pathlib.Path | None = None,
    source_texts: list[str] | None = None,
    directories: typing.Sequence[pathlib.Path | None] | None = None,
) -> list[BatchEntry]:
    if not texts:
        raise WebInputError(Check.MISTAKE.explain("取り込む本文が無い"), next_action="取り込む本文を1件以上指定してください")
    entries = [
        entry
        for text, directory in zip(texts, directories or [None] * len(texts), strict=True)
        for entry in parse_show_batch(text, directory)
    ]
    if source_texts is not None:
        _require_matching_source(entries, [entry for text in source_texts for entry in parse_show_batch(text)])
    validate_report_destination(
        private_notes,
        (
            (data.get("source"), _report_target(entry))
            for entry in entries
            for data in (entry.frontmatter,)
            if data.get("type") == WI_TYPE_UWI
            and is_report_entry(entry.body, question_type=data.get("question_type"), metadata=data)
        ),
        home=home,
    )
    return entries


def _require_matching_source(entries: list[BatchEntry], source: list[BatchEntry]) -> None:
    expected: dict[str, str] = {}
    next_action = "元の保存版と取り込み用原稿を照合し、同じ対象と完全な本文を指定する"
    for entry in source:
        if entry.original_name in expected:
            raise WebInputError(
                Check.MISTAKE.explain(f"照合元に同名の項目が複数あります: {entry.original_name}"), next_action=next_action
            )
        expected[entry.original_name] = entry.body
    seen: set[str] = set()
    for entry in entries:
        name = entry.original_name
        if name in seen or expected.get(name) != entry.body:
            raise WebInputError(
                Check.MISTAKE.explain(f"照合元と本文または項目の対応が一致しません: {name}"), next_action=next_action
            )
        seen.add(name)
    if missing := expected.keys() - seen:
        raise WebInputError(
            Check.MISTAKE.explain(f"取り込み対象に見つかりません: {', '.join(sorted(missing))}"), next_action=next_action
        )


def add_batch_entries(
    private_notes: pathlib.Path,
    *,
    texts: list[str],
    now: datetime.datetime,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    resolutions: typing.Mapping[str, str] | None = None,
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    entries = _parse_batch_entries(private_notes, texts)
    mapping, skipped, warnings = _save_batch_entries(private_notes, entries, now, storage, resolutions=resolutions or {})
    warnings.extend(
        with_next_action(reason, action) for reason, action in _import_warnings(entries, mapping, group_attachments=True)
    )
    return mapping, skipped, warnings


def _referenced_attachments(entries: list[BatchEntry]) -> attachments.Changes | None:
    """画面からの取り込みは添付を渡せないため、directoryのない項目は確かめない。
    `atk wi show`の出力で添付の件数を持つ項目は、本文を先に移して添付を後から付けるため、確かめない。
    pyfltr: allow-comment(判断の理由)
    """
    found = []
    for entry in entries:
        if entry.directory is None or entry.attachment_count:
            continue
        try:
            changes = attachment_references.changes(attachment_references.entry_text(entry.body), entry.directory)
        except WebInputError as error:
            raise WebInputError(f"{entry.original_name}: {error.reason}", next_action=error.next_action) from error
        if changes is not None:
            found.append((entry.original_name, changes))
    if found and len(entries) > 1:
        raise WebInputError(
            Check.MISTAKE.explain(
                f"添付を参照する項目は、ほかの項目とまとめて取り込めない: {'、'.join(name for name, _changes in found)}"
            ),
            next_action="示した項目を1件ずつ別の入力に分け、添付と同じディレクトリに置いて取り込む",
        )
    return found[0][1] if found else None


def _save_batch_entries(
    private_notes: pathlib.Path,
    entries: list[BatchEntry],
    now: datetime.datetime,
    storage: _wi_sync.Storage,
    *,
    resolutions: typing.Mapping[str, str],
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    inbox_dir = private_notes
    for entry in entries:
        _wi_web_input.validate_filename(entry.original_name, inbox_dir)
    with storage.mutation(private_notes) as mutation:
        case_sensitive = _wi_filenames.is_case_sensitive(inbox_dir)
        counts = collections.Counter(
            _wi_filenames.comparison_key(entry.original_name, case_sensitive=case_sensitive) for entry in entries
        )
        duplicated = sorted(
            {
                entry.original_name
                for entry in entries
                if counts[_wi_filenames.comparison_key(entry.original_name, case_sensitive=case_sensitive)] > 1
            }
        )
        if duplicated:
            raise WebInputError(
                Check.MISTAKE.explain(f"元ファイル名が重複しています: {'、'.join(duplicated)}"),
                next_action="重複した見出しのファイル名を別名にして再投入する",
            )
        paths = {path.name: path for path in iter_entry_paths(private_notes)}
        archived = wi_archive.records(private_notes)
        existing = paths.keys() | archived.keys()
        if duplicates := paths.keys() & archived.keys():
            raise WebInputError(
                Check.DATA.explain(f"Gitの履歴へ移したWIの台帳と元のパスに同じWIがあります: {', '.join(sorted(duplicates))}"),
                next_action="private-notesの履歴と照合して重複を解消してから取り込む",
            )
        skipped = _skipped_original_names(
            private_notes,
            entries,
            existing=existing,
            paths=paths,
            archived=archived,
            case_sensitive=case_sensitive,
            resolutions=resolutions,
        )
        imported = [entry for entry in entries if entry.original_name not in skipped]
        supplied = {entry.original_name for entry in entries}
        origin_warnings: list[str] = []
        assignments = _assign_filenames(
            private_notes,
            imported,
            existing=existing,
            now=now,
            case_sensitive=case_sensitive,
        )
        renames = {original: saved for original, saved in assignments.items() if original != saved}
        contents = []
        for entry in imported:
            try:
                path = _wi_entries.entry_path(private_notes, assignments[entry.original_name], fallback_date=now.date())
            except ActionableError as error:
                raise WebInputError(error.reason, next_action=error.next_action) from error
            entry = _transfer_sources(entry, supplied, renames, origin_warnings)
            content = _rewrite_depends_on(entry, renames, case_sensitive=case_sensitive)
            contents.append((path, _frontmatter.normalize_newlines(_inbox_content(content)).encode("utf-8")))
        attached = _referenced_attachments(imported)
        with contextlib.ExitStack() as rollback:
            with attached.applied(private_notes, contents[0][0].name) if attached is not None else contextlib.nullcontext():
                for path, data in contents:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    wi_save.write(path, data, exclusive=True)
                    rollback.callback(path.unlink, missing_ok=True)
            rollback.pop_all()
        warnings = _dependency_warnings(
            imported,
            assignments=assignments,
            existing=existing,
            case_sensitive=case_sensitive,
        )
        warnings.extend(origin_warnings)
        count = len(imported)
        if count:
            mutation.commit(
                f"chore: add {count} imported {'item' if count == 1 else 'items'}",
                [str(path.relative_to(private_notes)) for path, _ in contents]
                + (attached.relative_paths(private_notes) if attached is not None else []),
            )
    mapping = [(entry.original_name, assignments[entry.original_name]) for entry in imported]
    return mapping, [entry.original_name for entry in entries if entry.original_name in skipped], warnings


def _collect_batch_texts(args: argparse.Namespace) -> list[str]:
    body_files = getattr(args, "body_file", None)
    if body_files:
        try:
            return read_body_files(body_files)
        except WebInputError as error:
            _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
            sys.exit(1)
    text = _wi_cli_input.collect_message_via_editor(strip=False)
    if text is None:
        sys.exit(1)
    return [text]


def _cli_resolutions(args: argparse.Namespace) -> dict[str, str]:
    resolutions: dict[str, str] = {name: RESOLUTION_SAME for name in getattr(args, "batch_same", None) or ()}
    resolutions.update({name: RESOLUTION_DISTINCT for name in getattr(args, "batch_distinct", None) or ()})
    return resolutions


def cmd_add_batch(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    home: pathlib.Path,
    *,
    prepare_storage: Callable[[], pathlib.Path] | None = None,
) -> None:
    texts = _collect_batch_texts(args)
    resolutions = _cli_resolutions(args)
    if is_agent_environment() and (text := next((item for item in texts if _user_comment.has_reserved_heading(item)), None)):
        _outcome.report_failure(
            f"投入を拒否した: {_user_comment.AGENT_USER_COMMENT_ADD_ERROR}",
            next_action=_provisional.comment_guidance(text, _user_comment.AGENT_USER_COMMENT_ADD_NEXT_ACTION),
            check=Check.AUTHORITY,
        )
        sys.exit(1)
    try:
        source_paths = getattr(args, "batch_source_file", None)
        source_texts = read_body_files(source_paths, option="--batch-source-file") if source_paths else None
        body_files = getattr(args, "body_file", None)
        entries = _parse_batch_entries(
            private_notes,
            texts,
            home=home,
            source_texts=source_texts,
            directories=[pathlib.Path(path).expanduser().absolute().parent for path in body_files or []]
            or [pathlib.Path.cwd()],
        )
        if prepare_storage is not None:
            private_notes = prepare_storage()
        mapping, skipped, warnings = _save_batch_entries(
            private_notes, entries, now, _wi_sync.DEFAULT_STORAGE, resolutions=resolutions
        )
    except WebInputError as error:
        _outcome.report_failure(f"投入を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except subprocess.CalledProcessError:
        _outcome.report_failure(
            "リモート同期に失敗した。確定済みの本文を以下に再表示する",
            next_action=_wi_cli_input.unsynced_next_action(private_notes),
        )
        for text in texts:
            print("---", file=sys.stderr)
            print(text, file=sys.stderr)
        sys.exit(1)
    _wi_cli_input.discard_draft()
    _outcome.report_success(f"{len(mapping)}件をinboxへ取り込んだ")
    for original, saved in mapping:
        renamed = f"（{original} -> {saved}）" if original != saved else ""
        print(f"  {shorten_home(_wi_entries.entry_path(private_notes, saved), home)}{renamed}")
    designated = [original for original in skipped if resolutions.get(original) == RESOLUTION_SAME]
    matched = [original for original in skipped if original not in designated]
    if matched:
        print(f"{len(matched)}件スキップ（同名の既存項目と保存内容が一致）:")
        for original in matched:
            print(f"  {original}")
        print(f"  {_SKIPPED_AS_DISTINCT_HINT}{_REDO_HINT}")
    if designated:
        print(f"{len(designated)}件スキップ（--batch-sameで同じ項目と指定）:")
        for original in designated:
            print(f"  {original}")
        print(f"  {_SKIPPED_AS_DISTINCT_HINT}")
    for warning in warnings:
        _outcome.report_warning(warning, next_action=MISSING_DEPENDENCY_NEXT_ACTION)
    for reason, action in _import_warnings(entries, mapping, group_attachments=False):
        _outcome.report_warning(reason, next_action=action)


def _import_warnings(
    entries: list[BatchEntry], mapping: list[tuple[str, str]], *, group_attachments: bool
) -> typing.Iterator[tuple[str, str]]:
    saved_names = dict(mapping)
    missing = []
    for entry in entries:
        if entry.original_name not in saved_names:
            continue
        saved = saved_names[entry.original_name]
        if entry.attachment_count and group_attachments:
            missing.append(f"{saved}（{entry.attachment_count}件）")
        elif entry.attachment_count:
            yield (
                f"{saved}は本文だけを取り込んだ。元のWIには添付が{entry.attachment_count}件ある",
                f"添付を移す元から受け取り、`atk wi attach {saved} <ファイル>...`で付ける",
            )
        if entry.frontmatter["type"] == WI_TYPE_AWI and _provisional.undeliverable(entry.frontmatter, entry.body):
            yield (
                f"{saved}の{_provisional.DELIVERY_ERROR}",
                _provisional.FORMAT_GUIDANCE,
            )
    if missing:
        yield (
            "未取り込みの添付: " + "、".join(missing) + "。",
            "移す元から添付を受け取り、WIごとに`atk wi attach <WI名> <ファイル>...`で付ける",
        )
