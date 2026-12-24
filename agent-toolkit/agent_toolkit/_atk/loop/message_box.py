"""`atk wi process-loop tell`の伝言を、private-notesの共有の受付で場所をまたいで届ける。

伝言（取り消しと置き換えを含む）は1件1ファイルで`process-loop/messages/<stem>.json`へ書き、commitしてpushする。
配達するスーパーバイザーは、配達の前に印（`process-loop/marks/<stem>/<種類>-<スーパーバイザーの会話ID>.json`）をpushする。
1回限りの伝言は、push済みの直線の履歴で最初に現れた印だけを有効とし、1つのスーパーバイザーだけが届ける。
private-notesのリモートはfast-forwardのpushだけを受け付けるので、最初の印は全ホストで同じ1つに決まる。
続けて守る指示（`keep`）は、スーパーバイザーがそれぞれ自分の印を付けて1回ずつ届ける。
取り消しと置き換えは対象と同じ扱いになり、宛先（`to`）も対象から引き継ぐ。
1回限りの伝言の取り消しと置き換えは、対象を受け取ったスーパーバイザーがあればそこへ届く。
ファイル名は送り手のホストと時刻、印を書いたスーパーバイザーで分かれるので、別々の主体の書き込みはGitで衝突しない。
設計は`docs/development/design-process-loop.md`の「/interveneからの伝言」にある。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import functools
import json
import os
import pathlib
import re
import subprocess
import time
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Required, TypedDict

from agent_toolkit._atk import git_sync, place
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._git import command as git_command

MESSAGES = "process-loop/messages"
MARKS = "process-loop/marks"
DELIVERED = "delivered"
WITHDRAWN = "withdrawn"
_STEM = re.compile(r"[0-9]+-[A-Za-z0-9_.-]+-[0-9]+")
_MARK = re.compile(rf"{re.escape(MARKS)}/(?P<stem>[^/]+)/(?P<kind>{DELIVERED}|{WITHDRAWN})-(?P<owner>[^/]+)\.json")
LOCK_TIMEOUT_SECONDS = 30.0


@dataclasses.dataclass(frozen=True)
class Mark:
    kind: str
    owner: str
    host: str = ""
    at: float | None = None
    user: str | None = None

    @property
    def where(self) -> str:
        return str(place.Place(self.host or "ホスト不明", self.user))


@dataclasses.dataclass(frozen=True)
class Judgment:
    deliver: list[str]
    done: list[str]


@dataclasses.dataclass(frozen=True)
class View:
    messages: dict[str, dict[str, Any]]
    marks: dict[str, list[Mark]]
    owner: str = ""
    held: Collection[str] = ()
    draining: bool = False

    def record(self, ident: str) -> dict[str, Any] | None:
        return self.messages.get(stem_of(ident))

    def first(self, stem: str) -> Mark | None:
        return next(iter(self.marks.get(stem, ())), None)

    def own(self, stem: str) -> Mark | None:
        return next((mark for mark in self.marks.get(stem, ()) if mark.owner == self.owner), None)

    @functools.cached_property
    def targeted(self) -> set[str]:
        return {stem_of(target) for raw in self.messages.values() if (target := target_of(raw)) is not None}

    def _chain(self, stem: str) -> list[str]:
        found = [stem]
        while (target := target_of(self.messages.get(found[-1]) or {})) is not None and stem_of(target) not in found:
            found.append(stem_of(target))
        return found

    def broadcast(self, stem: str) -> bool:
        records = [self.messages.get(name) for name in self._chain(stem)]
        return any(raw is None or raw.get("keep") for raw in records)

    def reached_before(self, stem: str) -> bool:
        return any(name not in self.messages or self._reached(name) for name in self._chain(stem)[1:])

    def _reached(self, stem: str) -> bool:
        marks = self.marks.get(stem, [])
        return any(mark.kind == DELIVERED for mark in (marks if self.broadcast(stem) else marks[:1]))

    def successor(self, stem: str) -> str | None:
        found: str | None = None
        seen = {stem}
        while (
            following := next(
                (name for name, raw in self.messages.items() if name not in seen and self._targets(raw, stem)), None
            )
        ) is not None:
            raw = self.messages[following]
            if "release" in raw:
                return None
            seen.add(following)
            stem, found = following, ident_of(following, raw)
        return found

    @staticmethod
    def _targets(raw: Mapping[str, Any], stem: str) -> bool:
        target = target_of(raw)
        return target is not None and stem_of(target) == stem

    def destination(self, stem: str) -> str | None:
        records = [self.messages.get(name) or {} for name in self._chain(stem)]
        return next((raw["to"] for raw in records if isinstance(raw.get("to"), str)), None)

    def settled(self, stem: str) -> Mark | None:
        result: Mark | None = None
        receiver: Mark | None = None
        for name in reversed(self._chain(stem)):
            first = self.first(name)
            if first is not None and first.kind == WITHDRAWN:
                result = first
            else:
                receiver = receiver or first
                result = receiver
        return result

    def delivers(self, stem: str) -> bool:
        mark = self.own(stem) if self.broadcast(stem) else self.settled(stem)
        return mark is not None and mark.kind == DELIVERED and mark.owner == self.owner

    def received(self, ident: str) -> bool:
        return ident in self.held or (self.record(ident) is not None and self.delivers(stem_of(ident)))

    def ancestors(self, stem: str) -> list[str]:
        targets = [target_of(self.messages.get(name) or {}) for name in self._chain(stem)]
        return [target for target in targets if target is not None]

    def wanted_mark(self, stem: str, here: place.Place) -> str | None:
        destination = self.destination(stem)
        if self.own(stem) is not None or (destination is not None and not place.addressed(destination, here)):
            return None
        kind = WITHDRAWN if stem in self.targeted else DELIVERED
        if self.broadcast(stem):
            return kind
        if self.first(stem) is not None:
            return DELIVERED if self.delivers(stem) else None
        settled = self.settled(stem)
        if self.draining and kind == DELIVERED and destination is None and self._open_message(stem, settled):
            return None
        if kind == WITHDRAWN or settled is None or settled.kind == WITHDRAWN or settled.owner == self.owner:
            return kind
        return None

    def _open_message(self, stem: str, settled: Mark | None) -> bool:
        return "release" not in (self.messages.get(stem) or {}) and (settled is None or settled.kind == WITHDRAWN)

    def judge(self, done: Collection[str], cutoff: float) -> Judgment:
        deliver: list[str] = []
        judged: list[str] = []
        for stem in sorted(self.messages):
            broadcast = self.broadcast(stem)
            own = self.own(stem)
            mark = own if broadcast else own or self.first(stem)
            if mark is None or (mark.at is not None and mark.at < cutoff):
                continue
            key = f"{_KEPT_KEY}{stem}" if broadcast and mark.user is not None else stem
            if key not in done and self.delivers(stem):
                deliver.append(stem)
            judged.append(key)
        return Judgment(deliver, judged)


_KEPT_KEY = "kept-"


def target_of(raw: Mapping[str, Any]) -> str | None:
    target = raw.get("release") or raw.get("replaces")
    return target if isinstance(target, str) else None


def stem_of(ident: str) -> str:
    return ident.split("-", 1)[1] if ident.startswith(("msg-", "release-")) else ident


def new_stem(now: float | None = None) -> str:
    host = re.sub(r"[^A-Za-z0-9_.]", "_", lease.host_name()) or "unknown"
    stamp = time.time_ns() if now is None else int(now * 1e9)
    return f"{stamp}-{host}-{os.getpid()}"


def ident_of(stem: str, record: Mapping[str, Any]) -> str:
    return f"release-{stem}" if "release" in record else f"msg-{stem}"


def available(private_notes: pathlib.Path) -> bool:
    return (private_notes / ".git").exists()


def read_messages(private_notes: pathlib.Path) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for path in sorted((private_notes / MESSAGES).glob("*.json")):
        if not _STEM.fullmatch(path.stem):
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            raw = None
        found[path.stem] = raw if isinstance(raw, dict) else {}
    return found


def read_marks(private_notes: pathlib.Path, revision: str = "HEAD") -> dict[str, list[Mark]]:
    output = git_command.output(
        ["log", "--reverse", "--first-parent", "--diff-filter=A", "--name-only", "--format=", revision, "--", MARKS],
        private_notes,
    )
    found: dict[str, dict[str, Mark]] = {}
    for match in filter(None, map(_MARK.fullmatch, output.split("\n"))):
        found.setdefault(match["stem"], {}).setdefault(match["owner"], Mark(match["kind"], match["owner"]))
    return {
        stem: [_read_mark(private_notes / MARKS / stem / f"{mark.kind}-{mark.owner}.json", mark) for mark in marks.values()]
        for stem, marks in found.items()
    }


def _read_mark(path: pathlib.Path, mark: Mark) -> Mark:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return mark
    if not isinstance(raw, dict):
        return mark
    at, user = raw.get("at"), raw.get("user")
    return dataclasses.replace(
        mark,
        host=str(raw.get("host") or ""),
        at=at if isinstance(at, (int, float)) else None,
        user=user if isinstance(user, str) and user else None,
    )


def _confirmed(private_notes: pathlib.Path) -> bool:
    if not wi_sync.has_remote(private_notes):
        return True
    return git_command.optional_stdout(["merge-base", "--is-ancestor", "HEAD", "@{u}"], private_notes) is not None


class Outcome(enum.Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    WITHDRAWN = "withdrawn"
    REVOKED = "revoked"
    SETTLED = "settled"


@dataclasses.dataclass(frozen=True)
class Posted:
    stem: str
    pushed: bool
    has_remote: bool
    outcome: Outcome | None = None


class Message(TypedDict, total=False):
    at: Required[float]
    to: str
    text: str
    note: str
    said_at: float
    keep: bool
    until: str
    replaces: str
    release: str


def post(
    private_notes: pathlib.Path,
    record: Message,
    *,
    target: str | None = None,
    known: Iterable[str] = (),
) -> Posted:
    stem = new_stem()
    relative = f"{MESSAGES}/{stem}.json"
    with wi_sync.repo_lock(private_notes):
        wi_sync.ensure_mutation_allowed(private_notes)
        remote = wi_sync.has_remote(private_notes)
        with contextlib.suppress(subprocess.SubprocessError):
            wi_sync.pull(private_notes)
        if target is not None:
            _check_target(read_messages(private_notes), target, set(known))
        path = private_notes / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(record), ensure_ascii=False) + "\n", encoding="utf-8")
        wi_sync.commit_and_push(private_notes, f"process-loop: 伝言{ident_of(stem, record)}", [relative], skip_push=True)
        if remote:
            with contextlib.suppress(subprocess.SubprocessError):
                wi_sync.push_pending_commits(private_notes)
        confirmed = _confirmed(private_notes)
        outcome = None if target is None else _read(private_notes, ident_of(stem, record), confirmed=confirmed).outcome
        return Posted(stem, remote and confirmed, remote, outcome)


def _check_target(messages: Mapping[str, Mapping[str, Any]], target: str, known: set[str]) -> None:
    present = {ident_of(stem, raw) for stem, raw in messages.items() if "release" not in raw} | known
    withdrawn = {target_of(raw) for raw in messages.values()}
    if target not in present or target in withdrawn:
        reason = "取り消し済みの" if target in withdrawn else "存在しない"
        raise ValueError(f"伝言{target}は{reason}IDのため、何も変えなかった")


def claim(
    private_notes: pathlib.Path,
    owner: str,
    *,
    now: float,
    held: Collection[str] = (),
    here: place.Place | None = None,
    draining: bool = False,
) -> View | None:
    """手元の履歴がpush済みと確かめられなければNoneを返す（自分の印が最初かを決められないので、次の点検で確かめ直す）。
    pyfltr: allow-comment(判断の理由)
    """
    here = here or place.current()
    with wi_sync.Storage(lock_timeout=LOCK_TIMEOUT_SECONDS).mutation(private_notes) as mutation:
        view = View(read_messages(private_notes), read_marks(private_notes), owner, held, draining)
        written: list[str] = []
        for stem in view.messages:
            kind = view.wanted_mark(stem, here)
            if kind is None:
                continue
            relative = f"{MARKS}/{stem}/{kind}-{owner}.json"
            path = private_notes / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            record = {"kind": kind, "host": here.host, "user": here.user, "supervisor": owner, "at": now}
            path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
            written.append(relative)
        if written:
            mutation.commit(f"process-loop: 伝言の印{len(written)}件", written)
        elif git_sync.pending_commit_count(private_notes):
            wi_sync.push_pending_commits(private_notes)
        else:
            return view if _confirmed(private_notes) else None
        if not _confirmed(private_notes):
            return None
        return dataclasses.replace(view, marks=read_marks(private_notes))


@dataclasses.dataclass(frozen=True)
class Observation:
    record: dict[str, Any] | None
    marks: list[Mark]
    destination: str | None
    followers: list[str]
    confirmed: bool
    outcome: Outcome = Outcome.PENDING
    successor: str | None = None
    everywhere: bool = False

    @property
    def delivered(self) -> bool:
        return any(mark.kind == DELIVERED for mark in self.marks)


def status(private_notes: pathlib.Path, ident: str) -> Observation:
    with wi_sync.Storage().mutation(private_notes, push_pending=True):
        return _read(private_notes, ident, confirmed=_confirmed(private_notes))


def observe(private_notes: pathlib.Path, ident: str) -> Observation:
    with wi_sync.repo_lock(private_notes):
        wi_sync.ensure_mutation_allowed(private_notes)
        if wi_sync.has_remote(private_notes):
            wi_sync.pull_remote(private_notes)
            confirmed = _confirmed(private_notes)
        else:
            confirmed = not git_command.optional_stdout(["remote"], private_notes)
        return _read(private_notes, ident, confirmed=confirmed)


def _read(private_notes: pathlib.Path, ident: str, *, confirmed: bool) -> Observation:
    stem = stem_of(ident)
    view = View(read_messages(private_notes), read_marks(private_notes) if confirmed else {})
    followers = [ident_of(other, raw) for other, raw in view.messages.items() if target_of(raw) == ident]
    record = view.record(ident)
    if record is None:
        return Observation(None, [], None, followers, confirmed)
    destination = view.destination(stem)
    marks = view.marks.get(stem, [])
    broadcast = view.broadcast(stem)
    everywhere = broadcast and destination is None
    if not broadcast:
        settled = view.settled(stem)
        marks = [mark for mark in marks if settled is not None and mark.owner == settled.owner and mark.kind == settled.kind]
        destination = destination or (settled.where if settled is not None else None)
    needless = confirmed and "release" in record and not view.reached_before(stem)
    if needless:
        marks = []
    delivered = [mark for mark in marks if mark.kind == DELIVERED]
    shown = delivered or marks[:1]
    outcome = Outcome.PENDING
    if shown:
        outcome = Outcome.DELIVERED if delivered else Outcome.WITHDRAWN
    elif confirmed and followers:
        outcome = Outcome.REVOKED
    elif needless:
        outcome = Outcome.SETTLED
    successor = view.successor(stem) if outcome is Outcome.REVOKED else None
    return Observation(record, shown, destination, followers, confirmed, outcome, successor, everywhere)
