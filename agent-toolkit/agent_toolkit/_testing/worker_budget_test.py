import pytest

from agent_toolkit._testing import worker_budget


@pytest.mark.parametrize(
    ("environ", "cpus", "slots", "expected"),
    [
        ({}, 6, 2, 2),
        ({}, 6, 1, 4),
        ({}, 16, 2, 7),
        ({}, 2, 2, 1),
        ({}, None, 2, 1),
        ({"GITHUB_ACTIONS": "true"}, 4, 2, None),
    ],
)
def test_worker_limit_leaves_reserved_cpus_and_splits_by_slots(
    environ: dict[str, str], cpus: int | None, slots: int, expected: int | None
) -> None:
    assert worker_budget.worker_limit(environ, cpus, slots) == expected
