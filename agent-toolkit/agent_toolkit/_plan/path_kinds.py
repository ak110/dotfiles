from __future__ import annotations

import os
import pathlib

from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _locations


def _resolve(path: pathlib.Path) -> pathlib.Path:
    return path.expanduser().resolve(strict=False)


def _legacy_direct_name(file_path: str, home: pathlib.Path | str | None) -> str | None:
    """旧`~/.claude/plans/`直下のファイル名を返す。"""
    if not file_path:
        return None
    try:
        path = _resolve(pathlib.Path(file_path))
        plans_dir = _resolve(_locations.legacy_plans_root(home))
        relative = path.relative_to(plans_dir)
    except OSError, ValueError:
        return None
    if len(relative.parts) != 1:
        return None
    return relative.parts[0]


def _new_plan_kind(file_path: str | os.PathLike[str], home: pathlib.Path | str | None) -> _bundle_kinds.BundleKind | None:
    """`~/.claude/plans`または`private-notes/plans/`内の計画ファイルの種別を返す。"""
    try:
        path = _resolve(pathlib.Path(file_path))
        working_roots = tuple(_resolve(_locations.working_lists_root(home, d)) for d in _locations.PLAN_DIRECTORIES)
        notes = _locations.private_notes_root(home=home)
        saved_roots = tuple(_resolve(_locations.saved_plans_root(notes, d)) for d in _locations.PLAN_DIRECTORIES)
        root = next(candidate for candidate in (*working_roots, *saved_roots) if path.is_relative_to(candidate))
        candidate = _locations.main_candidate_path(path)
        if candidate is None:
            return None
        candidate_rel = candidate.relative_to(root)
        if root in working_roots and len(candidate_rel.parts) == 1:
            _locations.validate_working_plan_relative_path(candidate_rel)
        else:
            try:
                _locations.validate_plan_relative_path(candidate_rel)
            except ValueError:
                _locations.validate_migrated_plan_relative_path(candidate_rel)
    except OSError, StopIteration, ValueError:
        return None
    return _bundle_kinds.kind_of_name(path.name)


def _kind_of_file(file_path: str, home: pathlib.Path | str | None = None) -> _bundle_kinds.BundleKind | None:
    name = _legacy_direct_name(file_path, home)
    if name is not None:
        return _bundle_kinds.kind_of_name(name)
    try:
        path = _locations.resolve_plan_file(file_path, home=home)
    except OSError, ValueError:
        return None
    return _new_plan_kind(path, home)


def is_plan_main_file(file_path: str, *, home: pathlib.Path | str | None = None) -> bool:
    return _kind_of_file(file_path, home) is _bundle_kinds.MAIN


def is_plan_adjunct_file(file_path: str) -> bool:
    return _kind_of_file(file_path) is _bundle_kinds.BUGS


def is_plan_handoff_file(file_path: str) -> bool:
    return _kind_of_file(file_path) is _bundle_kinds.HANDOFF
