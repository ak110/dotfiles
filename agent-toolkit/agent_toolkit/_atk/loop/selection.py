from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import subprocess
import time
from collections.abc import Collection, Generator, Mapping

from filelock import Timeout

from agent_toolkit._atk import launch_admission_port
from agent_toolkit._atk.loop import (
    assignment,
    judgment,
    periodic,
    replied_wis,
    selection_lanes,
    selection_low,
    surplus,
    user_awis,
)
from agent_toolkit._atk.loop_state import drain, state_file
from agent_toolkit._atk.wi import assignments, filters, listing_candidates, provisional, sections, sync, uwi_answers, uwi_scan
from agent_toolkit._atk.wi.constants import SURPLUS_SOURCE, WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.formatters import parse_source
from agent_toolkit._atk.wi.frontmatter import is_observation
from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot
from agent_toolkit._common import claude_quota_guard, display_time, file_lock, user_utterance
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import exception_guidance
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.loop import quota_deadline

NAME = "selection.json"
PENDING_MARKS = "selection-low-*.pending.json"
_PREREQUISITES = re.compile("（[^（）]*）")
TEXT_LIMIT = 60
OLDEST_LIMIT = 10
"""表題を省いた残りも、判断とファイル名は全件を出す。
省いた件数だけを示すと、着手できるWIや条件が満たされたWIを見落とすためである。 pyfltr: allow-comment(判断の理由)
"""
TOGETHER = listing_candidates.TOGETHER
WAITING = listing_candidates.WAITING
LOW = "low"
UNDECIDED = "行き先を決めていないAWI"
UNDECIDED_ACTION = "割り当ての前に、agent-toolkit:process-wi/references/selection.md「行き先の決定」に従って行き先を決める"
_SURPLUS_ENGINES = frozenset({"claude", "codex"})
ENTRUST = "別の場所に任せる"
LEGEND = (
    "印: 〔新〕判断の記録がない、〔変〕判断の後に本文か区別（一括着手可、先行の処理待ちなど）が変わった、"
    "〔済〕判断の後に本文も区別も変わっていない"
)


