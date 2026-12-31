import os
import pathlib
import shutil
import subprocess

import pytest
from agent_toolkit._testing import git_bash

_SCRIPTS = pathlib.Path(__file__).resolve().parent


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("tail -2 a.log b.log", "==> a.log <==\n2\n3\n\n==> b.log <==\n5\n6\n"),
        ("tail -1 {a,b}.log; echo done", "==> a.log <==\n3\n\n==> b.log <==\n6\ndone\n"),
        ("tail -1 -q *.log", "3\n6\n"),
        ("printf '%s\\n' a.log b.log | xargs tail -1", "==> a.log <==\n3\n\n==> b.log <==\n6\n"),
        ("tail -1 a.log", "3\n"),
        ("tail -n 1 a.log", "3\n"),
        ("tail -c 2 a.log", "3\n"),
        ("tail -n +3 a.log", "3\n"),
        ("printf '1\\n2\\n' | tail -1", "2\n"),
        ("printf '1\\n2\\n' | tail -n 1 -", "2\n"),
        ("cat a.log | tail | wc -l | tr -d ' '", "3\n"),
    ],
)
def test_tail_shows_the_end_of_every_file(tmp_path: pathlib.Path, command: str, expected: str) -> None:
    (tmp_path / "a.log").write_bytes(b"1\n2\n3\n")
    (tmp_path / "b.log").write_bytes(b"4\n5\n6\n")
    another_version = tmp_path / "another version"
    another_version.mkdir()
    for name in ("atk", "tail"):
        shutil.copy2(_SCRIPTS / name, another_version / name)
    bash = shutil.which("bash")
    assert bash is not None
    path = os.pathsep.join((str(_SCRIPTS), str(another_version), os.environ["PATH"]))

    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", command],
        cwd=tmp_path,
        env={**os.environ, "PATH": path},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )

    assert (result.returncode, result.stdout, git_bash.own_stderr(result.stderr)) == (0, expected, "")
