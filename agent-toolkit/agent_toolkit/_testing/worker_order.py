"""xdistの`worksteal`は、集めた順の試験を各ワーカーへ続きのまとまりで配り、手の空いたワーカーへはまとまりの後ろから回す。
まとまりの途中にある長い試験は、ほかの試験が尽きてから始まり、最後にその1件だけを待つことになる。
pyfltr: allow-comment(外部制約)
"""

import json
import pathlib
import sys
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

_RECORD = pathlib.Path(__file__).with_name("test_durations.json")
_WORKER_INPUT = "test_long_seconds"


def long_first(nodeids: Sequence[str], seconds: Mapping[str, float], workers: int) -> list[int]:
    found = (index for index, nodeid in enumerate(nodeids) if nodeid in seconds)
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


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    # ワーカーごとに読むと、収集の間に記録が変わった時に並びが食い違い、xdistが全部の試験を止める。
    # pyfltr: allow-comment(外部制約)
    record = json.loads(_RECORD.read_text(encoding="utf-8"))
    if sys.platform == "win32":
        seconds = record["windows"]
    else:
        seconds = {key: value for key, value in record["short"].items() if value >= 5.0}
        seconds.update(record["linux_extra"])
    node.workerinput[_WORKER_INPUT] = seconds


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (worker := getattr(config, "workerinput", None)) is None:
        return
    order = long_first([item.nodeid for item in items], worker[_WORKER_INPUT], worker["workercount"])
    items[:] = [items[index] for index in order]
