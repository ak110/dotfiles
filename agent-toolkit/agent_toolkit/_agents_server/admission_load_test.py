"""ホストの負荷が高い間は新しい担当だけを待たせ、待ちが止まらず、起動が一度に通らないことを確かめる。

pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import pathlib
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import admission, service_rpc
from agent_toolkit._agents_server.admission_test import _write_status
from agent_toolkit._common import delivery_class, storage_locations

_CORES = 8
_WIDE = admission.Limit(32, "agents_concurrency=4x")


class _Host:
    """時計と負荷を持つ模擬のホスト。待つたびに`step`秒進む。  pyfltr: allow-comment"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: pathlib.Path) -> None:
        self.now = 1_000_000.0
        self.load = 0.0
        self.step = 1.0
        self.root = root
        self.running: dict[str, str] = {}
        self.started: list[float] = []
        self.on_tick = lambda: None
        monkeypatch.setattr(admission, "host_load", lambda: (self.load, _CORES))
        clock = lambda: self.now  # noqa: E731
        # 標準の`time`を変えるとイベントループの時計も進むため、このモジュールの名前だけを替える。  # pyfltr: allow-comment
        monkeypatch.setattr(admission, "time", SimpleNamespace(time=clock, monotonic=clock, time_ns=time.time_ns))

    def run(self, name: str) -> None:
        self.running[name] = "running"
        _write_status(self.root, "root", "w", None, self.running)

    async def sleep(self, _seconds: float) -> None:
        self.now += self.step
        assert self.now < 1_010_000, "待ちが終わらない"
        self.on_tick()
        await asyncio.sleep(0)

    async def start(self, name: str, *, limit: admission.Limit = _WIDE, new: bool = True, wait_limit: float | None = None):
        ticket = await admission.acquire(
            None, limit=limit, state_root=self.root, sleep=self.sleep, new=new, wait_limit=wait_limit
        )
        self.started.append(self.now)
        self.run(name)
        ticket.release()
        return ticket


