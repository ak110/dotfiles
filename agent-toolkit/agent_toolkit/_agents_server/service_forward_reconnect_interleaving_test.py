"""転送プロセスの再接続と、受付世代の公開・退役・接続口の閉鎖・終了・起動ロックの全ての合流を、実際のforwardで列挙する。

検査の対応・前提・性質は`.claude/skills/forward-reconnect-interleavings/SKILL.md`にある。  pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
import os
import pathlib
import threading
import time
from collections import Counter
from collections.abc import Callable, Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    service_context,
    service_forward,
    service_forward_link,
    service_transport,
    service_types,
    service_wire,
)
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index, runtime_environment
from agent_toolkit._testing import interleaving_mutants

_VERSION = "1.0.0"
_SCENARIOS: dict[str, tuple[str, ...]] = {
    # pyfltr: allow-comment service.runの世代交代の順序。公開後のredirectで接続口を閉じ、退役の記録を消してから終了する。
    "switch": ("B.start", "B.publish", "A.close", "A.retire", "A.exit"),
    # pyfltr: allow-comment WI 20261130-021716-001の順序。別の処理が起動ロックを取り、公開先の終了後に解放する。
    "shutdown": ("holder.acquire", "A.close", "A.exit", "holder.release"),
    "unlocked-shutdown": ("A.close", "A.exit"),
    "late-publish": ("B.start", "A.close", "B.publish", "A.retire", "A.exit"),
    # pyfltr: allow-comment 世代交代の後に、公開先のBも起動ロックを保持された間に終了する。
    "switch-shutdown": (
        "B.start",
        "B.publish",
        "A.close",
        "A.retire",
        "A.exit",
        "holder.acquire",
        "B.close",
        "B.exit",
        "holder.release",
    ),
}
_SCENARIOS["new-style-switch-shutdown"] = _SCENARIOS["switch-shutdown"]
# pyfltr: allow-comment 公開先の終了の前後に、readyの読み取りが一時的に拒否される（Windowsの共有違反など）。
_SCENARIOS["denied-shutdown"] = ("ready.deny", "A.close", "A.exit", "ready.allow")
_SCENARIOS["shutdown-denied"] = ("A.close", "A.exit", "ready.deny", "ready.allow")
# pyfltr: allow-comment 旧世代が切替を送った後も接続を閉じない（WI 20261213-144739-001）。閉じない版と後で閉じる版。
_SCENARIOS["redirect-open"] = ("B.start", "B.publish", "A.redirect", "A.retire")
_SCENARIOS["redirect-close"] = ("B.start", "B.publish", "A.redirect", "A.close", "A.retire", "A.exit")
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_FORWARD_RECONNECT_INTERLEAVINGS_MUTANT",
    ("no-recovery-launch", "denied-as-absent", "receive-ignores-redirect", "ignore-cancel"),
)
"""既知の誤りの版。内容は`.claude/skills/forward-reconnect-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""


def _no_recovery_launch(real: Callable[..., Any]) -> Callable[..., Any]:
    """再接続の後の接続失敗から`ensure_service`で復旧する経路を外した版。

    2回目以降の呼び出しは接続を拒否する。  pyfltr: allow-comment
    """
    calls = 0

    def ensure_service(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ConnectionRefusedError("変異: 復旧の起動を行わない")
        return real(*args, **kwargs)

    return ensure_service


def _denied_as_absent(real: Callable[..., Any]) -> Callable[..., Any]:
    """読めないreadyを記録の不在とみなす版。  pyfltr: allow-comment"""

    def read_ready(registry: GenerationRegistry, generation: str) -> dict[str, Any] | None:
        try:
            return real(registry, generation)
        except PermissionError:
            return None

    return read_ready


class _Deadlock(BaseException):
    """転送プロセスが待つ出来事も、環境の次の出来事も無い。  pyfltr: allow-comment"""


@dataclasses.dataclass
class _Process:
    generation: str
    endpoint: str
    open: bool = True
    alive: bool = True
    redirected: bool = False


@dataclasses.dataclass
class _World:
    directory: pathlib.Path
    root: pathlib.Path
    events: list[str]
    prefix: list[int]
    taken: list[int] = dataclasses.field(default_factory=list)
    widths: list[int] = dataclasses.field(default_factory=list)
    trace: list[str] = dataclasses.field(default_factory=list)
    processes: dict[str, _Process] = dataclasses.field(default_factory=dict)
    launches: list[tuple[str, int]] = dataclasses.field(default_factory=list)
    reachable_at_launch: list[str] = dataclasses.field(default_factory=list)
    attached: list[str] = dataclasses.field(default_factory=list)
    holder: bool = False
    denied: bool = False
    denied_retry: bool = False
    launched_while_denied: list[str] = dataclasses.field(default_factory=list)
    started: bool = False
    original: str = ""
    next_pid: int = 100

    @property
    def registry(self) -> GenerationRegistry:
        return GenerationRegistry(self.directory)

    def spawn(self, generation: str) -> str:
        self.next_pid += 1
        identity = f"{self.next_pid}:{generation}"
        endpoint = f"endpoint-{self.next_pid}"
        self.processes[identity] = _Process(generation, endpoint)
        record = {"generation": generation, "endpoint": endpoint, "process": identity, "root": str(self.root)}
        (self.directory / f"{generation}.json").write_text(json.dumps(record), encoding="utf-8")
        return identity

    def process_of(self, generation: str) -> _Process:
        if generation == "A":
            return self.processes[self.original]
        return next(process for process in self.processes.values() if process.generation == generation)

    def reachable(self, identity: str) -> bool:
        process = self.processes.get(identity)
        return process is not None and process.alive and process.open

    def decide(self, options: list[str]) -> str:
        index = len(self.taken)
        choice = self.prefix[index] if index < len(self.prefix) else 0
        self.taken.append(choice)
        self.widths.append(len(options))
        self.trace.append(options[choice])
        return options[choice]

    def enabled_event(self) -> list[str]:
        return self.events[:1] if self.started else []

    def gate(self, step: str, enabled: Callable[[], bool] = lambda: True) -> None:
        while True:
            options = ([step] if enabled() else []) + self.enabled_event()
            if not options:
                raise _Deadlock(step)
            if self.decide(options) == step:
                return
            self.apply(self.events.pop(0))

    def apply(self, event: str) -> None:
        if event == "B.start":
            self.registry.reserve("B", self.root, _VERSION)
            self.spawn("B")
        elif event == "B.publish":
            record = json.loads((self.directory / "B.json").read_text(encoding="utf-8"))
            self.registry.publish("B", endpoint=record["endpoint"], process=record["process"])
        elif event == "A.redirect":
            self.process_of("A").redirected = True
        elif event in {"A.close", "B.close"}:
            self.process_of(event[0]).open = False
        elif event == "A.retire":
            self.registry.retire("A", self.original)
        elif event in {"A.exit", "B.exit"}:
            self.process_of(event[0]).alive = False
        elif event == "holder.acquire":
            self.holder = True
        elif event == "holder.release":
            self.holder = False
        elif event == "ready.deny":
            self.denied = True
        elif event == "ready.allow":
            self.denied = False
        else:
            raise AssertionError(event)


@dataclasses.dataclass
class _Outcome:
    code: int | None
    world: _World
    deadlock: str | None


def _explore_one(scenario: str, prefix: list[int], tmp_path: pathlib.Path) -> _Outcome:
    directory = tmp_path / "services"
    directory.mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    world = _World(directory, root, list(_SCENARIOS[scenario]), prefix)
    world.registry.reserve("A", root, _VERSION)
    world.original = world.spawn("A")
    world.registry.publish("A", endpoint=world.processes[world.original].endpoint, process=world.original)
    last_probe = ""

    @contextlib.contextmanager
    def connect(endpoint: str, expected_process: str) -> Generator[Any]:
        world.gate("forwarder.connect")
        process = world.processes.get(expected_process)
        if not world.reachable(expected_process) or process is None or process.endpoint != endpoint:
            raise ConnectionRefusedError(f"接続を拒否: {expected_process}")
        yield SimpleNamespace(process=expected_process, poll=lambda _timeout=None: True)

    def launch(command: list[str], _attempts: Any, **_kwargs: Any) -> Any:
        generation = command[-1]
        current = world.registry.current()
        if current is not None and current.get("ready") and world.reachable(current["process"]):
            world.reachable_at_launch.append(current["generation"])
        if world.denied:
            world.launched_while_denied.append(generation)
        world.launches.append((generation, world.registry.generations()[generation]["epoch"]))
        identity = world.spawn(generation)
        return SimpleNamespace(pid=int(identity.split(":", 1)[0]), poll=lambda: None, wait=lambda timeout=None: 0)

    def acquire_lock(_handle: Any, *, blocking: bool = True) -> None:
        assert blocking
        world.gate("forwarder.startup-lock", lambda: not world.holder)

    def process_alive(identity: str) -> bool:
        nonlocal last_probe
        last_probe = identity
        return (process := world.processes.get(identity)) is not None and process.alive

    read_ready = GenerationRegistry.read_ready

    def denied_read(registry: GenerationRegistry, generation: str) -> service_types.GenerationTarget | None:
        if world.denied:
            world.denied_retry = True
            raise PermissionError(13, "読み取りの拒否", str(directory / f"{generation}.json"))
        return read_ready(registry, generation)

    def wait_for_exit(_seconds: float) -> None:
        if world.denied_retry:
            world.denied_retry = False
            world.gate("forwarder.ready-retry", lambda: not world.denied)
            return
        identity = last_probe

        def exited_or_replaced() -> bool:
            current = world.registry.current()
            return not process_alive(identity) or current is not None and current["process"] != identity

        world.gate("forwarder.process-exit", exited_or_replaced)

    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, tmp_path))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bridge, "output", lambda _message: None)
        for thread in (bridge.reader, bridge.watchdog):
            patch.setattr(thread, "start", lambda: None)
            patch.setattr(thread, "join", lambda timeout=None: None)

        def attach(peer: Any) -> bool:
            world.attached.append(peer.process)
            # pyfltr: allow-comment 初期化の再送そのものではなく、待機中にホスト要求へ応答する対照を模擬する。
            if scenario != "new-style-switch-shutdown":
                bridge.progress += 1
            world.started = True
            return True

        def receive(peer: Any) -> None:
            process = world.processes[peer.process]
            # pyfltr: allow-comment 接続先が接続を閉じるか切替を送るまで受信する。残る出来事が無ければホストの入力終了で終える。
            # pyfltr: allow-comment 切替には、応答待ちが無ければACKの後に旧接続から抜ける（`Forwarder.receive`）。
            redirect = _MUTANT != "receive-ignores-redirect"
            if not redirect:
                interleaving_mutants.announce(_MUTANT)
            world.gate(
                "forwarder.receive-eof", lambda: not process.open or (redirect and process.redirected) or not world.events
            )
            if process.open and redirect and process.redirected:
                return
            if process.open:
                bridge.input_closed = True
            raise EOFError

        patch.setattr(bridge, "attach", attach)
        patch.setattr(bridge, "detach", lambda _peer: None)
        patch.setattr(bridge, "receive", receive)
        patch.setattr(service_forward_link, "Forwarder", lambda _caller: bridge)
        patch.setattr(service_forward, "code_identity", lambda _root, _directory: ("A", _VERSION))
        patch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)
        patch.setattr(service_forward, "_launch_service", launch)
        patch.setattr(
            service_forward,
            "file_lock",
            SimpleNamespace(acquire_lock=acquire_lock, release_lock=lambda _handle: None, still_at=lambda _handle, _path: True),
        )
        patch.setattr(service_transport, "plugin_caller", lambda caller, _root: caller)
        patch.setattr(service_transport, "namespace", lambda _caller: directory)
        patch.setattr(service_transport, "process_alive", process_alive)
        # pyfltr: allow-comment 全ての主体は同じ名前空間で動くため、生存するプロセスはこの名前空間から確かめられる。
        patch.setattr(service_transport, "process_visible", process_alive)
        patch.setattr(service_transport, "other_network_namespace", lambda _identity: False)
        patch.setattr(service_forward.time, "sleep", wait_for_exit)
        patch.setattr(service_transport, "connect", connect)
        patch.setattr(service_transport, "send", lambda _peer, _payload: None)
        patch.setattr(
            service_transport, "receive", lambda peer: {"result": {"generation": world.processes[peer.process].generation}}
        )
        patch.setattr(service_forward, "report", lambda *_args, **_kwargs: None)
        patch.setattr(GenerationRegistry, "read_ready", denied_read)
        if _MUTANT == "denied-as-absent":
            interleaving_mutants.replace(patch, GenerationRegistry, "read_ready", _MUTANT, _denied_as_absent)
        if _MUTANT == "no-recovery-launch":
            interleaving_mutants.replace(patch, service_forward, "ensure_service", _MUTANT, _no_recovery_launch)
        deadlock = None
        code = None
        try:
            code = service_forward.forward(root=root, environment={service_forward.DEFER_PUBLISH_ENV: "1"})
        except _Deadlock as error:
            deadlock = str(error)
    while world.events:
        world.apply(world.events.pop(0))
    return _Outcome(code, world, deadlock)


def _violations(scenario: str, outcome: _Outcome) -> list[str]:
    world = outcome.world
    found = []
    if outcome.deadlock is not None:
        found.append(f"性質3: {outcome.deadlock}で進めない")
    if outcome.code != 0:
        found.append(f"性質1・2: 終了コード{outcome.code}")
    generations = world.registry.generations()
    current = world.registry.current()
    if world.reachable_at_launch:
        found.append(f"性質1: 接続できる受付先 {world.reachable_at_launch} がある間に起動した")
    if world.launched_while_denied:
        found.append(f"性質8: 読めない記録を不在とみなして起動した {world.launched_while_denied}")
    if scenario in {"switch", "late-publish", "redirect-open", "redirect-close"}:
        if world.launches:
            found.append(f"性質1: 起動した {world.launches}")
        if "A" in generations and generations["A"]["epoch"] > generations["B"]["epoch"]:
            found.append(f"性質1: Aを再予約した epoch={generations['A']['epoch']}")
        if world.attached[1:] != [next(name for name, item in world.processes.items() if item.generation == "B")]:
            found.append(f"性質1: 再接続先 {world.attached[1:]}")
        if current is None or current["generation"] != "B":
            found.append(f"性質1: 受付先 {current}")
    else:
        if len(world.launches) != 1:
            found.append(f"性質2: 起動 {world.launches}")
        relaunched = world.launches[0][0] if world.launches else None
        launched = [name for name, item in world.processes.items() if item.generation == relaunched]
        if not launched or world.attached[-1:] != launched[-1:]:
            found.append(f"性質2: 接続 {world.attached}")
    return found


def explore(scenario: str, tmp_path: pathlib.Path) -> dict[str, Any]:
    started = time.monotonic()
    prefix: list[int] = []
    runs = 0
    shapes: Counter[str] = Counter()
    counterexamples: dict[str, list[str]] = {}
    while True:
        outcome = _explore_one(scenario, prefix, tmp_path / f"run-{runs}")
        runs += 1
        world = outcome.world
        shapes[f"code={outcome.code} launches={len(world.launches)}"] += 1
        for violation in _violations(scenario, outcome):
            counterexamples.setdefault(violation.split(":", 1)[0], [violation, *world.trace])
        index = len(world.taken) - 1
        while index >= 0 and world.taken[index] + 1 >= world.widths[index]:
            index -= 1
        if index < 0:
            break
        prefix = [*world.taken[:index], world.taken[index] + 1]
    return {
        "runs": runs,
        "seconds": round(time.monotonic() - started, 2),
        "shapes": dict(shapes),
        "counterexamples": counterexamples,
    }


@pytest.mark.parametrize("scenario", sorted(_SCENARIOS))
def test_reconnect_reaches_published_generation_and_recovers_from_closed_one(scenario: str, tmp_path: pathlib.Path) -> None:
    result = explore(scenario, tmp_path)
    print(scenario, json.dumps(result, ensure_ascii=False))
    assert not result["counterexamples"], result
    assert result["runs"] > 1


@pytest.mark.parametrize(
    "events",
    [
        events
        for events in itertools.permutations(("master", "reserve", "publish", "connect"))
        if events.index("master") < events.index("reserve") < events.index("publish")
    ],
)
def test_pending_update_and_ordinary_reconnect_keep_one_current_generation(events, tmp_path: pathlib.Path) -> None:
    registry = GenerationRegistry(tmp_path)
    release = "2.340.0"
    develop = "2.340.0.11109"
    registry.reserve("old", tmp_path, release)
    registry.publish("old", endpoint="old", process="old")
    pending = registry.reserve("develop", tmp_path, develop)
    registry.reserve("master", tmp_path, release)
    expected = "old"
    for event in events:
        if event == "master":
            expected = "master"
            assert registry.publish("master", endpoint="master", process="master")["generation"] == expected
        elif event == "reserve":
            retried = registry.reserve("develop", tmp_path, develop, for_update=True)
            assert retried["epoch"] > pending["epoch"]
            assert not retried["ready"]
        elif event == "publish":
            expected = "develop"
            assert registry.publish("develop", endpoint="develop", process="develop")["generation"] == expected
        else:
            assert registry.reserve(expected, tmp_path, develop if expected == "develop" else release)["generation"] == expected
        current = registry.current()
        assert current is not None and current["generation"] == expected


@pytest.mark.parametrize(
    "order",
    [
        order
        for order in itertools.permutations(("exit", "cleanup", "discovery"))
        if order.index("exit") < order.index("cleanup")
    ],
)
def test_same_generation_discovery_keeps_live_owner_and_survives_late_cleanup(
    order: tuple[str, ...], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = GenerationRegistry(tmp_path)
    first: service_types.GenerationTarget = {"generation": "A", "process": "100:1", "endpoint": "first"}
    second: service_types.GenerationTarget = {"generation": "A", "process": "200:2", "endpoint": "second"}
    live = {first["process"], second["process"]}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", live.__contains__)
    ready = tmp_path / "A.json"
    registry.reserve("A", tmp_path, _VERSION)
    registry.write_ready(first)
    expected = first
    for event in order:
        if event == "exit":
            live.remove(first["process"])
        elif event == "cleanup":
            registry.remove_ready("A", first["process"])
        elif first["process"] in live:
            with pytest.raises(ValueError, match="同じ世代の管理サービスが既に稼働"):
                registry.write_ready(second)
        else:
            registry.write_ready(second)
            expected = second
        if expected is first and event == "cleanup":
            assert not ready.exists()
        else:
            assert json.loads(ready.read_text(encoding="utf-8")) == expected


_DUPLICATE_EXITS = {"graceful": ("withdraw", "cleanup", "exit"), "killed": ("exit",)}


@pytest.mark.parametrize(
    ("ending", "attempt"),
    [(ending, attempt) for ending, steps in _DUPLICATE_EXITS.items() for attempt in range(len(steps) + 1)],
)
def test_resident_reclaims_same_generation_only_after_duplicate_exits(
    ending: str, attempt: int, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ世代の後発が生存する先発を上書きした後、先発の取り戻しを後発の終了処理の各区切りへ入れる。  pyfltr: allow-comment

    取り戻しは後発の生存中には記録を変えず、後発の遅れた終了処理は取り戻した記録を消さず、最後の点検で先発が受付先に戻る。
    """
    registry = GenerationRegistry(tmp_path)
    resident = {"generation": "A", "process": "100:1", "endpoint": "resident", "server_instance": "resident"}
    duplicate: service_types.GenerationTarget = {"generation": "A", "process": "200:2", "endpoint": "duplicate"}
    live = {resident["process"]}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", live.__contains__)
    monkeypatch.setattr(service_transport, "process_alive", live.__contains__)
    ready = tmp_path / "A.json"
    coordinator = ServiceCoordinator(
        {**registry.reserve("A", tmp_path, _VERSION), **resident},
        tmp_path,
        service_context.ServiceManagers(state_root=tmp_path),
        Mock(activate=AsyncMock()),
        Mock(),
    )
    coordinator.record_discovery()

    async def scenario() -> None:
        await coordinator.publish()
        # pyfltr: allow-comment 後発は先発を生存と判定できずに上書きする（2026-12-09の観測）。
        live.symmetric_difference_update({resident["process"], duplicate["process"]})
        registry.write_ready(duplicate)
        registry.publish("A", endpoint=duplicate["endpoint"], process=duplicate["process"])
        live.add(resident["process"])
        steps = _DUPLICATE_EXITS[ending]
        for index, step in enumerate((*steps[:attempt], "reclaim", *steps[attempt:])):
            if step == "reclaim":
                accepted = await coordinator.tick()
                assert accepted == (duplicate["process"] not in live), (index, step)
            elif step == "withdraw":
                registry.withdraw_idle(duplicate, tmp_path)
            elif step == "cleanup":
                registry.remove_ready("A", duplicate["process"])
            else:
                live.remove(duplicate["process"])
            if duplicate["process"] in live:
                current = registry.current()
                assert current is not None and current["process"] == duplicate["process"], (index, step)
        assert await coordinator.tick()
        current = registry.current()
        assert current is not None
        assert (current["process"], current["endpoint"], current["ready"]) == (resident["process"], "resident", True)
        assert json.loads(ready.read_text(encoding="utf-8"))["process"] == resident["process"]

    asyncio.run(scenario())


_AFTER_EXIT = ("restore", "cleanup", "retire")
_OLDER_RESTORES = [(order, attempt) for order in itertools.permutations(_AFTER_EXIT) for attempt in range(len(_AFTER_EXIT) + 2)]


@pytest.mark.parametrize(("order", "attempt"), _OLDER_RESTORES)
def test_resident_reclaims_from_older_generation_in_every_order(
    order: tuple[str, ...], attempt: int, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """後発の終了後に旧版の世代が受付を戻す順序と、後発の後処理・常駐の点検の全ての合流。  pyfltr: allow-comment

    後発の生存中は受付を変えず、最後の点検で常駐が自分の世代を受付先へ戻し、後発の遅れた退役・後処理はそれを消さない。
    """
    registry = GenerationRegistry(tmp_path)
    resident = {"generation": "A", "process": "100:1", "endpoint": "resident", "server_instance": "resident"}
    duplicate: service_types.GenerationTarget = {"generation": "A", "process": "200:2", "endpoint": "duplicate"}
    older = "300:3"
    live = {resident["process"]}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", live.__contains__)
    monkeypatch.setattr(service_transport, "process_alive", live.__contains__)
    registry.reserve("O", tmp_path, "0.9.0")
    registry.publish("O", endpoint="older", process=older)
    coordinator = ServiceCoordinator(
        {**registry.reserve("A", tmp_path, _VERSION), **resident},
        tmp_path,
        service_context.ServiceManagers(state_root=tmp_path),
        Mock(activate=AsyncMock()),
        Mock(),
    )
    coordinator.record_discovery()

    async def scenario() -> None:
        await coordinator.publish()
        assert await coordinator.tick()
        live.update({older, duplicate["process"]})
        live.discard(resident["process"])
        registry.write_ready(duplicate)
        registry.publish("A", endpoint=duplicate["endpoint"], process=duplicate["process"])
        live.add(resident["process"])
        for index, step in enumerate((*("exit", *order)[:attempt], "reclaim", *("exit", *order)[attempt:])):
            if step == "reclaim":
                await coordinator.tick()
            elif step == "exit":
                live.remove(duplicate["process"])
            elif step == "restore":
                registry.restore()
            elif step == "cleanup":
                registry.remove_ready("A", duplicate["process"])
            else:
                registry.retire("A", duplicate["process"])
            current = registry.current()
            assert current is not None, (index, step)
            if duplicate["process"] in live:
                assert current["process"] == duplicate["process"], (index, step)
            else:
                assert current["process"] in (resident["process"], older, duplicate["process"]), (index, step)
        assert await coordinator.tick()
        current = registry.current()
        assert current is not None
        assert (current["generation"], current["process"], current["ready"]) == ("A", resident["process"], True)
        assert not current.get("retired")
        assert json.loads((tmp_path / "A.json").read_text(encoding="utf-8"))["process"] == resident["process"]

    asyncio.run(scenario())


def test_cancel_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(service_transport, "disconnect", lambda peer: None)
    monkeypatch.setattr(service_transport, "send", lambda peer, message: None)
    deadline_type = service_forward_link.service_forward_delivery.DeliveryDeadline
    monkeypatch.setattr(deadline_type, "start", lambda self: None)
    monkeypatch.setattr(deadline_type, "requires_fallback", lambda self: True)
    if _MUTANT == "ignore-cancel":
        interleaving_mutants.replace(
            monkeypatch,
            service_forward_link.Forwarder,
            "_forget_request",
            _MUTANT,
            lambda original: lambda *args, **kwargs: None,
        )
    count = 0
    for reply in [(), ("reply",)]:
        for order in itertools.permutations(("cancel", "other", "redirect", "expire", "eof", *reply)):
            if order.index("cancel") < order.index("eof"):
                with monkeypatch.context() as patch:
                    _cancel_order(tmp_path, order, patch)
                count += 1
    assert count == 420


def _cancel_order(tmp_path, order, patch):
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, tmp_path))
    os.close(bridge._stdin)
    bridge._stdin, writer = os.pipe()
    os.close(writer)
    outputs = []
    patch.setattr(bridge, "output", outputs.append)
    patch.setattr(bridge, "target", object())
    peer = SimpleNamespace(poll=lambda timeout: True)
    bridge.peer = peer
    bridge._send({"method": "tools/call", "id": 1, "params": {"name": "send_message", "arguments": {}}})
    bridge._send({"method": "ping", "id": 2})
    deadline = bridge.delivery_deadlines[1]
    steps = iter(order)
    waiting = threading.Event()
    wait = bridge.condition.wait

    def observe_wait(timeout=None):
        waiting.set()
        return wait(timeout)

    patch.setattr(bridge.condition, "wait", observe_wait)

    def receive(_peer):
        for step in steps:
            if step == "cancel":
                bridge._send({"method": "notifications/cancelled", "params": {"requestId": 1}})
                assert 1 not in bridge.pending, f"性質9: 取り消し後も応答待ち {order}"
            elif step == "expire":
                bridge._expire_delivery(1, deadline)
            elif step == "eof":
                bridge.reader.start()
                if bridge.pending:
                    assert waiting.wait(3), order
            elif step == "redirect":
                return service_wire.redirect({"generation": "next"})
            elif step == "other":
                return {"id": 2, "result": {}}
            else:
                return {"id": 1, "result": {}}
        raise EOFError

    patch.setattr(service_transport, "receive", receive)
    try:
        with contextlib.suppress(EOFError):
            bridge.receive(peer)
        # pyfltr: allow-comment 切替で受信が先に終わっても、入力側と発火済みのタイマーは進む。
        while True:
            try:
                receive(peer)
            except EOFError:
                break
        bridge.reader.join(3)
        assert bridge.input_closed and bridge.failure is None, order
        assert [msg for msg in outputs if msg["id"] == 2] == [{"id": 2, "result": {}}], order
        before_cancel = order[: order.index("cancel")]
        expired = "expire" in before_cancel and "redirect" not in before_cancel[: before_cancel.index("expire")]
        assert sum(msg["id"] == 1 for msg in outputs) == int(expired or "reply" in before_cancel), order
        assert not bridge.pending and not bridge.delivery_deadlines, order
    finally:
        bridge.close()
