"""選定の候補の表と、割り当てなかったWIの判断の記録。  pyfltr: allow-comment

オーケストレーターが交代しても仕分けをやり直さずに済むよう、判断と理由をWIごとに残し、候補の表に並べて出す。
判断は後任の作業契約に載せず、表を出したときだけ読む。件数が増えても会話の費用を増やさないためである。
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import time
from collections.abc import Collection, Mapping

from filelock import Timeout

from agent_toolkit._atk.loop import judgment, selection_low, state_file
from agent_toolkit._atk.wi import filters, listing_candidates, sections, sync
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.frontmatter import is_observation
from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot
from agent_toolkit._common import display_time
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

NAME = "selection.json"
PENDING_MARKS = "selection-low-*.pending.json"
_PREREQUISITES = re.compile("（[^（）]*）")
TEXT_LIMIT = 60
OLDEST_LIMIT = 10
"""判断が記録のとおりの行のうち、既定の表に表題付きで出す、古い方からの件数。  pyfltr: allow-comment

表は会話に残り、後の応答のたびに読み直される。表題を省いた残りも、判断とファイル名は全件を出す。
省いた件数だけを示すと、着手できるWIや条件が満たされたWIを見落とすためである。
"""
TOGETHER = listing_candidates.TOGETHER
"""先行も未着手で、先行と1組で割り当てればすぐ始められるWIの区別。画面の一覧と同じ言葉にする。  pyfltr: allow-comment"""
WAITING = listing_candidates.WAITING
LOW = "low"
"""判断をこの語で始めると、WIの優先度も`low`にする。  pyfltr: allow-comment"""
LEGEND = (
    "印: 〔新〕判断の記録がない、〔変〕判断の後に本文か区別（一括着手可、先行の処理待ちなど）が変わった、"
    "〔済〕判断の後に本文も区別も変わっていない"
)


class InvalidInput(ValueError):
    """記録できない入力と、直し方。  pyfltr: allow-comment"""

    def __init__(self, message: str, *, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


@dataclasses.dataclass(frozen=True)
class Judged:
    text: str
    at: float
    digest: str
    labels: str | None = None
    """判断した時の区別。区別を控える前の記録では`None`になる。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Record:
    session: str = ""
    """最後に表を出したオーケストレーターの会話。  pyfltr: allow-comment"""
    seen: dict[str, str] = dataclasses.field(default_factory=dict)
    """最後に出した表の時点の、候補の本文のダイジェスト。  pyfltr: allow-comment"""
    shown: dict[str, str] = dataclasses.field(default_factory=dict)
    """最後に出した表の、未割当の候補の区別（一括着手可など）。  pyfltr: allow-comment"""
    judged: dict[str, Judged] = dataclasses.field(default_factory=dict)
    revisions: dict[str, str] = dataclasses.field(default_factory=dict)


def read(directory: pathlib.Path) -> Record:
    """読めない記録は無いものとして扱う（本文を読み直せば判断を作り直せる）。  pyfltr: allow-comment"""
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
        )
    except OSError, ValueError, AttributeError, KeyError, TypeError:
        return Record()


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
    record = read(directory)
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
        except OSError, Timeout, ValueError, TypeError, KeyError:
            pass
        unresolved.update(names)
    return frozenset(unresolved)


def _digest(text: str) -> str:
    """状態や依存だけの変更を本文の変更と数えないよう、frontmatterを除いて求める。  pyfltr: allow-comment"""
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
    return {name: item.strip() for name, item in value.items()}