class InvalidInput(ValueError):
    def __init__(self, message: str, *, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


@dataclasses.dataclass(frozen=True)
class Judged:
    text: str
    at: float
    digest: str
    labels: str | None = None

    @property
    def shown(self) -> str:
        return self.text if len(self.text) <= TEXT_LIMIT else self.text[: TEXT_LIMIT - 1] + "…"


@dataclasses.dataclass(frozen=True)
class Record:
    session: str = ""
    seen: dict[str, str] = dataclasses.field(default_factory=dict)
    shown: dict[str, str] = dataclasses.field(default_factory=dict)
    judged: dict[str, Judged] = dataclasses.field(default_factory=dict)
    revisions: dict[str, str] = dataclasses.field(default_factory=dict)
    entrusted: dict[str, float] = dataclasses.field(default_factory=dict)
    kept: dict[str, str] = dataclasses.field(default_factory=dict)
    surplus: dict[str, str] = dataclasses.field(default_factory=dict)


def read(directory: pathlib.Path) -> Record:
    try:
        value = json.loads((directory / NAME).read_text(encoding="utf-8"))
        return Record(
            str(value["session"]),
            {str(name): str(digest) for name, digest in value["seen"].items()},
            {str(name): str(labels) for name, labels in value["shown"].items()},
            {
                str(name): Judged(str(row["text"]), float(row["at"]), str(row["digest"]), row.get("labels"))
                for name, row in value["judged"].items()
            },
            {str(name): str(digest) for name, digest in value.get("revisions", {}).items()},
            {str(name): float(at) for name, at in value.get("entrusted", {}).items()},
            {str(name): str(reason) for name, reason in value.get("kept", {}).items()},
            {str(name): str(row) for name, row in value.get("surplus", {}).items()},
        )
    except OSError, ValueError, AttributeError, KeyError, TypeError:
        return Record()


@contextlib.contextmanager
def _updating(directory: pathlib.Path) -> Generator[Record]:
    """判断の保存と表の保存が互いの更新を消さないよう、書き込みの直前に読み直した記録を渡す。
    private-notesのロックを持ったまま取る経路があるため、この中でprivate-notesのロックを取らない。
    pyfltr: allow-comment(判断の理由)
    """
    with file_lock.locked(directory / "selection.lock"):
        yield read(directory)


def _write(directory: pathlib.Path, record: Record) -> None:
    atomic_write(directory / NAME, json.dumps(dataclasses.asdict(record), ensure_ascii=False))


def _write_mark(
    directory: pathlib.Path,
    notes: pathlib.Path,
    base: str,
    token: str,
    changes: tuple[selection_low.Mark, ...],
    judged: dict[str, Judged],
) -> pathlib.Path:
    path = directory / f"selection-low-{token}.pending.json"
    names = {pathlib.PurePosixPath(item.path).name for item in changes}
    data = {
        "notes": str(notes.resolve()),
        "base": base,
        "token": token,
        "marks": [dataclasses.asdict(item) for item in changes],
        "judged": {name: dataclasses.asdict(judged[name]) for name in names},
    }
    atomic_write(path, json.dumps(data, ensure_ascii=False))
    return path


def has_pending_mark(directory: pathlib.Path) -> bool:
    return next(directory.glob(PENDING_MARKS), None) is not None


def _complete_mark(directory: pathlib.Path, names: set[str], updates: dict[str, object], superseded: frozenset[str]) -> None:
    with _updating(directory) as record:
        judged = dict(record.judged)
        for name in names:
            raw = updates[name]
            if not isinstance(raw, dict):
                raise ValueError(Check.MISTAKE.explain("lowの判断が不正です"))
            value = Judged(**raw)
            existing = judged.get(name)
            if existing is not None and existing.at > value.at:
                continue
            if name in superseded:
                if value == existing:
                    judged.pop(name, None)
            else:
                judged[name] = value
        _write(directory, dataclasses.replace(record, judged=judged))


def _settle_marks(directory: pathlib.Path, notes: pathlib.Path) -> frozenset[str]:
    unresolved: set[str] = set()
    for path in sorted(directory.glob(PENDING_MARKS)):
        names: set[str] = set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            changes = tuple(selection_low.Mark(**item) for item in data["marks"])
            names = {pathlib.PurePosixPath(mark.path).name for mark in changes}
            if data["notes"] == str(notes.resolve()):
                with sync.repo_lock(notes, timeout=0):
                    state, superseded = selection_low.mark_status(notes, changes, base=data["base"], token=data["token"])
                    if state == "applied":
                        _complete_mark(directory, names, data["judged"], superseded)
                    if state in {"applied", "unchanged"}:
                        path.unlink(missing_ok=True)
                        continue
        except OSError, Timeout, ValueError, TypeError, KeyError, subprocess.SubprocessError:
            pass
        unresolved.update(names)
    return frozenset(unresolved)


def _digest(text: str) -> str:
    parsed = parse_frontmatter(text)
    return hashlib.sha256((text if parsed is None else parsed[1]).encode()).hexdigest()


def parse_input(text: str) -> dict[str, str]:
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, dict) or not value or any(not isinstance(item, str) for item in value.values()):
        raise InvalidInput(
            "判断は、WIのファイル名をキー、本文を値とするJSONオブジェクトで渡す",
            next_action='--fileの中身を{"<WIのファイル名>": "<判断>"}の形に直して再実行する',
        )
    return {name: " ".join(item.split()) for name, item in value.items()}


_RELIST = "表にないWIは、atk wi process-loop candidatesを出し直し、それでも表にない時（割り当て済みなど）は--fileから除く。"
_KEEP_HERE = "任せられないWIは、この場所で扱う。判断を、割り当てるレーンか処置する担当、待つならその理由に書き直す。"


