"""別の場所のスーパーバイザーの稼働の照会と、`tell --to`の宛先の照合。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, NamedTuple

from agent_toolkit._atk import place
lazy from agent_toolkit._atk.ssh import remote

logger = logging.getLogger(__name__)
RUNNING_OPERATION = "process-loop-running"
"""接続先のヘルパーへ稼働を尋ねる操作。  pyfltr: allow-comment"""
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


@dataclasses.dataclass(frozen=True)
class RemoteState:
    host: str
    """接続に使う`remote_hosts`の値。  pyfltr: allow-comment"""
    name: str
    """`tell --to`に渡せる場所の名前。相手が名乗った名前で、応答しなければ`host`と同じ。  pyfltr: allow-comment"""
    state: str
    system: str | None = None
    """相手のOSの種類。応答しないか、応答に無ければNone。  pyfltr: allow-comment"""

    audit: dict[str, Any] | None = None

    def at(self, other: place.Place) -> bool:
        """`other`の場所か。どちらかにOSの種類が無ければ、名前だけで比べる。  pyfltr: allow-comment"""
        return place.addressed(self.name, other) and (None in (self.system, other.system) or self.system == other.system)

    @property
    def label(self) -> str:
        """SSHの別名で登録した場所には、どの接続先かが分かるよう`host`を添える。  pyfltr: allow-comment"""
        known = place.addressed(self.host, _parse(self.name))
        return self.name if known else f"{self.name}（接続先 {self.host}）"

    def __str__(self) -> str:
        labels = {RUNNING: "稼働中", STOPPED: "停止", UNANSWERED: "応答なし（稼働は不明）"}
        return f"{self.label} {labels[self.state]}"


@dataclasses.dataclass(frozen=True)
class Destination:
    """`tell --to`の宛先を照会した結果。  pyfltr: allow-comment"""

    found: list[RemoteState]
    """宛先に当たる場所。  pyfltr: allow-comment"""
    problem: str = ""
    """当たる場所を確かめられなかった理由。  pyfltr: allow-comment"""


def find_destination(target: str) -> Destination:
    """この場所でない宛先を、接続先が名乗った名前と照合する。  pyfltr: allow-comment

    `remote_hosts`の値は別名のことがあり、その値に当たるだけでは伝言が届くか分からないため、接続して確かめる。
    """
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


async def _run_helper(host: str, op: str, args: list[str]) -> str:
    return await remote.run_remote_read(remote.SESSIONS_BOOTSTRAP, host, op, args, timeout=RUNNING_SECONDS)


class Answer(NamedTuple):
    """CLIからの単発照会の応答。応答しない・読めないホストはすべてNone（確かめていない）。  pyfltr: allow-comment"""

    running: bool | None = None
    name: str | None = None
    """相手が名乗った`<ユーザー>@<ホスト>`。  pyfltr: allow-comment"""
    system: str | None = None
    """相手のOSの種類。同じPCのWindowsとWSLは同じ名前を名乗るため、場所の照合に使う。  pyfltr: allow-comment"""
    audit: dict[str, Any] | None = None


def query_running(
    hosts: Sequence[str], runner: Callable[[str, str, list[str]], Awaitable[str]] | None = None
) -> dict[str, Answer]:
    """`hosts`の各ホストでスーパーバイザーが動くかと、相手が名乗った場所を、serveの常駐接続を持たないCLIから単発SSHで照会する。

    判定は画面と同じヘルパーの`RUNNING_OPERATION`の応答に任せ、上限は画面の照会と同じ数秒とする。
    応答しない・読めないホストは確かめていないとし、稼働していないことと区別する。  pyfltr: allow-comment
    """
    call = _run_helper if runner is None else runner

    async def one(host: str) -> Answer:
        try:
            data = json.loads(await call(host, RUNNING_OPERATION, []))
        except Exception as error:  # noqa: BLE001
            logger.debug("process-loopのスーパーバイザーの単発照会に失敗 host=%s: %s", host, error)
            return Answer()
        if not isinstance(data, dict) or not isinstance(running := data.get("running"), bool) or "read_failure" in data:
            return Answer()
        return Answer(
            running,
            *(value if isinstance(value := data.get(key), str) else None for key in ("place", "system")),
            audit=data["audit"] if isinstance(data.get("audit"), dict) else None,
        )

    async def gather() -> list[Answer]:
        return list(await asyncio.gather(*(one(host) for host in hosts)))

    return dict(zip(hosts, asyncio.run(gather()), strict=True))


def remote_states(hosts: Sequence[str] | None = None) -> list[RemoteState]:
    """`remote_hosts`の接続先ごとの稼働を、atk serveの画面と同じ判定で照会する。  pyfltr: allow-comment"""
    hosts = _remote_hosts() if hosts is None else hosts
    if not hosts:
        return []
    labels = {True: RUNNING, False: STOPPED, None: UNANSWERED}
    return [
        RemoteState(host, answer.name or host, labels[answer.running], answer.system, answer.audit)
        for host, answer in query_running(hosts).items()
    ]


def remote_text(*, local_running: bool) -> str:
    """接続先ごとの稼働。起動の案内は、全ての接続先が応答し、どの場所でも動いていない時だけ出す。  pyfltr: allow-comment"""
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
