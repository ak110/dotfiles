from __future__ import annotations

import os
import pathlib
from collections.abc import Sequence

from agent_toolkit._atk.selection_validation import LANE_NONE
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import locations
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan.structure import parse_plan_metadata
from agent_toolkit._plan.structure.parsing import is_awi_plan

NEXT_RESUME_PLAN = "同じ再開計画を指す項目を同じレーンへまとめる"

_NEXT_RESUME_PATH = "再開する処理対象WI一覧の絶対パスと対象WIを確かめる"


def _resume_plan_reference(value: object) -> tuple[str, pathlib.Path | None] | None:
    candidate = _selection.resume_plan_path(value)
    if candidate is None:
        return None
    notes = locations.private_notes_root().absolute()
    path = pathlib.Path(candidate).expanduser()
    if not path.is_absolute():
        if pathlib.PureWindowsPath(candidate).is_absolute() or pathlib.PurePosixPath(candidate).is_absolute():
            return candidate, None
        path = notes.joinpath(*locations.relative_resume_plan_path(candidate).parts)

    roots = tuple(
        root
        for directory in locations.PLAN_DIRECTORIES
        for root in (locations.working_plans_root().absolute().with_name(directory), notes / directory)
    )
    if not any(path.is_relative_to(root) for root in roots):
        return str(path), None
    directory, relative_path, saved = locations.locate_plan_input(path, private_notes=notes)
    if saved:
        return os.path.normcase(f"{directory}/{relative_path.as_posix()}"), path
    if path.is_file():
        portable = locations.to_portable_plan_file(path, private_notes=notes)
        return os.path.normcase(portable.removeprefix(locations.PORTABLE_PLAN_PREFIX)), path
    return os.path.normcase(str(path)), path


def resume_plan_id(value: object) -> str | None:
    reference = _resume_plan_reference(value)
    return reference[0] if reference is not None else None


def resume_plan_errors(items: Sequence[dict[str, object]], *, check_plan_body: bool) -> list[ActionableError]:
    assigned: dict[str, tuple[str, str]] = {}
    errors: list[ActionableError] = []
    for item in items:
        lane = item.get(_selection.LANE_KEY)
        if not isinstance(lane, str) or lane == LANE_NONE:
            continue
        awi = str(item[_selection.WI_KEY])
        try:
            reference = _resume_plan_reference(item.get("再開位置"))
        except (OSError, ValueError) as error:
            detail = f"再開位置が不正です: {awi}: {error}"
            if isinstance(error, ValueError):
                detail = Check.MISTAKE.explain(detail)
            errors.append(ActionableError(detail, next_action=_NEXT_RESUME_PATH))
            continue
        if reference is None:
            continue
        plan, path = reference
        if check_plan_body and path is not None:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as error:
                errors.append(ActionableError(f"再開位置の記録を読めない: {path}: {error}", next_action=_NEXT_RESUME_PATH))
            else:
                if is_awi_plan(text):
                    metadata, _errors = parse_plan_metadata(text)
                    if metadata is None or awi not in {name for name, _summary in metadata.related_wi}:
                        errors.append(
                            ActionableError(
                                Check.MISTAKE.explain(f"再開位置の記録の関連WIにない: {path}: {awi}"),
                                next_action=_NEXT_RESUME_PATH,
                            )
                        )
        previous = assigned.setdefault(plan, (awi, lane))
        if previous[1] != lane:
            errors.append(
                ActionableError(
                    Check.MISTAKE.explain(
                        f"同じ再開計画を別レーンへ割り当てている: {plan}: {previous[0]}（{previous[1]}）と{awi}（{lane}）"
                    ),
                    next_action=NEXT_RESUME_PLAN,
                )
            )
    return errors
