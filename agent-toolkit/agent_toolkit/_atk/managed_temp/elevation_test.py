from __future__ import annotations

import base64
import logging
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit._atk.managed_temp import elevation as subject
from agent_toolkit._atk.managed_temp.sweep import SweepResult

pytestmark = pytest.mark.windows


@pytest.mark.parametrize(
    "condition", ["interactive", "noninteractive", "process-loop", "no-sudo", "no-candidate", "recovered-parent"]
)
def test_sweep_requests_at_most_one_elevation(monkeypatch, tmp_path, caplog, condition):
    targets = [tmp_path / name for name in ("first", "second")]
    for target in targets:
        target.mkdir()
    candidates = tuple(targets)
    nested = targets[0] / "nested"
    failed = tuple((target, "permission denied") for target in targets)
    if condition == "recovered-parent":
        nested.mkdir()
        failed += ((targets[1], "permission denied"), (nested, "permission denied"))
    sweeps: list[bool] = []
    commands: list[tuple[list[str], pathlib.Path]] = []

    def sweep(*, now, force):
        del now
        sweeps.append(force)
        return SweepResult([], failed, permission_candidates=() if condition == "no-candidate" else candidates)

    def run(argv, *, cwd, check):
        assert check is False
        commands.append((argv, cwd))
        shutil.rmtree(targets[0])
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(subject.sweep, "sweep_managed_temp", sweep)
    monkeypatch.setattr(subject.paths, "temp_root_path", lambda: tmp_path)
    monkeypatch.setattr(subject.sys, "stdin", SimpleNamespace(isatty=lambda: condition != "noninteractive"))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1" if condition == "process-loop" else "0")
    monkeypatch.setattr(subject.subprocess, "run", run)
    monkeypatch.setattr(subject, "_command", lambda names: ["elevate", *names])
    subject.sweep_interactively(no_sudo=condition == "no-sudo", logger=logging.getLogger(__name__))
    assert sweeps == ([] if condition in {"noninteractive", "process-loop"} else [True])
    elevated = condition in {"interactive", "recovered-parent"}
    expected = [(["elevate", "first", "second"], tmp_path)] if elevated else []
    assert commands == expected
    assert targets[0].exists() is (not elevated)
    assert targets[1].exists()
    retry = [record.message for record in caplog.records if "通常のupdate-dotfilesを再実行" in record.message]
    assert len(retry) == sum(bool(sweeps) and target.exists() for target in (*targets, nested))
    for target in (*targets, nested):
        assert any(f"{target}:" in message for message in retry) is (bool(sweeps) and target.exists())


def test_linux_command_separates_candidate_names() -> None:
    if os.name == "nt":
        pytest.skip("Linuxのコマンド境界")
    assert subject._command(["--looks-like-option", "a name"]) == [
        "/usr/bin/sudo",
        "--",
        "/bin/rm",
        "-rf",
        "--one-file-system",
        "--",
        "--looks-like-option",
        "a name",
    ]


def test_windows_command_transports_names_as_data() -> None:
    names = ["a & b", "single'quote"]
    argv = subject._windows_command(names)
    assert argv[-2] == "-EncodedCommand"
    content = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert "-Verb RunAs -Wait" in content and "-I -S" in content
    assert all(name not in content for name in names)


def test_windows_deletion_removes_read_only_files_and_links_without_following(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    nested = root / "tree" / "nested"
    nested.mkdir(parents=True)
    outside.mkdir()
    (outside / "kept").write_text("kept", encoding="utf-8")
    read_only = nested / "object"
    read_only.write_text("object", encoding="utf-8")
    read_only.chmod(stat.S_IREAD)
    names = ["tree", "link", "missing"]
    for link in (root / "link", nested / "link"):
        link.symlink_to(outside, target_is_directory=True)
    if sys.platform == "win32":
        import _winapi  # noqa: PLC0415

        for link in (root / "junction", nested / "junction"):
            _winapi.CreateJunction(str(outside), str(link))
        names.append("junction")

    launch = base64.b64decode(subject._windows_command(names)[-1]).decode("utf-16-le")
    code = re.search(r'-I -S -c "(.+?)"', launch)
    assert code is not None
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "-c", code[1].replace("''", "'")], cwd=root, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert not list(root.iterdir())
    assert (outside / "kept").read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize("value", ["", None])
def test_elevation_uses_the_default_system_directory(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("SYSTEMROOT", raising=False)
    else:
        monkeypatch.setenv("SYSTEMROOT", value)
    expected = pathlib.PureWindowsPath(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    assert pathlib.PureWindowsPath(subject._windows_command(["target"])[0]) == expected
