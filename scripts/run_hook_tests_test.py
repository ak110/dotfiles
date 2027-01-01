from __future__ import annotations

import os
import pathlib
import subprocess

import pytest
import run_hook_tests

_OUTPUT = """
hooks/a.test.ts:
(fail) 最初の試験 [8803.50ms]
  Error: timed out after 5000 ms
(pass) 次の試験 [0.10ms]

hooks/b.test.tsx:
(pass) 長い出力 [0.10ms]
(fail) 別の試験 [1.00ms]
  Error: 期待と違う
    at b.test.tsx:1

 2 pass
 2 fail
"""


def _claude(monkeypatch: pytest.MonkeyPatch, code: int) -> list[pathlib.Path | None]:
    used: list[pathlib.Path | None] = []

    def run(argv: list[str], *, env: dict[str, str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        assert argv == ["claude", "plugin", "test", "agent-toolkit"]
        root = pathlib.Path(env["TMPDIR"])
        assert root.is_dir()
        used.append(root)
        return subprocess.CompletedProcess(argv, code, _OUTPUT.encode())

    monkeypatch.setattr(run_hook_tests.subprocess, "run", run)
    return used


def test_plugins_are_written_to_memory_and_removed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    used = _claude(monkeypatch, 0)
    assert run_hook_tests.main(tmp_path) == 0
    [root] = used
    assert root is not None and root.parent == tmp_path and not root.exists()


def test_standard_place_is_used_without_memory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    used = _claude(monkeypatch, 0)
    assert run_hook_tests.main(tmp_path / "missing") == 0
    assert used == [pathlib.Path(os.environ["TMPDIR"])]


def test_failure_ends_with_every_failed_test(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _claude(monkeypatch, 1)
    assert run_hook_tests.main(tmp_path) == 1
    assert capsys.readouterr().out.partition("不合格の試験:\n")[2].splitlines() == [
        "hooks/a.test.ts: (fail) 最初の試験 [8803.50ms]",
        "  Error: timed out after 5000 ms",
        "hooks/b.test.tsx: (fail) 別の試験 [1.00ms]",
        "  Error: 期待と違う",
        "    at b.test.tsx:1",
    ]
