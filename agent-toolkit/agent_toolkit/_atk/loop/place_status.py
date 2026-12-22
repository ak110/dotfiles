"""別の場所のスーパーバイザーの稼働の照会と、`tell --to`の宛先の照合。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from agent_toolkit._atk import place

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


def remote_states(hosts: Sequence[str] | None = None) -> list[RemoteState]:
    """`remote_hosts`の接続先ごとの稼働を、atk serveの画面と同じ判定で照会する。  pyfltr: allow-comment"""
    from agent_toolkit._atk.serve import process_loop_remote  # noqa: PLC0415

    hosts = _remote_hosts() if hosts is None else hosts
    if not hosts:
        return []
    labels = {True: RUNNING, False: STOPPED, None: UNANSWERED}
    return [
        RemoteState(host, answer.name or host, labels[answer.running], answer.system, answer.audit)
        for host, answer in process_loop_remote.query_running(hosts).items()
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
