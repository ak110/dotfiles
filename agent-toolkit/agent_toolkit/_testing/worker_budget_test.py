import pytest

from agent_toolkit._common import short_pytest
from agent_toolkit._testing import worker_budget


@pytest.mark.parametrize(
    ("environ", "cpus", "slots", "expected"),
    [
        ({}, 6, 2, 1),
        ({}, 6, 1, 3),
        ({}, 16, 2, 6),
        ({}, 2, 2, 1),
        ({}, None, 2, 1),
        ({"GITHUB_ACTIONS": "true"}, 4, 2, None),
    ],
)
def test_worker_limit_leaves_reserved_cpus_and_splits_by_slots(
    environ: dict[str, str], cpus: int | None, slots: int, expected: int | None
) -> None:
    assert worker_budget.worker_limit(environ, cpus, slots) == expected


def test_worker_limit_reserves_the_short_pytest_slot() -> None:
    cpus = 32
    reserved = worker_budget.RESERVED_CPUS + short_pytest.MAX_CPUS
    assert worker_budget.worker_limit({}, cpus, 1) == cpus - reserved


@pytest.mark.parametrize(("cpus", "expected"), [(12, 2), (8, 1), (32, 7)])
def test_browser_workers_count_the_processes_each_one_runs(cpus: int, expected: int) -> None:
    assert worker_budget.worker_limit({}, cpus, 2, browser=True) == expected
    assert worker_budget.worker_limit({"GITHUB_ACTIONS": "true"}, cpus, 2, browser=True) is None


@pytest.mark.parametrize(
    ("load", "browser", "expected"),
    [
        ((8.9, 12), False, 4),
        ((9.0, 12), False, 2),
        ((6.0, 8), False, 2),
        ((12.0, 12), False, 2),
        ((60.0, 12), True, 2),
        (None, False, 4),
    ],
)
def test_workers_are_halved_once_while_the_host_lacks_cpu(load: tuple[float, int] | None, browser: bool, expected: int) -> None:
    assert worker_budget.worker_limit({}, 12, 2, browser=browser, load=load) == expected


@pytest.mark.parametrize(("platform", "expected"), [("linux", 2), ("darwin", 4)])
def test_host_limit_follows_the_load_where_starts_are_held(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: int
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(worker_budget.admission.sys, "platform", platform)
    monkeypatch.setattr(worker_budget.os, "cpu_count", lambda: 12)
    monkeypatch.setattr(worker_budget.execution_slot, "slot_count", lambda: 2)
    monkeypatch.setattr(worker_budget.status_resources, "load_pressure", lambda: (99.0, 12))
    assert worker_budget.host_worker_limit() == expected
