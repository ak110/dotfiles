"""`atk wi process-loop tell`の伝言を、private-notesの共有の受付で場所をまたいで届ける。  pyfltr: allow-comment

伝言（取り消しと置き換えを含む）は1件1ファイルで`process-loop/messages/<stem>.json`へ書き、commitしてpushする。
配達するスーパーバイザーは、配達の前に印（`process-loop/marks/<stem>/<種類>-<スーパーバイザーの会話ID>.json`）をpushする。
1回限りの伝言は、push済みの直線の履歴で最初に現れた印だけを有効とし、1つのスーパーバイザーだけが届ける。
private-notesのリモートはfast-forwardのpushだけを受け付けるので、最初の印は全ホストで同じ1つに決まる。
続けて守る指示（`keep`）は、スーパーバイザーがそれぞれ自分の印を付けて1回ずつ届ける。
取り消しと置き換えは対象と同じ扱いになり、宛先（`to`）も対象から引き継ぐ。
1回限りの伝言の取り消しと置き換えは、対象を受け取ったスーパーバイザーがあればそこへ届く。
ファイル名は送り手のホストと時刻、印を書いたスーパーバイザーで分かれるので、別々の主体の書き込みはGitで衝突しない。
設計は`docs/development/design-process-loop-llm-orchestrator.md`の「/interveneからオーケストレーターへの伝え方」にある。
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
"""配達の印。印のスーパーバイザーが伝言を項目にして届ける。  pyfltr: allow-comment"""
WITHDRAWN = "withdrawn"
"""取り下げの印。届ける前に取り消しか置き換えの対象になった伝言に付ける。  pyfltr: allow-comment

1回限りの伝言では最初の印なら、どのスーパーバイザーからも届かない。続けて守る指示では、印のスーパーバイザーからだけ届かない。
"""
_STEM = re.compile(r"[0-9]+-[A-Za-z0-9_.-]+-[0-9]+")
_MARK = re.compile(rf"{re.escape(MARKS)}/(?P<stem>[^/]+)/(?P<kind>{DELIVERED}|{WITHDRAWN})-(?P<owner>[^/]+)\.json")
LOCK_TIMEOUT_SECONDS = 30.0
"""スーパーバイザーがprivate-notesのロックを待つ上限。超えたら次の点検で読み直す。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Mark:
    kind: str
    owner: str
    """印を書いたスーパーバイザーの会話ID。  pyfltr: allow-comment"""
    host: str = ""
    at: float | None = None
    user: str | None = None
    """印を書いた場所のOSユーザー。旧版の印には無い。  pyfltr: allow-comment"""

    @property
    def where(self) -> str:
        return str(place.Place(self.host or "ホスト不明", self.user))