@pytest.fixture(name="host")
def _host(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> _Host:
    return _Host(monkeypatch, tmp_path)


def test_high_load_holds_new_agents_below_the_raised_limit_until_it_falls(host: _Host) -> None:
    """人数の上限を4xへ上げて空きがあっても、負荷が高い間は始めず、下がれば始める。  pyfltr: allow-comment"""
    host.run("busy")
    host.load = 12.0
    begun = host.now

    def tick() -> None:
        if host.now >= begun + 30:
            host.load = 11.0

    host.on_tick = tick
    ticket = asyncio.run(host.start("new"))
    assert host.started == [begun + 30]
    fields = ticket.response_fields()
    assert "負荷平均12.0" in fields.get("admission_limit", "") and fields.get("admission_wait_seconds") == 30


def test_agents_continue_and_orchestrators_start_under_high_load(host: _Host) -> None:
    """負荷で待つ起動が先頭にいても、動いている仕事を続ける追送とオーケストレーターは待たない。  pyfltr: allow-comment"""
    host.run("busy")
    host.load = 40.0

    async def scenario() -> None:
        held = asyncio.create_task(host.start("new"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert admission.observe(host.root, now=host.now).waiting == 1
        before = host.now
        await host.start("continued", new=False)
        await admission.acquire(None, limit=_WIDE, state_root=host.root, model_type="orchestrate", new=True)
        assert not held.done() and host.now <= before + 3
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("queued", [1, 2, 6])
def test_continuations_pass_every_new_agent_that_waits_on_load(host: _Host, queued: int) -> None:
    """負荷で待つ新しい担当が何人並んでも、追送は待たず、追送どうしの順は変わらない。  pyfltr: allow-comment"""
    host.run("busy")
    host.load = 100.0
    begun = host.now
    order: list[tuple[str, float]] = []

    async def launch(name: str, new: bool) -> None:
        ticket = await admission.acquire(None, limit=_WIDE, state_root=host.root, sleep=host.sleep, new=new)
        order.append((name, host.now - begun))
        ticket.release()

    async def scenario() -> None:
        tasks = []
        for name, new in [*((f"new-{index}", True) for index in range(queued)), ("send-1", False), ("send-2", False)]:
            tasks.append(asyncio.create_task(launch(name, new)))
            await asyncio.sleep(0)
        while len(order) < 3:
            await host.sleep(0)
            if queued == 1 and len(order) == 2:
                host.load = 0.0
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
    assert [name for name, _ in order[:3]] == ["send-1", "send-2", "new-0"]
    assert order[1][1] <= 10 * (queued + 2), "負荷で待つ起動の後ろで止まった"


def test_full_limit_still_keeps_request_order_between_starts_and_continuations(host: _Host) -> None:
    """人数の上限で待つ起動は、後から来た追送に抜かれない。  pyfltr: allow-comment"""
    host.run("busy")
    limit = admission.Limit(1, "one")

    async def scenario() -> list[str]:
        order: list[str] = []

        async def launch(name: str, new: bool) -> None:
            ticket = await admission.acquire(None, limit=limit, state_root=host.root, sleep=host.sleep, new=new)
            order.append(name)
            ticket.release()

        first = asyncio.create_task(launch("start", True))
        await asyncio.sleep(0)
        second = asyncio.create_task(launch("send", False))
        for _ in range(5):
            await asyncio.sleep(0)
        assert order == []
        host.running["busy"] = "completed"
        host.run("other-done")
        host.running["other-done"] = "completed"
        _write_status(host.root, "root", "w", None, host.running)
        await asyncio.gather(first, second)
        return order

    assert asyncio.run(scenario()) == ["start", "send"]


def test_constant_high_load_admits_one_agent_per_interval(host: _Host) -> None:
    """担当以外の仕事で負荷が下がらなくても、起動は止まらず、間隔ごとに1つだけ始まる。  pyfltr: allow-comment"""
    host.run("busy")
    host.load = 100.0
    host.step = 5.0
    begun = host.now

    async def scenario() -> None:
        for index in range(3):
            await host.start(f"new-{index}")

    asyncio.run(scenario())
    interval = admission.LOAD_INTERVAL_SECONDS
    assert host.started[0] == begun + interval
    assert all(second - first >= interval for first, second in zip(host.started, host.started[1:], strict=False))
    assert host.started[-1] <= begun + 3 * interval + 3 * host.step


def test_load_without_working_agents_does_not_hold_the_first_agent(host: _Host) -> None:
    host.load = 100.0
    asyncio.run(host.start("first"))
    assert host.started == [host.now] and host.now == 1_000_000.0


def test_lagging_load_average_does_not_let_the_queue_through_at_once(host: _Host) -> None:
    """遅れて表れる負荷平均で通し過ぎず、担当1人が1コアを使う20件の起動でも、負荷が線の近くに収まる。

    pyfltr: allow-comment
    """
    host.run("busy")
    count = 20
    # 全員が約10秒ごとに確かめる時間の進みにする。  # pyfltr: allow-comment
    host.step = 10 / count
    peak = 0.0

    def tick() -> None:
        # 1分の負荷平均は、動く仕事の数へ60秒の時定数で近づく。  # pyfltr: allow-comment
        nonlocal peak
        host.load += (len(host.running) - host.load) * host.step / 60
        peak = max(peak, host.load)

    host.on_tick = tick

    async def scenario() -> None:
        tasks = [asyncio.create_task(host.start(f"new-{index}")) for index in range(count)]
        while host.now < 1_000_000 + 240:
            await host.sleep(0)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
    line = admission.LOAD_FACTOR * _CORES
    assert line * 0.6 <= len(host.running) <= line * 1.5
    assert peak <= line * 1.5


def test_waiting_start_reports_the_reason_before_the_caller_gives_up(host: _Host) -> None:
    """依頼元が応答を待つ上限より先に、担当を作っていないことと理由を返し、待ちの記録を残さない。  pyfltr: allow-comment"""
    host.run("busy")
    with pytest.raises(admission.AdmissionTimeout) as raised:
        asyncio.run(
            host.start("new", limit=admission.Limit(1, "agents_concurrency=1"), wait_limit=admission.START_WAIT_SECONDS)
        )
    assert "agents_concurrency=1" in str(raised.value) and "担当を起動していない" in str(raised.value)
    assert "もう一度出せる" in raised.value.next_action and "`start_submit`" in raised.value.next_action
    assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE
    assert admission.observe(host.root, now=host.now).waiting == 0
    timeout = inspect.signature(service_rpc.request).parameters["timeout"].default
    assert admission.LOAD_INTERVAL_SECONDS < admission.START_WAIT_SECONDS < timeout - 30


@pytest.mark.parametrize(("platform", "expected"), [("linux", (99.0, 8)), ("darwin", None), ("win32", None)])
def test_load_holds_starts_on_linux_only(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: tuple[float, int] | None
) -> None:
    for name in storage_locations.TEST_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(admission.status_resources, "load_pressure", lambda: (99.0, 8))
    monkeypatch.setattr(sys, "platform", platform)
    assert admission.host_load() == expected


def test_host_load_is_read_outside_tests_only() -> None:
    assert admission.host_load() is None
    environment = {name: value for name, value in os.environ.items() if name not in storage_locations.TEST_ENVS}
    script = "import json\nfrom agent_toolkit._agents_server import admission\nprint(json.dumps(admission.host_load()))"
    printed = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True, check=True).stdout
    observed = json.loads(printed)
    if sys.platform.startswith("linux"):
        assert observed[0] >= 0 and observed[1] >= 1
    else:
        assert observed is None