def judge(
    directory: pathlib.Path, session_id: str | None, values: Mapping[str, str], *, private_notes: pathlib.Path | None = None
) -> tuple[int, int, dict[str, str]]:
    judgment.require_current(directory, session_id)
    pending = _settle_marks(directory, private_notes) if private_notes is not None else frozenset()
    if pending.intersection(values):
        raise InvalidInput(
            "前回のlowの設定はprivate-notesへの保存を確認中です",
            next_action="private-notesの同期を確認し、atk wi process-loop candidatesで結果を確かめてから判断する",
        )
    record = read(directory)
    problems: list[tuple[str, str]] = []
    for name, text in values.items():
        if name not in record.shown:
            problems.append((f"{name}: 最後に出した候補の表にない", _RELIST))
        repeated = name in record.judged and record.judged[name].text == text
        if text.startswith(ENTRUST) and not repeated and (reason := record.kept.get(name)):
            problems.append((f"{name}: {reason}ため、別の場所に任せられない", _KEEP_HERE))
    if problems:
        raise InvalidInput(
            "判断を1件も記録していない。" + "、".join(reason for reason, _ in problems),
            next_action="".join(dict.fromkeys(action for _, action in problems)) + "--fileを直したら再実行する",
        )
    now = time.time()
    removed = sum(not text and name in record.judged for name, text in values.items())
    judged = {name: Judged(text, now, record.seen[name], record.shown[name]) for name, text in values.items() if text}
    requested = {name: record.revisions.get(name, "") for name, text in values.items() if text.startswith(LOW)}
    reasons: dict[str, str] = {}
    prepared: list[pathlib.Path] = []
    if requested and private_notes is not None:
        try:
            reasons = selection_low.mark(
                private_notes,
                requested,
                require_current=lambda: judgment.require_current(directory, session_id),
                prepare=lambda base, token, changes: prepared.append(
                    _write_mark(directory, private_notes, base, token, changes, judged)
                ),
            )
        except Exception, KeyboardInterrupt:
            if prepared:
                _settle_marks(directory, private_notes)
            raise
    with _updating(directory) as latest:
        entrusted = latest.entrusted | {name: 0.0 for name in values if name in latest.entrusted}
        entrusted |= {name: latest.entrusted.get(name) or now for name, text in values.items() if text.startswith(ENTRUST)}
        kept = {name: row for name, row in latest.judged.items() if name not in values}
        _write(directory, dataclasses.replace(latest, judged=kept | judged, entrusted=entrusted))
    for path in prepared:
        path.unlink(missing_ok=True)
    return sum(bool(text) for text in values.values()), removed, reasons


@dataclasses.dataclass(frozen=True)
class _Row:
    name: str
    days: str
    labels: str
    title: str
    mark: str
    judged: Judged | None
    target: str = ""

    @property
    def line(self) -> str:
        note = "" if self.judged is None else f"{display_time.format_display_time(self.judged.at)} {self.judged.shown}"
        return " ".join(
            part for part in (self.name, self.days, self.target, self.labels, self.title, f"〔{self.mark}〕{note}") if part
        )

    @property
    def settled(self) -> bool:
        labels = _unmarked(self.labels)
        return self.mark == "済" and (not labels or labels.startswith((TOGETHER, WAITING)))


def _days(name: str, now: datetime.datetime) -> str:
    try:
        created = datetime.datetime.strptime(name[:15], "%Y%m%d-%H%M%S").astimezone()
    except ValueError:
        return "日数不明"
    return f"{max((now - created).total_seconds(), 0) / 86400:.1f}日"


def _row(
    entry: tuple[pathlib.Path, str, str, str, str | None],
    wait: str,
    judged: Judged | None,
    now: datetime.datetime,
    target: str,
) -> _Row:
    path, _repo, text, state, kind = entry
    labels = []
    if (priority := listing_candidates.text_priority(text, kind)) != "normal":
        labels.append(priority)
    if kind == WI_TYPE_UWI:
        labels.append("UWI")
    if _is_merge(entry):
        labels.append("マージ用")
    if _is_check(entry):
        labels.append("公開後の確認")
    if state == WI_STATE_PROCESSING:
        labels.append("再開")
    if wait:
        labels.append(wait)
    label = " ".join(labels)
    same = judged is not None and judged.digest == _digest(text) and _same_distinction(judged.labels, label)
    mark = "新" if judged is None else "済" if same else "変"
    return _Row(path.name, _days(path.name, now), label, sections.title(text), mark, judged, target)


def _is_merge(entry: tuple[pathlib.Path, str, str, str, str | None]) -> bool:
    return filters.merge_branch(entry[4], (parse_frontmatter(entry[2]) or ({}, ""))[0]) is not None


def _is_check(entry: tuple[pathlib.Path, str, str, str, str | None]) -> bool:
    return is_observation((parse_frontmatter(entry[2]) or ({}, ""))[0])


def _unmarked(labels: str) -> str:
    return labels.removeprefix("high").removeprefix(LOW).lstrip()


def _same_distinction(judged: str | None, current: str) -> bool:
    return judged is None or _PREREQUISITES.sub("", _unmarked(judged)) == _PREREQUISITES.sub("", _unmarked(current))


