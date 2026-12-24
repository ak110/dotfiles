"""processingのWIの所有を、着手した所有者の記録として扱う。

`atk wi start-processing`はfrontmatterの`owner`へ着手したホスト・所有者の種類・会話・会話のプロセスを書く。
所有者が終わったと所有者の場所で確かめた項目は、`reconcile`が経緯を本文へ残してinboxへ戻す。
プロセスを記録できない会話だけは、本文と添付が24時間更新されず、生死を判定できない時に戻す。
その会話以外で長く処理中の項目と判定できない項目は、`atk status`の要対応でユーザーへ示す（`progress_status`）。

所有者の種類と判定（判定は所有者の場所でだけ行い、別の場所の項目は`other_host`とする。場所は`_atk/place.py`が定める）:

- `delegate`: agents_serverの委譲先（レーンを含む）。登録から消えたら戻す。ただし保持期限の失効で解放された
  委譲先の起動元が交代で停止したオーケストレーターで、その起動元が稼働中のスーパーバイザーなら継続とする。
- `process_loop`: スーパーバイザーの会話IDでの着手。スーパーバイザーの記録の会話IDが変われば戻し、
  同じ会話IDで停止中なら再起動の間に戻さないよう判定できないとする。
- `conversation`: 対話の会話。着手時に記録した会話のプロセスが終わったら戻す。照会した会話自身の所有は生きているとし、
  プロセスが変わっていれば記録を更新する（会話の再開での移転）。
- `user`: エージェント環境でない着手。判定できないとし、戻さない。

旧版が書く`lease`（期限付き）を持つ項目は、旧版と同じ期限と委譲先の消失で戻し、照会した会話自身か
スーパーバイザーが自分の会話IDのリースを見つけたら`owner`へ移す。旧版は`lease`のない処理中を自動で戻さないため、
新版の所有を旧版が戻すことはない。`lease`と`owner`を両方持つ項目は、旧版が着手し直した印として`lease`を現在の所有とする。
エージェントがprocessingの項目を変える操作は、着手した会話か委譲元が`remember`で控えた所有のidを持つ場合だけ`guard`が通す。
pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import os
import pathlib
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Literal

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import unattended_returns
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.frontmatter import (
    normalize_newlines,
    parse_frontmatter,
    serialize_frontmatter,
)
from agent_toolkit._atk.wi.layout import iter_entry_paths
from agent_toolkit._atk.wi.layout import unique_dated_entry_path as unique_dated_entry_path
from agent_toolkit._atk.wi.lease_owner import _DELEGATOR_DEPTH, _describe, _supervisor_id
from agent_toolkit._atk.wi.lease_owner import KEY as KEY
from agent_toolkit._atk.wi.lease_owner import LEGACY_KEY as LEGACY_KEY
from agent_toolkit._atk.wi.lease_owner import LEGACY_TTL as LEGACY_TTL
from agent_toolkit._atk.wi.lease_owner import Context as Context
from agent_toolkit._atk.wi.lease_owner import Holder as Holder
from agent_toolkit._atk.wi.lease_owner import Kind as Kind
from agent_toolkit._atk.wi.lease_owner import Lease as Lease
from agent_toolkit._atk.wi.lease_owner import Owner as Owner
from agent_toolkit._atk.wi.lease_owner import Status as Status
from agent_toolkit._atk.wi.lease_owner import acquire as acquire
from agent_toolkit._atk.wi.lease_owner import check_expired_owner as check_expired_owner
from agent_toolkit._atk.wi.lease_owner import current_leases as current_leases
from agent_toolkit._atk.wi.lease_owner import guard as guard
from agent_toolkit._atk.wi.lease_owner import held as held
from agent_toolkit._atk.wi.lease_owner import held_by_process_loop as held_by_process_loop
from agent_toolkit._atk.wi.lease_owner import held_elsewhere as held_elsewhere
from agent_toolkit._atk.wi.lease_owner import holder_of as holder_of
from agent_toolkit._atk.wi.lease_owner import holder_sessions as holder_sessions
from agent_toolkit._atk.wi.lease_owner import host_name as host_name
from agent_toolkit._atk.wi.lease_owner import lease_id as lease_id
from agent_toolkit._atk.wi.lease_owner import leased as leased
from agent_toolkit._atk.wi.lease_owner import owns as owns
from agent_toolkit._atk.wi.lease_owner import remember as remember
from agent_toolkit._atk.wi.lease_owner import transfer_deferred_owners as transfer_deferred_owners
from agent_toolkit._common import delegated_session
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._atk.wi import attachments
lazy from agent_toolkit._atk.wi.history import RELEASE_HEADING
lazy from agent_toolkit._common import agents_db, session_activity, session_launchers, session_registry

_LEGACY_LOG_LIMIT = 512

type RegistryState = Literal["running", "terminal", "missing", "unreadable", "released", "stopped"]


@dataclasses.dataclass(frozen=True)
class Observer:
    """所有者の生死を判定する観測。`sessions`は照会した会話自身のid、`process`はその会話のプロセス。  pyfltr: allow-comment"""

    host: str
    sessions: frozenset[str]
    resolve: Callable[[str], RegistryState]
    supervisor: Callable[[], tuple[str | None, bool]] = lambda: (None, False)
    alive: Callable[[ProcessIdentity], bool | None] = lambda identity: None
    process: ProcessIdentity | None = None
    delegator: Callable[[str], bool | None] = lambda session: None
    """委譲先の会話を`send_message`で続けられる委譲元が、このホストで続いているか。不明ならNone。  pyfltr: allow-comment"""
    user: str | None = None
    system: str | None = None

    @property
    def place(self) -> _place.Place:
        return _place.Place(self.host, self.user, self.system)


_STOPPED = "stopped"
"""明示の停止で登録を解放した委譲先の状態。agents_serverも破棄済みとして扱う（`service_handoff`）。

