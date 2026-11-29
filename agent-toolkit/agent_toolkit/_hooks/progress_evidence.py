"""通常の点検に使うWI・起動・受領の証拠を読み取る。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable, Sequence
from functools import cache, partial
from typing import TYPE_CHECKING, Literal

from agent_toolkit._common import json_lines, task_documents
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

if TYPE_CHECKING:
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
    from agent_toolkit._common.session_registry import ResumeInfo, SessionResolution

_MAX_RECORD_BYTES = 512 * 1024
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_START_LINE = re.compile(r"^(\S+) (着手待ち|実着手|実再開): (\S+)$")

type Publication = Literal["published", "not_covered", "unknown"]
type RepositoryIdentity = tuple[pathlib.Path, pathlib.Path, str]
type SelectionReader = Callable[[pathlib.Path, str], object]
type Reflection = tuple[bool | None, bool | None, float | None]
_UNKNOWN_REFLECTION: Reflection = (None, None, None)


@dataclasses.dataclass
class Assignments:
    wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    targets: set[str] = dataclasses.field(default_factory=set)
    repository_wide: set[str] = dataclasses.field(default_factory=set)
    ended_wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    selection: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    observation_only: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    uncertain: set[str] = dataclasses.field(default_factory=set)
    started: dict[tuple[str, str], tuple[float, bool]] = dataclasses.field(default_factory=dict)
    complete: bool = False

    def for_wi(self, target: str, name: str) -> bool | None:
        if (target, name) in self.wis:
            return True
        if (
            self.complete
            and target not in self.uncertain
            and (target not in self.repository_wide or (target, name) in self.ended_wis)
        ):
            return False
        return None


def _text(path: pathlib.Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("点検資料が通常ファイルではない")
    with path.open("rb") as stream:
        data = stream.read(_MAX_RECORD_BYTES + 1)
    if len(data) > _MAX_RECORD_BYTES:
        raise ValueError("点検資料の読取上限を超えた")
    return data.decode("utf-8")


def _source(root: pathlib.Path, raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("証拠の参照がない")
    source = pathlib.Path(raw)
    if not source.is_absolute() or not source.resolve().is_relative_to(root.resolve()):
        raise ValueError("対象一覧が所有する証拠ではない")
    return _text(source)


def _published(repo: pathlib.Path, integrated: str | None, public: str | None) -> Publication:
    if integrated is None or public is None:
        return "unknown"
    result = git.run(
        ["merge-base", "--is-ancestor", integrated, public],
        cwd=repo,
        capture_output=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode == 0:
        return "published"
    return "not_covered" if result.returncode == 1 else "unknown"


def _wait_receipt_names(
    path: pathlib.Path, session: str, current: SessionResolution, root: pathlib.Path, *, targets: bool
) -> frozenset[str]:
    from agent_toolkit._agents_server import shared_layout, wait_delivery, wait_run  # pylint: disable=import-outside-toplevel

    owner = current.owner_root_session_id
    if owner is None or not path.is_absolute() or path.is_symlink() or not path.is_file():
        return frozenset()
    wait_root = shared_layout.status_directory(owner) / "wait-results"
    if path.resolve().parent.parent != wait_root.resolve() or path.stat().st_size > _MAX_RECORD_BYTES:
        return frozenset()
    run = wait_run.read_run(path)
    if (
        not isinstance(run, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun))
        or run.exit_code != 0
        or run.stream != "stdout"
        or session not in run.targets
    ):
        return frozenset()
    names: set[str] = set()
    parse = wait_delivery.assignment_targets if targets else wait_delivery.assignment_wis
    for line in json_lines.split_lines(run.output):
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("session_id") != session:
            continue
        for notice in row.get("notices") or ():
            if not isinstance(notice, dict) or not isinstance(body := notice.get("body"), str):
                continue
            names.update(parse(wait_delivery.assignment_notice_body(session, body)))
        if row.get("status") == "completed" and (receipt := row.get("agent_message_path")):
            body = _source(root, receipt)
            info = current.resume_info or current.handoff_info
            if info is not None and any(
                n == run.result_turns.get(session) and text.strip() == body.strip()
                for n, text in info.launch_info.final_responses
            ):
                names.update(parse(body))
    return frozenset(names)


def _selection_document(root: pathlib.Path, path: str) -> object:
    import yaml  # pylint: disable=import-outside-toplevel

    try:
        return yaml.safe_load(_source(root, path))
    except OSError, ValueError, yaml.YAMLError:
        return None


def _current_lane(
    info: ResumeInfo, inputs: dict[str, str], root: pathlib.Path, selection_document: SelectionReader
) -> tuple[pathlib.Path, frozenset[str], frozenset[str]] | None:
    from agent_toolkit._atk import lane_records  # pylint: disable=import-outside-toplevel
    from agent_toolkit._plan import selection as wi_selection  # pylint: disable=import-outside-toplevel

    lane = inputs.get("レーン識別子", "")
    path = pathlib.Path(inputs.get("所有登録", ""))
    if (
        inputs.get("担当種別") != "レーン担当"
        or not lane_records.LANE.fullmatch(lane)
        or not path.is_absolute()
        or path != lane_records.session_directory(path.parent.name) / f"{lane}.json"
    ):
        return None
    record = json.loads(_text(path))
    if (
        record["session_id"] != path.parent.name
        or record["lane"] != lane
        or record["base_branch"] != inputs.get("統合先branch")
        or record["selection_file"] != inputs.get("選定結果の出力先ファイル")
        or pathlib.Path(record["worktree"]).resolve() != pathlib.Path(info.cwd).resolve()
    ):
        return None
    saved = record["selection"]
    document = selection_document(root, record["selection_file"])
    decisions = wi_selection.decisions(document)
    if decisions is not None:
        saved = lane_records.selection_snapshot(document, lane)
    selected, finished = saved["lane_wis"], saved["processed_wis"]
    if (
        not isinstance(selected, list)
        or not isinstance(finished, list)
        or not all(isinstance(name, str) and DATED_NAME.fullmatch(name) for name in [*selected, *finished])
    ):
        return None
    pending = frozenset(selected) - frozenset(finished)
    observation = frozenset(
        row[wi_selection.WI_KEY]
        for row in decisions or ()
        if isinstance(row, dict)
        and row.get(wi_selection.LANE_KEY) == lane
        and isinstance(row.get(wi_selection.WI_KEY), str)
        and DATED_NAME.fullmatch(row[wi_selection.WI_KEY])
        and str(row.get("再開位置", "")).startswith("反映後の観測だけが残る")
    )
    return pathlib.Path(record["common_dir"]).resolve(), pending, observation


def _starts(root: pathlib.Path, inputs: dict, pending: frozenset[str], now: float) -> dict[str, tuple[float, bool]]:
    events: dict[str, tuple[float, bool]] = {}
    lines = _source(root, inputs.get("引き継ぎ記録先")).splitlines()
    for line in lines:
        match = _START_LINE.fullmatch(line)
        if match:
            time, event, names = match.groups()
            stamp = _checked(partial(_timestamp, time, now), None)
            if stamp is None:
                continue
            for name in names.split(","):
                previous = events.get(name)
                started = event != "着手待ち"
                if name in pending and (previous is None or (stamp >= previous[0])):
                    events[name] = (stamp, started)
    return events


def _repository_targets(root: pathlib.Path, inputs: dict) -> frozenset[str]:
    if "repositories" not in inputs:
        key = inputs.get("target") or inputs.get("target_repo")
        return frozenset({key}) if isinstance(key, str) and key else frozenset()
    rows = json.loads(_source(root, inputs["repositories"]))
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        return frozenset()
    keys = [row.get("target") or row["target_repo"] for row in rows]
    if any(not isinstance(key, str) or not key for key in keys) or len(set(keys)) != len(keys):
        return frozenset()
    return frozenset(keys)


def _role(info: ResumeInfo) -> str | None:
    if info.launch_info.task_role:
        return info.launch_info.task_role.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    path = task_documents.launched_task_document(info.launch_info.prompt)
    return path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) if path else None


def assignments(session_id: str, snapshot: ProgressWiSnapshot, state: dict, now: float) -> Assignments:
    from agent_toolkit._atk import managed_temp  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import agents_server_observations  # pylint: disable=import-outside-toplevel

    result = Assignments()
    tracked = state.get("agents_server_sessions", {})
    root = managed_temp.find_session_temp(session_id)
    if not isinstance(tracked, dict) or len(tracked) > 256 or root is None:
        return result
    owner, live = agents_server_observations.progress_coverage(session_id)
    result.complete = live is not None
    owned = owner or session_id
    by_wi: dict[str, list[RepositoryIdentity]] = {}
    for scope in snapshot.repositories:
        identity = scope.repository.worktree.resolve(), scope.repository.common_dir.resolve(), scope.repository.key
        for entry in scope.entries:
            by_wi.setdefault(entry[0].name, []).append(identity)

    assign = _AssignmentScan(result, owned, live, by_wi, now, cache(_selection_document))
    covered: set[str] = set()
    for session, record in tracked.items():
        repository = _assigned_session(assign, session, record, root)
        if repository and live is not None:
            children = [child for child, parent in live.items() if parent == session]
            nested_root = managed_temp.find_session_temp(session)
            nested_records = _tracked_sessions(session)
            covered.update(children)
            terminal = nested_records.keys() - live.keys()
            for child in [*children, *sorted(terminal)]:
                if nested_root is None or child not in nested_records:
                    result.uncertain.update(repository)
                    continue
                _assigned_session(assign, child, nested_records[child], nested_root, repository)
    if live is not None and live.keys() - tracked.keys() - covered:
        result.complete = False
    return result


def _tracked_sessions(session: str) -> dict:
    from agent_toolkit._common import session_state  # pylint: disable=import-outside-toplevel

    records = session_state.read_state(session).get("agents_server_sessions")
    return records if isinstance(records, dict) and len(records) <= 256 else {}


@dataclasses.dataclass(frozen=True)
class _AssignmentScan:
    result: Assignments
    owner: str
    live: dict[str, str | None] | None
    by_wi: dict[str, list[RepositoryIdentity]]
    now: float
    selection_document: SelectionReader


def _assigned_session(
    scan: _AssignmentScan,
    session: str,
    record: object,
    root: pathlib.Path,
    repository: frozenset[str] = frozenset(),
) -> frozenset[str]:
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    result, live = scan.result, scan.live

    def uncertain() -> frozenset[str]:
        if repository:
            result.uncertain.update(repository)
        else:
            result.complete = False
        return frozenset()

    if not isinstance(record, dict) or record.get("kill_requested") or record.get("owner_agent_id") != "main":
        return uncertain() if live is not None and session in live else frozenset()
    current = _checked(partial(session_registry.resolve, session), None)
    if current is None or current.owner_root_session_id != scan.owner:
        return uncertain()
    terminal = (
        current.state is session_registry.Resolution.TERMINAL and not current.inferred_terminal and not current.resume_pending
    )
    active = (
        current.state is session_registry.Resolution.RUNNING and not current.resume_pending and bool(current.live_executors)
    )
    if (live is not None and ((session in live) != active)) or (not active and not terminal):
        return uncertain()
    info = current.resume_info or current.handoff_info
    if info is None:
        return uncertain() if active else frozenset()
    role = _role(info)
    inputs = task_documents.task_prompt_inputs(info.launch_info.prompt)
    if role == "session-termination":
        if terminal:
            _read_deferred_observations(result, info, inputs, scan.by_wi)
        return frozenset()
    if (terminal and role != "exec") or role in {
        "exec-review",
        "wi-draft-review",
        "similar-review",
        "reader-fit-review",
        "usability-review",
    }:
        return frozenset()
    if role == "repository-process" and not repository:
        targets: frozenset[str] = _checked(partial(_repository_targets, root, inputs), frozenset())
        if not targets:
            return uncertain()
        received = _read_receipt(record, session, current, root, targets, targets=True)
        result.repository_wide.update(received)
        result.targets.update(received)
        result.uncertain.update(targets - received)
        return received
    if role != "exec":
        return uncertain()
    lane = _checked(partial(_current_lane, info, inputs, root, scan.selection_document), None)
    if lane is None:
        return uncertain() if active else frozenset()
    common, pending, observations = lane
    received = _read_receipt(record, session, current, root, pending | observations)
    starts: dict[str, tuple[float, bool]] = _checked(partial(_starts, root, inputs, pending, scan.now), {})
    for name in pending | observations:
        keys = [
            key
            for _, directory, key in scan.by_wi.get(name, ())
            if directory == common and (not repository or key in repository)
        ]
        if len(keys) != 1:
            if active and name in pending:
                uncertain()
            continue
        key = keys[0]
        identity = (key, name)
        if name in observations:
            result.observation_only.add(identity)
        if name in pending:
            result.selection.add(identity)
        if name in received:
            if active:
                result.wis.add(identity)
                result.targets.add(key)
            elif terminal:
                result.ended_wis.add(identity)
        elif active and name in pending:
            result.uncertain.add(key)
        if name in starts:
            previous = result.started.get(identity)
            if previous is None or previous < starts[name]:
                result.started[identity] = starts[name]
    return frozenset()


def _read_deferred_observations(
    result: Assignments, info: ResumeInfo, inputs: dict[str, str], by_wi: dict[str, list[RepositoryIdentity]]
) -> None:
    if info.status != "completed" or not info.launch_info.final_responses:
        return
    _, response = info.launch_info.final_responses[-1]
    if not response.startswith("公開完了\n") or len(response) > _MAX_RECORD_BYTES:
        return
    lines = response.splitlines()
    try:
        offered = json.loads(inputs.get("延期adopt", "[]"))
        returned = json.loads(_resume_field(lines, "反映後の観測だけが残るAWI") or "{}")
    except ValueError:
        return
    if (
        not isinstance(offered, list)
        or not isinstance(returned, dict)
        or not isinstance(target := returned.get("対象"), str)
        or not isinstance(observations := returned.get("AWI"), list)
    ):
        return
    names = {row["awi"] for row in offered if isinstance(row, dict) and isinstance(row.get("awi"), str)}
    accepted = {name for name in observations if isinstance(name, str) and DATED_NAME.fullmatch(name)} & names
    cwd = pathlib.Path(info.cwd)
    if not cwd.is_absolute():
        return
    cwd = cwd.resolve()
    common = cache(_publication_common)
    for name in accepted:
        possible = [(path, directory) for path, directory, key in by_wi.get(name, ()) if key == target]
        if len(possible) == 1 and (cwd == possible[0][0] or common(cwd) == possible[0][1]):
            result.observation_only.add((target, name))


def _publication_common(cwd: pathlib.Path) -> pathlib.Path | None:
    try:
        output = git.run(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2.0,
            recover_stale_lock=False,
        )
        common = pathlib.Path(output.stdout.strip())
        return common.resolve() if output.returncode == 0 and common.is_absolute() else None
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _read_receipt(
    record: dict,
    session: str,
    current: SessionResolution,
    root: pathlib.Path,
    wanted: frozenset[str],
    *,
    targets: bool = False,
) -> frozenset[str]:
    raw = record.get("progress_receipt")
    bindings = raw.get("targets" if targets else "wis") if isinstance(raw, dict) else None
    if not isinstance(bindings, dict):
        return frozenset()
    by_source: dict[str, set[str]] = {}
    for name in wanted:
        if isinstance(path := bindings.get(name), str):
            by_source.setdefault(path, set()).add(name)
    names: set[str] = set()
    for path, expected in by_source.items():
        received: frozenset[str] = _checked(
            partial(_wait_receipt_names, pathlib.Path(path), session, current, root, targets=targets), frozenset()
        )
        names.update(received & expected)
    return frozenset(names)


def _timestamp(value: object, now: float, *, future: bool = False) -> float | None:
    if not isinstance(value, str):
        return None
    stamp = datetime.datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        return None
    seconds = stamp.timestamp()
    return seconds if future or seconds <= now else None


def reflection(
    scope: RepositorySnapshot, text: str, now: float, ancestry: Callable[[pathlib.Path, str, str], Publication]
) -> Reflection:
    from agent_toolkit._atk.wi import headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING  # pylint: disable=import-outside-toplevel

    lines = headings.last_h2_section_lines(text, OBSERVATION_RESUME_HEADING) or ()
    waiting = _resume_field(lines, "観測待機")
    wait_until = _checked(partial(_timestamp, _resume_field(lines, "観測できる最も早い時刻"), now, future=True), None)
    if wait_until is not None and wait_until > now:
        return None, True, None
    waiting_flag = False if waiting == "なし" else None
    raw = _resume_field(lines, "観測先への反映")
    if raw is None:
        return None, waiting_flag, None
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or not all(
        isinstance(evidence.get(field), str) and evidence[field].strip() for field in ("環境", "結果")
    ):
        return None, waiting_flag, None
    if evidence.get("対象") != scope.repository.key or evidence["環境"] != _resume_field(lines, "観測環境"):
        return None, waiting_flag, None
    published = evidence.get("公開HEAD")
    integrated = _resume_field(lines, "実装commit")
    if (
        not isinstance(published, str)
        or not _OID.fullmatch(published)
        or not integrated
        or not _OID.fullmatch(integrated)
        or ancestry(scope.repository.worktree, integrated, published) != "published"
    ):
        return None, waiting_flag, None
    reflected_at = _timestamp(evidence.get("反映確認時刻"), now)
    if reflected_at is None:
        return None, waiting_flag, None
    return True, waiting_flag, max(reflected_at, wait_until) if wait_until is not None else None


def _resume_field(lines: Sequence[str], name: str) -> str | None:
    prefix = f"- {name}: "
    values = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return values[0] if len(values) == 1 else None


def read_reflections(scope: RepositorySnapshot, observations: frozenset[str], now: float) -> dict[str, Reflection]:
    ancestry = cache(_published)
    return {
        path.name: _checked(partial(reflection, scope, body, now, ancestry), _UNKNOWN_REFLECTION)
        for path, _, body, _, _ in scope.entries
        if path.name in observations
    }


def _checked[T](read: Callable[[], T], default: T) -> T:
    try:
        return read()
    except OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError:
        return default
