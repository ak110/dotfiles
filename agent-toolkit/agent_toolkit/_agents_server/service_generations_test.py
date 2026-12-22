"""連続・同時準備で、遅れてreadyになった旧世代が受付先を戻さない。"""

import itertools
import pathlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index


def test_three_generations_publish_in_reverse_order(tmp_path: pathlib.Path) -> None:
    registry = GenerationRegistry(tmp_path)
    reserved = [registry.reserve(f"generation-{number}", tmp_path / str(number), f"1.0.{number}") for number in range(3)]
    assert [item["epoch"] for item in reserved] == [1, 2, 3]
    for number in (2, 0, 1):
        accepted = registry.publish(f"generation-{number}", endpoint=f"endpoint-{number}", process=f"process-{number}")
        assert accepted["generation"] == "generation-2"
    assert registry.reserve("generation-0", tmp_path, "1.0.0")["generation"] == "generation-2"
    assert registry.reserve("unknown-older", tmp_path, "0.9.0")["generation"] == "generation-2"


def test_same_generation_startup_requests_join(tmp_path: pathlib.Path) -> None:
    def reserve(_index: int) -> service_types.GenerationEntry:
        return GenerationRegistry(tmp_path).reserve("same-version", tmp_path, "1.0.0")

    with ThreadPoolExecutor(max_workers=4) as workers:
        values = list(workers.map(reserve, range(8)))
    assert {value["epoch"] for value in values} == {1}
    assert GenerationRegistry(tmp_path).current() is None
    assert GenerationRegistry(tmp_path / "isolated").current() is None


@pytest.mark.parametrize("published", [False, True])
def test_live_generation_keeps_its_ready_record_and_publication(tmp_path, monkeypatch, published):
    registry = GenerationRegistry(tmp_path)
    registry.reserve("same", tmp_path, "1.0.0")
    active: service_types.GenerationTarget = {"generation": "same", "process": "100:10", "endpoint": "active"}
    extra: service_types.GenerationTarget = {**active, "process": "101:20", "endpoint": "extra"}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", lambda process: process == active["process"])
    registry.write_ready(active)
    if published:
        registry.publish("same", process=active["process"], endpoint=active["endpoint"])
    baseline = registry.current()
    ready = tmp_path / "same.json"
    before = ready.read_bytes()

    with pytest.raises(ValueError, match="既に稼働"):
        registry.write_ready(extra)
    with pytest.raises(ValueError, match="既に稼働"):
        registry.publish("same", process=extra["process"], endpoint=extra["endpoint"])
    registry.remove_ready("same", extra["process"])
    registry.retire("same", extra["process"])

    assert ready.read_bytes() == before
    assert registry.current() == baseline


def test_stopped_generation_may_be_replaced_but_cannot_remove_successors_ready_file(tmp_path):
    registry = GenerationRegistry(tmp_path)
    registry.reserve("same", tmp_path, "1.0.0")
    old: service_types.GenerationTarget = {"generation": "same", "process": "old", "endpoint": "previous"}
    successor: service_types.GenerationTarget = {**old, "process": "next", "endpoint": "successor"}
    registry.write_ready(old)
    registry.publish("same", process=old["process"], endpoint=old["endpoint"])

    registry.write_ready(successor)
    published = registry.publish("same", process=successor["process"], endpoint=successor["endpoint"])
    registry.remove_ready("same", old["process"])
    ready = tmp_path / "same.json"
    assert ready.is_file() and registry.current() == published
    registry.remove_ready("same", successor["process"])

    assert not ready.exists()


@pytest.mark.parametrize("already_retired", [False, True])
def test_retirement_sweep_keeps_another_live_startups_ready_file(tmp_path, monkeypatch, already_retired):
    registry = _published(tmp_path)
    registry.reserve("later", tmp_path / "later", "1.0.2")
    registry.publish("later", endpoint="later", process="later")
    if already_retired:
        (tmp_path / "old").mkdir()
        registry.retire("old", "old")
        (tmp_path / "old").rmdir()
    successor: service_types.GenerationTarget = {"generation": "old", "process": "101:20", "endpoint": "successor"}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", lambda process: process == "101:20")
    registry.write_ready(successor)
    ready = tmp_path / "old.json"
    before = ready.read_bytes()

    registry.retire("old", "old")
    registry.retire("new", "new")

    assert ready.read_bytes() == before
    assert (registry.current() or {})["generation"] == "later"
    assert bool(registry.generations()["old"].get("retired")) is already_retired
    assert registry.retired("new", "new")


def test_failed_preparation_leaves_accepting_generation(tmp_path: pathlib.Path) -> None:
    registry = GenerationRegistry(tmp_path)
    registry.reserve("initial", tmp_path, "1.0.0")
    registry.publish("initial", endpoint="initial", process="initial")
    registry.reserve("not-ready", tmp_path, "1.0.1")
    current = registry.current()
    assert current is not None and current["generation"] == "initial"


@pytest.mark.parametrize("order", ["before", "after"])
def test_update_reorders_only_the_pending_candidate_and_never_retires_current(tmp_path: pathlib.Path, order: str) -> None:
    registry = GenerationRegistry(tmp_path)
    pending = registry.reserve("develop", tmp_path / "develop", "2.340.0.11109")
    registry.reserve("master", tmp_path / "master", "2.340.0")
    first = registry.publish("master", endpoint="master", process="master")
    if order == "before":
        assert registry.reserve("develop", tmp_path / "develop", pending["version"]) == first
    candidate = registry.reserve("develop", tmp_path / "develop", pending["version"], for_update=True)
    assert candidate["epoch"] > first["epoch"] > pending["epoch"]
    assert registry.current() == first
    if order == "after":
        assert registry.reserve("master", tmp_path / "master", first["version"]) == first
    accepted = registry.publish("develop", endpoint="develop", process="develop")
    assert accepted["generation"] == "develop"
    assert registry.reserve("master", tmp_path / "master", first["version"]) == accepted
    with pytest.raises(ValueError, match="古い版"):
        registry.reserve("master", tmp_path / "master", first["version"], for_update=True)