def _reply_guidance(entry: tuple[pathlib.Path, str, str, str, str | None], shown: set[str]) -> str:
    path, _repo, text, _state, kind = entry
    if kind != WI_TYPE_UWI or uwi_scan.only_choices_pending(text):
        return ""
    notes_root = path.parents[2] if len(path.parents) >= 3 else None
    prev = uwi_answers.last_delegate_handler(notes_root, path.name) if notes_root is not None else None
    previous = user_utterance.resolve_previous(prev.host, prev.session) if prev is not None else None
    return f"\n  - {user_utterance.launch_for_uwi(path.name, shown=shown, previous=previous)}"


def _full(rows: list[_Row]) -> list[str]:
    grouped: dict[str, list[str]] = {}
    for row in [row for row in rows if row.settled][OLDEST_LIMIT:]:
        reason = f"{row.labels} {row.judged.shown if row.judged else ''}".strip()
        grouped.setdefault(reason, []).append(row.name)
    untitled = {name for names in grouped.values() for name in names}
    lines = [row.line for row in rows if row.name not in untitled]
    if untitled:
        lines.append(f"残りの〔済〕{len(untitled)}件（判断: WI。表題は--allで出す）")
        lines += [f"- {reason}: {'、'.join(names)}" for reason, names in grouped.items()]
    return lines


def _unchanged_line(count: int) -> str:
    return f"このセッションで前に出した表から変わらない候補: {count}件（--allで全件を出す）"


def _changes(rows: list[_Row], record: Record) -> list[str]:
    oldest = {row.name for row in [row for row in rows if row.settled][:OLDEST_LIMIT]}
    lines = [row.line for row in rows if row.mark != "済" or row.name in oldest or record.shown.get(row.name) != row.labels]
    if len(lines) < len(rows):
        lines.append(_unchanged_line(len(rows) - len(lines)))
    return lines


@dataclasses.dataclass(frozen=True)
class Observer:
    assigned: frozenset[str]
    supervisor_id: str | None
    lanes_readable: bool

    def divisions(self, snapshot: RepositorySnapshot) -> listing_candidates.Divisions:
        return snapshot.divisions(self.assigned, self.supervisor_id)


def observer(directory: pathlib.Path) -> Observer:
    lanes = assignments.lane_wis()
    supervisor = (state_file.read(directory) or {}).get("supervisor_id")
    return Observer(
        frozenset().union(*(lanes or {}).values()), supervisor if isinstance(supervisor, str) else None, lanes is not None
    )


def target_name(snapshot: RepositorySnapshot) -> str:
    branch = snapshot.repository.branch
    return snapshot.repository.repo_id + ("" if branch is None else f"（{branch}）")


def repository_summary(divisions: listing_candidates.Divisions, lanes: str) -> str:
    return f"{divisions.text()}。レーン {lanes}"


def repository_line(snapshot: RepositorySnapshot, divisions: listing_candidates.Divisions, lanes: str) -> str:
    return f"{target_name(snapshot)}: {repository_summary(divisions, lanes)}"


@dataclasses.dataclass(frozen=True)
class _Table:
    queue: list[_Row]
    held: list[_Row]
    immediate: list[_Row]
    entrusted: list[_Row]
    surplus: list[_Row]
    surplus_lanes: list[str]
    used: frozenset[str]
    waiting: list[_Row]
    waiting_for: list[str]
    following: str
    draining: bool
    quota: str
    kept: dict[str, str]


type _Entries = list[tuple[RepositorySnapshot, tuple[pathlib.Path, str, str, str, str | None]]]


@dataclasses.dataclass(frozen=True)
class _Queue:
    entries: _Entries
    immediate: set[str]
    away: set[str]
    surplus: set[str]
    prerequisites: dict[str, tuple[str, ...]]
    own: dict[str, dict[assignment.Lane, selection_lanes.OwnLane]]
    groups: list[assignment.Group]
    assignable: list[assignment.Group]
    following: assignment.Assignment | None
    draining: bool
    quota: str

    @property
    def held(self) -> set[str]:
        return _names(self.groups) - _names(self.assignable)

    @property
    def idle(self) -> bool:
        return not self.draining and all(row.priority == "low" for group in self.groups for row in group.members)


def _names(groups: list[assignment.Group]) -> set[str]:
    return {row.name for group in groups for row in group.members}


def _quota_block() -> tuple[bool, str]:
    try:
        block = launch_admission_port.admissions().assignment_block()
    except surplus.UNREADABLE as error:
        return False, f"利用枠のために待たせるかを確かめられない（{exception_guidance(error)}）"
    if block is None:
        return False, ""
    release = claude_quota_guard.format_release_estimate(
        None if block.retry_at is None else block.retry_at.timestamp(), explain=block.cause == "pace"
    )
    return True, "。".join(filter(None, (block.reason, "`execute`のほかの候補も使えない", release)))


