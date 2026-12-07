"""processingのWIの所有を、所有者と期限を持つリースとして扱う。

`atk wi start-processing`はfrontmatterの`lease`へ着手したホスト・会話・期限を書く。
所有者の活動が期限を延ばし、所有者が消えたか期限が過ぎた項目は`reconcile`が経緯を本文へ残してinboxへ戻す。
リース欄の無い項目（リース導入前の着手）は戻さず`Result.unleased`で示し、オーケストレーターかユーザーが判断して戻す。
`atk wi list`と`atk status --pull`は同じ`reconcile`を呼び、解放と延長の判定は`judge`だけが行う。

期限は取得から`TTL`で、前回の取得・延長から`RENEW_AFTER`を過ぎた時だけ延長して延長のcommitを抑える。
延長は所有者が生きている証拠がある時だけ行う。証拠は、着手した会話（`session`）自身の照会と、
agents_serverの登録簿で稼働中（running）の委譲先である。process-loopのスーパーバイザーは自分の会話IDを照会者として定期的に照会する（`loop/leases.py`）。
`delegated`はagents_serverの委譲先が着手したことを表し、同じホストの登録簿から消えたら期限を待たずに解放する。
エージェントがprocessingの項目を変える操作は、着手した会話か委譲元が`remember`で控えたリースのidを持つ場合だけ`guard`が通す。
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
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._common import delegated_session
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._atk.wi.mutations.targets import atomic_write_text
lazy from agent_toolkit._atk.wi.web_input import WebInputError
lazy from agent_toolkit._common import session_registry, session_state

KEY = WI_LEASE_KEY
TTL = datetime.timedelta(hours=6)
RENEW_AFTER = datetime.timedelta(hours=1)
RELEASE_HEADING = "着手の解放"
_LEGACY_LOG_LIMIT = 512
_HELD = "wi_held_leases"


@dataclasses.dataclass(frozen=True)
class Lease:
    id: str
    host: str
    session: str | None
    delegated: bool
    process_loop: bool
    acquired: datetime.datetime
    expires: datetime.datetime

    def to_frontmatter(self) -> dict[str, str]:
        # frontmatterの読取は値を全て文字列で返すため、書く時点で文字列にそろえる。  # pyfltr: allow-comment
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


def lease_id(text: str) -> str | None:
    parsed = parse_frontmatter(text)
    lease = Lease.parse(parsed[0].get(KEY)) if parsed is not None else None
    return lease.id if lease is not None else None


def host_name() -> str:
    return platform.node() or "unknown"


def acquire(now: datetime.datetime, environ: Mapping[str, str] | None = None) -> Lease:
    environment = os.environ if environ is None else environ
    stamp = now.astimezone(datetime.UTC).replace(microsecond=0)
    return Lease(
        uuid.uuid4().hex,
        host_name(),
        delegated_session.current_conversation_session_id(environment),
        delegated_session.is_delegated(environment),
        False,
        stamp,
        stamp + TTL,
    )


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


def _current(text: str) -> Lease | None:
    parsed = parse_frontmatter(text)
    if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING:
        return None
    return Lease.parse(parsed[0].get(KEY))


def leased(private_notes: pathlib.Path, filenames: Iterable[str]) -> bool:
    """指定した項目のうち、ローカルでリースを持つprocessingの項目があるかを返す。  pyfltr: allow-comment"""
    names = set(filenames)
    for path in iter_entry_paths(private_notes):
        if path.name in names or path.stem in names:
            try:
                if _current(path.read_text(encoding="utf-8")) is not None:
                    return True
            except OSError:
                continue
    return False


def current_leases(private_notes: pathlib.Path, filenames: Iterable[str]) -> dict[str, Lease]:
    """指定した項目のうち、processingでリースを持つ項目のリースを名前ごとに返す。  pyfltr: allow-comment"""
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
    found: dict[str, Lease] = {}
    for name, path in paths.items():
        try:
            current = _current(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if current is not None:
            found[name] = current
    return found


def _not_held(reason: str, *, expires: datetime.datetime | None = None) -> WebInputError:
    # 解放は照会時に起きるため、時刻ではなく照会の結果でやり直しを決めさせる。  # pyfltr: allow-comment
    # ユーザーの操作は自分で引き取る時の選択肢として最後に置き、依頼の文にしない。  # pyfltr: allow-comment
    deadline = "期限の時刻は目安で、過ぎても照会で解放されていなければやり直さない。" if expires is not None else ""
    return WebInputError(
        reason,
        next_action=(
            "(1) この項目の操作を止める。結果を残す場合は`atk wi edit --append`で本文へ追記する。"
            "(2) `atk wi list`で現在の状態を照会する。期限切れか所有者の消失で解放されてinboxへ戻っていれば、"
            "担当が正規の着手（`atk wi start-processing`）からやり直す。"
            "processingのままなら所有者に、別の担当が着手し直していればその担当に任せる。"
            f"{deadline}"
            "(3) ユーザーが自分で引き取ると決めた時は、ユーザーが端末か`atk serve`から操作できる"
            "（担当からユーザーへこの操作を依頼しない）"
        ),
    )


def guard(
    private_notes: pathlib.Path, paths: Iterable[pathlib.Path], environ: Mapping[str, str] | None = None
) -> Callable[[], None] | None:
    """エージェントがprocessingの項目を変える前に、現在のリースを自分が持つかを確かめる。

    同期後のロック内で呼ぶ。持たない項目があれば拒否し、持つ項目があればpush競合の再試行前に上流でも同じidかを確かめる関数を返す。
    リース欄の無い導入前の項目は照合できる着手が無いため通す。
    pyfltr: allow-comment
    """
    owned = [held(session, private_notes) for session in holder_sessions(os.environ if environ is None else environ)]
    expected: dict[str, str] = {}
    for path in paths:
        current = _current(path.read_text(encoding="utf-8"))
        if current is None:
            continue
        if not any(record.get(path.name) == current.id for record in owned):
            raise _not_held(
                f"{path.name}は別の着手（{format_display_time(current.acquired)}、ホスト{current.host}、"
                f"会話{current.session or '不明'}）が処理中で、この会話はそのリースを持たない。"
                f"リースの期限は{format_display_time(current.expires)}の見込み（所有者の活動で延びることがある）",
                expires=current.expires,
            )
        expected[path.relative_to(private_notes).as_posix()] = current.id
    if not expected:
        return None

    def verify_upstream() -> None:
        for relative, lease_value in expected.items():
            shown = _git_command.run(
                ["show", f"@{{u}}:{relative}"], cwd=private_notes, capture_output=True, text=True, timeout=5.0
            )
            current = _current(shown.stdout) if shown.returncode == 0 else None
            if current is None or current.id != lease_value:
                raise _not_held(f"{pathlib.PurePosixPath(relative).name}のリースが、確認の後に他の更新で解放か着手し直しされた")

    return verify_upstream


@dataclasses.dataclass(frozen=True)
class Observer:
    """延長の根拠となる生存の証拠を持つ観測者。`sessions`は生きていると確かめた会話のid。  pyfltr: allow-comment"""

    host: str
    sessions: frozenset[str]
    resolve: Callable[[str], str]


def _registry_state(session_id: str) -> str:
    try:
        return str(session_registry.resolve(session_id).state)
    except ValueError:
        return "unreadable"


def observer(environ: Mapping[str, str] | None = None) -> Observer:
    """照会した会話自身を、生きている会話とする。  pyfltr: allow-comment"""
    environment = os.environ if environ is None else environ
    own = delegated_session.current_conversation_session_id(environment)
    return Observer(host_name(), frozenset({own} if own else ()), _registry_state)


class Action(enum.Enum):
    KEEP = "keep"
    RENEW = "renew"
    RELEASE = "release"


@dataclasses.dataclass(frozen=True)
class Verdict:
    action: Action
    reason: str = ""


_KEEP = Verdict(Action.KEEP)


def judge(lease: Lease, *, now: datetime.datetime, observer: Observer) -> Verdict:
    """リースを持つ1件のprocessingの項目を保つか、延長するか、解放するかを決める。  pyfltr: allow-comment"""
    local = lease.host == observer.host
    tracked = local and lease.delegated and lease.session is not None
    state = observer.resolve(lease.session) if tracked and lease.session is not None else None
    if state == "missing":
        return Verdict(Action.RELEASE, "着手した委譲先の会話がagents_serverの登録から消えた")
    if now >= lease.expires:
        return Verdict(Action.RELEASE, "期限までに所有者の更新が無かった")
    if not local or now - (lease.expires - TTL) < RENEW_AFTER:
        return _KEEP
    if lease.session is not None and lease.session in observer.sessions:
        return Verdict(Action.RENEW)
    if state == "running":
        return Verdict(Action.RENEW)
    return _KEEP


@dataclasses.dataclass(frozen=True)
class Change:
    path: pathlib.Path
    verdict: Verdict
    lease: Lease
    raw: object


@dataclasses.dataclass(frozen=True)
class Unleased:
    """リース欄の無いprocessingの項目（リース導入前の着手）と、着手と最終更新のcommitの時刻。

    旧版の担当は着手の会話もホストも記録せず、private-notesのcommitも全ホストで同じ作者になる。
    旧版はリースを照合せずに確定できるため、まだ処理中なら戻して別の担当が着手し直すと二重に処理する。
    稼働を判定できる記録が無いため自動では戻さない。  pyfltr: allow-comment
    """

    name: str
    started: datetime.datetime | None
    updated: datetime.datetime | None


@dataclasses.dataclass(frozen=True)
class Result:
    released: tuple[tuple[str, str], ...] = ()
    renewed: tuple[str, ...] = ()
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


def unleased(private_notes: pathlib.Path) -> tuple[Unleased, ...]:
    paths = sorted(path for path, data in _processing(private_notes) if Lease.parse(data.get(KEY)) is None)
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


def plan(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer) -> list[Change]:
    """未commitの編集がある項目は書き換えず、次の照会へ回す。  pyfltr: allow-comment"""
    entries = list(_processing(private_notes))
    edited = _uncommitted(private_notes, [path for path, _ in entries])
    entries = [(path, data) for path, data in entries if path.name not in edited]
    changes = []
    for path, data in entries:
        raw = data.get(KEY)
        lease = Lease.parse(raw)
        if lease is None:
            continue
        verdict = judge(lease, now=now, observer=observer)
        if verdict.action is not Action.KEEP:
            changes.append(Change(path, verdict, lease, raw))
    return changes


def _trace(change: Change, data: Mapping[str, object], now: datetime.datetime) -> str:
    lease = change.lease
    parts = [f"{format_display_time(now)}: {change.verdict.reason}ため、processingからinboxへ戻した。"]
    role = "巡回の委譲先" if lease.process_loop and lease.delegated else "巡回" if lease.process_loop else "会話"
    parts.append(
        f"着手: {format_display_time(lease.acquired)}、ホスト{lease.host}、{role}{lease.session or '（会話ID不明）'}。"
    )
    if lease.session is not None and lease.host == host_name():
        area = managed_temp.find_session_temp(lease.session)
        if area is not None:
            parts.append(f"再開記録の候補: {area}。")
    branch = data.get("merge_branch")
    if isinstance(branch, str) and branch:
        parts.append(f"作業ブランチ: {branch}。")
    return "- " + "".join(parts)


def _append_trace(body: str, line: str) -> str:
    stripped = body.rstrip("\n")
    last = next((row for row in reversed(stripped.split("\n")) if row.startswith("## ")), None)
    if last == f"## {RELEASE_HEADING}":
        return f"{stripped}\n{line}\n"
    return f"{stripped}\n\n## {RELEASE_HEADING}\n\n{line}\n"


def _apply(change: Change, now: datetime.datetime) -> None:
    parsed = parse_frontmatter(change.path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    if change.verdict.action is Action.RENEW:
        stamp = now.astimezone(datetime.UTC).replace(microsecond=0)
        data[KEY] = dataclasses.replace(change.lease, expires=stamp + TTL).to_frontmatter()
    else:
        data["state"] = WI_STATE_INBOX
        body = _append_trace(body, _trace(change, data, now))
    atomic_write_text(change.path, serialize_frontmatter(data, body))


class _UpstreamChanged(RuntimeError):
    pass


def _verify_upstream(private_notes: pathlib.Path, changes: list[Change]) -> None:
    for change in changes:
        relative = change.path.relative_to(private_notes).as_posix()
        shown = _git_command.run(["show", f"@{{u}}:{relative}"], cwd=private_notes, capture_output=True, text=True, timeout=5.0)
        parsed = parse_frontmatter(shown.stdout) if shown.returncode == 0 else None
        if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING or parsed[0].get(KEY) != change.raw:
            raise _UpstreamChanged(f"{change.path.name}のリースが他の更新で変わった")


def _commit_message(changes: list[Change]) -> str:
    released = sum(change.verdict.action is Action.RELEASE for change in changes)
    renewed = len(changes) - released
    parts = [f"release {released}" if released else "", f"renew {renewed}" if renewed else ""]
    return f"chore: {' and '.join(part for part in parts if part)} processing lease(s)"


def _reconcile(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer, storage: _wi_sync.Storage) -> Result:
    if not plan(private_notes, now=now, observer=observer):
        return Result()
    with storage.mutation(private_notes) as mutation:
        changes = plan(private_notes, now=now, observer=observer)
        if not changes:
            return Result()
        for change in changes:
            _apply(change, now)
        mutation.commit_guarded(
            _commit_message(changes),
            [change.path.relative_to(private_notes).as_posix() for change in changes],
            lambda: _verify_upstream(private_notes, changes),
        )
    return Result(
        tuple((c.path.name, c.verdict.reason) for c in changes if c.verdict.action is Action.RELEASE),
        tuple(c.path.name for c in changes if c.verdict.action is Action.RENEW),
    )


def reconcile(
    private_notes: pathlib.Path,
    *,
    now: datetime.datetime,
    observer: Observer,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
) -> Result | None:
    """期限切れと所有者の消えたリースを解放し、所有者のリースを延長する。リース欄の無い項目は戻さずに`unleased`で返す。

    呼出元の読取を止めないよう、同期や競合の失敗は警告して`None`を返す。次の呼出が同じ判定をやり直す。
    pyfltr: allow-comment
    """
    try:
        result = dataclasses.replace(
            _reconcile(private_notes, now=now, observer=observer, storage=storage), unleased=unleased(private_notes)
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        _outcome.report_warning(
            f"processingのリースを確かめられなかった（{type(error).__name__}: {error}）",
            next_action="同期の状態を確かめ、次の`atk wi list`か`atk status`で再判定させる",
        )
        return None
    if result.released:
        details = "、".join(f"{name}（{reason}）" for name, reason in result.released)
        _outcome.report_warning(
            f"processingのリースを解放し{len(result.released)}件をinboxへ戻した: {details}",
            next_action=f"経緯は各項目の`## {RELEASE_HEADING}`にある。作業を続ける場合は`atk wi start-processing`で着手し直す",
        )
    return result


def unleased_guidance(items: Iterable[Unleased]) -> tuple[str, str] | None:
    """リース欄の無い項目を示す文と、判断と戻し方を示す次の操作を返す。項目が無ければ`None`。  pyfltr: allow-comment"""

    def stamp(value: datetime.datetime | None) -> str:
        return format_display_time(value) if value is not None else "不明"

    listed = [f"{item.name}（着手 {stamp(item.started)}、最終更新 {stamp(item.updated)}）" for item in items]
    if not listed:
        return None
    return (
        f"リース導入前に着手したprocessingの項目が{len(listed)}件ある: {'、'.join(listed)}",
        "旧版の担当がまだ処理中なら戻すと二重に処理するため、自動では戻さない。"
        "着手したホストと会話で処理が止まったと確かめた項目だけ`atk wi return-to-inbox <名前>`で戻す",
    )
