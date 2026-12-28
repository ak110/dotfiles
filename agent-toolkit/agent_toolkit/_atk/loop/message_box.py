"""`atk wi process-loop tell`の伝言を、private-notesの共有の受付で場所をまたいで届ける。

伝言（取り消しを含む）は1件1ファイルで`process-loop/messages/<stem>.json`へ書き、コミットしてプッシュする。
配達するスーパーバイザーは、配達の前に印（`process-loop/marks/<stem>/<種類>-<スーパーバイザーの会話ID>.json`）をプッシュする。
伝言は、プッシュ済みの直線の履歴で最初に現れた印だけを有効とし、1つのスーパーバイザーだけが届ける。
private-notesのリモートはfast-forwardのプッシュだけを受け付けるので、最初の印は全ホストで同じ1つに決まる。
取り消しは、宛先（`to`）を対象から引き継ぎ、対象を受け取ったスーパーバイザーがあればそこへ届く。
前のバージョンのホストが送る指示（`text`・`keep`・`replaces`）も、1回限りの伝言として1か所へ届ける。
ファイル名は送り手のホストと時刻、印を書いたスーパーバイザーで分かれるので、別々の主体の書き込みはGitで衝突しない。
設計は`docs/development/design-process-loop.md`の「注記の伝言」にある。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import enum
import json
import os
import pathlib
import re
import subprocess
import time
from collections.abc import Mapping
from typing import Any, Literal, Required, TypedDict

from agent_toolkit._atk import git_sync, place
from agent_toolkit._atk.message_records import (
    DELIVERED,
    MESSAGES,
    WITHDRAWN,
    Mark,
    View,
    ident_of,
    read_messages,
    stem_of,
    target_of,
)
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

MARKS = "process-loop/marks"
_MARK = re.compile(rf"{re.escape(MARKS)}/(?P<stem>[^/]+)/(?P<kind>{DELIVERED}|{WITHDRAWN})-(?P<owner>[^/]+)\.json")
LOCK_TIMEOUT_SECONDS = 30.0
_DISCARD_TIMEOUT_SECONDS = 10.0
type _Remains = Literal["nothing", "committed", "file"]


def new_stem(now: float | None = None) -> str:
    host = re.sub(r"[^A-Za-z0-9_.]", "_", lease.host_name()) or "unknown"
    stamp = time.time_ns() if now is None else int(now * 1e9)
    return f"{stamp}-{host}-{os.getpid()}"


def available(private_notes: pathlib.Path) -> bool:
    return (private_notes / ".git").exists()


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
    if git_sync.sharing_target(private_notes) is None:
        return not git_command.query(["remote"], private_notes)
    return git_command.query(["merge-base", "--is-ancestor", "HEAD", "@{u}"], private_notes, absent=(1,)) is not None


class Outcome(enum.Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    WITHDRAWN = "withdrawn"
    REVOKED = "revoked"
    SETTLED = "settled"


@dataclasses.dataclass(frozen=True)
class Posted:
    stem: str
    shared: bool
    confirmed: bool
    outcome: Outcome | None = None
    committed: bool = True

    @property
    def pushed(self) -> bool:
        return self.shared and self.confirmed


class Message(TypedDict, total=False):
    at: Required[float]
    to: str
    note: str
    release: str


def post(
    private_notes: pathlib.Path,
    record: Message,
    *,
    target: str | None = None,
) -> Posted:
    stem = new_stem()
    relative = f"{MESSAGES}/{stem}.json"
    with wi_sync.repo_lock(private_notes):
        wi_sync.ensure_mutation_allowed(private_notes)
        shared = git_sync.sharing_target(private_notes) is not None
        if shared:
            with contextlib.suppress(subprocess.SubprocessError):
                wi_sync.pull(private_notes)
            git_sync.sharing_target(private_notes)
        if target is not None:
            _check_target(read_messages(private_notes), target)
        path = private_notes / relative
        try:
            atomic_write(path, json.dumps(dict(record), ensure_ascii=False) + "\n")
            message = f"process-loop: 伝言{ident_of(stem, record)}"
            wi_sync.commit_and_push(private_notes, message, [relative], skip_push=True)
        except Exception, KeyboardInterrupt:
            # コミットの成立後にも失敗が返る。伝言が残る時に失敗を返すと、送り直しで2通になる。
            # pyfltr: allow-comment(外部制約)
            remains = _discard(private_notes, relative)
            if remains == "nothing":
                raise
            return Posted(stem, shared, confirmed=False, committed=remains == "committed")
        # 保存した後の失敗を返すと、送り手が同じ伝言を送り直す。 pyfltr: allow-comment(判断の理由)
        if shared:
            with contextlib.suppress(
                subprocess.SubprocessError, git_sync.SharingUndecidedError, git_sync.RebaseInProgressError
            ):
                wi_sync.push_pending_commits(private_notes)
        try:
            confirmed = _confirmed(private_notes)
        except OSError, subprocess.SubprocessError, git_sync.SharingUndecidedError:
            confirmed = False
        outcome = None if target is None else _read(private_notes, ident_of(stem, record), confirmed=confirmed).outcome
        return Posted(stem, shared, confirmed, outcome)


def _discard(private_notes: pathlib.Path, relative: str) -> _Remains:
    def discard() -> _Remains:
        path = private_notes / relative
        try:
            if git_command.query(["rev-parse", "--verify", "--quiet", f"HEAD:{relative}"], private_notes, absent=(1,)):
                return "committed"
            if path.exists():
                wi_sync.run_git(["reset", "--quiet", "--", relative], private_notes)
                path.unlink()
        except OSError, subprocess.SubprocessError:
            return "file" if path.exists() else "nothing"
        return "nothing"

    # ロックの期限を使い切った後も片付けられるよう、期限を引き継がない。 pyfltr: allow-comment(判断の理由)
    def bounded() -> _Remains:
        with git_command.timeout_scope(_DISCARD_TIMEOUT_SECONDS):
            return discard()

    return contextvars.Context().run(bounded)


def _check_target(messages: Mapping[str, Mapping[str, Any]], target: str) -> None:
    present = {ident_of(stem, raw) for stem, raw in messages.items() if "release" not in raw}
    withdrawn = {target_of(raw) for raw in messages.values()}
    if target not in present or target in withdrawn:
        reason = "取り消し済みの" if target in withdrawn else "存在しない"
        raise ValueError(f"伝言{target}は{reason}IDのため、何も変えなかった")


def claim(
    private_notes: pathlib.Path,
    owner: str,
    *,
    now: float,
    here: place.Place | None = None,
    draining: bool = False,
) -> View | None:
    """手元の履歴がプッシュ済みと確かめられなければNoneを返す（自分の印が最初かを決められないので、次の点検で確かめ直す）。
    pyfltr: allow-comment(判断の理由)
    """
    here = here or place.current()
    with wi_sync.Storage(lock_timeout=LOCK_TIMEOUT_SECONDS).mutation(private_notes) as mutation:
        view = View(read_messages(private_notes), read_marks(private_notes), owner, draining)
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

    @property
    def delivered(self) -> bool:
        return any(mark.kind == DELIVERED for mark in self.marks)


def status(private_notes: pathlib.Path, ident: str) -> Observation:
    with git_sync.continue_undecided(), wi_sync.Storage().mutation(private_notes, push_pending=True):
        return _read(private_notes, ident, confirmed=_confirmed(private_notes))
    with wi_sync.repo_lock(private_notes):
        return _read(private_notes, ident, confirmed=False)


def observe(private_notes: pathlib.Path, ident: str) -> Observation:
    with wi_sync.repo_lock(private_notes):
        wi_sync.ensure_mutation_allowed(private_notes)
        if git_sync.sharing_target(private_notes) is not None:
            wi_sync.pull_remote(private_notes)
        return _read(private_notes, ident, confirmed=_confirmed(private_notes))


def _read(private_notes: pathlib.Path, ident: str, *, confirmed: bool) -> Observation:
    stem = stem_of(ident)
    view = View(read_messages(private_notes), read_marks(private_notes) if confirmed else {})
    followers = [ident_of(other, raw) for other, raw in view.messages.items() if target_of(raw) == ident]
    record = view.record(ident)
    if record is None:
        return Observation(None, [], None, followers, confirmed)
    destination = view.destination(stem)
    marks = view.marks.get(stem, [])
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
    return Observation(record, shown, destination, followers, confirmed, outcome, successor)
