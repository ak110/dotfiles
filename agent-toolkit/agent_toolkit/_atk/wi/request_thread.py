from __future__ import annotations

import collections
from pathlib import Path
from typing import NamedTuple

from agent_toolkit._atk.wi import archive, entries, entry_index, frontmatter, origins, sync, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES, WI_STATES
from agent_toolkit._common import wi_archive
from agent_toolkit._git import command


def _originals(notes: Path, path: Path) -> list[str]:
    missing = ["この保存先の最初の本文を復元できません。"]
    if archive.is_shallow(notes):
        return missing
    relative = path.relative_to(notes).as_posix()
    log = command.run(["log", "--reverse", "--format=%H", "--", relative], cwd=notes, capture_output=True, text=True)
    if log.returncode or not log.stdout.strip():
        return missing
    versions: list[str] = []
    for oid in log.stdout.splitlines():
        result = command.run(["show", f"{oid}:{relative}"], cwd=notes, capture_output=True)
        if result.returncode:
            break
        data, body = frontmatter.parse_frontmatter(frontmatter.decode_entry_text(result.stdout)) or ({}, "")
        if not body:
            break
        if data.get("state") == "processing":
            if not versions:
                versions.append(body.strip())
            break
        versions.append(body.strip())
    if not versions:
        return missing
    sections = [f"この保存先の最初の本文\n{versions[0]}"]
    if versions[-1] != versions[0]:
        sections.append(f"着手前の最後の本文\n{versions[-1]}")
    return sections


def _turn(text: str, kind: str | None, state: str) -> str:
    if state not in WI_ACTIVE_STATES:
        return "終了"
    if kind == "uwi":
        thread = uwi_thread.parse_or_none(uwi_thread.body_of(text))
        if thread and thread.pending_user_posts():
            return "エージェントの番"
        if uwi_scan.is_report(text):
            return "回答不要"
        if not uwi_scan.is_uwi_answered(text):
            return "ユーザーの番"
    return "エージェントの番"


class Section(NamedTuple):
    name: str
    title: str
    body: str
    thread: uwi_thread.Thread | None = None


def sections_for(notes: Path, name: str, *, omit_current: bool = False) -> list[Section]:
    with sync.repo_lock(notes):
        rows, roots, incomplete = _snapshot(notes, name)
    sections: list[Section] = []
    if incomplete:
        sections.append(Section("", "一部を取得できません", "元の依頼や続きに、読み取れないWIがあります。"))
    for path, _, text, state, kind in rows:
        _, body = frontmatter.parse_frontmatter(text) or ({}, text)
        turn = _turn(text, kind, state)
        if path.name in roots:
            versions = _originals(notes, path)
            unchanged = versions[-1].partition("\n")[2] == body.strip()
            for index, version in enumerate(versions):
                heading, _, original = version.partition("\n")
                if omit_current and name == path.name and original == body.strip():
                    continue
                status = f" · {turn}" if unchanged and index == len(versions) - 1 else ""
                sections.append(Section(path.name, f"元のAWI: {path.name} · {heading}{status}", original))
            if unchanged:
                continue
        if omit_current and path.name == name:
            continue
        thread = uwi_thread.parse_or_none(body) if kind == "uwi" else None
        sections.append(Section(path.name, f"{(kind or 'WI').upper()} {path.name} · {turn}", body.strip(), thread))
    return sections


def read(notes: Path, name: str) -> list[tuple[str, str]]:
    result = []
    for section in sections_for(notes, name):
        if not section.thread:
            result.append((section.title, section.body))
            continue
        lines = []
        for post in section.thread.posts:
            author = "ユーザー" if post.author == uwi_thread.AUTHOR_USER else "エージェント"
            lines.extend([f"{author} · {post.at}", post.question or "", post.body])
            lines.extend(f"- {choice.label} {choice.description}".rstrip() for choice in post.choices)
        lines.append(section.thread.tail.strip())
        result.append((section.title, "\n\n".join(line for line in lines if line)))
    return result


def _snapshot(notes: Path, name: str) -> tuple[list[entries.EntryRecord], set[str], bool]:
    index = entry_index.EntryIndex(notes, cache_path=entry_index.default_cache_path(), save=False)
    current, warnings = index.scan(WI_STATES)
    metadata = {key: record.metadata for key, record in wi_archive.records(notes).items()}
    metadata.update({row.path.name: row.metadata for row in current})
    ancestors = {key: origins.parents(data) for key, data in metadata.items()}
    for key, data in metadata.items():
        child = data.get("observed_by")
        if isinstance(child, str) and child in ancestors:
            ancestors[child].append(key)
    children: dict[str, set[str]] = collections.defaultdict(set)
    for key, sources in ancestors.items():
        for parent in sources:
            if parent in metadata:
                children[parent].add(key)
    family: set[str] = set()
    pending = [name]
    while pending:
        key = pending.pop()
        if key in family:
            continue
        family.add(key)
        pending.extend(ancestors.get(key, []))
    roots = {key for key in family if key in metadata and not ancestors[key] and metadata[key].get("type") == "awi"}
    pending = list(family)
    descendants: set[str] = set()
    while pending:
        key = pending.pop()
        if key not in descendants:
            descendants.add(key)
            pending.extend(children[key])
    names = sorted((family | descendants) & metadata.keys(), key=lambda key: (key not in roots, key))
    rows, missing = entries.read_named_entries(notes, [(key, key) for key in names], target_repo=None)
    incomplete = bool(missing or any(warning["filename"] in family for warning in warnings) or family - metadata.keys())
    return rows, roots, incomplete