def _published(tmp_path: pathlib.Path) -> GenerationRegistry:
    registry = GenerationRegistry(tmp_path)
    for name, version in (("old", "1.0.0"), ("new", "1.0.1")):
        registry.reserve(name, tmp_path / name, version)
        registry.publish(name, endpoint=name, process=name)
    return registry


def test_restore_returns_acceptance_to_live_generation_after_published_one_exited(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公開後に終了した世代を受付先に残さず、生存する世代を、全世代が新しい受付先と観測できる順序で戻す。

    2026-11-18、起動確認の終了とともに終了した新世代を受付先が指し続け、旧世代の会話の保存と送達が失敗した。
    """
    registry = _published(tmp_path)
    exited = registry.current()
    assert exited is not None
    monkeypatch.setattr(service_transport, "process_alive", lambda identity: identity != "new")
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "old"
    assert registry.current() == restored

    assert restored["epoch"] >= exited["epoch"]
    assert "cause=publish" in (tmp_path / "new.stderr.log").read_text(encoding="utf-8")
    events = (tmp_path / "old.stderr.log").read_text(encoding="utf-8").splitlines()
    assert len(events) == 2
    assert "cause=restore_after_exit" in events[-1]
    assert f"old=new/new/{exited['epoch']} new=old/old/{restored['epoch']}" in events[-1]
    assert registry.restore() == restored
    assert (tmp_path / "old.stderr.log").read_text(encoding="utf-8").splitlines() == events

    relaunched = registry.reserve("new", tmp_path / "new", "1.0.1")
    assert relaunched["generation"] == "new" and not relaunched["ready"]
    assert registry.publish("new", endpoint="new", process="relaunched")["generation"] == "new"


def test_restore_returns_acceptance_to_newest_of_several_live_generations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = GenerationRegistry(tmp_path)
    for name, version in (("oldest", "1.0.0"), ("middle", "1.0.1"), ("exited", "1.0.2")):
        registry.reserve(name, tmp_path / name, version)
        registry.publish(name, endpoint=name, process=name)
    monkeypatch.setattr(service_transport, "process_alive", lambda identity: identity != "exited")
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "middle"


def test_restore_keeps_newer_candidate_ahead_of_exited_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _published(tmp_path)
    registry.reserve("next", tmp_path / "next", "1.0.2")
    monkeypatch.setattr(service_transport, "process_alive", lambda identity: identity != "new")
    registry.restore()
    assert registry.publish("next", endpoint="next", process="next")["generation"] == "next"
    # 終了した世代の配布物から接続しても、公開済みの後継世代を受付先から外さない。
    assert registry.reserve("new", tmp_path / "new", "1.0.1")["generation"] == "next"
    assert registry.publish("new", endpoint="new", process="relaunched")["generation"] == "next"


@pytest.mark.parametrize("alive", [{"old", "new"}, set()], ids=["current-alive", "no-survivor"])
def test_restore_keeps_acceptance_without_exited_current_or_survivor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, alive: set[str]
) -> None:
    registry = _published(tmp_path)
    before = registry.generations()
    monkeypatch.setattr(service_transport, "process_alive", lambda identity: identity in alive)
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "new"
    assert registry.generations() == before


def test_acceptance_never_returns_to_generation_that_closed_its_endpoint(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接続口を閉じた旧世代を、どの順序でも受付先にしない。  pyfltr: allow-comment

    旧世代の終了処理と、新世代の終了・受付の復元・再起動の全ての合流を試す。

    2026-12-23、CIで旧世代が接続口を閉じた後、退役を記録する前に新世代が終了し、再接続が失敗した。
    """
    old_steps = ("begin_stop", "close", "retire", "exit_old")
    new_steps = ("exit_new", "restore", "relaunch")
    total = len(old_steps) + len(new_steps)
    kept_serving = 0
    for number, positions in enumerate(itertools.combinations(range(total), len(old_steps))):
        old, new = iter(old_steps), iter(new_steps)
        order = [next(old) if index in positions else next(new) for index in range(total)]
        directory = tmp_path / str(number)
        registry = _published(directory)
        alive = {"old", "new"}
        monkeypatch.setattr(service_transport, "process_alive", alive.__contains__)
        monkeypatch.setattr(agents_generation_index, "generation_process_alive", alive.__contains__)
        stopping = closed = False
        for step in order:
            if step == "begin_stop":
                stopping = registry.begin_stop("old", "old")
                kept_serving += not stopping
            elif step == "exit_new":
                alive.remove("new")
            elif step == "restore":
                registry.restore()
            elif step == "relaunch":
                alive.add("relaunched")
                registry.reserve("new", directory / "new", "1.0.1")
                registry.restore()
                accepted = registry.publish("new", endpoint="new", process="relaunched")
                assert accepted["process"] == "relaunched", order
            elif not stopping:
                continue
            elif step == "close":
                closed = True
            elif step == "retire":
                registry.retire("old", "old")
            else:
                alive.remove("old")
            current = registry.current()
            assert current is not None and not (closed and current["process"] == "old"), order
    # pyfltr: allow-comment 復元が先に旧世代を受付先へ戻した順序では、旧世代は終了を始めずに受付を続ける。
    assert kept_serving > 0
