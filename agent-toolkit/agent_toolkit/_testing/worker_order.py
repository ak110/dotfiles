"""xdistの`worksteal`は、集めた順の試験を各ワーカーへ続きのまとまりで配り、手の空いたワーカーへはまとまりの後ろから回す。
まとまりの途中にある長い試験は、ほかの試験が尽きてから始まり、最後にその1件だけを待つことになる。
pyfltr: allow-comment(外部制約)
"""

from collections.abc import Mapping, Sequence

import pytest

from agent_toolkit._common import short_pytest

_LONG_SECONDS = 5.0


def long_first(nodeids: Sequence[str], seconds: Mapping[str, float], workers: int) -> list[int]:
    found = (index for index, nodeid in enumerate(nodeids) if seconds.get(nodeid, 0.0) >= _LONG_SECONDS)
    longest = sorted(found, key=lambda index: -seconds[nodeids[index]])[: len(nodeids) // workers * workers]
    placed = set(longest)
    rest = [index for index in range(len(nodeids)) if index not in placed]
    order: list[int] = []
    for worker in range(workers):
        size = (len(nodeids) - len(order)) // (workers - worker)
        head = longest[worker::workers]
        order += head + rest[: size - len(head)]
        del rest[: size - len(head)]
    return order


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (worker := getattr(config, "workerinput", None)) is None:
        return
    order = long_first([item.nodeid for item in items], short_pytest.recorded_durations(), worker["workercount"])
    items[:] = [items[index] for index in order]
