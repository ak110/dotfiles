"""終了待ち（新しい仕事を受け付けず、動いている仕事が終わったら止まる状態）の記録と、新しい仕事の拒否。  pyfltr: allow-comment

記録はこの場所のスーパーバイザーの状態ディレクトリの`drain.json`だけに置く。
指定・解除・止まり始めの印は同じロックの中で書き、解除と停止が同時に成立しないようにする。
拒否するのは常駐のオーケストレーターとその担当の操作だけで、人の会話・一時巡回・介入は対象にしない。
オーケストレーターが交代や圧縮の後に終了待ちを忘れても、仕事が増えないようにするためである。
"""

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
from agent_toolkit._atk.loop import orchestrator_identity, publication_scope, state_file
from agent_toolkit._atk.wi import lease_owner
from agent_toolkit._common import delegated_session, file_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

FILE = "drain.json"
RESUME_COMMAND = "atk wi process-loop stop --resume"


@dataclasses.dataclass(frozen=True)
class Drain:
    at: float
    """指定した時刻。読めない記録では0。  pyfltr: allow-comment"""
    stopping: bool = False
    """残る仕事がないと確かめ、止まり始めた。この後の解除は受け付けない。  pyfltr: allow-comment"""
    started: frozenset[str] = frozenset()
    """指定した時点で担当が着手していたWI。担当の異常終了でinboxへ戻っても、後任が続けられる。  pyfltr: allow-comment"""


class Resumed(enum.Enum):
    ABSENT = enum.auto()
    DONE = enum.auto()
    STOPPING = enum.auto()


def read(directory: pathlib.Path) -> Drain | None:
    """終了待ちの記録。壊れた記録は、受け付けを止めた意図を失わないよう終了待ちとして扱う。  pyfltr: allow-comment"""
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
    """終了待ちを記録する。既に終了待ちなら、着手済みの一覧を変えずに偽を返す。  pyfltr: allow-comment"""
    with _locked(directory):
        if read(directory) is not None:
            return False
        _write(directory, Drain(now, started=frozenset(started)))
        return True


def resume(directory: pathlib.Path, *, running: bool) -> Resumed:
    """終了待ちを解除する。止まり始めた後は、動いている間だけ拒む。  pyfltr: allow-comment"""
    with _locked(directory):
        record = read(directory)
        if record is None:
            return Resumed.ABSENT
        if record.stopping and running:
            return Resumed.STOPPING
        (directory / FILE).unlink(missing_ok=True)
        return Resumed.DONE


def mark_stopping(directory: pathlib.Path, at: float, *, stopping: bool = True) -> bool:
    """`at`の指定の、止まり始めた印を付けるか外す。先に解除か指定し直しがあれば変えずに偽を返す。  pyfltr: allow-comment"""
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
    """スーパーバイザーと歴代のオーケストレーターの会話。  pyfltr: allow-comment"""
    if state is None:
        return frozenset()
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    found = (state.get("supervisor_id"), state.get("orchestrator"), *history)
    return frozenset(value for value in found if isinstance(value, str) and value)


def from_resident(directory: pathlib.Path, environ: Mapping[str, str] | None = None) -> bool:
    """呼出元が、常駐のオーケストレーターか、そこから起動された担当か。  pyfltr: allow-comment"""
    environment = os.environ if environ is None else environ
    callers = lease_owner.holder_sessions(environment)
    if caller := environment.get(delegated_session.RERUN_CALLER):
        callers = (*callers, caller)
    return lease_owner.launched_from(callers, resident_sessions(state_file.read(directory)))


def refusing() -> Drain | None:
    """呼出元の新しい仕事を拒む終了待ちの記録。拒まないならNone。  pyfltr: allow-comment"""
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
    """終了待ちの間と、停止を求められて区切りを待つ間は、常駐の側からの新しいレーンを拒む。  pyfltr: allow-comment"""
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
    """既存のレーンへ足すか、着手し直すWIが、着手済みのものだけかを確かめる。  pyfltr: allow-comment"""
    if added and (record := refusing()) is not None and (new := sorted(set(added) - record.started)):
        raise _refuse(f"未着手のWIを割り当てない: {', '.join(new)}")


def require_startable(private_notes: pathlib.Path, filenames: Iterable[str]) -> None:
    """着手するWIが、指定の時点で着手済みか、担当が処理中のものだけかを確かめる。

    スーパーバイザーの会話が所有する`processing`は、レーンへ割り当てただけで担当がまだ着手していない。  pyfltr: allow-comment
    """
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
    """`status`と画面が示す終了待ち。スーパーバイザーがまだ観測していない間は、担当の数をNoneにする。

    止まっているのに残る記録は、次の起動まで何も待っていないため示さない。  pyfltr: allow-comment
    """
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
    """`view`の値を、`status`と`snapshot`が示す1行にする。  pyfltr: allow-comment"""
    count = "確認中" if view["workers"] is None else f"{view['workers']}件"
    return f"終了待ち: 新しい仕事を受け付けない。残りの担当 {count}。待っている理由: {'、'.join(view['waiting'])}"


def published_here() -> list[str]:
    """この場所が公開を担当するリポジトリ。記録を読めなければ空。  pyfltr: allow-comment"""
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
