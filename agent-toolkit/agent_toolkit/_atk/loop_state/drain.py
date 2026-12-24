from __future__ import annotations

import contextlib
import dataclasses
import enum
import json
import os
import pathlib
from collections.abc import Collection, Generator, Iterable, Mapping
from typing import Any

from agent_toolkit._atk import publisher
from agent_toolkit._atk.loop_state import orchestrator_identity, publication_scope, state_file
from agent_toolkit._atk.wi import lease_owner
from agent_toolkit._common import delegated_session, file_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

FILE = "drain.json"
RESUME_COMMAND = "atk wi process-loop stop --resume"


@dataclasses.dataclass(frozen=True)
class Drain:
    at: float
    stopping: bool = False
    started: frozenset[str] = frozenset()


class Resumed(enum.Enum):
    ABSENT = enum.auto()
    DONE = enum.auto()
    STOPPING = enum.auto()


def read(directory: pathlib.Path) -> Drain | None:
    try:
        raw: Any = json.loads((directory / FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError, ValueError:
        return Drain(0.0)
    if not isinstance(raw, dict):
        return Drain(0.0)
    at, started = raw.get("at"), raw.get("started")
    return Drain(
        float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0,
        raw.get("stopping") is True,
        frozenset(name for name in started if isinstance(name, str)) if isinstance(started, list) else frozenset(),
    )


@contextlib.contextmanager
def _locked(directory: pathlib.Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "drain.lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


def _write(directory: pathlib.Path, record: Drain) -> None:
    value = {"at": record.at, "stopping": record.stopping, "started": sorted(record.started)}
    atomic_write(directory / FILE, json.dumps(value, ensure_ascii=False))


def request(directory: pathlib.Path, now: float, started: Iterable[str]) -> bool:
    with _locked(directory):
        if read(directory) is not None:
            return False
        _write(directory, Drain(now, started=frozenset(started)))
        return True


def resume(directory: pathlib.Path, *, running: bool) -> Resumed:
    with _locked(directory):
        record = read(directory)
        if record is None:
            return Resumed.ABSENT
        if record.stopping and running:
            return Resumed.STOPPING
        (directory / FILE).unlink(missing_ok=True)
        return Resumed.DONE


def mark_stopping(directory: pathlib.Path, at: float, *, stopping: bool = True) -> bool:
    with _locked(directory):
        record = read(directory)
        if record is None or record.at != at:
            return False
        _write(directory, dataclasses.replace(record, stopping=stopping))
        return True


def clear(directory: pathlib.Path) -> None:
    with _locked(directory):
        (directory / FILE).unlink(missing_ok=True)


def resident_sessions(state: Mapping[str, Any] | None) -> frozenset[str]:
    return orchestrator_identity.known_sessions(None if state is None else dict(state))


def from_resident(directory: pathlib.Path, environ: Mapping[str, str] | None = None) -> bool:
    environment = os.environ if environ is None else environ
    callers = lease_owner.holder_sessions(environment)
    if caller := environment.get(delegated_session.RERUN_CALLER):
        callers = (*callers, caller)
    return lease_owner.launched_from(callers, resident_sessions(state_file.read(directory)))


def refusing() -> Drain | None:
    directory = orchestrator_identity.supervisor_directory()
    record = read(directory)
    return record if record is not None and from_resident(directory) else None


def _refuse(what: str) -> ValueError:
    return ValueError(
        Check.AUTHORITY.explain(
            f"この場所のprocess-loopは終了待ちのため、{what}。"
            "着手済みのWIだけを仕上げ、未着手のWIはatk wi return-to-inboxでinboxへ戻す。"
            f"終了待ちを解除できるのはユーザーだけ（{RESUME_COMMAND}）"
        )
    )


def require_new_lane() -> None:
    if refusing() is not None:
        raise _refuse("新しいレーンを作らない")
    directory = orchestrator_identity.supervisor_directory()
    if (directory / "stop.json").exists() and from_resident(directory):
        raise ValueError(
            Check.AUTHORITY.explain(
                "この場所のprocess-loopは停止を求められているため、新しいレーンを作らない。"
                "オーケストレーターは新しい仕事を始めずにturnを終える。既存のレーンと担当はそのまま続けられる"
            )
        )


def require_assignable(added: Collection[str]) -> None:
    if added and (record := refusing()) is not None and (new := sorted(set(added) - record.started)):
        raise _refuse(f"未着手のWIを割り当てない: {', '.join(new)}")


def require_startable(private_notes: pathlib.Path, filenames: Iterable[str]) -> None:
    record = refusing()
    if record is None:
        return
    names = {f"{name.removesuffix('.md')}.md" for name in filenames}
    holders = lease_owner.current_leases(private_notes, names)
    working = {
        name
        for name, holder in holders.items()
        if (
            not holder.process_loop
            if isinstance(holder, lease_owner.Lease)
            else holder.kind is not lease_owner.Kind.PROCESS_LOOP
        )
    }
    if new := sorted(names - record.started - working):
        raise _refuse(f"未着手のWIに着手しない: {', '.join(new)}")


def view(directory: pathlib.Path, state: Mapping[str, Any] | None) -> dict[str, Any] | None:
    record = read(directory)
    if record is None or not state_file.is_running(directory):
        return None
    observed = (state or {}).get("drain")
    if record.stopping:
        return {"at": record.at, "workers": 0, "waiting": ["止まり始めている"]}
    if not isinstance(observed, dict) or observed.get("at") != record.at or observed.get("checked_at") is None:
        return {"at": record.at, "workers": None, "waiting": ["残る仕事の確認中"]}
    waiting = [str(line) for key in ("working", "judgments", "own") for line in observed.get(key) or ()]
    return {"at": record.at, "workers": observed.get("workers"), "waiting": waiting or ["オーケストレーターのturnの区切り"]}


def line(view: Mapping[str, Any]) -> str:
    count = "確認中" if view["workers"] is None else f"{view['workers']}件"
    return f"終了待ち: 新しい仕事を受け付けない。残りの担当 {count}。待っている理由: {'、'.join(view['waiting'])}"


def published_here() -> list[str]:
    try:
        here = publisher.here()
        return [repo for repo in publication_scope.repositories() if publisher.get_publisher(repo) == here]
    except OSError, ValueError, RuntimeError, KeyError, TypeError:
        return []


def publisher_notice(repos: Iterable[str]) -> str:
    return (
        f"この場所は公開担当（{'、'.join(repos)}）のため、止まった後は、ほかの場所の成果が取り込まれない。"
        "担当を移すにはatk config repos set <REPO> --publisher <USER@HOST>を実行する"
    )
