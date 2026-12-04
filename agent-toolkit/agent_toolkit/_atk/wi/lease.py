"""processingのWIの所有を、所有者と期限を持つリースとして扱う。

`atk wi start-processing`はfrontmatterの`lease`へ着手したホスト・会話・期限を書く。
所有者の活動が期限を延ばし、所有者が消えたか期限が過ぎた項目は`reconcile`が経緯を本文へ残してinboxへ戻す。
`atk wi list`・`atk status`・巡回のスケジューラは同じ`reconcile`を呼び、解放と延長の判定は`judge`だけが行う。

期限は取得から`TTL`で、前回の取得・延長から`RENEW_AFTER`を過ぎた時だけ延長して延長のcommitを抑える。
延長するのは、同じホストで着手した会話（`session`）と、巡回の中の着手（`process_loop`）では同じホストの巡回である。
`delegated`はagents_serverの委譲先が着手したことを表し、同じホストの登録簿から消えたら期限を待たずに解放する。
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
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.layout import iter_entry_paths
from agent_toolkit._common import delegated_session
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._atk.wi.mutations.targets import atomic_write_text
lazy from agent_toolkit._common import session_registry

KEY = "lease"
TTL = datetime.timedelta(hours=6)
RENEW_AFTER = datetime.timedelta(hours=1)
RELEASE_HEADING = "着手の解放"
_PROCESS_LOOP_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION"
_LEGACY_LOG_LIMIT = 512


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


def attach(paths: Iterable[pathlib.Path], lease: Lease) -> None:
    for path in paths:
        parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
        if parsed is not None:
            data, body = parsed
            data[KEY] = lease.to_frontmatter()
            atomic_write_text(path, serialize_frontmatter(data, body))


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
        environment.get(_PROCESS_LOOP_ENV) == "1",
        stamp,
        stamp + TTL,
    )


@dataclasses.dataclass(frozen=True)
class Observer:
    host: str
    session: str | None
    process_loop: bool
    resolve: Callable[[str], str]


def _registry_state(session_id: str) -> str:
    try:
        return str(session_registry.resolve(session_id).state)
    except ValueError:
        return "unreadable"


def observer(environ: Mapping[str, str] | None = None, *, process_loop: bool = False) -> Observer:
    environment = os.environ if environ is None else environ
    return Observer(
        host_name(),
        delegated_session.current_conversation_session_id(environment),
        process_loop,
        _registry_state,
    )


class Action(enum.Enum):
    KEEP = "keep"
    RENEW = "renew"
    RELEASE = "release"


@dataclasses.dataclass(frozen=True)
class Verdict:
    action: Action
    reason: str = ""


_KEEP = Verdict(Action.KEEP)


def judge(
    lease: Lease | None, *, now: datetime.datetime, observer: Observer, legacy_started: datetime.datetime | None
) -> Verdict:
    """1件のprocessingの項目を保つか、延長するか、解放するかを決める。

    リース欄の無い項目はリース導入前の着手である。所有者を確かめられないため、着手のcommitの時刻を取得時刻として扱い、
    その時刻から`TTL`が過ぎたか時刻を確かめられなければ解放する。延長する主体はいないため、導入から`TTL`以内に全て解放される。
    pyfltr: allow-comment
    """
    if lease is None:
        if legacy_started is None or now - legacy_started >= TTL:
            return Verdict(Action.RELEASE, "リース導入前の着手で、着手から6時間を過ぎたか着手の時刻を確かめられない")
        return _KEEP
    local = lease.host == observer.host
    tracked = local and lease.delegated and lease.session is not None
    state = observer.resolve(lease.session) if tracked and lease.session is not None else None
    if state == "missing":
        return Verdict(Action.RELEASE, "着手した委譲先の会話がagents_serverの登録から消えた")
    if now >= lease.expires:
        return Verdict(Action.RELEASE, "期限までに所有者の更新が無かった")
    if not local or now - (lease.expires - TTL) < RENEW_AFTER:
        return _KEEP
    if lease.session is not None and observer.session == lease.session:
        return Verdict(Action.RENEW)
    if observer.process_loop and lease.process_loop and state != "released":
        return Verdict(Action.RENEW)
    return _KEEP


@dataclasses.dataclass(frozen=True)
class Change:
    path: pathlib.Path
    verdict: Verdict
    lease: Lease | None
    raw: object


@dataclasses.dataclass(frozen=True)
class Result:
    released: tuple[tuple[str, str], ...] = ()
    renewed: tuple[str, ...] = ()


def _processing(private_notes: pathlib.Path) -> Iterable[tuple[pathlib.Path, dict[str, object]]]:
    for path in iter_entry_paths(private_notes):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if f"state: {WI_STATE_PROCESSING}" not in text:
            continue
        parsed = parse_frontmatter(text)
        if parsed is not None and parsed[0].get("state") == WI_STATE_PROCESSING:
            yield path, parsed[0]


def _legacy_start_times(private_notes: pathlib.Path) -> dict[str, datetime.datetime]:
    result = _git_command.run(
        [
            "log",
            f"--max-count={_LEGACY_LOG_LIMIT}",
            "--grep=^chore: start processing ",
            "--format=%x1e%ct",
            "--name-only",
            "-z",
            "HEAD",
            "--",
        ],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=5.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return {}
    times: dict[str, datetime.datetime] = {}
    for block in result.stdout.split("\x1e")[1:]:
        raw_time, _, names = block.partition("\0")
        if not raw_time.strip().isdecimal():
            continue
        stamp = datetime.datetime.fromtimestamp(int(raw_time.strip()), datetime.UTC)
        for raw in names.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if DATED_NAME.fullmatch(name):
                times[name] = max(stamp, times.get(name, stamp))
    return times


def plan(private_notes: pathlib.Path, *, now: datetime.datetime, observer: Observer) -> list[Change]:
    entries = list(_processing(private_notes))
    legacy = _legacy_start_times(private_notes) if any(KEY not in data for _, data in entries) else {}
    changes = []
    for path, data in entries:
        raw = data.get(KEY)
        lease = Lease.parse(raw)
        verdict = judge(lease, now=now, observer=observer, legacy_started=legacy.get(path.name))
        if verdict.action is not Action.KEEP:
            changes.append(Change(path, verdict, lease, raw))
    return changes


def _trace(change: Change, data: Mapping[str, object], now: datetime.datetime) -> str:
    lease = change.lease
    parts = [f"{format_display_time(now)}: {change.verdict.reason}ため、processingからinboxへ戻した。"]
    if lease is None:
        parts.append("リース欄なし。")
    else:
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
        assert change.lease is not None
        stamp = now.astimezone(datetime.UTC).replace(microsecond=0)
        data[KEY] = dataclasses.replace(change.lease, expires=stamp + TTL).to_frontmatter()
    else:
        data["state"] = WI_STATE_INBOX
        data.pop(KEY, None)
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
    """期限切れと所有者の消えたリースを解放し、所有者のリースを延長する。

    呼出元の読取を止めないよう、同期や競合の失敗は警告して`None`を返す。次の呼出が同じ判定をやり直す。
    pyfltr: allow-comment
    """
    try:
        result = _reconcile(private_notes, now=now, observer=observer, storage=storage)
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
