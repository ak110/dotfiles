from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import lane_integration_steps
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
    _skip_adoption,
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
        assert rc == 2 and _WI in stderr and "`--leave <WI>`" in stderr
    else:
        assert rc == 0 and result["phase"] == "finalized", stderr
        assert [row["treatment"] for row in result["input"]["wis"]] == [expected]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == (base if expected is None else head)


@pytest.mark.parametrize("suffix", ["", "（一部）"])
@pytest.mark.parametrize(
    ("state", "record", "accepted"),
    [
        ("processing", None, False),
        ("inbox", "base", False),
        ("inbox", "head", True),
        ("processing", "head", True),
        (None, None, False),
    ],
)
def test_commit_of_an_unassigned_wi_needs_a_partial_record(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str | None,
    record: str | None,
    accepted: bool,
    suffix: str,
) -> None:
    repo, lane = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    other = "20261023-000000-002.md"
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "feature").write_text("実装\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"実装\n\nWI: {_WI}\nWI: {other}{suffix}")
    if state is not None:
        recorded = partial_record.body({"base": base, "head": head}[record]) if record else ""
        wi_entry_files.entry_path(tmp_path / "notes", other, state=state).write_text(
            f"---\ntype: awi\nstate: {state}\nsource: test\ntarget_repo: github.com/test/repo\n---\n\n# 元のWI\n\n{recorded}",
            encoding="utf-8",
        )
    _skip_adoption(monkeypatch)

    rc, _, stderr = _invoke(capsys, *_integration_args(lane, repo, head))

    assert (rc == 0) is accepted, stderr
    if not accepted:
        assert f"- {other}（" in stderr, stderr
        shown = partial_record.body(head).strip() in stderr
        assert shown is (state is not None), "ファイルのないWIには、記録を足せない"
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == (head if accepted else base)
