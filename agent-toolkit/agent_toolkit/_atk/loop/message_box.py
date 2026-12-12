"""`atk wi process-loop tell`の伝言を、private-notesの共有の受付でホストをまたいで届ける。  pyfltr: allow-comment

伝言（取り消しと置き換えを含む）は1件1ファイルで`process-loop/messages/<stem>.json`へ書き、commitしてpushする。
配達するスーパーバイザーは、配達の前に印（`process-loop/marks/<stem>/<種類>-<スーパーバイザーの会話ID>.json`）をpushする。
同じ伝言の印は、push済みの直線の履歴で最初に現れたものだけを有効とする。
private-notesのリモートはfast-forwardのpushだけを受け付けるので、最初の印は全ホストで同じ1つに決まる。
ファイル名は送り手のホストと時刻、印を書いたスーパーバイザーで分かれるので、別々の主体の書き込みはGitで衝突しない。
設計は`docs/development/design-process-loop-llm-orchestrator.md`の「/interveneからオーケストレーターへの伝え方」にある。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import re
import subprocess
import time
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._git import command as git_command

MESSAGES = "process-loop/messages"
MARKS = "process-loop/marks"
DELIVERED = "delivered"
"""配達の印。最初の印なら、その印のスーパーバイザーだけが伝言を項目にして届ける。  pyfltr: allow-comment"""
WITHDRAWN = "withdrawn"
"""取り下げの印。配達の印より先なら、伝言はどのスーパーバイザーからも届かない。  pyfltr: allow-comment"""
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


@dataclasses.dataclass(frozen=True)
class View:
    """ある時点の共有の受付。`first`は、push済みと確かめた履歴で最初に現れた印。  pyfltr: allow-comment"""

    messages: dict[str, dict[str, Any]]
    first: dict[str, Mark]

    def record(self, ident: str) -> dict[str, Any] | None:
        return self.messages.get(stem_of(ident))

    def withdrawn(self, ident: str) -> bool:
        mark = self.first.get(stem_of(ident))
        return mark is not None and mark.kind == WITHDRAWN

    def inherited(self, ident: str) -> tuple[str | None, bool]:
        """取り下げた伝言が置き換えていた配達済みの指示と、続けて守る指示だったか。  pyfltr: allow-comment

        取り下げた置き換えが、さらに取り下げた置き換えを指すときは、配達済みの指示まで遡る。
        """
        replaced: str | None = ident
        keep = False
        seen: set[str] = set()
        while replaced is not None and replaced not in seen and self.withdrawn(replaced):
            seen.add(replaced)
            raw = self.record(replaced) or {}
            keep = keep or bool(raw.get("keep"))
            replaced = raw.get("replaces") if isinstance(raw.get("replaces"), str) else None
        return replaced, keep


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


def _marked(private_notes: pathlib.Path) -> set[str]:
    directory = private_notes / MARKS
    return {path.name for path in directory.iterdir() if path.is_dir()} if directory.is_dir() else set()


def first_marks(private_notes: pathlib.Path, revision: str = "HEAD") -> dict[str, Mark]:
    """`revision`の直線の履歴で、伝言ごとに最初に現れた印。時刻では順序を決めない。  pyfltr: allow-comment"""
    output = git_command.output(
        ["log", "--reverse", "--first-parent", "--diff-filter=A", "--name-only", "--format=", revision, "--", MARKS],
        private_notes,
    )
    first: dict[str, Mark] = {}
    for line in output.splitlines():
        match = _MARK.fullmatch(line.strip())
        if match is None or match["stem"] in first:
            continue
        first[match["stem"]] = Mark(match["kind"], match["owner"])
    for stem, mark in first.items():
        path = private_notes / MARKS / stem / f"{mark.kind}-{mark.owner}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if isinstance(raw, dict):
            at = raw.get("at")
            first[stem] = Mark(mark.kind, mark.owner, str(raw.get("host") or ""), at if isinstance(at, (int, float)) else None)
    return first


def _confirmed(private_notes: pathlib.Path) -> bool:
    """手元の履歴がpush済みか。remoteがなければ手元の履歴が唯一の履歴である。  pyfltr: allow-comment"""
    if not wi_sync.has_remote(private_notes):
        return True
    return git_command.optional_stdout(["merge-base", "--is-ancestor", "HEAD", "@{u}"], private_notes) is not None


@dataclasses.dataclass(frozen=True)
class Posted:
    stem: str
    pushed: bool
    """remoteへ届いたか。remoteが無ければFalse（このホストのスーパーバイザーにしか届かない）。  pyfltr: allow-comment"""
    has_remote: bool


def post(
    private_notes: pathlib.Path,
    record: Mapping[str, Any],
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
        return Posted(stem, remote and _confirmed(private_notes), remote)


def _check_target(messages: Mapping[str, Mapping[str, Any]], target: str, known: set[str]) -> None:
    present = {ident_of(stem, raw) for stem, raw in messages.items() if "release" not in raw} | known
    withdrawn = {
        str(raw.get("release") or raw.get("replaces")) for raw in messages.values() if raw.get("release") or raw.get("replaces")
    }
    if target not in present or target in withdrawn:
        reason = "取り消し済みの" if target in withdrawn else "存在しない"
        raise ValueError(f"伝言{target}は{reason}IDのため、何も変えなかった")


def claim(private_notes: pathlib.Path, owner: str, *, now: float) -> View | None:
    """取得し直した受付のうち、まだ印のない伝言へ自分の印をpushし、push済みの履歴の最初の印を返す。  pyfltr: allow-comment

    取り消しか置き換えの対象になった伝言には取り下げの印、他は配達の印を書く。
    手元の履歴がpush済みと確かめられなければNoneを返す（自分の印が最初かを決められないので、次の点検で確かめ直す）。
    """
    with wi_sync.Storage(lock_timeout=LOCK_TIMEOUT_SECONDS).mutation(private_notes) as mutation:
        messages = read_messages(private_notes)
        marked = _marked(private_notes)
        targets = {
            stem_of(str(raw.get("release") or raw.get("replaces")))
            for raw in messages.values()
            if raw.get("release") or raw.get("replaces")
        }
        written: list[str] = []
        for stem in messages:
            if stem in marked:
                continue
            kind = WITHDRAWN if stem in targets else DELIVERED
            relative = f"{MARKS}/{stem}/{kind}-{owner}.json"
            path = private_notes / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"kind": kind, "host": lease.host_name(), "supervisor": owner, "at": now}, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            written.append(relative)
        if written:
            mutation.commit(f"process-loop: 伝言の印{len(written)}件", written)
        elif git_sync.pending_commit_count(private_notes):
            # 前の点検でpushできなかった印を送る。送る物がない点検ではpushしない。  # pyfltr: allow-comment
            wi_sync.push_pending_commits(private_notes)
        if not _confirmed(private_notes):
            return None
        return View(messages, first_marks(private_notes))


def status(private_notes: pathlib.Path, ident: str) -> tuple[dict[str, Any] | None, Mark | None, list[str]]:
    """取得し直した受付での伝言の内容、最初の印、その伝言を取り消すか置き換える伝言のID。  pyfltr: allow-comment"""
    with wi_sync.Storage().mutation(private_notes, push_pending=True):
        seen = _read(private_notes, ident, confirmed=_confirmed(private_notes))
    return seen.record, seen.mark, seen.followers


@dataclasses.dataclass(frozen=True)
class Observation:
    record: dict[str, Any] | None
    mark: Mark | None
    followers: list[str]
    confirmed: bool
    """共有側の履歴で印の有無を確かめたか。偽なら印が無いのではなく確かめられていない。  pyfltr: allow-comment"""


def observe(private_notes: pathlib.Path, ident: str, *, lock_timeout: float | None = None) -> Observation:
    """印を読むためだけに受付を取得し直して、伝言の内容と最初の印を読む。  pyfltr: allow-comment

    印の確認に要らない書き込みをしない。未送信のcommitを送らず、旧形式の予約・配置の移行（commitとpushを伴う）も行わない。
    remoteがあるのにupstreamを解決できない時は、共有側の履歴を読めないため確かめられなかったとする。
    """
    with wi_sync.repo_lock(private_notes, timeout=lock_timeout):
        wi_sync.ensure_mutation_allowed(private_notes)
        if wi_sync.has_remote(private_notes):
            wi_sync.pull_remote(private_notes)
            confirmed = _confirmed(private_notes)
        else:
            confirmed = not git_command.optional_stdout(["remote"], private_notes)
        return _read(private_notes, ident, confirmed=confirmed)


def _read(private_notes: pathlib.Path, ident: str, *, confirmed: bool) -> Observation:
    stem = stem_of(ident)
    messages = read_messages(private_notes)
    followers = [ident_of(other, raw) for other, raw in messages.items() if ident in (raw.get("release"), raw.get("replaces"))]
    first = first_marks(private_notes).get(stem) if confirmed else None
    return Observation(messages.get(stem), first, followers, confirmed)
