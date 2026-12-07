"""スーパーバイザーの起動し直しが、スーパーバイザーの上に残るプロセスの段数を増やさない振る舞い。  pyfltr: allow-comment

`os.execv`は偽物で置き換え、渡す引数を確かめる。
"""

from __future__ import annotations

import os
import pathlib
import sys

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._common import plugin_environment


class _Restarted(Exception):
    """偽の`os.execv`が呼ばれたことを示す。  pyfltr: allow-comment"""


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_restart_argv_bypasses_uv(tmp_path: pathlib.Path) -> None:
    argv = runner.restart_argv(tmp_path, ["wi", "process-loop", "run"])

    # uvを経由すると、置き換わったスーパーバイザーのPIDがuvになる。  # pyfltr: allow-comment
    # 新しいスーパーバイザーはその子になる。  # pyfltr: allow-comment
    assert argv[0] == str(plugin_environment.base_python())
    assert not any(pathlib.Path(part).name in ("uv", "atk", "atk-launcher") for part in argv)
    assert argv[1:] == [
        str(tmp_path / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(tmp_path / "agent_toolkit" / "atk.py"),
        "wi",
        "process-loop",
        "run",
    ]


def test_run_restarts_in_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    class FakeLoop:
        def __init__(self, directory: pathlib.Path) -> None:
            self.directory = directory

        def run(self) -> tuple[int, bool]:
            return 0, True

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append((path, list(argv)))
        raise _Restarted

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    monkeypatch.setattr(sys, "argv", ["atk.py", "wi", "process-loop", "run"])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)

    with pytest.raises(_Restarted):
        runner.run()

    expected = runner.restart_argv(runner._ROOT, ["wi", "process-loop", "run"])  # pylint: disable=protected-access
    assert calls == [(expected[0], expected)]
    # 起動し直したスーパーバイザーは、前のプロセスがロックを手放すのを待ってから取る。  # pyfltr: allow-comment
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="記述子の参照先を/procで読めるOSだけ")
def test_release_inherited_locks(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "env.usage-lock").open("a+b") as lock, (tmp_path / "other").open("a+b") as other:
        os.set_inheritable(lock.fileno(), True)
        os.set_inheritable(other.fileno(), True)

        runner.release_inherited_locks()

        assert not os.get_inheritable(lock.fileno())
        assert os.get_inheritable(other.fileno())
