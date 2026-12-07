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
    """少数の試験専用の枠は共有実行枠と同時に動くため、その最大CPUを共有実行枠の配分から除く。  pyfltr: allow-comment"""
    cpus = 32
    reserved = worker_budget.RESERVED_CPUS + short_pytest.MAX_CPUS
    assert worker_budget.worker_limit({}, cpus, 1) == cpus - reserved
