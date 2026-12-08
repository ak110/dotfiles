import os
import pathlib
import threading
import time

import pytest
from pyfltr.command import execution_slot

from agent_toolkit._common import short_pytest


@pytest.fixture(name="project")
def _project(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    for name in [name for name in os.environ if name.endswith(("_INTERLEAVINGS", "_INTERLEAVINGS_MUTANT"))]:
        monkeypatch.delenv(name)
    for name in ("a_test.py", "b_test.py", "slow_test.py"):
        (tmp_path / name).write_text("def test_sample():\n    pass\n", encoding="utf-8")
    (tmp_path / "package").mkdir()
    monkeypatch.setattr(
        short_pytest,
        "_recorded_durations",
        lambda: {"slow_test.py::test_slow[1]": 20.0, "slow_test.py::test_slow[2]": 15.0, "a_test.py::test_sample": 10.0},
    )
    return tmp_path


@pytest.mark.parametrize(
    ("targets", "expected"),
    [
        (["a_test.py::test_sample"], True),
        (["a_test.py", "b_test.py"], True),
        (["a_test.py::test_sample"] * 5, False),  # 記録の合計が50秒で上限を超える  pyfltr: allow-comment
        (["b_test.py"] * 5, True),
        (["b_test.py"] * 6, False),
        ([], False),
        (["package"], False),
        (["missing_test.py"], False),
        (["a_test.py::"], False),
        (["slow_test.py"], False),
        (["slow_test.py::test_slow[1]"], True),
        (["slow_test.py::test_slow"], False),
    ],
)
def test_targets_are_short_limits_count_and_recorded_duration(
    project: pathlib.Path, targets: list[str], expected: bool
) -> None:
    assert short_pytest.targets_are_short(targets, project, project) is expected


@pytest.mark.parametrize("name", ["AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "AGENT_TOOLKIT_LANE_ALLOCATION_INTERLEAVINGS_MUTANT"])
def test_targets_are_not_short_while_an_exhaustive_check_is_requested(
    project: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "all")
    assert not short_pytest.targets_are_short(["b_test.py"], project, project)


def test_targets_are_resolved_against_the_root_of_the_recorded_node_ids(project: pathlib.Path) -> None:
    nested = project / "nested"
    nested.mkdir()
    assert short_pytest.targets_are_short(["../a_test.py::test_sample"], nested, project)
    assert not short_pytest.targets_are_short(["../slow_test.py"], nested, project)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["pytest", "a_test.py"], ["a_test.py"]),
        (["uv", "run", "--frozen", "pytest", "-q", "a_test.py"], ["-q", "a_test.py"]),
        ([".venv/bin/pytest", "a_test.py"], ["a_test.py"]),
        (["python", "-m", "pytest", "a_test.py"], ["a_test.py"]),
        (["uv", "run", "--with", "pytest", "python", "script.py"], None),
        (["pyfltr", "run", "a_test.py"], None),
        (["tool", "--config", "pytest.ini", "a_test.py"], None),
        (["C:\\venv\\Scripts\\pytest.exe", "a_test.py"], ["a_test.py"]),
    ],
)
def test_pytest_arguments_find_the_pytest_launch(argv: list[str], expected: list[str] | None) -> None:
    assert short_pytest.pytest_arguments(argv) == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["-q", "-n", "0", "--timeout", "60", "a_test.py::test_sample"], True),
        (["-n0", "-x", "a_test.py", "b_test.py"], True),
        (["-n", "2", "a_test.py"], False),
        (["-nauto", "a_test.py"], False),
        (["--numprocesses=1", "a_test.py"], False),
        (["-o", "addopts=", "a_test.py"], False),
        (["-m", "browser", "b_test.py"], False),
        (["-mbrowser", "b_test.py"], False),
        (["--test-shard=1/2", "b_test.py"], False),
        (["-p", "other_plugin", "b_test.py"], False),
        (["-p", "no:cacheprovider", "b_test.py"], True),
        (["-pno:cacheprovider", "-p", "no:randomly", "b_test.py"], True),
        (["-p", "no:agent_toolkit._testing.pytest_plugin", "b_test.py"], False),
        (["-p", "no:dotfiles-xdist-stop", "b_test.py"], False),
        (["-pno:xdist", "b_test.py"], False),
        (["-p", "no:timeout", "b_test.py"], False),
        (["-p", "no:", "b_test.py"], False),
        (["b_test.py", "-p"], False),
        (["--unknown-value", "x", "b_test.py"], False),
        (["package"], False),
        ([], False),
    ],
)
def test_arguments_are_short_is_conservative(project: pathlib.Path, arguments: list[str], expected: bool) -> None:
    assert short_pytest.arguments_are_short(arguments, project) is expected