def judge(
    directory: pathlib.Path, session_id: str | None, values: Mapping[str, str], *, private_notes: pathlib.Path | None = None
) -> tuple[int, int, dict[str, str]]:
    """判断をまとめて書き、記録した件数と消した件数を返す。1件でも不正なら何も書かない。  pyfltr: allow-comment"""
    judgment.require_current(directory, session_id)
    pending = _settle_marks(directory, private_notes) if private_notes is not None else frozenset()
    if pending.intersection(values):
        raise InvalidInput(
            "前回のlowの設定はprivate-notesへの保存を確認中です",
            next_action="private-notesの同期を確認し、atk wi process-loop candidatesで結果を確かめてから判断する",
        )
    record = read(directory)
    problems = []
    for name, text in values.items():
        if name not in record.shown:
            problems.append(f"{name}: 最後に出した候補の表にない")
        if len(text) > TEXT_LIMIT:
            problems.append(f"{name}: {len(text)}文字ある（{TEXT_LIMIT}文字以内）")
        if len(text.splitlines()) > 1:
            problems.append(f"{name}: 改行を含む")
    if problems:
        raise InvalidInput(
            "判断を1件も記録していない。" + "、".join(problems),
            next_action=f"判断は1行{TEXT_LIMIT}文字以内に直す。表にないWIは、atk wi process-loop candidatesを出し直し、"
            "それでも表にない時（割り当て済みなど）は--fileから除く。直したら再実行する",
        )
    now = time.time()
    judged = {name: row for name, row in record.judged.items() if name not in values}
    removed = sum(not text and name in record.judged for name, text in values.items())
    judged.update({name: Judged(text, now, record.seen[name], record.shown[name]) for name, text in values.items() if text})
    requested = {name: record.revisions.get(name, "") for name, text in values.items() if text.startswith(LOW)}
    reasons: dict[str, str] = {}
    prepared: list[pathlib.Path] = []
    if requested and private_notes is not None:
        reasons = selection_low.mark(
            private_notes,
            requested,
            require_current=lambda: judgment.require_current(directory, session_id),
            prepare=lambda base, token, changes: prepared.append(
                _write_mark(directory, private_notes, base, token, changes, judged)
            ),
        )
    _write(directory, dataclasses.replace(record, judged=judged))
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

    @property
    def line(self) -> str:
        note = "" if self.judged is None else f"{display_time.format_display_time(self.judged.at)} {self.judged.text}"
        return " ".join(part for part in (self.name, self.days, self.labels, self.title, f"〔{self.mark}〕{note}") if part)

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
    prerequisites: tuple[str, ...] | None,
    together: bool,
    judged: Judged | None,
    now: datetime.datetime,
) -> _Row:
    path, _repo, text, state, kind = entry
    parsed = parse_frontmatter(text)
    labels = []
    if (priority := listing_candidates.text_priority(text, kind)) != "normal":
        labels.append(priority)
    if kind == WI_TYPE_UWI:
        labels.append("UWI")
    if filters.merge_branch(kind, parsed[0] if parsed is not None else {}) is not None:
        labels.append("マージ用")
    if parsed is not None and is_observation(parsed[0]):
        labels.append("公開後の確認")
    if state == "processing":
        labels.append("再開")
    if prerequisites is not None:
        labels.append(f"{TOGETHER if together else WAITING}（{'・'.join(prerequisites)}）")
    label = " ".join(labels)
    same = judged is not None and judged.digest == _digest(text) and _same_distinction(judged.labels, label)
    mark = "新" if judged is None else "済" if same else "変"
    return _Row(path.name, _days(path.name, now), label, sections.title(text), mark, judged)


def _unmarked(labels: str) -> str:
    return labels.removeprefix("high").removeprefix(LOW).lstrip()


def _same_distinction(judged: str | None, current: str) -> bool:
    """先行の一部が終わった変化と優先度の変化は、判断を見直す理由にならないため除いて比べる。  pyfltr: allow-comment"""
    return judged is None or _PREREQUISITES.sub("", _unmarked(judged)) == _PREREQUISITES.sub("", _unmarked(current))


def _full(rows: list[_Row]) -> list[str]:
    """会話で最初の表。表題を省く行も、判断とファイル名は全件を出す。  pyfltr: allow-comment"""
    grouped: dict[str, list[str]] = {}
    for row in [row for row in rows if row.settled][OLDEST_LIMIT:]:
        reason = f"{row.labels} {row.judged.text if row.judged else ''}".strip()
        grouped.setdefault(reason, []).append(row.name)
    untitled = {name for names in grouped.values() for name in names}
    lines = [row.line for row in rows if row.name not in untitled]
    if untitled:
        lines.append(f"残りの〔済〕{len(untitled)}件（判断: WI。表題は--allで出す）")
        lines += [f"- {reason}: {'、'.join(names)}" for reason, names in grouped.items()]
    return lines


def _changes(rows: list[_Row], record: Record) -> list[str]:
    """同じ会話の2回目からの表。前の表は会話に残っているので、変わった行と古い行だけを出す。  pyfltr: allow-comment"""
    oldest = {row.name for row in [row for row in rows if row.settled][:OLDEST_LIMIT]}
    lines = [row.line for row in rows if row.mark != "済" or row.name in oldest or record.shown.get(row.name) != row.labels]
    if len(lines) < len(rows):
        lines.append(f"このセッションで前に出した表から変わらない候補: {len(rows) - len(lines)}件（--allで全件を出す）")
    return lines


