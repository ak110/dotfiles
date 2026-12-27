import os
import pathlib
import subprocess
import sys

import pytest

_ATK = pathlib.Path(__file__).resolve().parents[1] / "atk.py"


@pytest.mark.windows
@pytest.mark.parametrize("unbuffered", [False, True])
def test_reader_that_stops_early_ends_the_command_quietly(unbuffered: bool) -> None:
    code = (
        "import sys; from agent_toolkit import atk; "
        "atk.main = lambda: [print('行' * 40) for _ in range(100_000)]; atk._run_cli()"
    )
    with subprocess.Popen(
        [sys.executable, *(["-u"] if unbuffered else []), "-c", code],
        cwd=_ATK.parents[1],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None and child.stderr is not None
        assert child.stdout.read(100)
        child.stdout.close()
        error = child.stderr.read()
        assert child.wait(timeout=30) == 1
    assert error == b""
