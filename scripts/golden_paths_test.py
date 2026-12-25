import json
import pathlib
import subprocess
import sys

import golden_paths
import pytest

_LEDGER = golden_paths.Ledger(
    shared=("core/state.py",),
    paths=(
        golden_paths.GoldenPath("loop", ("loop/**", "skills/loop/SKILL.md"), ("loop/run_test.py::test_run",)),
        golden_paths.GoldenPath("wi", ("wi/*.py",), ("wi/add_test.py", "wi/sync_test.py::Sync::test_push")),
    ),
)


def _junit(path: pathlib.Path, cases: list[tuple[str, str, bool]]) -> pathlib.Path:
    body = "".join(
        f'<testcase classname="{classname}" name="{name}">{"<skipped />" if skipped else ""}</testcase>'
        for classname, name, skipped in cases
    )
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>', encoding="utf-8")
    return path


def test_check_junit_fails_only_on_skipped_path_tests(tmp_path: pathlib.Path) -> None:
    junit = _junit(
        tmp_path / "j.xml",
        [
            ("loop.run_test", "test_run[a]", False),
            ("loop.run_test", "test_runner", True),
            ("wi.add_test", "test_add", True),
            ("wi.sync_test.Sync", "test_push", True),
        ],
    )
    problems = golden_paths.check_junit(_LEDGER, junit)
    assert len(problems) == 2
    assert "流れwiの試験wi/add_test.pyがskipされた" in problems[0]
    assert "流れwiの試験wi/sync_test.py::Sync::test_pushがskipされた" in problems[1]


def test_check_junit_command_reports_the_path_and_exits_1(tmp_path: pathlib.Path) -> None:
    ledger = {"paths": {"loop": {"owners": ["loop/**"], "tests": ["loop/run_test.py::test_run"]}}}
    (tmp_path / "scripts").mkdir()
    (tmp_path / golden_paths.LEDGER_PATH).write_text(json.dumps(ledger), encoding="utf-8")
    junit = _junit(tmp_path / "j.xml", [("loop.run_test", "test_run", True)])

    completed = subprocess.run(
        [sys.executable, str(pathlib.Path(golden_paths.__file__)), "check-junit", str(junit)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )

    assert completed.returncode == 1
    assert "流れloopの試験loop/run_test.py::test_runがskipされた" in completed.stderr


@pytest.mark.parametrize(
    "ledger",
    [{}, {"paths": {"a": {"owners": [], "tests": ["t.py"]}}}, {"paths": {"a": {"owners": ["a"], "tests": "t.py"}}}],
)
def test_malformed_ledger_is_rejected(tmp_path: pathlib.Path, ledger: dict[str, object]) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / golden_paths.LEDGER_PATH).write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(ValueError, match="golden_paths.json"):
        golden_paths.load(tmp_path)
