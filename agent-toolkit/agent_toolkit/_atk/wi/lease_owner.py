"""WIの所有の記録、着手、引き継ぎと書き込み権限の照合。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import os
import pathlib
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import place as _place
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY, WI_OWNER_KEY, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.frontmatter import normalize_newlines, parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._common import delegated_session
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk.loop import state_file as _loop_state
lazy from agent_toolkit._atk.wi import attachments
lazy from agent_toolkit._atk.wi.web_input import WebInputError
lazy from agent_toolkit._common import session_activity, session_launchers, session_state

KEY = WI_OWNER_KEY
LEGACY_KEY = WI_LEASE_KEY
LEGACY_TTL = datetime.timedelta(hours=6)
"""旧版の`lease`の期限の長さ。旧版の項目を旧版と同じ期限で判定するためだけに使う。  pyfltr: allow-comment"""
_DELEGATOR_DEPTH = 8
_HELD = "wi_held_leases"


class _OwnerFields(TypedDict):
    id: str
    host: str
    user: NotRequired[str]
    system: NotRequired[str]
    kind: Literal["delegate", "process_loop", "conversation", "user"]
    session: NotRequired[str]
    process: NotRequired[dict[str, str]]
    acquired: str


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
    """期限を持たない所有。`process`は対話の会話のプロセス（他の種類と記録できなかったときはNone）。  pyfltr: allow-comment"""

    id: str
    host: str
    kind: Kind
    session: str | None
    process: ProcessIdentity | None
    acquired: datetime.datetime
    user: str | None = None
    system: str | None = None
    """着手した場所のOSユーザーとOSの種類。旧版の記録には無い。  pyfltr: allow-comment"""

    @property
    def place(self) -> _place.Place:
        return _place.Place(self.host, self.user, self.system)

    def to_frontmatter(self) -> _OwnerFields:
        # frontmatterの読取は値をすべて文字列で返すため、書く時点で文字列にそろえる。  # pyfltr: allow-comment
        return {
            "id": self.id,
            "host": self.host,
            **({"user": self.user} if self.user is not None else {}),
            **({"system": self.system} if self.system is not None else {}),
            "kind": self.kind.value,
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
            *(item if isinstance(item := value.get(key), str) and item else None for key in ("user", "system")),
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

    @property
    def place(self) -> _place.Place:
        return _place.Place(self.host)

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


def held_elsewhere(data: Mapping[str, object], *, here: _place.Place | None = None) -> bool:
    """別の場所（`_atk/place.py`、既定はこの場所）が持つ所有か。

    process-loopが2か所以上で動く時に、場所ごとの上限と要対応から別の場所の処理中を除くために使う。  pyfltr: allow-comment
    """
    holder = holder_of(data)
    return holder is not None and not holder.place.same(here or _place.current())


def held_by_process_loop(data: Mapping[str, object]) -> bool:
    """process-loopかその委譲先の所有か。積み残しをどの場所でも同じに数えるため、場所は問わない。  pyfltr: allow-comment"""
    holder = holder_of(data)
    if holder is None:
        return False
    if isinstance(holder, Lease):
        return holder.process_loop or holder.delegated
    return holder.kind in {Kind.PROCESS_LOOP, Kind.DELEGATE}


def lease_id(text: str) -> str | None:
    parsed = parse_frontmatter(text)
    holder = holder_of(parsed[0]) if parsed is not None else None
    return holder.id if holder is not None else None


def host_name() -> str:
    return _place.current().host


def _own(kind: Kind, session: str | None, process: ProcessIdentity | None, acquired: datetime.datetime) -> Owner:
    """この場所で着手した所有。  pyfltr: allow-comment"""
    here = _place.current()
    return Owner(uuid.uuid4().hex, here.host, kind, session, process, acquired, here.user, here.system)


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
    return _own(kind, session, process, stamp)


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


_RELEASED_GUIDANCE = (
    "`atk wi list`で現在の状態を確かめる。inboxに戻っていれば`atk wi start-processing`からやり直し、"
    "別の担当が着手していればその担当に任せる。"
)
_OTHER_HOST_GUIDANCE = (
    "所有者は別のホストにいるため、そのホストの`atk wi list`で所有者の判定（`owner.status`）を確かめる。"
    "確かめるまでは稼働中とみなし、AWIは`atk wi edit --append`で所有者に伝える。"
)
_LOCAL_GUIDANCE = (
    "`atk wi list`で所有者の判定（JSON Linesの`owner.status`、テキストの`owner_status=`）を確かめる。"
    "aliveは動かせない制約（他者の作業の保護）で、閉じる決定があっても強制せず、AWIは`atk wi edit --append`で所有者に伝える。"
    "endedなら、うっかり防止の検査なので`--force-lease <理由>`で自分で進める。"
    "unknownは稼働中とみなし、AWIには追記して所有者かオーケストレーターへ照会する。"
    "ユーザーがそのWIを閉じると決めている時だけ、`--force-lease`の理由に決定の所在を書いて自分で閉じる。"
)


def _not_held(reason: str, guidance: str) -> WebInputError:
    return WebInputError(
        reason,
        next_action=(
            f"{guidance}UWIの内部連絡は追記でユーザーに返信せず、所有者かオーケストレーターへ直接送る。"
            "ユーザーが自分で引き取ると決めた時は端末か`atk serve`から操作できる（担当からユーザーへこの操作を依頼しない）"
        ),
    )


def _describe(holder: Holder) -> str:
    kind = holder.kind if isinstance(holder, Owner) else "旧版の着手"
    return f"{format_display_time(holder.acquired)}、場所{holder.place}、{kind}、会話{holder.session or '不明'}"


def owns(holder: Holder, environ: Mapping[str, str], private_notes: pathlib.Path, name: str) -> bool:
    """呼出元の会話か委譲元が、この所有のidを控えているか、所有の会話自身かを返す。  pyfltr: allow-comment"""
    sessions = holder_sessions(environ)
    if (
        holder.session is not None
        and holder.place.same(_place.current())
        and holder.session == delegated_session.current_conversation_session_id(environ)
    ):
        return True
    return any(held(session, private_notes).get(name) == holder.id for session in sessions)


def check_expired_owner(private_notes: pathlib.Path, name: str, environ: Mapping[str, str] | None = None) -> None:
    """解放後も正当な編集と結果の追記は残し、取り直していない元の会話による置換だけを防ぐ。  pyfltr: allow-comment"""
    for session in holder_sessions(os.environ if environ is None else environ):
        previous = held(session, private_notes).get(name)
        if previous and any(item.name == "history.md" for item in attachments.paths(private_notes, name)):
            history, _ = attachments.read_attachment(private_notes, name, "history.md")
            if f"解放した所有ID: {previous}。".encode() in history:
                raise _not_held(f"{name}の所有は24時間更新がなく解放された", _RELEASED_GUIDANCE)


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
                check_expired_owner(private_notes, path.name, environment)
            continue
        if not owns(current, environment, private_notes, path.name):
            raise _not_held(
                f"{path.name}は別の着手（{_describe(current)}）が処理中で、この会話はその所有を持たない",
                _LOCAL_GUIDANCE if current.place.same(_place.current()) else _OTHER_HOST_GUIDANCE,
            )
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
                raise _not_held(
                    f"{pathlib.PurePosixPath(relative).name}の所有が、確認の後に他の更新で解放か着手し直しされた",
                    _RELEASED_GUIDANCE,
                )

    return verify_upstream


def _reaches_supervisor(environment: Mapping[str, str], supervisor: str) -> bool:
    """現在の会話または起動元の連鎖が指定スーパーバイザーの会話IDへ到達するかを返す。  pyfltr: allow-comment"""
    own = delegated_session.current_conversation_session_id(environment)
    parent = delegated_session.owner_session_id(environment)
    return launched_from([session for session in (own, parent) if session], frozenset({supervisor}))


def launched_from(sessions: Iterable[str], targets: frozenset[str]) -> bool:
    """会話のどれかか、その起動元の連鎖が`targets`の会話へ届くか。  pyfltr: allow-comment"""
    for start in sessions:
        if start in targets:
            return True
        seen = {start}
        current = start
        for _ in range(_DELEGATOR_DEPTH):
            launcher = session_launchers.launcher_of(current)
            if launcher is None or launcher in seen:
                break
            if launcher in targets:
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
        new_owner: Owner | None = _own(Kind.PROCESS_LOOP, supervisor, None, stamp)
    elif (parent := delegated_session.owner_session_id(environment)) is not None:
        new_owner = _own(Kind.CONVERSATION, parent, observed.conversation_process(parent), stamp)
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
            if current.kind is new_owner.kind and current.session == new_owner.session and current.place.same(new_owner.place):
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