def _deadlines() -> list[quota_deadline.Deadline]:
    try:
        return quota_deadline.find()
    except surplus.UNREADABLE:
        return []


def _queue(
    record: Record,
    snapshots: tuple[RepositorySnapshot, ...],
    divisions: Mapping[str, listing_candidates.Divisions],
    directory: pathlib.Path,
    supervisor_id: str | None,
) -> _Queue:
    done = periodic.read_observed(directory)
    returned = float("inf") if done is None else done.get("queue", 0.0)
    away = {name for name, at in record.entrusted.items() if at > returned}
    entries = [
        (snapshot, entry)
        for snapshot in snapshots
        for entry in snapshot.candidates
        if divisions[snapshot.repository.key].of[entry[0].name] in listing_candidates.UNSELECTED
        and not (
            entry[4] == WI_TYPE_UWI
            and entry[3] == WI_STATE_INBOX
            and len(entry[0].parents) >= 3
            and not user_awis.uwi_claimable_here(entry[0].parents[2], entry[0].name, entry[1], entry[2])
        )
    ]
    immediate = {
        entry[0].name
        for _snapshot, entry in entries
        if entry[4] == WI_TYPE_UWI or entry[3] == WI_STATE_PROCESSING or _is_merge(entry)
    }
    prerequisites = {name: names for item in snapshots for name, names in item.readiness.internal_prerequisites}
    checks = {entry[0].name for _snapshot, entry in entries if _is_check(entry)}
    immediate |= checks - prerequisites.keys()
    surplus = {entry[0].name for _snapshot, entry in entries if parse_source(entry[2]) == SURPLUS_SOURCE} - immediate
    deadlines = _deadlines()
    own = {item.repository.key: selection_lanes.own_lanes(item.repository, supervisor_id, deadlines) for item in snapshots}
    targets = [
        assignment.Target(
            item.repository.key,
            tuple(
                assignment.Candidate(
                    entry[0].name,
                    listing_candidates.text_priority(entry[2], entry[4]),
                    prerequisites.get(entry[0].name, ()),
                )
                for snapshot, entry in entries
                if snapshot is item and entry[0].name not in immediate | away | checks | surplus
            ),
            # 通常のWIを、枠が尽きるとリセットまで待つ担当へ渡さない。 pyfltr: allow-comment(判断の理由)
            tuple(lane for lane, registered in own[item.repository.key].items() if not registered.subscription_only),
            selection_lanes.full(item),
        )
        for item in snapshots
    ]
    groups = assignment.queue(targets)
    draining = drain.read(directory) is not None
    assignable, quota = groups, ""
    urgent = [assignment.urgent(item) for item in targets]
    if not draining and urgent != targets:
        blocked, quota = _quota_block()
        if blocked:
            targets, assignable = urgent, assignment.queue(urgent)
    following = None if draining else assignment.following(targets, assignable)
    return _Queue(entries, immediate, away, surplus, prerequisites, own, groups, assignable, following, draining, quota)


@dataclasses.dataclass(frozen=True)
class NextAssignment:
    target: str
    wis: tuple[str, ...]
    place: str


def next_assignment(
    directory: pathlib.Path,
    snapshots: tuple[RepositorySnapshot, ...],
    divisions: Mapping[str, listing_candidates.Divisions],
) -> NextAssignment | None:
    if not (here := observer(directory)).lanes_readable:
        return None
    queue = _queue(read(directory), snapshots, divisions, directory, here.supervisor_id)
    if (found := queue.following) is None:
        return None
    return NextAssignment(found.target, found.names, _place(queue, found))


def idle_surplus(
    directory: pathlib.Path,
    snapshots: tuple[RepositorySnapshot, ...],
    divisions: Mapping[str, listing_candidates.Divisions],
) -> list[surplus.Surplus]:
    here = observer(directory)
    if not here.lanes_readable or here.supervisor_id is None:
        return []
    queue = _queue(read(directory), snapshots, divisions, directory, here.supervisor_id)
    if queue.draining:
        return []
    return [item for item in surplus.find(here.supervisor_id, idle=queue.idle) if item.short and item.notify]


