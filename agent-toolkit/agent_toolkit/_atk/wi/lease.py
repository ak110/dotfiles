"""processingのWIの所有を、着手した所有者の記録として扱う。

`atk wi start-processing`はfrontmatterの`owner`へ着手したホスト・所有者の種類・会話・会話のプロセスを書く。
所有者が終わったと所有者のホストで確かめた項目は、`reconcile`が経緯を本文へ残してinboxへ戻す。
プロセスを記録できない会話だけは、本文と添付が24時間更新されず、生死を判定できない時に戻す。
その会話以外で長く処理中の項目と判定できない項目は、`atk status`の要対応でユーザーへ示す（`progress_status`）。

所有者の種類と判定（判定は所有者のホストでだけ行い、別のホストの項目は`other_host`とする）:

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
import platform
import subprocess
import uuid
from collections.abc import Callable, Iterable, Mapping

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY, WI_OWNER_KEY, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.frontmatter import normalize_newlines, parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._common import delegated_session
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._atk.loop import state_file as _loop_state
lazy from agent_toolkit._atk.wi import attachments
lazy from agent_toolkit._atk.wi.history import RELEASE_HEADING
lazy from agent_toolkit._atk.wi.web_input import WebInputError
lazy from agent_toolkit._common import session_activity, session_launchers, session_registry, session_state

KEY = WI_OWNER_KEY
LEGACY_KEY = WI_LEASE_KEY
LEGACY_TTL = datetime.timedelta(hours=6)
"""旧版の`lease`の期限の長さ。旧版の項目を旧版と同じ期限で判定するためだけに使う。  pyfltr: allow-comment"""
_LEGACY_LOG_LIMIT = 512
_HELD = "wi_held_leases"


class Kind(enum.StrEnum):
    DELEGATE = "delegate"
    PROCESS_LOOP = "process_loop"
    CONVERSATION = "conversation"
    USER = "user"


class Status(enum.StrEnum):
    """一覧と要対応に出す、所有者の判定。  pyfltr: allow-comment"""

    ALIVE = "alive"
    OTHER_HOST = "other_host"
    UNKNOWN = "unknown"
    ENDED = "ended"
    """所有者の終了を確かめた。書き換えない読取（一覧の表示）や同期の失敗の後にだけ見え、次の照会でinboxへ戻る。

    pyfltr: allow-comment
    """


@dataclasses.dataclass(frozen=True)
class Owner:
    """着手時の所有。`process`は対話の会話のプロセス（他の種類と記録できなかったときはNone）。  pyfltr: allow-comment"""

    id: str
    host: str
    kind: Kind
    session: str | None
    process: ProcessIdentity | None
    acquired: datetime.datetime

    def to_frontmatter(self) -> dict[str, object]:
        # frontmatterの読取は値をすべて文字列で返すため、書く時点で文字列にそろえる。  # pyfltr: allow-comment
        return {
            "id": self.id,
            "host": self.host,
            "kind": str(self.kind),
            **({"session": self.session} if self.session is not None else {}),
            **({"process": {key: str(value) for key, value in self.process.payload().items()}} if self.process else {}),
            "acquired": self.acquired.isoformat(timespec="seconds"),
        }

    @classmethod
    def parse(cls, value: object) -> Owner | None:
        if not isinstance(value, Mapping):
            return None
        owner_id, host, session, kind = value.get("id"), value.get("host"), value.get("session"), value.get("kind")
        acquired = _timestamp(value.get("acquired"))
        if not isinstance(owner_id, str) or not owner_id or not isinstance(host, str) or acquired is None:
            return None
        try:
            parsed_kind = Kind(kind)
        except ValueError:
            return None
        return cls(
            owner_id,
            host,
            parsed_kind,
            session if isinstance(session, str) and session else None,
            _process(value.get("process")),
            acquired,
        )


@dataclasses.dataclass(frozen=True)
class Lease:
    """旧版が書く期限付きの所有。  pyfltr: allow-comment"""

    id: str
    host: str
    session: str | None
    delegated: bool
    process_loop: bool
    acquired: datetime.datetime
    expires: datetime.datetime

    def to_frontmatter(self) -> dict[str, str]:
        return {
            "id": self.id,
            "host": self.host,
            **({"session": self.session} if self.session is not None else {}),
            "delegated": "true" if self.delegated else "false",
            "process_loop": "true" if self.process_loop else "false",
            "acquired": self.acquired.isoformat(timespec="seconds"),
            "expires": self.expires.isoformat(timespec="seconds"),
        }

    @classmethod
    def parse(cls, value: object) -> Lease | None:
        if not isinstance(value, Mapping):
            return None
        lease_id, host, session = value.get("id"), value.get("host"), value.get("session")
        acquired, expires = _timestamp(value.get("acquired")), _timestamp(value.get("expires"))
        if not isinstance(lease_id, str) or not lease_id or not isinstance(host, str) or acquired is None or expires is None:
            return None
        return cls(
            lease_id,
            host,
            session if isinstance(session, str) and session else None,
            value.get("delegated") == "true",
            value.get("process_loop") == "true",
            acquired,
            expires,
        )


Holder = Owner | Lease


def _timestamp(value: object) -> datetime.datetime | None:
    if isinstance(value, datetime.datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return stamp if stamp.tzinfo is not None else None


def _process(value: object) -> ProcessIdentity | None:
    if not isinstance(value, Mapping):
        return None
    try:
        pid, created = int(str(value.get("pid"))), float(str(value.get("create_time")))
    except ValueError:
        return None
    token = value.get("start_id")
    try:
        return ProcessIdentity.parse(
            {"pid": pid, "create_time": created, **({"start_id": token} if isinstance(token, str) else {})}
        )
    except ValueError:
        return None


def holder_of(data: Mapping[str, object]) -> Holder | None:
    """frontmatterから現在の所有を返す。旧版の`lease`があればそれを優先する（旧版が着手し直した印）。  pyfltr: allow-comment"""
    return Lease.parse(data.get(LEGACY_KEY)) or Owner.parse(data.get(KEY))


def lease_id(text: str) -> str | None:
    parsed = parse_frontmatter(text)
    holder = holder_of(parsed[0]) if parsed is not None else None
    return holder.id if holder is not None else None


def host_name() -> str:
    return platform.node() or "unknown"


def _supervisor_id() -> str | None:
    from agent_toolkit._atk.loop import runner as _loop_runner  # noqa: PLC0415

    state = _loop_state.read(_loop_runner.root())
    value = state.get("supervisor_id") if state is not None else None
    return value if isinstance(value, str) and value else None


def _conversation_process(session: str | None) -> ProcessIdentity | None:
    host = session_activity.host_process()
    if host is not None:
        return host.identity
    return session_activity.recorded_root_process(session) if session else None


@dataclasses.dataclass(frozen=True)
class Context:
    """着手の時点の観測。試験は観測を差し替える。  pyfltr: allow-comment"""

    supervisor_id: Callable[[], str | None] = _supervisor_id
    conversation_process: Callable[[str | None], ProcessIdentity | None] = _conversation_process


def acquire(now: datetime.datetime, environ: Mapping[str, str] | None = None, context: Context | None = None) -> Owner:
    environment = os.environ if environ is None else environ
    observed = context or Context()
    stamp = now.astimezone(datetime.UTC).replace(microsecond=0)
    session = delegated_session.current_conversation_session_id(environment)
    process: ProcessIdentity | None = None
    if not is_agent_environment(environment):
        kind = Kind.USER
    elif session is not None and session == observed.supervisor_id():
        # pyfltr: allow-comment オーケストレーターのatkは委譲先の印を残してスーパーバイザーの会話IDで動くため、
        # pyfltr: allow-comment 委譲先より先に判定する。
        kind = Kind.PROCESS_LOOP
    elif delegated_session.is_delegated(environment):
        kind = Kind.DELEGATE
    else:
        kind = Kind.CONVERSATION
        process = observed.conversation_process(session)
    return Owner(uuid.uuid4().hex, host_name(), kind, session, process, stamp)


def holder_sessions(environ: Mapping[str, str]) -> tuple[str, ...]:
    own = delegated_session.current_conversation_session_id(environ)
    owner = delegated_session.owner_session_id(environ)
    return tuple(dict.fromkeys(session for session in (own, owner) if session))


def remember(
    private_notes: pathlib.Path, filenames: Iterable[str], lease_id: str, environ: Mapping[str, str] | None = None
) -> None:
    started = dict.fromkeys(filenames, lease_id)
    location = str(private_notes.resolve())

    def record(state: dict) -> dict:
        roots = state.get(_HELD)
        roots = roots if isinstance(roots, dict) else {}
        known = roots.get(location)
        known = known if isinstance(known, dict) else {}
        return {**state, _HELD: {**roots, location: {**known, **started}}}

    for session in holder_sessions(os.environ if environ is None else environ) if started else ():
        session_state.update_state(session, record)


def held(session_id: str, private_notes: pathlib.Path) -> dict[str, str]:
    roots = session_state.read_state(session_id).get(_HELD)
    entries = roots.get(str(private_notes.resolve())) if isinstance(roots, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {name: value for name, value in entries.items() if isinstance(name, str) and isinstance(value, str) and value}


def _current(text: str) -> Holder | None:
    parsed = parse_frontmatter(text)
    if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING:
        return None
    return holder_of(parsed[0])


def leased(private_notes: pathlib.Path, filenames: Iterable[str]) -> bool:
    """指定した項目のうち、ローカルで所有を持つprocessingの項目があるかを返す。  pyfltr: allow-comment"""
    names = set(filenames)
    for path in iter_entry_paths(private_notes):
        if path.name in names or path.stem in names:
            try:
                if _current(path.read_text(encoding="utf-8")) is not None:
                    return True
            except OSError:
                continue
    return False


def current_leases(private_notes: pathlib.Path, filenames: Iterable[str]) -> dict[str, Holder]:
    """指定した項目のうち、processingで所有を持つ項目の所有を名前ごとに返す。  pyfltr: allow-comment"""
    paths: dict[str, pathlib.Path] = {}
    pending: set[str] = set()
    for name in set(filenames):
        direct = unique_dated_entry_path(private_notes, name)
        if direct is None:
            pending.add(name)
        else:
            paths[name] = direct
    for path in iter_entry_paths(private_notes) if pending else ():
        if path.name in pending:
            paths[path.name] = path
    found: dict[str, Holder] = {}
    for name, path in paths.items():
        try:
            current = _current(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if current is not None:
            found[name] = current
    return found


def _not_held(reason: str) -> WebInputError:
    # 解放は照会時に起きるため、照会の結果でやり直しを決めさせる。  # pyfltr: allow-comment
    # ユーザーの操作は自分で引き取るときの選択肢として最後に置き、依頼の文にしない。  # pyfltr: allow-comment
    return WebInputError(
        reason,
        next_action=(
            "(1) この項目の操作を止める。結果を残す場合は`atk wi edit --append`で本文へ追記する。"
            "(2) `atk wi list`で現在の状態と所有者の判定（JSON Linesの`owner.status`、テキストの`owner_status=`）を照会する。"
            "所有者の終了か24時間更新のない会話の解放でinboxへ戻っていれば、"
            "担当が正規の着手（`atk wi start-processing`）からやり直す。"
            "processingのままなら所有者に、別の担当が着手し直していればその担当に任せる。"
            "(3) ユーザーが自分で引き取ると決めた時は、ユーザーが端末か`atk serve`から操作できる"
            "（担当からユーザーへこの操作を依頼しない）"
        ),
    )


def _describe(holder: Holder) -> str:
    kind = holder.kind if isinstance(holder, Owner) else "旧版の着手"
    return f"{format_display_time(holder.acquired)}、ホスト{holder.host}、{kind}、会話{holder.session or '不明'}"


def owns(holder: Holder, environ: Mapping[str, str], private_notes: pathlib.Path, name: str) -> bool:
    """呼出元の会話か委譲元が、この所有のidを控えているか、所有の会話自身かを返す。  pyfltr: allow-comment"""
    sessions = holder_sessions(environ)
    if (
        holder.session is not None
        and holder.host == host_name()
        and holder.session == delegated_session.current_conversation_session_id(environ)
    ):
        return True
    return any(held(session, private_notes).get(name) == holder.id for session in sessions)


def guard(
    private_notes: pathlib.Path,
    paths: Iterable[pathlib.Path],
    environ: Mapping[str, str] | None = None,
    *,
    claiming: bool = False,
) -> Callable[[], None] | None:
    """エージェントがprocessingの項目を変える前に、現在の所有を自分が持つかを確かめる。

    同期後のロック内で呼ぶ。持たない項目があれば拒否し、持つ項目があればpush競合の再試行前に上流でも同じidかを確かめる関数を返す。
    所有の記録のない項目は照合できる着手がないため通す。
    pyfltr: allow-comment
    """
    environment = os.environ if environ is None else environ
    expected: dict[str, str] = {}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        current = _current(text)
        if current is None:
            parsed = parse_frontmatter(text)
            if not claiming and parsed and parsed[0].get("state") == WI_STATE_INBOX:
                for session in holder_sessions(environment):
                    previous = held(session, private_notes).get(path.name)
                    if previous and any(item.name == "history.md" for item in attachments.paths(private_notes, path.name)):
                        history, _ = attachments.read_attachment(private_notes, path.name, "history.md")
                        if f"解放した所有ID: {previous}。".encode() in history:
                            raise _not_held(f"{path.name}の所有は24時間更新がなく解放された")
            continue
        if not owns(current, environment, private_notes, path.name):
            raise _not_held(f"{path.name}は別の着手（{_describe(current)}）が処理中で、この会話はその所有を持たない")
        expected[path.relative_to(private_notes).as_posix()] = current.id
    if not expected:
        return None

    def verify_upstream() -> None:
        for relative, holder_id in expected.items():
            shown = _git_command.run(
                ["show", f"@{{u}}:{relative}"], cwd=private_notes, capture_output=True, text=True, timeout=5.0
            )
            current = _current(shown.stdout) if shown.returncode == 0 else None
            if current is None or current.id != holder_id:
                raise _not_held(f"{pathlib.PurePosixPath(relative).name}の所有が、確認の後に他の更新で解放か着手し直しされた")

    return verify_upstream


@dataclasses.dataclass(frozen=True)
class Observer:
    """所有者の生死を判定する観測。`sessions`は照会した会話自身のid、`process`はその会話のプロセス。  pyfltr: allow-comment"""

    host: str
    sessions: frozenset[str]
    resolve: Callable[[str], str]
    supervisor: Callable[[], tuple[str | None, bool]] = lambda: (None, False)
    alive: Callable[[ProcessIdentity], bool | None] = lambda identity: None
    process: ProcessIdentity | None = None
    delegator: Callable[[str], bool | None] = lambda session: None
    """委譲先の会話を`send_message`で続けられる委譲元が、このホストで続いているか。不明ならNone。  pyfltr: allow-comment"""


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
_DELEGATOR_DEPTH = 8


def _registry_state(session_id: str) -> str:
    try:
        resolution = session_registry.resolve(session_id)
    except ValueError:
        return "unreadable"
    if resolution.state is session_registry.Resolution.RELEASED and resolution.released_reason == "stopped":
        return _STOPPED
    return str(resolution.state)


def _delegator_continues(session_id: str) -> bool | None:
    """委譲先の起動元を登録の`launcher_session_id`でたどり、その会話を続けられる委譲元がこのホストで続いているかを返す。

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
        launcher = session_launchers.read_launcher(session_registry.registry_directory() / f"{current}.json")
        if launcher is None or launcher in seen:
            return False if stopped_on_path else None
        seen.add(launcher)
        if launcher == supervisor:
            return True if running else None
        try:
            resolution = session_registry.resolve(launcher)
        except ValueError:
            return False if stopped_on_path else None
        state = resolution.state
        if state is session_registry.Resolution.RUNNING:
            return not stopped_on_path
        if state is session_registry.Resolution.RELEASED and resolution.released_reason == "stopped":
            stopped_on_path = True
            current = launcher
            continue
        if state in (session_registry.Resolution.TERMINAL, session_registry.Resolution.RELEASED):
            current = launcher
            continue
        if state is session_registry.Resolution.MISSING:
            if stopped_on_path:
                return False
            identity = session_activity.recorded_root_process(launcher)
            return None if identity is None else identity.exists()
        return False if stopped_on_path else None
    return False if stopped_on_path else None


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
    return Observer(
        host_name(),
        frozenset({own} if own else ()),
        _registry_state,
        supervisor=_supervisor_state,
        alive=_process_alive,
        process=process,
        delegator=_delegator_continues,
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
    local = lease.host == observer.host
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
    if holder.host != observer.host:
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


def _processing(private_notes: pathlib.Path) -> Iterable[tuple[pathlib.Path, dict[str, object]]]:
    for path in iter_entry_paths(private_notes):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if WI_STATE_PROCESSING not in text:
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


def last_start_times(private_notes: pathlib.Path, paths: list[pathlib.Path]) -> dict[str, datetime.datetime]:
    """項目ごとの最後の着手のcommitの時刻。履歴を読めない項目は含めない。  pyfltr: allow-comment"""
    return {name: started for name, (started, _updated) in _commit_times(private_notes, paths).items() if started is not None}


def unleased(private_notes: pathlib.Path) -> tuple[Unleased, ...]:
    paths = sorted(path for path, data in _processing(private_notes) if holder_of(data) is None)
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
    """未commitの編集がある項目は書き換えず、次の照会へ回す。  pyfltr: allow-comment"""
    entries = list(_processing(private_notes))
    edited = _uncommitted(private_notes, [path for path, _ in entries])
    changes = []
    for path, data in entries:
        if path.name in edited:
            continue
        holder = holder_of(data)
        if holder is None:
            continue
        updated = None
        if processless_conversation(holder) and holder.host == observer.host and holder.session not in observer.sessions:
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
    if holder.session is not None and holder.host == host_name():
        area = managed_temp.find_session_temp(holder.session)
        if area is not None:
            parts.append(f"再開記録の候補: {area}。")
    if change.updated is not None:
        parts.append(f"解放した所有ID: {holder.id}。")
    branch = data.get("merge_branch")
    if isinstance(branch, str) and branch:
        parts.append(f"作業ブランチ: {branch}。")
    return "- " + "".join(parts)


def _apply(change: Change, now: datetime.datetime, records: dict[str, list[str]]) -> bytes:
    parsed = parse_frontmatter(change.path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    if change.verdict.action is Action.UPDATE:
        assert change.verdict.owner is not None
        data.pop(LEGACY_KEY, None)
        data[KEY] = change.verdict.owner.to_frontmatter()
    else:
        data["state"] = WI_STATE_INBOX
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
    if not plan(private_notes, now=now, observer=observer):
        return Result()
    with storage.mutation(private_notes) as mutation:
        changes = plan(private_notes, now=now, observer=observer)
        if not changes:
            return Result()
        records: dict[str, list[str]] = {}
        bodies = {change.path: _apply(change, now, records) for change in changes}
        changed = attachments.write_histories(private_notes, bodies, records, now)
        mutation.commit_guarded(
            _commit_message(changes),
            changed,
            lambda: _verify_upstream(private_notes, changes),
        )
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
        result = dataclasses.replace(
            _reconcile(private_notes, now=now, observer=observer, storage=storage), unleased=unleased(private_notes)
        )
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


def _reaches_supervisor(environment: Mapping[str, str], supervisor: str) -> bool:
    """現在の会話または起動元の連鎖が指定スーパーバイザーの会話IDへ到達するかを返す。  pyfltr: allow-comment"""
    own = delegated_session.current_conversation_session_id(environment)
    parent = delegated_session.owner_session_id(environment)
    if supervisor in (own, parent):
        return True
    for start in (own, parent):
        if not start:
            continue
        seen = {start}
        current = start
        for _ in range(_DELEGATOR_DEPTH):
            launcher = session_launchers.read_launcher(session_registry.registry_directory() / f"{current}.json")
            if launcher is None or launcher in seen:
                break
            if launcher == supervisor:
                return True
            seen.add(launcher)
            current = launcher
    return False


def transfer_deferred_owners(
    private_notes: pathlib.Path,
    wi_names: Iterable[str],
    *,
    now: datetime.datetime,
    environ: Mapping[str, str] | None = None,
    context: Context | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
) -> tuple[str, ...]:
    """延期adoptを確定したprocessingのWIの所有をprocess-loop（または統合を許可した会話）へ移す。

    現在の会話または起動元連鎖がスーパーバイザーへ到達する場合はスーパーバイザーの会話ID（`Kind.PROCESS_LOOP`）へ移し、
    process-loopの外では統合を許可した会話（委譲元があればその会話、無ければ現在の会話）へ移す。
    元の所有が`Kind.DELEGATE`の項目だけを対象とし、会話IDが確定しない場合は書き換えない。
    pyfltr: allow-comment
    """
    names = sorted(dict.fromkeys(wi_names))
    if not names or not private_notes.is_dir():
        return ()
    environment = os.environ if environ is None else environ
    observed = context or Context()
    stamp = now.astimezone(datetime.UTC).replace(microsecond=0)
    supervisor = context.supervisor_id() if context is not None else _supervisor_id()
    if supervisor is not None and _reaches_supervisor(environment, supervisor):
        new_owner: Owner | None = Owner(uuid.uuid4().hex, host_name(), Kind.PROCESS_LOOP, supervisor, None, stamp)
    elif (parent := delegated_session.owner_session_id(environment)) is not None:
        new_owner = Owner(
            uuid.uuid4().hex, host_name(), Kind.CONVERSATION, parent, observed.conversation_process(parent), stamp
        )
    else:
        acquired = acquire(now, environment, observed)
        new_owner = acquired if acquired.session is not None else None
    if new_owner is None:
        return ()

    def _collect_updates() -> dict[pathlib.Path, bytes]:
        bodies: dict[pathlib.Path, bytes] = {}
        for name in names:
            path = unique_dated_entry_path(private_notes, name)
            if path is None or not path.is_file():
                continue
            parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
            if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING:
                continue
            data, body = parsed
            current = holder_of(data)
            if not isinstance(current, Owner) or current.kind is not Kind.DELEGATE:
                continue
            if current.kind is new_owner.kind and current.session == new_owner.session and current.host == new_owner.host:
                continue
            data.pop(LEGACY_KEY, None)
            data[KEY] = new_owner.to_frontmatter()
            bodies[path] = normalize_newlines(serialize_frontmatter(data, body)).encode("utf-8")
        return bodies

    if (private_notes / ".git").exists():
        with storage.mutation(private_notes) as mutation:
            bodies = _collect_updates()
            if not bodies:
                return ()
            for target_path, content in bodies.items():
                target_path.write_bytes(content)
            rel_paths = [p.relative_to(private_notes).as_posix() for p in bodies]
            mutation.commit(f"chore: transfer deferred owner(s) ({len(bodies)})", rel_paths)
    else:
        bodies = _collect_updates()
        for target_path, content in bodies.items():
            target_path.write_bytes(content)
    if bodies:
        remember(private_notes, [p.name for p in bodies], new_owner.id, environment)
    return tuple(sorted(p.name for p in bodies))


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
