from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import lane_integration_steps
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
)
from agent_toolkit._testing.lane_support import _create, _invoke

_WI = "20261023-000000-001.md"


@pytest.mark.parametrize(
    ("options", "commit", "expected"),
    [
        pytest.param((), "対応付けの無い実装", None, id="missing-trailer"),
        pytest.param((), f"実装\n\nWI: {_WI}", "adopt", id="labeled"),
        pytest.param(("--adopt", _WI), None, "adopt", id="without-commit"),
        pytest.param(("--adopt", f"{_WI}=HEAD"), "対応付けの無い実装", "adopt", id="shown-commit"),
        pytest.param(("--reject", f"{_WI}=効果がない"), None, "reject", id="reject"),
        pytest.param(("--leave", _WI), "対応付けの無い実装", "untouched", id="left"),
        pytest.param((), None, "untouched", id="nothing-done"),
    ],
)
def test_integrate_checks_wi_trailer_before_moving_target(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: tuple[str, ...],
    commit: str | None,
    expected: str | None,
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    base = head = git_repository.git_output(repo, "rev-parse", "HEAD")
    if commit is not None:
        worktree = pathlib.Path(record["worktree"])
        (worktree / "feature").write_text("実装\n", encoding="utf-8")
        head = git_repository.commit_all(worktree, commit)
    run = lane_integration_steps.integration_command

    def finalization(*args, **kwargs):
        if args[2].startswith("wis:"):
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)

    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, head, *options))

    if expected is None:
        assert rc == 2 and _WI in stderr and "--reviewed-head" in stderr
    else:
        assert rc == 0 and result["phase"] == "finalized", stderr
        assert [row["treatment"] for row in result["input"]["wis"]] == [expected]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == (base if expected is None else head)