def _surplus_lines(supervisor_id: str) -> tuple[list[str], bool]:
    try:
        found = surplus.find(supervisor_id, idle=True)
    except surplus.UNREADABLE as error:
        return [surplus.unreadable(error)], True
    if not found:
        return [], False
    lines = ["余る見込みの枠:", *(item.line for item in found)]
    return lines, any(item.engine in _SURPLUS_ENGINES for item in found)


def _place(queue: _Queue, found: assignment.Assignment) -> str:
    return "新しいレーン" if found.lane is None else f"{queue.own[found.target][found.lane].title}へ足す"


def _arrange(
    record: Record,
    snapshots: tuple[RepositorySnapshot, ...],
    divisions: Mapping[str, listing_candidates.Divisions],
    directory: pathlib.Path,
    supervisor_id: str | None,
    now: datetime.datetime,
) -> _Table:
    queue = _queue(record, snapshots, divisions, directory, supervisor_id)
    entries, immediate, away, own, groups = queue.entries, queue.immediate, queue.away, queue.own, queue.groups
    prerequisites = queue.prerequisites
    joined = {
        row.name: own[group.target][group.lane].title for group in queue.assignable if group.lane for row in group.members
    }
    order = [row.name for group in groups for row in group.members]
    rows: dict[str, _Row] = {}
    for snapshot, entry in entries:
        name = entry[0].name
        behind = "・".join(prerequisites.get(name, ()))
        wait = (
            f"{f'{joined[name]}へ足す' if name in joined else TOGETHER if name in order else WAITING}（{behind}）"
            if behind
            else ""
        )
        target = target_name(snapshot) if len(snapshots) > 1 else ""
        rows[name] = _row(entry, wait, record.judged.get(name), now, target)
    waiting = [row for name, row in rows.items() if name not in {*order, *immediate, *away, *queue.surplus}]
    held = {row.name for row in waiting}
    quota_held = queue.held
    return _Table(
        [rows[name] for name in order if name not in quota_held],
        [rows[name] for name in order if name in quota_held],
        [row for name, row in rows.items() if name in immediate],
        [row for name, row in rows.items() if name in away and name not in immediate],
        [row for name, row in rows.items() if name in queue.surplus - away],
        _surplus_lanes(queue),
        frozenset(target for target, lanes in own.items() if lanes),
        waiting,
        sorted({name for row in waiting for name in prerequisites.get(row.name, ()) if name not in held}),
        _following(queue, {item.repository.key: item for item in snapshots}),
        queue.draining,
        queue.quota,
        {
            **dict.fromkeys(held, "先行の終了を待つ"),
            **dict.fromkeys(immediate, "すぐ処置する"),
            **{row.name: "priority: highの" for group in groups for row in group.members if row.priority == "high"},
            **{name: f"先行を処理している{lane}へ足す" for name, lane in joined.items()},
            **dict.fromkeys(record.entrusted, "前に1回任せた"),
        },
    )


def _targets_of(queue: _Queue, names: set[str]) -> dict[str, RepositorySnapshot]:
    return {snapshot.repository.key: snapshot for snapshot, entry in queue.entries if entry[0].name in names - queue.away}


def _surplus_lanes(queue: _Queue) -> list[str]:
    if queue.draining:
        return []
    lines = []
    for target, snapshot in _targets_of(queue, queue.surplus).items():
        lanes = [
            f"{registered.title}（{registered.record['subscription_only']}）"
            for lane, registered in queue.own[target].items()
            if registered.subscription_only and lane.addable
        ]
        place = f"{target_name(snapshot)}で今足せる" if len(queue.own) > 1 else "今足せる"
        if lanes:
            lines.append(f"{place}余り枠のレーン: {'、'.join(sorted(lanes))}")
    return lines


def _closed_reason(lane: assignment.Lane) -> str:
    if lane.submitting_since is not None:
        return f"取り込みの検証中（{lane.submitting_since}に開始）で、終わるまでWIを足せない"
    return f"担当の{lane.expiring}で、途中で止まるためWIを足さない"


def _closed_lines(queue: _Queue) -> list[str]:
    joining = {
        (group.target, lane): [row.name for other in queue.assignable if other.lane == lane for row in other.members]
        for group in queue.assignable
        if (lane := group.lane) is not None
    }
    outside = _targets_of(queue, queue.surplus | queue.immediate)
    return [
        f"{registered.title}は{_closed_reason(lane)}"
        + (
            f"。{'終わった' if lane.submitting_since else '枠が戻った'}後に足すWI: {'、'.join(names)}"
            if (names := joining.get((target, lane)))
            else ""
        )
        for target in dict.fromkeys([*(group.target for group in queue.assignable), *outside])
        for lane, registered in queue.own[target].items()
        if not lane.addable and (target in outside or not registered.subscription_only)
    ]


