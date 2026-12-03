import pathlib
import time
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import wait_run
from agent_toolkit._common.atomic_file import atomic_write


def test_delivered_children_reuses_unchanged_runs_and_observes_atomic_replacement(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "run.json"
    published = wait_run.RunningRun(run_id="run", targets=["child"]).publish("output", 0, "stdout", result_turns={"child": 2})
    atomic_write(path, published.model_dump_json())
    reads: list[pathlib.Path] = []
    read_run = wait_run.read_run

    def observed_read(candidate: pathlib.Path) -> wait_run.WaitRun | None:
        reads.append(candidate)
        return read_run(candidate)

    monkeypatch.setattr(wait_run, "read_run", observed_read)
    monkeypatch.setattr(wait_run, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 3_000_000_000))
    assert wait_run.delivered_children(tmp_path, {"child": 2}) == set()
    assert wait_run.delivered_children(tmp_path, {"child": 2}) == set()
    assert reads == [path]

    atomic_write(path, published.deliver(continuable=False).model_dump_json())
    assert wait_run.delivered_children(tmp_path, {"child": 1}) == set()
    assert wait_run.delivered_children(tmp_path, {"child": 2}) == {"child"}
    assert reads == [path, path]

    path.unlink()
    assert wait_run.delivered_children(tmp_path, {"child": 2}) == set()
    assert reads == [path, path]
