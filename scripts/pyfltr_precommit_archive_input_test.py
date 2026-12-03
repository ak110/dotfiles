import pathlib
from typing import Any

import pyfltr_precommit
import pyfltr_precommit_archive_input
import pyfltr_precommit_verification
import pytest
from _pyfltr_precommit_test_support import _install_pyfltr, _iso, _repository, _structured_input
from agent_toolkit._testing.git_repository import run_git


@pytest.mark.parametrize(
    ("overrides", "missing", "expected"),
    [
        ({}, None, 0),
        ({"additional_options_known": False}, None, 1),
        ({"non_pytest_tool_options_supplied": True}, None, 1),
        ({"non_pytest_tool_options_supplied": 0}, None, 1),
        ({}, "non_pytest_tool_options_supplied", 1),
        ({}, "pytest_options", 1),
    ],
)
def test_verify_run_uses_structured_input_without_reverting_to_legacy(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    missing: str | None,
    expected: int,
) -> None:
    root = _repository(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    _install_pyfltr(monkeypatch, root, pytest_started_at=_iso(60))
    value = _structured_input(**overrides)
    if missing is not None:
        del value[missing]
    meta = {"cwd": str(root), "version": "3.30.1", "verification_input": value}
    if expected:
        meta["argv"] = ["run", "--no-fix"]
    started, finished = _iso(60), _iso(120)
    command = {
        "command": "pytest",
        "status": "succeeded",
        "returncode": 0,
        "started_at": started,
        "pytest_executions": [
            {
                "cwd": str(root),
                "files": ["sample_test.py"],
                "file_scope_confirmed": True,
                "options": _structured_input()["pytest_options"],
                "started_at": started,
                "finished_at": finished,
                "returncode": 0,
                "timed_out": False,
            }
        ],
    }

    def query(_pyfltr, _root, arguments):
        return {"command": command} if "--commands=pytest" in arguments else {"meta": meta, "commands": [command]}

    monkeypatch.setattr(pyfltr_precommit_verification, "_query_json", query)
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    assert pyfltr_precommit.main(["--verify-run", "01RUN", "--against", base]) == expected


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ({}, True),
        ({"file_scope_confirmed": False}, False),
        ({"files": ["../outside.py"]}, False),
        ({"cwd": None}, False),
        ({"started_at": None}, False),
        ({"started_at": "2000-01-01T00:00:00Z"}, False),
        ({"finished_at": None}, False),
        ({"returncode": 1}, False),
        ({"returncode": False}, False),
        ({"timed_out": True}, False),
        ({"options": {"known": False}}, False),
        ({"options": {"known": True}}, False),
    ],
)
def test_recorded_pytest_scope_requires_successful_fresh_execution(
    tmp_path: pathlib.Path, changed: dict[str, Any], expected: bool
) -> None:
    root = tmp_path.resolve()
    record = {
        "pytest_executions": [
            {
                "cwd": str(root),
                "files": ["sample_test.py"],
                "file_scope_confirmed": True,
                "options": {"known": True, "basetemp": None, "workers": 2, "maxfail": None},
                "started_at": "2026-12-02T19:27:12.397054+00:00",
                "finished_at": "2026-12-02T19:27:13.738581+00:00",
                "returncode": 0,
                "timed_out": False,
                **changed,
            }
        ]
    }
    assert pyfltr_precommit_archive_input.recorded_pytest_paths(
        root, record, 1_500_000_000_000_000_000, None, allow_basetemp=True
    ) == ({root / "sample_test.py"} if expected else None)


@pytest.mark.parametrize(
    ("planned", "observed", "used", "standalone", "ok"),
    [
        (None, None, False, False, True),
        (None, "fixtures", False, True, False),
        (None, "fixtures", True, True, True),
        (None, "fixtures", True, False, False),
        ("fixtures", None, False, True, False),
        ("fixtures", "other", True, True, False),
        ("fixtures", "fixtures", False, True, False),
        ("fixtures", "fixtures", True, True, True),
    ],
)
def test_recorded_pytest_area_requires_its_own_execution_evidence(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    planned: str | None,
    observed: str | None,
    used: bool,
    standalone: bool,
    ok: bool,
) -> None:
    root = tmp_path.resolve()
    area = pyfltr_precommit_archive_input.pytest_verification_area
    monkeypatch.setattr(area, "fixtures", pathlib.Path)
    monkeypatch.setattr(area, "used_during", lambda *args, **kwargs: used)
    record = {
        "pytest_executions": [
            {
                "cwd": str(root),
                "files": ["sample_test.py"],
                "file_scope_confirmed": True,
                "options": _structured_input()["pytest_options"]
                | {"basetemp": None if observed is None else str(root / observed)},
                "started_at": _iso(60),
                "finished_at": _iso(120),
                "returncode": 0,
                "timed_out": False,
            }
        ]
    }
    expected = None if planned is None else root / planned
    result = pyfltr_precommit_archive_input.recorded_pytest_paths(
        root, record, 1_500_000_000_000_000_000, expected, allow_basetemp=standalone
    )
    assert result == ({root / "sample_test.py"} if ok else None)


@pytest.mark.parametrize(
    ("standard", "known", "executed"), [(True, True, True), (False, True, True), (True, False, True), (True, True, False)]
)
def test_recorded_ty_scope_requires_standard_execution(
    tmp_path: pathlib.Path, standard: bool, known: bool, executed: bool
) -> None:
    root = tmp_path.resolve()
    record = {
        "status": "recorded",
        "units": [
            {
                "outcome": "executed" if executed else "planned",
                "file_arguments": ["sample.py"],
                "file_scope_confirmed": True,
                "settings": {"cwd": str(root), "ty": {"standard_invocation": standard, "options_known": known}},
            }
        ],
    }
    assert pyfltr_precommit_archive_input.recorded_static_paths(root, record, builtin_ty=True) == (
        {root / "sample.py"} if standard and known and executed else None
    )