def _following(queue: _Queue, snapshots: Mapping[str, RepositorySnapshot]) -> str:
    if queue.draining:
        return "次の割り当て: なし（終了待ちの間は新しいWIを割り当てない）"
    if (found := queue.following) is None:
        busy = _closed_lines(queue)
        if any(
            lane.submitting_since is not None and not registered.subscription_only
            for group in queue.assignable
            for lane, registered in queue.own[group.target].items()
        ):
            reason = "今始められるものがない。検証中のレーンの取り込みが終わったら表を取り直す"
        elif queue.assignable:
            reason = "どの対象も、レーンが上限で、追加を受けられるレーンもない"
        elif queue.groups:
            reason = "着手できる`priority: high`のWIがなく、ほかは利用枠を待つ"
        else:
            reason = "割り当てられるWIがない"
        return "\n".join([f"次の割り当て: なし（{reason}）", *busy])
    item = snapshots[found.target]
    own = queue.own
    lane = None if found.lane is None else own[found.target][found.lane]
    lines = [f"次の割り当て: {target_name(item)}の{len(found.names)}件、{_place(queue, found)}"]
    if lane is not None:
        lines.append(f"足すWI: {'、'.join(found.names)}")
        if others := [
            entry.title
            for key, entry in own[found.target].items()
            if key != found.lane and key.addable and not entry.subscription_only
        ]:
            lines.append(f"ほかに追加を受けられるレーン: {'、'.join(sorted(others))}")
    return "\n".join([*lines, *_closed_lines(queue), selection_lanes.command(item.repository, found.names, lane)])


