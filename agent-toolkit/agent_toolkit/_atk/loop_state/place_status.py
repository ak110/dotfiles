from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, NamedTuple

from agent_toolkit._atk import place
from agent_toolkit._common.diagnostic_redaction import exception_excerpt
lazy from agent_toolkit._atk.ssh import remote

logger = logging.getLogger(__name__)
RUNNING_OPERATION = "process-loop-running"
RUNNING_SECONDS = 5.0
RUNNING = "running"
STOPPED = "stopped"
UNANSWERED = "unanswered"


def _remote_hosts() -> tuple[str, ...]:
    from agent_toolkit._atk import config  # noqa: PLC0415

    return config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))


def _parse(name: str) -> place.Place:
    user, _, host = name.rpartition("@")
    return place.Place(host, user or None)


class Problem(NamedTuple):
    reason: str
    next_action: str


_CONNECTION_CHECK = "接続先の電源・SSH接続と、remote_hostsの設定を確かめて再実行する"

_UNREADABLE_THERE = Problem(
    "接続先が稼働の記録を読めなかった",
    "少し待って再実行する。続く時は、接続先で`atk wi process-loop status --local`の結果を確かめる",
)


def _problem(error: Exception, seconds: float) -> Problem:
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return Problem(f"{seconds:g}秒以内に答えなかった", "少し待って再実行する。続く時は、接続先の負荷とSSH接続を確かめる")
    if isinstance(error, ValueError):
        return Problem("応答を読めない", "接続先の`atk`を更新してから再実行する")
    return Problem(f"照会に失敗した（{exception_excerpt(error)}）", _CONNECTION_CHECK)


@dataclasses.dataclass(frozen=True)
class RemoteState:
    host: str
    name: str
    state: str
    system: str | None = None

    audit: dict[str, Any] | None = None
    problem: Problem | None = None

    def at(self, other: place.Place) -> bool:
        return place.addressed(self.name, other) and (None in (self.system, other.system) or self.system == other.system)

    @property
    def label(self) -> str:
        known = place.addressed(self.host, _parse(self.name))
        return self.name if known else f"{self.name}（接続先 {self.host}）"

    def __str__(self) -> str:
        labels = {RUNNING: "稼働中", STOPPED: "停止", UNANSWERED: "応答なし（稼働は不明）"}
        return f"{self.label} {labels[self.state]}"


@dataclasses.dataclass(frozen=True)
class Destination:
    found: list[RemoteState]
    problem: str = ""


def find_destination(target: str) -> Destination:
    try:
        hosts = _remote_hosts()
    except (OSError, ValueError) as error:
        return Destination([], f"remote_hostsの設定を読めず、宛先{target}を確かめていない（{error}）")
    if not hosts:
        return Destination([], f"remote_hostsが空のため、宛先{target}を確かめていない")
    states = remote_states([host for host in hosts if place.addressed(target, _parse(host))] or hosts)
    if found := [item for item in states if place.addressed(target, _parse(item.name))]:
        return Destination(found)
    problem = f"宛先{target}に当たる場所を確かめられなかった。確かめた場所: {'、'.join(map(str, states))}"
    if any(item.state == UNANSWERED for item in states):
        problem += "。応答しない接続先は、名前も確かめられていない"
    return Destination([], problem)


class Answer(NamedTuple):
    running: bool | None = None
    name: str | None = None
    system: str | None = None
    audit: dict[str, Any] | None = None
    problem: Problem | None = None


def query_running(
    hosts: Sequence[str],
    runner: Callable[[str, str, list[str]], Awaitable[str]] | None = None,
    *,
    timeout: float = RUNNING_SECONDS,
) -> dict[str, Answer]:
    """応答しない・読めないホストは確かめていないとし、稼働していないことと区別する。
    pyfltr: allow-comment(判断の理由)
    """

    async def run_helper(host: str, op: str, args: list[str]) -> str:
        return await remote.run_remote_read(remote.SESSIONS_BOOTSTRAP, host, op, args, timeout=timeout)

    call = run_helper if runner is None else runner

    async def one(host: str) -> Answer:
        try:
            data = json.loads(await call(host, RUNNING_OPERATION, []))
        except Exception as error:  # noqa: BLE001
            logger.debug("process-loopのスーパーバイザーの単発照会に失敗 host=%s: %s", host, error)
            return Answer(problem=_problem(error, timeout))
        if isinstance(data, dict) and "read_failure" in data:
            return Answer(problem=_UNREADABLE_THERE)
        if not isinstance(data, dict) or not isinstance(running := data.get("running"), bool):
            return Answer(problem=_problem(ValueError(), timeout))
        return Answer(
            running,
            *(value if isinstance(value := data.get(key), str) else None for key in ("place", "system")),
            audit=data["audit"] if isinstance(data.get("audit"), dict) else None,
        )

    async def gather() -> list[Answer]:
        return list(await asyncio.gather(*(one(host) for host in hosts)))

    return dict(zip(hosts, asyncio.run(gather()), strict=True))


def remote_states(hosts: Sequence[str] | None = None, *, timeout: float = RUNNING_SECONDS) -> list[RemoteState]:
    hosts = _remote_hosts() if hosts is None else hosts
    if not hosts:
        return []
    labels = {True: RUNNING, False: STOPPED, None: UNANSWERED}
    return [
        RemoteState(host, answer.name or host, labels[answer.running], answer.system, answer.audit, answer.problem)
        for host, answer in query_running(hosts, timeout=timeout).items()
    ]


def remote_text(*, local_running: bool) -> str:
    try:
        states = remote_states()
    except (OSError, ValueError) as error:
        return f"remote_hostsの設定を読めず、稼働を確かめていない（{error}）"
    if not states:
        return "remote_hostsが空のため、稼働を確かめていない"
    text = "、".join(map(str, states))
    if local_running or any(item.state != STOPPED for item in states):
        return text
    return f"{text}。どの場所でも動いていない（atk wi process-loop runで起動する）"