保持期限の失効による解放（`retention_expired`）は`send_message`で同じ会話を続けられるため、`released`のまま区別する。
続けられる委譲元がこのホストで終わったと確かめた時だけ、終了とする（`_released_delegate`）。
pyfltr: allow-comment
"""

_ENDED_DELEGATE = {
    "missing": "着手した委譲先の会話がagents_serverの登録から消えた",
    _STOPPED: "着手した委譲先の会話が停止され、登録が解放された",
}
_ENDED_DELEGATOR = "着手した委譲先の会話が保持期限の失効で登録から解放され、その会話を続けられる委譲元もこのホストで終わった"


def _registry_state(session_id: str) -> RegistryState:
    try:
        resolution = session_registry.resolve_conversation(session_id)
    except ValueError:
        return "unreadable"
    if resolution.phase is session_registry.Phase.STOPPED:
        return _STOPPED
    return resolution.state.value


def _delegator_continues(session_id: str) -> bool | None:
    return _successor(session_id)[0]


def _successor(session_id: str) -> tuple[bool | None, str | None]:
    """委譲先の起動元を登録の`launcher_session_id`でたどり、その会話を続けられる委譲元がこのホストで続いているかと、その会話を返す。

    実行中の起動元は続いているとする。終了済みか保持期限で解放された起動元は、それを続けられる更に上の起動元で決める。
    明示に停止された起動元は、その起動元が稼働中のスーパーバイザーへ届く場合だけ継続（停止中なら判定しない）とし、
    届かなければ終わったとする。登録にない起動元は対話の会話として記録したプロセスの存否で決める。
    スーパーバイザーの会話IDの起動元は、スーパーバイザーが稼働中なら続いているとし、止まっている間は判定しない（再起動の間に戻さない）。
    pyfltr: allow-comment
    """
    supervisor, running = _supervisor_state()
    seen = {session_id}
    current = session_id
    stopped_on_path = False
    for _ in range(_DELEGATOR_DEPTH):
        launcher = session_launchers.launcher_of(current)
        if launcher is None or launcher in seen:
            break
        seen.add(launcher)
        if launcher == supervisor:
            return (True if running else None), launcher
        try:
            phase = session_registry.resolve_conversation(launcher).phase
        except ValueError:
            break
        if phase in session_registry.ACTIVE_PHASES:
            return not stopped_on_path, launcher
        if phase is session_registry.Phase.STOPPED:
            stopped_on_path = True
            current = launcher
            continue
        if phase in {*session_registry.END_PHASES, session_registry.Phase.EXPIRED}:
            current = launcher
            continue
        if phase is session_registry.Phase.MISSING and not stopped_on_path:
            identity = session_activity.recorded_root_process(launcher)
            return (None if identity is None else identity.exists()), launcher
        break
    return (False if stopped_on_path else None), None


def inherited(holder: Holder, sessions: Collection[str]) -> bool:
    """この場所の委譲先が終わったまま持つ所有を、`sessions`の会話が引き継ぐかを返す。

    終わりは、登録の終端か保持期限の失効による解放とする。引き継ぐのは、起動元をたどって最初に続いている会話で、
    途中に実行中の委譲先があればその委譲先が引き継ぐ。  pyfltr: allow-comment
    """
    delegated = holder.kind is Kind.DELEGATE if isinstance(holder, Owner) else holder.delegated
    if not sessions or not delegated or holder.session is None or not holder.place.same(_place.current()):
        return False
    if _registry_state(holder.session) not in {"terminal", "released"}:
        return False
    continues, successor = _successor(holder.session)
    return continues is True and successor in sessions


def _released_delegate(session_id: str, observer: Observer) -> Verdict | None:
    """保持期限で解放された委譲先のうち、続けられる委譲元が終わったものを終了とする。  pyfltr: allow-comment"""
    if observer.delegator(session_id) is False:
        return Verdict(Action.RELEASE, Status.ENDED, reason=_ENDED_DELEGATOR)
    return None


def _supervisor_state() -> tuple[str | None, bool]:
    from agent_toolkit._atk.loop import runner as _loop_runner  # noqa: PLC0415
    from agent_toolkit._atk.loop import state_file as _loop_state_file  # noqa: PLC0415

    directory = _loop_runner.root()
    return _supervisor_id(), _loop_state_file.is_running(directory)


def _process_alive(identity: ProcessIdentity) -> bool | None:
    return identity.exists()


def observer(environ: Mapping[str, str] | None = None) -> Observer:
    """照会した会話自身を、生きている会話とする。  pyfltr: allow-comment"""
    environment = os.environ if environ is None else environ
    own = delegated_session.current_conversation_session_id(environment)
    process = None
    if own and is_agent_environment(environment) and not delegated_session.is_delegated(environment):
        host = session_activity.host_process()
        process = host.identity if host is not None else None
    here = _place.current()
    return Observer(
        here.host,
        agents_db.same_worker(own) if own else frozenset(),
        _registry_state,
        supervisor=_supervisor_state,
        alive=_process_alive,
        process=process,
        delegator=_delegator_continues,
        user=here.user,
        system=here.system,
    )


class Action(enum.Enum):
    KEEP = "keep"
    UPDATE = "update"
    RELEASE = "release"


@dataclasses.dataclass(frozen=True)
class Verdict:
    action: Action
    status: Status
    """一覧に出す判定。RELEASEは`ended`、UPDATEは照会した会話自身かスーパーバイザーの所有なので`alive`。

    pyfltr: allow-comment
    """
    reason: str = ""
    owner: Owner | None = None
    """UPDATEで書き直す所有。  pyfltr: allow-comment"""


def _owner_status(owner: Owner, observer: Observer) -> Verdict:
    if owner.kind is Kind.USER:
        return Verdict(Action.KEEP, Status.UNKNOWN)
    if owner.kind is Kind.DELEGATE:
        if owner.session is None:
            return Verdict(Action.KEEP, Status.UNKNOWN)
        state = observer.resolve(owner.session)
        if state in _ENDED_DELEGATE:
            return Verdict(Action.RELEASE, Status.ENDED, reason=_ENDED_DELEGATE[state])
        if state == "released" and (ended := _released_delegate(owner.session, observer)) is not None:
            return ended
        return Verdict(Action.KEEP, Status.ALIVE if state != "unreadable" else Status.UNKNOWN)
    if owner.kind is Kind.PROCESS_LOOP:
        current, running = observer.supervisor()
        if current is not None and current != owner.session:
            return Verdict(Action.RELEASE, Status.ENDED, reason="着手したスーパーバイザーが別の会話へ交代した")
        if current == owner.session and running:
            return Verdict(Action.KEEP, Status.ALIVE)
        return Verdict(Action.KEEP, Status.UNKNOWN)
    if owner.session is not None and owner.session in observer.sessions:
        if observer.process is not None and observer.process != owner.process:
            return Verdict(Action.UPDATE, Status.ALIVE, owner=dataclasses.replace(owner, process=observer.process))
        return Verdict(Action.KEEP, Status.ALIVE)
    if owner.process is None:
        return Verdict(Action.KEEP, Status.UNKNOWN)
    alive = observer.alive(owner.process)
    if alive is False:
        return Verdict(Action.RELEASE, Status.ENDED, reason="着手した会話のプロセスが終了した")
    return Verdict(Action.KEEP, Status.ALIVE if alive else Status.UNKNOWN)


def _legacy_status(lease: Lease, *, now: datetime.datetime, observer: Observer) -> Verdict:
    local = lease.place.same(observer.place)
    tracked = local and lease.delegated and lease.session is not None
    state = observer.resolve(lease.session) if tracked and lease.session is not None else None
    if state in _ENDED_DELEGATE:
        return Verdict(Action.RELEASE, Status.ENDED, reason=_ENDED_DELEGATE[state])
    if state == "released" and lease.session is not None and (ended := _released_delegate(lease.session, observer)) is not None:
        return ended
    if now >= lease.expires:
        return Verdict(Action.RELEASE, Status.ENDED, reason="期限までに所有者の更新が無かった")
    if not local:
        return Verdict(Action.KEEP, Status.OTHER_HOST)
    if lease.session is not None and lease.session == observer.supervisor()[0] and not lease.delegated:
        return Verdict(
            Action.UPDATE,
            Status.ALIVE,
            owner=Owner(lease.id, lease.host, Kind.PROCESS_LOOP, lease.session, None, lease.acquired),
        )
    if lease.session is not None and lease.session in observer.sessions:
        kind, process = Kind.CONVERSATION, observer.process
        if lease.delegated:
            kind, process = Kind.DELEGATE, None
        converted = Owner(lease.id, lease.host, kind, lease.session, process, lease.acquired)
        return Verdict(Action.UPDATE, Status.ALIVE, owner=converted)
    return Verdict(Action.KEEP, Status.ALIVE if state == "running" else Status.UNKNOWN)


def processless_conversation(holder: Holder | None) -> bool:
    return isinstance(holder, Owner) and holder.kind is Kind.CONVERSATION and holder.process is None


def judge(holder: Holder, *, now: datetime.datetime, observer: Observer, updated: datetime.datetime | None = None) -> Verdict:
    """所有を持つ1件のprocessingの項目を保つか、書き直すか、戻すかと、一覧に出す判定を決める。  pyfltr: allow-comment"""
    if isinstance(holder, Lease):
        return _legacy_status(holder, now=now, observer=observer)
    if not holder.place.same(observer.place):
        return Verdict(Action.KEEP, Status.OTHER_HOST)
    verdict = _owner_status(holder, observer)
    if (
        verdict.status is Status.UNKNOWN
        and processless_conversation(holder)
        and updated is not None
        and now - updated >= datetime.timedelta(hours=24)
    ):
        return Verdict(Action.RELEASE, Status.ENDED, reason="最後の更新から24時間たち、会話の生死を判定できない")
    return verdict


@dataclasses.dataclass(frozen=True)
class Change:
    path: pathlib.Path
    verdict: Verdict
    holder: Holder
    raw: object
    updated: datetime.datetime | None = None


@dataclasses.dataclass(frozen=True)
class Unleased:
    """所有の記録のないprocessingの項目（所有の導入前の着手）と、着手と最終更新のcommitの時刻。

    旧版の担当は着手の会話もホストも記録せず、private-notesのcommitも全ホストで同じ作者になる。
    旧版は所有を照合せずに確定できるため、まだ処理中なら戻して別の担当が着手し直すと二重に処理する。
    稼働を判定できる記録がないため自動では戻さない。  pyfltr: allow-comment
    """

    name: str
    started: datetime.datetime | None
    updated: datetime.datetime | None


@dataclasses.dataclass(frozen=True)
class Result:
    released: tuple[tuple[str, str], ...] = ()
    updated: tuple[str, ...] = ()
    unleased: tuple[Unleased, ...] = ()


type _Entries = list[tuple[pathlib.Path, dict[str, object]]]


def _processing(private_notes: pathlib.Path) -> Iterable[tuple[pathlib.Path, dict[str, object]]]:
    for path in iter_entry_paths(private_notes):
        try:
            text = normalize_newlines(path.read_bytes().decode("utf-8"))
        except OSError:
            continue
        # 照会のたびに全項目を読むため、本文だけに語がある項目は解析しない。  # pyfltr: allow-comment
        if WI_STATE_PROCESSING not in text.partition("\n---\n")[0]:
            continue
        parsed = parse_frontmatter(text)
        if parsed is not None and parsed[0].get("state") == WI_STATE_PROCESSING:
            yield path, parsed[0]


def _commit_times(
    private_notes: pathlib.Path, paths: list[pathlib.Path]
) -> dict[str, tuple[datetime.datetime | None, datetime.datetime]]:
    """項目ごとに、最後の着手のcommitと最後のcommitの時刻を返す。  pyfltr: allow-comment"""
    relative = [path.relative_to(private_notes).as_posix() for path in paths]
    names = {path.name for path in paths}
    result = _git_command.run(
        ["log", f"--max-count={_LEGACY_LOG_LIMIT}", "--format=%x1e%ct%x00%s", "--name-only", "-z", "HEAD", "--", *relative],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=5.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return {}
    times: dict[str, tuple[datetime.datetime | None, datetime.datetime]] = {}
    for block in result.stdout.split("\x1e")[1:]:
        raw_time, _, rest = block.partition("\0")
        subject, _, files = rest.partition("\n")
        if not raw_time.strip().isdecimal():
            continue
        stamp = datetime.datetime.fromtimestamp(int(raw_time.strip()), datetime.UTC)
        for raw in files.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if name not in names:
                continue
            started, updated = times.get(name, (None, stamp))
            if started is None and subject.startswith("chore: start processing "):
                started = stamp
            times[name] = (started, updated)
    return times


def starts_since(private_notes: pathlib.Path, since: float) -> dict[str, float] | None:
    """`since`（UNIX時刻）以降に着手のcommitがある項目と、その最後の時刻を返す。履歴を読めなければNone。

    パスで絞ると、該当するcommitが少ない項目では全履歴の差分を調べて時間切れになるため、期間と件名だけで絞る。
    pyfltr: allow-comment
    """
    result = _git_command.run(
        ["log", f"--since=@{int(since)}", "--grep=^chore: start processing ", "--format=%x1e%ct", "--name-only", "-z", "HEAD"],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=5.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return None
    times: dict[str, float] = {}
    for block in result.stdout.split("\x1e")[1:]:
        raw_time, _, files = block.partition("\0")
        stamp = float(raw_time)
        for raw in files.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            times[name] = max(stamp, times.get(name, stamp))
    return times


def _unleased(private_notes: pathlib.Path, entries: _Entries) -> tuple[Unleased, ...]:
    paths = sorted(path for path, data in entries if holder_of(data) is None)
    if not paths:
        return ()
    times = _commit_times(private_notes, paths)
    return tuple(Unleased(path.name, *times.get(path.name, (None, None))) for path in paths)


def _uncommitted(private_notes: pathlib.Path, paths: list[pathlib.Path]) -> set[str]:
    if not paths:
        return set()
    relative = [path.relative_to(private_notes).as_posix() for path in paths]
    status = _git_command.run(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", *relative],
        private_notes,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return {pathlib.PurePosixPath(record[3:]).name for record in status.split("\0") if len(record) > 3}


def _last_update(notes: pathlib.Path, path: pathlib.Path, ref: str = "HEAD") -> datetime.datetime | None:
    times = []
    for relative in (path.relative_to(notes).as_posix(), f"attachments/{path.stem}/"):
        result = _git_command.run(
            ["log", "-1", "--format=%ct", ref, "--", relative],
            cwd=notes,
            capture_output=True,
            text=True,
            timeout=5.0,
            recover_stale_lock=False,
        )
        if result.returncode or (not times and not result.stdout.strip()):
            return None
        if result.stdout.strip():
            times.append(datetime.datetime.fromtimestamp(int(result.stdout), datetime.UTC))
    return max(times)


def plan(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer) -> list[Change]:
    return _plan(private_notes, list(_processing(private_notes)), now=now, observer=observer)


def _plan(private_notes: pathlib.Path, entries: _Entries, *, now: datetime.datetime, observer: Observer) -> list[Change]:
    """未commitの編集がある項目は書き換えず、次の照会へ回す。  pyfltr: allow-comment"""
    edited = _uncommitted(private_notes, [path for path, _ in entries])
    changes = []
    for path, data in entries:
        if path.name in edited:
            continue
        holder = holder_of(data)
        if holder is None:
            continue
        updated = None
        if processless_conversation(holder) and holder.place.same(observer.place) and holder.session not in observer.sessions:
            updated = _last_update(private_notes, path)
        verdict = judge(holder, now=now, observer=observer, updated=updated)
        if verdict.action is not Action.KEEP:
            raw = data.get(LEGACY_KEY if isinstance(holder, Lease) else KEY)
            changes.append(Change(path, verdict, holder, raw, updated))
    return changes


def statuses(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer) -> dict[str, tuple[Holder, Status]]:
    """processingの項目ごとに、所有と一覧に出す判定を返す（書き換えない）。  pyfltr: allow-comment"""
    found: dict[str, tuple[Holder, Status]] = {}
    for path, data in _processing(private_notes):
        holder = holder_of(data)
        if holder is not None:
            found[path.name] = (holder, judge(holder, now=now, observer=observer).status)
    return found


def _trace(change: Change, data: Mapping[str, object], now: datetime.datetime) -> str:
    holder = change.holder
    parts = [f"{format_display_time(now)}: {change.verdict.reason}ため、processingからinboxへ戻した。"]
    parts.append(f"着手: {_describe(holder)}。")
    if holder.session is not None and holder.place.same(_place.current()):
        area = managed_temp.find_session_temp(holder.session)
        if area is not None:
            parts.append(f"再開記録の候補: {area}。")
    if change.updated is not None:
        parts.append(f"解放した所有ID: {holder.id}。")
    branch = data.get("merge_branch")
    if isinstance(branch, str) and branch:
        parts.append(f"作業ブランチ: {branch}。")
    return "- " + "".join(parts)


def _apply(private_notes: pathlib.Path, change: Change, now: datetime.datetime, records: dict[str, list[str]]) -> bytes:
    parsed = parse_frontmatter(change.path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    if change.verdict.action is Action.UPDATE:
        assert change.verdict.owner is not None
        data.pop(LEGACY_KEY, None)
        data[KEY] = change.verdict.owner.to_frontmatter()
    else:
        data["state"] = WI_STATE_INBOX
        unattended_returns.flag(data, private_notes, now)
        records[change.path.name] = [f"## {RELEASE_HEADING}\n\n{_trace(change, data, now)}\n"]
    return normalize_newlines(serialize_frontmatter(data, body)).encode()


class _UpstreamChanged(RuntimeError):
    pass


def _verify_upstream(private_notes: pathlib.Path, changes: list[Change]) -> None:
    for change in changes:
        if change.updated is not None and _last_update(private_notes, change.path, "@{u}") != change.updated:
            raise _UpstreamChanged(f"{change.path.name}の本文か添付が更新された")
        relative = change.path.relative_to(private_notes).as_posix()
        shown = _git_command.run(["show", f"@{{u}}:{relative}"], cwd=private_notes, capture_output=True, text=True, timeout=5.0)
        parsed = parse_frontmatter(shown.stdout) if shown.returncode == 0 else None
        key = LEGACY_KEY if isinstance(change.holder, Lease) else KEY
        if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING or parsed[0].get(key) != change.raw:
            raise _UpstreamChanged(f"{change.path.name}の所有が他の更新で変わった")


def _commit_message(changes: list[Change]) -> str:
    released = sum(change.verdict.action is Action.RELEASE for change in changes)
    updated = len(changes) - released
    parts = [f"release {released}" if released else "", f"update {updated}" if updated else ""]
    return f"chore: {' and '.join(part for part in parts if part)} processing owner(s)"


def _reconcile(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer, storage: _wi_sync.Storage) -> Result:
    entries = list(_processing(private_notes))
    if _plan(private_notes, entries, now=now, observer=observer):
        # 書き換えは同期を伴い、項目の状態も変わりうるため読み直す。  # pyfltr: allow-comment
        result = _apply_changes(private_notes, now=now, observer=observer, storage=storage)
        entries = list(_processing(private_notes))
    else:
        result = Result()
    return dataclasses.replace(result, unleased=_unleased(private_notes, entries))


def _apply_changes(
    private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer, storage: _wi_sync.Storage
) -> Result:
    with storage.mutation(private_notes) as mutation:
        changes = plan(private_notes, now=now, observer=observer)
        if not changes:
            return Result()
        records: dict[str, list[str]] = {}
        bodies = {change.path: _apply(private_notes, change, now, records) for change in changes}
        changed = attachments.write_histories(private_notes, bodies, records, now)
        mutation.commit_guarded(_commit_message(changes), changed, lambda: _verify_upstream(private_notes, changes))
    return Result(
        tuple((c.path.name, c.verdict.reason) for c in changes if c.verdict.action is Action.RELEASE),
        tuple(c.path.name for c in changes if c.verdict.action is Action.UPDATE),
    )


def reconcile(
    private_notes: pathlib.Path,
    *,
    now: datetime.datetime,
    observer: Observer,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
) -> Result | None:
    """所有者が終わった項目を戻し、照会者自身の所有の記録を更新する。所有の記録のない項目は戻さずに`unleased`で返す。

    呼出元の読取を止めないよう、同期や競合の失敗は警告して`None`を返す。次の呼出が同じ判定をやり直す。
    pyfltr: allow-comment
    """
    try:
        result = _reconcile(private_notes, now=now, observer=observer, storage=storage)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        _outcome.report_warning(
            f"processingの所有を確かめられなかった（{type(error).__name__}: {error}）",
            next_action="同期の状態を確かめ、次の`atk wi list`か`atk status`で再判定させる",
        )
        return None
    if result.released:
        details = "、".join(f"{name}（{reason}）" for name, reason in result.released)
        _outcome.report_warning(
            f"所有を解放した{len(result.released)}件をprocessingからinboxへ戻した: {details}",
            next_action="`atk wi show <WI> --history`で確認し、続けるなら`atk wi start-processing <WI>`で再着手してください",
        )
    return result


def unleased_guidance(items: Iterable[Unleased]) -> tuple[str, str] | None:
    """所有の記録のない項目を示す文と、判断と戻し方を示す次の操作を返す。項目がなければ`None`。  pyfltr: allow-comment"""

    def stamp(value: datetime.datetime | None) -> str:
        return format_display_time(value) if value is not None else "不明"

    listed = [f"{item.name}（着手 {stamp(item.started)}、最終更新 {stamp(item.updated)}）" for item in items]
    if not listed:
        return None
    return (
        f"所有の記録の無いprocessingの項目が{len(listed)}件ある: {'、'.join(listed)}",
        "着手した担当がまだ処理中なら戻すと二重に処理するため、自動では戻さない。"
        "着手したホストと会話で処理が止まったと確かめた項目だけ`atk wi return-to-inbox <名前>`で戻す",
    )
