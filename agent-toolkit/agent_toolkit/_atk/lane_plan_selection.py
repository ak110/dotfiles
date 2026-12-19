from __future__ import annotations

import contextlib
import pathlib
from collections.abc import Callable, Generator

import yaml

from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import selection, structure

_RESUME = "再開位置"


def _retarget(path: pathlib.Path, source: pathlib.Path, saved: pathlib.Path) -> None:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except yaml.YAMLError as error:
        raise ValueError(Check.MISTAKE.explain(f"選定原本のYAMLが不正: {path}")) from error
    raw = selection.raw_decisions(document)
    normalized = selection.decisions(document)
    if raw is None or normalized is None:
        raise ValueError(f"選定原本の項目を読めない: {path}")
    changes = []
    references = []
    for row, item in zip(raw, normalized, strict=True):
        if not isinstance(row, dict) or not isinstance(item, dict):
            raise ValueError(Check.MISTAKE.explain(f"選定原本の項目が写像ではない: {path}"))
        previous = row.get(_RESUME)
        changed = selection.replace_working_resume_path(previous, source, saved)
        if changed != previous:
            changes.append((row, changed))
            references.append(item)
        elif selection.resume_plan_path(previous) == str(saved):
            references.append(item)
    if not changes:
        return
    metadata, errors = structure.parse_plan_metadata(saved.read_text(encoding="utf-8"))
    if metadata is None or errors:
        raise ValueError(f"保存版の関連WIを読めない: {saved}")
    related = {wi for wi, _ in metadata.related_wi}
    if missing := {str(item.get(selection.WI_KEY)) for item in references} - related:
        raise ValueError(Check.MISTAKE.explain(f"再開位置の記録の関連WIにない: {saved}: {sorted(missing)}"))
    lanes = {lane for item in references if isinstance(lane := item.get(selection.LANE_KEY), str) and lane != "なし"}
    if len(lanes) > 1:
        raise ValueError(Check.MISTAKE.explain(f"同じ再開計画を別レーンへ割り当てている: {saved}: {sorted(lanes)}"))
    for row, changed in changes:
        row[_RESUME] = changed
    atomic_write(path, yaml.safe_dump(document, allow_unicode=True, sort_keys=False), fsync=True)


@contextlib.contextmanager
def locked_retarget(path: pathlib.Path, source: pathlib.Path) -> Generator[Callable[[pathlib.Path], None]]:
    if not path.parent.is_dir():
        yield lambda _saved: None
        return
    with path.with_name(path.name + ".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            yield lambda saved: _retarget(path, source.resolve(), saved)
        finally:
            release_lock(lock)
