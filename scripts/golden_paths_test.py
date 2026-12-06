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


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["skills/loop/SKILL.md"], {"loop"}),
        (["loop/deep/runner.py"], {"loop"}),
        (["wi/add.py", "README.md"], {"wi"}),
        (["wi/deep/add.py"], set()),
        (["README.md", "docs/a.md"], set()),
        (["core/state.py"], {"loop", "wi"}),
        ([golden_paths.LEDGER_PATH], {"loop", "wi"}),
    ],
)
def test_changed_files_select_paths_by_owner_globs(changed: list[str], expected: set[str]) -> None:
    assert set(golden_paths.matched_paths(_LEDGER, changed)) == expected


def test_select_adds_this_shards_nodes_and_reports_specs_that_collect_nothing() -> None:
    reasons = golden_paths.matched_paths(_LEDGER, ["core/state.py"])
    collected = ["loop/run_test.py::test_run[a]", "loop/run_test.py::test_runner", "wi/add_test.py::test_add", "x_test.py::t"]
    spec_collected = [*collected, "wi/sync_test.py::Sync::test_pushes"]

    nodes, notes, missing = golden_paths.select(_LEDGER, reasons, collected, spec_collected, ["loop", "wi"])

    assert nodes == ["loop/run_test.py::test_run[a]", "wi/add_test.py::test_add"]
    assert len(notes) == 2
    assert len(missing) == 1 and "経路wiの試験wi/sync_test.py::Sync::test_push" in missing[0] and "直し方" in missing[0]


def test_select_ignores_specs_outside_the_targets() -> None:
    reasons = golden_paths.matched_paths(_LEDGER, ["wi/add.py"])
    _, _, missing = golden_paths.select(_LEDGER, reasons, [], [], ["loop"])
    assert missing == []


def _junit(path: pathlib.Path, cases: list[tuple[str, str, bool]]) -> pathlib.Path:
    body = "".join(
        f'<testcase classname="{classname}" name="{name}">{"<skipped />" if skipped else ""}</testcase>'
        for classname, name, skipped in cases
    )
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>', encoding="utf-8")
    return path


def test_check_junit_fails_when_a_selected_path_test_was_skipped_or_did_not_run(tmp_path: pathlib.Path) -> None:
    junit = _junit(tmp_path / "j.xml", [("loop.run_test", "test_run[a]", True), ("wi.sync_test.Sync", "test_push", False)])
    selected = ["loop/run_test.py::test_run[a]", "wi/add_test.py::test_add", "wi/sync_test.py::Sync::test_push"]

    problems = golden_paths.check_junit(_LEDGER, junit, selected)

    assert len(problems) == 2
    assert "経路loopの試験loop/run_test.py::test_runがskipされた" in problems[0]
    assert "経路wiの試験wi/add_test.pyを選んだがJUnitに結果が無い" in problems[1]


def test_check_junit_passes_when_selected_path_tests_ran(tmp_path: pathlib.Path) -> None:
    junit = _junit(
        tmp_path / "j.xml",
        [("loop.run_test", "test_run[a]", False), ("wi.add_test", "test_add", False), ("wi.add_test.Cls", "test_b", False)],
    )
    assert golden_paths.check_junit(_LEDGER, junit, ["loop/run_test.py::test_run[a]", "wi/add_test.py::test_add"]) == []


def test_check_junit_without_selection_fails_only_on_skipped_path_tests(tmp_path: pathlib.Path) -> None:
    junit = _junit(tmp_path / "j.xml", [("loop.run_test", "test_runner", True), ("wi.add_test", "test_add", True)])
    problems = golden_paths.check_junit(_LEDGER, junit, None)
    assert len(problems) == 1 and "経路wiの試験wi/add_test.pyがskipされた" in problems[0]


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
    assert "経路loopの試験loop/run_test.py::test_runがskipされた" in completed.stderr


@pytest.mark.parametrize(
    "ledger",
    [{}, {"paths": {"a": {"owners": [], "tests": ["t.py"]}}}, {"paths": {"a": {"owners": ["a"], "tests": "t.py"}}}],
)
def test_malformed_ledger_is_rejected(tmp_path: pathlib.Path, ledger: dict[str, object]) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / golden_paths.LEDGER_PATH).write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(ValueError, match="golden_paths.json"):
        golden_paths.load(tmp_path)
