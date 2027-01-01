from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

from agent_toolkit._common import host_homes, session_record_paths
from agent_toolkit._common.session_family import (
    _codex_record_thread_id,
    _CollectedRecord,
    _load_records_checked,
    _Record,
    _resolve_claude_transcript,
    _Runtime,
)
from agent_toolkit._common.session_family import (
    _collect_records as _collect_family_records,
)
from agent_toolkit._common.session_record_paths import RECORD_ENGINES, RecordLocator

__all__ = [
    "scan_roots",
    "walk_records",
    "_resolve_claude_transcript",
    "_collect_records",
    "_codex_record_thread_id",
]


def scan_roots() -> tuple[Path, Path, Path]:
    return host_homes.claude_config_dir() / "projects", *session_record_paths.codex_record_roots(
        host_homes.codex_home().absolute()
    )


def walk_records(roots: tuple[Path, Path, Path], on_error: Callable[[OSError], None]) -> Iterator[tuple[str, Path, Path]]:
    projects, sessions, archive = roots
    # Codexは会話の保管と解除で記録を移すため、両方向の移動を見つけられるよう保管先を前後に調べる。
    # pyfltr: allow-comment(外部制約)
    for root in (projects, archive, sessions, archive):
        for directory, _, names in root.walk(on_error=on_error):
            for name in names:
                if name.endswith(session_record_paths.RECORD_SUFFIX) and (
                    root == projects or name.startswith(session_record_paths.CODEX_ROLLOUT_PREFIX)
                ):
                    path = directory / name
                    yield str(path) if root == projects else name, path, root


def _fork_parent(records: list[_Record]) -> str | None:
    for record in records:
        if record.entry.get("type") == "session_meta":
            payload = record.entry.get("payload")
            if isinstance(payload, dict) and isinstance(parent := payload.get("forked_from_id"), str):
                return parent or None
    return None


def _fork_context(records: list[_Record], parent: list[_Record] | None) -> tuple[tuple[_Record, ...], bool]:
    child_rows = [row for row in records if row.entry.get("type") != "session_meta"]
    if parent is None:
        return tuple(child_rows), False
    parent_rows = (row for row in parent if row.entry.get("type") != "session_meta")
    matched = []
    for child, original in zip(child_rows, parent_rows, strict=False):
        if (child.entry.get("type"), child.entry.get("payload")) != (original.entry.get("type"), original.entry.get("payload")):
            break
        matched.append(child)

    return (tuple(matched), True) if matched else (tuple(child_rows), False)


def _collect_records(
    transcript_path, main_records, codex_home=None, boundary=None, *, locator=None, session_resolver=None, **options
):
    if session_resolver is None:
        locator = locator or RecordLocator(codex_home=Path(codex_home) if codex_home else None)

        def resolve(session_id: str) -> tuple[Path, _Runtime] | None:
            found = locator.find(session_id, refresh_missing=False)
            if found is None or found.engine not in RECORD_ENGINES or (found.engine == "codex" and len(found.paths) > 1):
                return None
            return found.paths[0], cast(_Runtime, found.engine)

        session_resolver = resolve
    collected, unresolved = _collect_family_records(
        transcript_path, main_records, boundary, session_resolver=session_resolver, **options
    )
    by_id = {item.record_id: item.records for item in collected}
    loader = options.get("record_loader", _load_records_checked)
    result: list[_CollectedRecord] = []
    for item in collected:
        parent = _fork_parent(item.records) if item.runtime == "codex" else None
        if parent is None:
            result.append(item)
            continue
        parent_rows = by_id.get(f"codex:{parent}")
        if parent_rows is None:
            resolved = session_resolver(parent)
            if resolved is not None and resolved[1] == "codex" and resolved[0] != item.path:
                parent_rows = loader(str(resolved[0])).records
        context, known = _fork_context(item.records, parent_rows)
        excluded = {row.line for row in context}
        result.append(
            item._replace(
                records=[row for row in item.records if row.line not in excluded],
                fork_context=context,
                fork_parent=parent,
                fork_attribution_known=known,
            )
        )
    return result, unresolved