@dataclasses.dataclass(frozen=True)
class Judgment:
    deliver: list[str]
    """自分が今回届ける伝言の名前。  pyfltr: allow-comment"""
    done: list[str]
    """判定を終えた伝言の鍵。呼出元が保存し、次の判定へ渡す。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class View:
    """push済みと確かめた時点の共有の受付を、スーパーバイザー`owner`から見たもの。  pyfltr: allow-comment"""

    messages: dict[str, dict[str, Any]]
    marks: dict[str, list[Mark]]
    """伝言ごとの印。履歴に現れた順に並ぶ。  pyfltr: allow-comment"""
    owner: str = ""
    held: Collection[str] = ()
    """`owner`の契約に残る続けて守る指示のID。受付に記録の無い古い指示を見分ける。  pyfltr: allow-comment"""
    draining: bool = False
    """`owner`の場所が終了待ちか。宛先のない1回限りの伝言を、続けて動く場所のために残す。  pyfltr: allow-comment"""

    def record(self, ident: str) -> dict[str, Any] | None:
        return self.messages.get(stem_of(ident))

    def first(self, stem: str) -> Mark | None:
        return next(iter(self.marks.get(stem, ())), None)

    def own(self, stem: str) -> Mark | None:
        return next((mark for mark in self.marks.get(stem, ()) if mark.owner == self.owner), None)

    @functools.cached_property
    def targeted(self) -> set[str]:
        """取り消しか置き換えの対象になった伝言。  pyfltr: allow-comment"""
        return {stem_of(target) for raw in self.messages.values() if (target := target_of(raw)) is not None}

    def _chain(self, stem: str) -> list[str]:
        """伝言から、取り消しか置き換えの対象を順に遡った名前。  pyfltr: allow-comment"""
        found = [stem]
        while (target := target_of(self.messages.get(found[-1]) or {})) is not None and stem_of(target) not in found:
            found.append(stem_of(target))
        return found

    def broadcast(self, stem: str) -> bool:
        """全部の場所へ届ける伝言か。続けて守る指示と、その取り消し・置き換えが当たる。  pyfltr: allow-comment

        受付に記録の無い対象は、`post`が送り手の契約に残る続けて守る指示とだけ照合して受け付けたものである。
        """
        records = [self.messages.get(name) for name in self._chain(stem)]
        return any(raw is None or raw.get("keep") for raw in records)

    def reached_before(self, stem: str) -> bool:
        """取り消しか置き換えが遡る対象のどれかが、どこかへ届いたか。  pyfltr: allow-comment

        受付に記録の無い対象は、送り手の契約に残る指示なので届いている。
        """
        return any(name not in self.messages or self._reached(name) for name in self._chain(stem)[1:])

    def _reached(self, stem: str) -> bool:
        """1回限りの伝言は最初の印で決まり、取り下げの印の後に付いた配達の印では届かない。  pyfltr: allow-comment"""
        marks = self.marks.get(stem, [])
        return any(mark.kind == DELIVERED for mark in (marks if self.broadcast(stem) else marks[:1]))

    def successor(self, stem: str) -> str | None:
        """置き換えを先へたどった、代わりに届く伝言のID。取り消しに行き着けばNone。  pyfltr: allow-comment"""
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
        """`tell --to`の宛先。取り消しと置き換えは対象の宛先を引き継ぐ。  pyfltr: allow-comment"""
        records = [self.messages.get(name) or {} for name in self._chain(stem)]
        return next((raw["to"] for raw in records if isinstance(raw.get("to"), str)), None)

    def settled(self, stem: str) -> Mark | None:
        """1回限りの伝言を受け取るスーパーバイザーの印か、取り下げの印。まだ決まらなければNone。  pyfltr: allow-comment

        取り消しと置き換えは、遡った対象を受け取ったスーパーバイザーがあればそこへ届ける。
        別のスーパーバイザーが対象を受け取る前に、取り消しだけに印を付ける順序があるためである。
        """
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
        """`owner`がこの伝言を届けるか。  pyfltr: allow-comment"""
        mark = self.own(stem) if self.broadcast(stem) else self.settled(stem)
        return mark is not None and mark.kind == DELIVERED and mark.owner == self.owner

    def received(self, ident: str) -> bool:
        return ident in self.held or (self.record(ident) is not None and self.delivers(stem_of(ident)))

    def inherited(self, ident: str) -> tuple[str | None, bool]:
        """届いていない伝言が置き換えていた、届いた指示と、続けて守る指示だったか。  pyfltr: allow-comment

        届いていない置き換えが、さらに届いていない置き換えを指すときは、届いた指示まで遡る。
        """
        replaced: str | None = ident
        keep = False
        seen: set[str] = set()
        while replaced is not None and replaced not in seen and not self.received(replaced):
            seen.add(replaced)
            raw = self.record(replaced)
            keep = keep or raw is None or bool(raw.get("keep"))
            target = (raw or {}).get("replaces")
            replaced = target if isinstance(target, str) else None
        return (None if replaced in seen else replaced), keep

    def wanted_mark(self, stem: str, here: place.Place) -> str | None:
        """`owner`がこの伝言へ新しく付ける印の種類。付けないならNone。  pyfltr: allow-comment"""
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
        """どの場所もまだ受け取っていない、内容のある伝言か。取り消しと、自分が受け取った伝言の置き換えは当たらない。

        pyfltr: allow-comment
        """
        return "release" not in (self.messages.get(stem) or {}) and (settled is None or settled.kind == WITHDRAWN)

    def judge(self, done: Collection[str], cutoff: float) -> Judgment:
        """判定が済んでいない伝言のうち`owner`が届けるものを選ぶ。  pyfltr: allow-comment

        印が`cutoff`より古い伝言は届けず、判定済みの記録にも残さない（刈り込んだ後に届け直さないため）。
        """
        deliver: list[str] = []
        judged: list[str] = []
        for stem in sorted(self.messages):
            broadcast = self.broadcast(stem)
            own = self.own(stem)
            mark = own if broadcast else own or self.first(stem)
            if mark is None or (mark.at is not None and mark.at < cutoff):
                continue
            # 旧版は、別のスーパーバイザーだけが受け取った続けて守る指示も判定済みと記録した。  # pyfltr: allow-comment
            # 新しい印を付けて受け取る伝言は鍵を分け、旧版の記録で飛ばさない。  # pyfltr: allow-comment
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
    """送り手のホストと時刻から、別々のホストの伝言で重ならない名前を作る。  pyfltr: allow-comment"""
    host = re.sub(r"[^A-Za-z0-9_.]", "_", lease.host_name()) or "unknown"
    stamp = time.time_ns() if now is None else int(now * 1e9)
    return f"{stamp}-{host}-{os.getpid()}"


def ident_of(stem: str, record: Mapping[str, Any]) -> str:
    return f"release-{stem}" if "release" in record else f"msg-{stem}"


def available(private_notes: pathlib.Path) -> bool:
    return (private_notes / ".git").exists()


def read_messages(private_notes: pathlib.Path) -> dict[str, dict[str, Any]]:
    """作業ツリーの伝言。読めないファイルは空の辞書にする（項目では読めない伝言として示す）。  pyfltr: allow-comment"""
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
    """`revision`の直線の履歴に現れた順の、伝言ごとの印。時刻では順序を決めない。  pyfltr: allow-comment"""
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
    """手元の履歴がpush済みか。remoteがなければ手元の履歴が唯一の履歴である。  pyfltr: allow-comment"""
    if not wi_sync.has_remote(private_notes):
        return True
    return git_command.optional_stdout(["merge-base", "--is-ancestor", "HEAD", "@{u}"], private_notes) is not None


class Outcome(enum.Enum):
    """伝言の配達の結果。受付の応答、`--status`、`--wait`が同じ値から文と終了コードを決める。  pyfltr: allow-comment"""

    PENDING = "pending"
    """まだ決まらない。印が無いか、共有側の履歴を確かめられていない。  pyfltr: allow-comment"""
    DELIVERED = "delivered"
    WITHDRAWN = "withdrawn"
    """スーパーバイザーが取り下げの印を付けた。  pyfltr: allow-comment"""
    REVOKED = "revoked"
    """印が付く前に、取り消しか置き換えが共有側の履歴に入った。  pyfltr: allow-comment

    後から受付を取得する場所は、この伝言に取り下げの印だけを付ける。
    取り消しの前に取得した場所が印を後から付けることはあり、その場所へは取り消しか置き換えも続けて届く。
    """
    SETTLED = "settled"
    """取り消しの知らせで、遡った対象がどこにも届いていない。知らせの配達を待つ必要は無い。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Posted:
    stem: str
    pushed: bool
    """remoteへ届いたか。remoteが無ければFalse（このホストのスーパーバイザーにしか届かない）。  pyfltr: allow-comment"""
    has_remote: bool
    outcome: Outcome | None = None
    """取り消しか置き換えを書いた時点の、その伝言の結果。  pyfltr: allow-comment"""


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
    """伝言を共有の受付へ書き、commitしてpushする。  pyfltr: allow-comment

    `target`（取り消しか置き換えの対象）は、取得し直した受付の伝言か`known`（このホストの契約に残る指示）にあり、
    まだ取り消されていないときだけ受け付ける。満たさなければ`ValueError`で何も書かない。
    remoteとの通信の失敗では手元の受付で照合してcommitを残し、`pushed=False`で返す（次の同期で送る）。
    """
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
    """取得し直した受付の伝言へ自分の印をpushし、push済みの履歴の印を返す。  pyfltr: allow-comment

    続けて守る指示には自分の印が無ければ、1回限りの伝言にはまだ誰の印も無ければ付ける（`View.wanted_mark`）。
    取り消しか置き換えの対象になった伝言には取り下げの印、他は配達の印を書く。
    手元の履歴がpush済みと確かめられなければNoneを返す（自分の印が最初かを決められないので、次の点検で確かめ直す）。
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
            # 前の点検でpushできなかった印を送る。送る物がない点検ではpushしない。  # pyfltr: allow-comment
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
    """配達の印。続けて守る指示では受け取った場所の数だけある。配達の印が無く取り下げられたなら、取り下げの印1件。

    pyfltr: allow-comment
    """
    destination: str | None
    """届く場所が決まっている伝言の宛先。  pyfltr: allow-comment"""
    followers: list[str]
    confirmed: bool
    """共有側の履歴で印の有無を確かめたか。偽なら印が無いのではなく確かめられていない。  pyfltr: allow-comment"""
    outcome: Outcome = Outcome.PENDING
    successor: str | None = None
    """`Outcome.REVOKED`の伝言の代わりに届く伝言のID。取り消しただけなら無い。  pyfltr: allow-comment"""
    everywhere: bool = False
    """動いている全部の場所へ届く伝言か。届く場所の数は受付から決まらない。  pyfltr: allow-comment"""

    @property
    def delivered(self) -> bool:
        return any(mark.kind == DELIVERED for mark in self.marks)


def status(private_notes: pathlib.Path, ident: str) -> Observation:
    """取得し直した受付での伝言の内容と印、その伝言を取り消すか置き換える伝言のID。  pyfltr: allow-comment"""
    with wi_sync.Storage().mutation(private_notes, push_pending=True):
        return _read(private_notes, ident, confirmed=_confirmed(private_notes))


def observe(private_notes: pathlib.Path, ident: str) -> Observation:
    """印を読むためだけに受付を取得し直して、伝言の内容と最初の印を読む。  pyfltr: allow-comment

    印の確認に要らない書き込みをしない。未送信のcommitを送らず、旧形式の予約・配置の移行（commitとpushを伴う）も行わない。
    remoteがあるのにupstreamを解決できない時は、共有側の履歴を読めないため確かめられなかったとする。
    """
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
        # 対象を受け取ったスーパーバイザーが、取り消しか置き換えをまだ取得していない間は未配達である。  # pyfltr: allow-comment
        marks = [mark for mark in marks if settled is not None and mark.owner == settled.owner and mark.kind == settled.kind]
        destination = destination or (settled.where if settled is not None else None)
    needless = confirmed and "release" in record and not view.reached_before(stem)
    if needless:
        # 対象がどこにも届いていない知らせは、受付を取得した場所が印を付けても何も届けない。  # pyfltr: allow-comment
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