@dataclasses.dataclass(frozen=True)
class Observer:
    """この場所から見た区分の入力。レーンに割り当てたWIと、この場所のスーパーバイザーの会話。  pyfltr: allow-comment"""

    assigned: frozenset[str]
    supervisor_id: str | None
    lanes_readable: bool

    def divisions(self, snapshot: RepositorySnapshot) -> listing_candidates.Divisions:
        return snapshot.divisions(self.assigned, self.supervisor_id)


def observer(directory: pathlib.Path) -> Observer:
    """レーンの登録を読めない時は、割り当て済みのWIも未割当などに数え、`lanes_readable`で示す。  pyfltr: allow-comment"""
    lanes = judgment.lane_wis()
    supervisor = (state_file.read(directory) or {}).get("supervisor_id")
    return Observer(
        frozenset().union(*(lanes or {}).values()), supervisor if isinstance(supervisor, str) else None, lanes is not None
    )


def target_name(snapshot: RepositorySnapshot) -> str:
    branch = snapshot.repository.branch
    return snapshot.repository.repo_id + ("" if branch is None else f"（{branch}）")


def repository_summary(divisions: listing_candidates.Divisions, lanes: str) -> str:
    """対象ごとの区分とレーン数。件数とレーン数を出すコマンドは、この形で出す。  pyfltr: allow-comment"""
    return f"{divisions.text()}。レーン {lanes}"


def repository_line(snapshot: RepositorySnapshot, divisions: listing_candidates.Divisions, lanes: str) -> str:
    return f"{target_name(snapshot)}: {repository_summary(divisions, lanes)}"


def table(
    directory: pathlib.Path,
    session_id: str | None,
    snapshots: tuple[RepositorySnapshot, ...],
    assigned: Collection[str],
    now: datetime.datetime,
    *,
    show_all: bool = False,
) -> str:
    """対象ごとに区分の件数を示し、まだ割り当てていない区分の候補を優先度と古い順に並べ、今のオーケストレーターが出した時は控えを書き直す。

    区分は`RepositorySnapshot.divisions`の結果をそのまま使い、表の側では数え直さない。
    判断は控えた本文へ結び付ける。記録の時点の本文へ結び付けると、読んでから記録するまでの追記を見落とす。
    pyfltr: allow-comment
    """
    current = state_file.current(directory, session_id)
    notes = {item.private_notes for item in snapshots}
    pending = _settle_marks(directory, next(iter(notes))) if current is not None and len(notes) == 1 else frozenset()
    record = read(directory)
    here = Observer(frozenset(assigned), (state_file.read(directory) or {}).get("supervisor_id"), True)
    digests = {path.name: _digest(text) for item in snapshots for path, _repo, text, _state, _kind in item.candidates}
    revisions = {path.name: selection_low.revision(text) for item in snapshots for path, _, text, _, _ in item.candidates}
    shown: dict[str, str] = {}
    lines = [LEGEND]
    if pending:
        lines.append("前回のlowの設定はprivate-notesへの保存を確認中。同期後に表を取り直す。")
    for snapshot in snapshots:
        divisions = here.divisions(snapshot)
        prerequisites = dict(snapshot.readiness.internal_prerequisites)
        rows = [
            _row(
                entry,
                None
                if divisions.of[entry[0].name] in (listing_candidates.UNASSIGNED, listing_candidates.RESUME)
                else prerequisites.get(entry[0].name, ()),
                divisions.of[entry[0].name] == listing_candidates.TOGETHER,
                record.judged.get(entry[0].name),
                now,
            )
            for entry in snapshot.candidates
            if divisions.of[entry[0].name] in listing_candidates.UNSELECTED
        ]
        shown.update({row.name: row.labels for row in rows})
        counts = "、".join(f"〔{mark}〕{sum(row.mark == mark for row in rows)}件" for mark in "新変済")
        lines += ["", f"## {target_name(snapshot)}: {divisions.text()}", f"表の候補 {len(rows)}件（{counts}）"]
        if show_all:
            lines += [row.line for row in rows]
        elif current is not None and record.session == session_id:
            lines += _changes(rows, record)
        else:
            lines += _full(rows)
        others = divisions.names(listing_candidates.ELSEWHERE)
        if others:
            lines.append(f"{listing_candidates.ELSEWHERE}: {'、'.join(others)}")
    if current is not None:
        judged = {name: row for name, row in record.judged.items() if name in digests}
        _write(directory, Record(session_id or "", digests, shown, judged, revisions))
    return "\n".join(lines)
