import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._agents_server import child_io, load_breakdown, service_load

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="子の`/proc/<pid>/io`はLinuxだけにある")

_CHILD = """
import os, subprocess, sys
source = os.open("/dev/zero", os.O_RDONLY)
sink = os.open("/dev/null", os.O_WRONLY)
for _ in range(3000):
    os.read(source, 1)
for _ in range(2000):
    os.write(sink, b"x")
print("ready", flush=True)
sys.stdin.readline()
"""


def _drain(sampler: child_io.ChildSampler) -> list[tuple[str, int, int]]:
    return list(sampler.poll())


def test_ended_child_explains_the_transfer_the_parent_inherits() -> None:
    sampler = child_io.ChildSampler()
    assert _drain(sampler) == []
    child_io.take_started_sites()
    counters = service_load._LinuxThreadIO()
    own, whole, _ = counters()
    before = (whole[0] - own[0], whole[1] - own[1])
    with subprocess.Popen([sys.executable, "-c", _CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdin is not None and child.stdout is not None
        assert child.stdout.readline() == b"ready\n"
        assert _drain(sampler) == []
        name = pathlib.Path(f"/proc/{child.pid}/comm").read_text(encoding="utf-8").strip()
        child.stdin.write(b"\n")
    own, whole, _ = counters()
    inherited = (whole[0] - own[0] - before[0], whole[1] - own[1] - before[1])

    (site,) = child_io.take_started_sites()
    ended = [row for row in _drain(sampler) if row[0] == f"{name}<{site}>"]

    assert len(ended) == 1
    assert ended[0][1] >= 3000 and ended[0][2] >= 2000
    # 控えの後から終了までの分だけが、説明できない残りになる。  pyfltr: allow-comment
    assert 0 <= inherited[0] - ended[0][1] < 200
    assert 0 <= inherited[1] - ended[0][2] < 50
    assert _drain(sampler) == []


def test_idle_polls_read_only_each_live_child(tmp_path: pathlib.Path) -> None:
    task = tmp_path / "self/task/1"
    task.mkdir(parents=True)
    (task / "children").write_text("42 ", encoding="utf-8")
    process = tmp_path / "42"
    process.mkdir()
    (process / "io").write_text("syscr: 5\nsyscw: 6\n", encoding="utf-8")
    (process / "comm").write_text("claude\n", encoding="utf-8")
    (process / "cmdline").write_bytes(b"node\0/opt/claude\0--print\0x\0")
    child_io._launches.append(([b"claude", b"--print", b"x"], "a:start"))
    sampler = child_io.ChildSampler(tmp_path)
    assert _drain(sampler) == []
    (task / "children").write_text("42 43 ", encoding="utf-8")
    assert _drain(sampler) == []
    (process / "io").write_text("syscr: 9\nsyscw: 8\n", encoding="utf-8")
    assert _drain(sampler) == []
    (process / "io").unlink()
    assert _drain(sampler) == [("claude<a:start>", 9, 8)]


def test_ended_children_are_summed_by_command_in_the_window() -> None:
    totals = load_breakdown.Totals()
    totals.ended_child("claude", 10, 3)
    totals.ended_child("claude", 5, 4)
    totals.ended_child("git", 1, 1)
    values = totals.rotate()
    assert values.child_read_count == {"claude": 15, "git": 1}
    assert values.child_write_count == {"claude": 7, "git": 1}
    assert totals.rotate().child_read_count == {}


def test_launch_through_the_shared_helper_names_the_operation_that_called_it() -> None:
    child_io.children_started()
    child_io.take_started_sites()
    helper: dict[str, Any] = {"__name__": "agent_toolkit._common.process_tree"}
    exec("def launch(site): return site()", helper)  # noqa: S102  # pylint: disable=exec-used
    site = helper["launch"](lambda: child_io.frame_site(sys._getframe(1), skip=child_io._LAUNCH_HELPERS))
    assert site == "_agents_server.child_io_test:test_launch_through_the_shared_helper_names_the_operation_that_called_it"