@pytest.mark.parametrize(
    ("inherited", "short", "expected"),
    [
        (None, True, True),
        (None, False, False),
        ("shared", True, False),
        ("short", False, True),
    ],
)
def test_inherited_slot_wins_over_own_judgment(
    monkeypatch: pytest.MonkeyPatch, inherited: str | None, short: bool, expected: bool
) -> None:
    directories = {"shared": short_pytest.execution_slot.default_lock_dir(), "short": short_pytest.lock_dir()}
    monkeypatch.setattr(short_pytest, "ancestor_slot_directory", lambda: directories.get(inherited or ""))
    assert short_pytest.uses_short_slot(short) is expected


def test_hold_uses_one_dedicated_slot_and_restores_the_slot_count(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = {}

    def hold(**kwargs: object):
        observed.update(kwargs, slots=short_pytest.os.environ.get(short_pytest.execution_slot.SLOTS_ENV))
        return short_pytest.contextlib.nullcontext()

    monkeypatch.setenv(short_pytest.execution_slot.SLOTS_ENV, "2")
    monkeypatch.setattr(short_pytest.execution_slot, "hold", hold)
    with short_pytest.hold(label="pytest"):
        assert short_pytest.os.environ[short_pytest.execution_slot.SLOTS_ENV] == "2"
    assert observed == {
        "lock_dir": short_pytest.lock_dir(),
        "label": "pytest",
        "should_abort": None,
        "on_wait": None,
        "on_wait_interval": None,
        "priority": False,
        "slots": "1",
    }


def test_launch_mark_is_read_once_and_not_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(short_pytest.LAUNCH_ENV, "1")
    assert short_pytest.take_launch_mark()
    assert short_pytest.LAUNCH_ENV not in short_pytest.os.environ
    assert not short_pytest.take_launch_mark()


def test_priority_request_takes_the_filled_short_slot_before_an_earlier_normal_waiter(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """専用の枠を埋めて通常の要求を待たせた後の優先の要求が先に枠を取り、保持者は中断されない。  pyfltr: allow-comment"""
    monkeypatch.setattr(short_pytest, "lock_dir", lambda: tmp_path / "locks")
    order: list[str] = []
    release = threading.Event()
    holding = threading.Event()

    def holder() -> None:
        with short_pytest.hold(label="holder"):
            holding.set()
            release.wait(10)
            order.append("holder-done")

    def waiter(name: str, priority: bool) -> None:
        with short_pytest.hold(label=name, priority=priority):
            order.append(name)

    threads = [threading.Thread(target=holder)]
    threads[0].start()
    assert holding.wait(10)
    for name, priority in (("normal", False), ("ci-fix", True)):
        thread = threading.Thread(target=waiter, args=(name, priority))
        thread.start()
        threads.append(thread)
        _wait_for_waiters(tmp_path / "locks", len(threads) - 1)
    release.set()
    for thread in threads:
        thread.join(10)
    assert order == ["holder-done", "ci-fix", "normal"]


def _wait_for_waiters(directory: pathlib.Path, count: int) -> None:
    deadline = time.monotonic() + 10
    while execution_slot.waiter_count(directory) < count:
        assert time.monotonic() < deadline
        time.sleep(0.01)