def table(
    directory: pathlib.Path,
    session_id: str | None,
    snapshots: tuple[RepositorySnapshot, ...],
    assigned: Collection[str],
    now: datetime.datetime,
    *,
    show_all: bool = False,
    undecided: Collection[str] = (),
) -> str:
    current = state_file.current(directory, session_id)
    notes = {item.private_notes for item in snapshots}
    pending = _settle_marks(directory, next(iter(notes))) if current is not None and len(notes) == 1 else frozenset()
    record = read(directory)
    here = Observer(frozenset(assigned), (state_file.read(directory) or {}).get("supervisor_id"), True)
    digests = {path.name: _digest(text) for item in snapshots for path, _repo, text, _state, _kind in item.candidates}
    revisions = {path.name: selection_low.revision(text) for item in snapshots for path, _, text, _, _ in item.candidates}
    divisions = {item.repository.key: here.divisions(item) for item in snapshots}
    found = _arrange(record, snapshots, divisions, directory, here.supervisor_id, now)
    later = current is not None and record.session == session_id and not show_all
    lines = [] if later else [LEGEND]
    if pending:
        lines.append("前回のlowの設定はprivate-notesへの保存を確認中。同期後に表を取り直す。")
    busy = [item for item in snapshots if not divisions[item.repository.key].empty or item.repository.key in found.used]
    lines += [f"{target_name(item)}: {divisions[item.repository.key].text()}" for item in busy]
    if rest := len(snapshots) - len(busy):
        lines.append(listing_candidates.idle_repositories(rest, others=bool(busy)))
    if others := [name for value in divisions.values() for name in value.names(listing_candidates.ELSEWHERE)]:
        lines.append(f"{listing_candidates.ELSEWHERE}: {'、'.join(others)}")
    if undecided:
        lines += ["", f"## {UNDECIDED} {len(undecided)}件（{UNDECIDED_ACTION}）", *sorted(undecided)]
    lines += ["", f"## {found.following}"]
    if found.quota and not found.held:
        lines.append(found.quota)
    usable = not found.draining
    if not found.draining and here.supervisor_id is not None:
        shares, usable = _surplus_lines(here.supervisor_id)
        lines += shares
    guidance_shown: set[str] = set()
    if found.immediate:
        replies = {entry[0].name: entry for item in snapshots for entry in item.candidates}
        lines += ["", f"## すぐ処置するもの {len(found.immediate)}件"]
        lines += [row.line + _reply_guidance(replies[row.name], guidance_shown) for row in found.immediate]
    written = [
        path
        for item in snapshots
        for path, _repo, text, state, kind in item.candidates
        if kind == WI_TYPE_AWI
        and state == WI_STATE_INBOX
        and provisional.awaits_reply_check((parse_frontmatter(text) or ({}, ""))[0])
        and record.seen.get(path.name) != digests[path.name]
    ]
    for root in notes:
        replied = replied_wis.find(root, [path for path in written if root in path.parents])
        written = [path for path in written if path.name not in replied]
    if written:
        lines += [
            "",
            f"## ユーザーへの応答を確認する新しいWI {len(written)}件（同じ本文では1回だけ出す）",
            f"対象: {'、'.join(path.name for path in written)}",
        ]
        wi_previous: list[tuple[pathlib.Path, user_utterance.PreviousSession]] = []
        for path in written:
            notes_root = path.parents[2] if len(path.parents) >= 3 else None
            prev = uwi_answers.last_delegate_handler_for_wi(notes_root, path.name) if notes_root is not None else None
            resolved = (
                user_utterance.resolve_previous(prev.host, prev.session)
                if prev is not None
                else user_utterance.resolve_previous_by_label(f"{user_utterance.ROLE}-{path.stem}")
            )
            if resolved is not None:
                wi_previous.append((path, resolved))
        if wi_previous:
            lines.append(user_utterance.classification(guidance_shown))
            for path, resolved in wi_previous:
                lines.append(f"- {path.name}: {user_utterance.launch_for_wi(path.name, previous=resolved)}")
            if len(wi_previous) < len(written):
                lines.append(
                    f"作業の完了を待たずに答える問い・是正・調査が要る提案が本文にあれば: {user_utterance.launch_for_wi()}"
                )
        else:
            lines.append(
                user_utterance.classification(guidance_shown)
                + f"作業の完了を待たずに答える問い・是正・調査が要る提案が本文にあれば: {user_utterance.launch_for_wi()}"
            )
    counts = "、".join(f"〔{mark}〕{sum(row.mark == mark for row in found.queue)}件" for mark in "新変済")
    lines += ["", f"## 割り当ての列 {len(found.queue)}件（{counts}）"]

    def listed(rows: list[_Row]) -> list[str]:
        if show_all:
            return [row.line for row in rows]
        return _changes(rows, record) if later else _full(rows)

    lines += listed(found.queue)
    if found.held:
        lines += [
            "",
            f"## 利用枠を待つもの（動いているレーンにも足さない） {len(found.held)}件",
            found.quota,
            *listed(found.held),
        ]
    if found.entrusted:
        lines += ["", f"## 別の場所に任せたもの（次のキューの再判定まで） {len(found.entrusted)}件"]
        lines += [row.line for row in found.entrusted]
    surplus_rows = {row.name: f"{row.mark} {row.labels} {digests[row.name]}" for row in found.surplus}
    listed_surplus = record.surplus if record.session == session_id else {}
    if found.surplus:
        lines += ["", f"## 余った利用枠だけで進めるもの（通常のレーンへ入れない） {len(found.surplus)}件"]
        lines += found.surplus_lanes
        if usable or show_all:
            changed = [row for row in found.surplus if not later or record.surplus.get(row.name) != surplus_rows[row.name]]
            lines += [row.line for row in changed]
            if hidden := len(found.surplus) - len(changed):
                lines.append(_unchanged_line(hidden))
            listed_surplus |= surplus_rows
        else:
            lines.append("ClaudeとCodexの余り枠を使えないため、一覧を省いた（--allで全件を出す）")
    if found.waiting:
        lines += ["", f"{WAITING}: {len(found.waiting)}件（先行: {'、'.join(found.waiting_for)}）"]
    if unreleased := sorted({name for item in snapshots for name in item.readiness.release_waits}):
        lines += ["", f"元の実装の公開待ち: {len(unreleased)}件（{'、'.join(unreleased)}）"]
    if current is not None:
        rows = [*found.queue, *found.held, *found.immediate, *found.entrusted, *found.surplus, *found.waiting]
        shown = {row.name: row.labels for row in rows}
        with _updating(directory) as latest:
            judged = {name: row for name, row in latest.judged.items() if name in digests}
            entrusted = {name: at for name, at in latest.entrusted.items() if name in digests}
            _write(
                directory,
                Record(session_id or "", digests, shown, judged, revisions, entrusted, found.kept, listed_surplus),
            )
    return "\n".join(lines)
