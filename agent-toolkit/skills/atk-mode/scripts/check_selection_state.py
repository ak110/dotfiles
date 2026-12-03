from __future__ import annotations

import contextlib
import json
import pathlib
import typing

import selection_contract
import yaml
from agent_toolkit._atk import lane_records
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import selection as _selection
from check_selection_common import (
    _FIX_CONTENT,
    _FIX_PATHS,
    InputError,
)
from check_selection_loading import repair_compact_lane_bound
from check_selection_verify import check


def _resolve_work_dir(value: pathlib.Path | None) -> pathlib.Path:
    if value is not None:
        if not value.is_dir():
            raise InputError(f"`--work-dir`がディレクトリではない: {value}", next_action=_FIX_PATHS)
        return value.resolve()
    result = _git_command.run(["rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise InputError(f"現在のディレクトリからGitルートを解決できない: {result.stderr.strip()}", next_action=_FIX_PATHS)
    return pathlib.Path(result.stdout.strip())


def _mark_integrated(selection: dict[str, object], lanes: set[str], processed_wis: set[str] | None) -> None:
    items = typing.cast(list[dict[str, object]], selection.get(_selection.DECISIONS_KEY, selection.get("decisions")))
    for item in items:
        lane = item.get(_selection.LANE_KEY, item.get("lane"))
        if (
            lane in lanes
            and _selection.lane_owns(item, lane)
            and (processed_wis is None or str(item.get(_selection.WI_KEY, item.get("awi"))) in processed_wis)
        ):
            item[_selection.INTEGRATION_STATE_KEY] = _selection.INTEGRATED
    rows = typing.cast(list[dict[str, object]], _selection.lane_costs(selection))
    for row in rows:
        if row[_selection.LANE_KEY] in lanes and all(
            item.get(_selection.INTEGRATION_STATE_KEY) == _selection.INTEGRATED
            for item in items
            if _selection.lane_owns(item, row[_selection.LANE_KEY])
        ):
            row[_selection.INTEGRATION_STATE_KEY] = _selection.INTEGRATED
    selection[_selection.lane_rows_key(selection)] = rows


def _handoff_observations(selection: dict[str, object], names: set[str]) -> set[str]:
    items = typing.cast(list[dict[str, object]], selection.get(_selection.DECISIONS_KEY, selection.get("decisions")))
    found = {str(item.get(_selection.WI_KEY, item.get("awi"))): item for item in items}
    if names - found.keys():
        raise InputError(f"観測を引き継ぐWIが選定に無い: {sorted(names - found.keys())}", next_action=_FIX_CONTENT)
    lanes: set[str] = set()
    integrated = _selection.integrated_lanes(selection)
    for name in sorted(names):
        item = found[name]
        lane = item.get(_selection.LANE_KEY, item.get("lane"))
        if not isinstance(lane, str) or not lane_records.LANE.fullmatch(lane) or _selection.wi_is_integrated(item, integrated):
            raise InputError(f"{name}: レーン所属の未統合WIを指定する", next_action=_FIX_CONTENT)
        item[_selection.OBSERVATION_OWNER_KEY] = _selection.OBSERVATION_OWNER_MAIN
        lanes.add(lane)
    return lanes


def _output_contents(path: pathlib.Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _observation_record_paths(path: pathlib.Path, lanes: set[str], owner: str | None) -> list[pathlib.Path]:
    if not lanes:
        return []
    selected = str(path.resolve())
    matches: dict[str, list[pathlib.Path]] = {}
    for entry in lane_records.list_resources(owner)["records"]:
        record = entry["record"]
        lane = record.get("lane")
        if (
            isinstance(lane, str)
            and lane in lanes
            and record.get("selection_file") == selected
            and not lane_records.recovered(record)
        ):
            matches.setdefault(lane, []).append(pathlib.Path(entry["record_path"]))
    results = []
    for lane in sorted(lanes):
        choices = matches.get(lane, [])
        if len(choices) > 1 or (owner is not None and not choices):
            raise ValueError(f"{lane}: 選定原本と一致する所有登録を特定できない。--lane-session-idで対象別の所有IDを指定する")
        results.extend(choices)
    return results


def _save_selection(
    path: pathlib.Path,
    original: bytes | None,
    selection: dict[str, object],
    *,
    observation_lanes: set[str],
    lane_session_id: str | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    record_paths = _observation_record_paths(path, observation_lanes, lane_session_id)
    # 本体の置換でinodeが変わっても、別の書込主体は同じロックを使う。pyfltr: allow-comment
    with contextlib.ExitStack() as stack, lock_path.open("a+", encoding="utf-8") as lock:
        snapshots = []
        for record_path in record_paths:
            stack.enter_context(lane_records.lane_locked(record_path, blocking=False))
            record = json.loads(record_path.read_text(encoding="utf-8"))
            if (
                record.get("session_id") != record_path.parent.name
                or record.get("record_path") != str(record_path)
                or record.get("lane") != record_path.stem
                or record.get("selection_file") != str(path.resolve())
                or lane_records.recovered(record)
            ):
                raise ValueError(f"観測を引き継ぐレーンの所有登録が変わった: {record_path}")
            phase = (record.get("integration") or {}).get("phase")
            if phase is not None and phase != "finalized":
                raise ValueError(f"統合途中には観測を引き継げない: {record_path.stem} ({phase})")
            record["selection"] = lane_records.selection_snapshot(selection, record["lane"])
            snapshots.append((record_path, record))
        acquire_lock(lock)
        try:
            if _output_contents(path) != original:
                raise OSError(f"読取後に別の実行が保存先を更新した: {path}")
            # 選定原本の失効時はこの控えを使うため、原本より先に保存する。pyfltr: allow-comment
            for record_path, record in snapshots:
                lane_records.save(record_path, record)
            atomic_write(path, yaml.safe_dump(selection, allow_unicode=True, sort_keys=False))
        finally:
            release_lock(lock)


def _repair_lane_bound(selection_file: pathlib.Path, work_dir: pathlib.Path, output: pathlib.Path) -> int:
    try:
        original = _output_contents(output)
        document, count = repair_compact_lane_bound(selection_file, work_dir)
        errors = check(selection_file, work_dir, _plan_file.private_notes_root(), selection=document)
        if errors:
            raise InputError("\n".join(error.reason for error in errors), next_action=_FIX_CONTENT)
        _save_selection(output, original, document, observation_lanes=set(), lane_session_id=None)
    except (OSError, ValueError) as error:
        _next_action.report(str(error), next_action=error.next_action if isinstance(error, InputError) else _FIX_CONTENT)
        return 2
    print(f"保存先: {output.resolve()}\n対象候補: N={count}、上限B={selection_contract.lane_bound(count)}")
    return 0
