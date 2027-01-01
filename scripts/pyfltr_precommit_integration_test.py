import json
import os
import pathlib
import sys

import pyfltr_precommit
import pytest
import verification_records
from _pyfltr_precommit_test_support import slot_events as slot_events
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


def _repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = init_repository(tmp_path / "repo")
    commands = "".join(
        f'[tool.pyfltr.custom-commands.{name}]\ntype = "linter"\npath = {json.dumps(sys.executable)}\n'
        f'args = ["-c", "import pathlib; pathlib.Path({str(tmp_path / f"ran-{name}")!r}).touch()"]\ntargets = ["{pattern}"]\n'
        for name, pattern in (("unused-definitions", "*.py"), ("prose", "*.txt"))
    )
    (repo / "pyproject.toml").write_text(f"[tool.pyfltr]\ntypos = false\nprek = false\n{commands}", encoding="utf-8")
    return repo, commit_all(repo, "init")


class _Integration:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        self.monkeypatch = monkeypatch
        self.capfd = capfd

    def __call__(self, repo: pathlib.Path, base: str) -> tuple[int, str, str]:
        self.capfd.readouterr()
        with self.monkeypatch.context() as patch:
            patch.chdir(repo)
            patch.setenv("PATH", os.pathsep.join([str(pathlib.Path(sys.executable).parent), os.environ["PATH"]]))
            code = pyfltr_precommit.main(["--integration", base])
        captured = self.capfd.readouterr()
        return code, captured.out, captured.err


@pytest.fixture(name="integration")
def _integration(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], slot_events: list[str]) -> _Integration:
    del slot_events
    return _Integration(monkeypatch, capfd)


def _merge_advanced_target(repo: pathlib.Path, base: str) -> str:
    branch = run_git(repo, "branch", "--show-current").stdout.strip()
    run_git(repo, "checkout", "-b", "target", base)
    (repo / "target.md").write_text("x\n", encoding="utf-8")
    advanced = commit_all(repo, "advance")
    run_git(repo, "checkout", branch)
    run_git(repo, "merge", "--no-ff", "--no-edit", advanced)
    return advanced


@pytest.mark.parametrize("state", ["exact", "not-recorded", "target-advanced", "merged-after-ci", "untracked"])
def test_only_the_exact_head_that_passed_ci_skips_the_checks(
    tmp_path: pathlib.Path, integration: _Integration, state: str
) -> None:
    repo, base = _repository(tmp_path)
    (repo / "feature.txt").write_text("x\n", encoding="utf-8")
    head = commit_all(repo, "change")
    if state != "not-recorded":
        verification_records.record_impact_success(repo, head)
    if state == "merged-after-ci":
        base = _merge_advanced_target(repo, base)
    elif state == "target-advanced":
        _merge_advanced_target(repo, base)
        run_git(repo, "reset", "--hard", head)
        base = run_git(repo, "rev-parse", "target").stdout.strip()
    elif state == "untracked":
        (repo / "forgotten.txt").write_text("x\n", encoding="utf-8")

    code, output, error = integration(repo, base)

    if state == "exact":
        assert code == 0, error
        [line] = output.splitlines()
        assert "impact.json" in line
        assert not list(tmp_path.glob("ran-*"))
        return
    assert (tmp_path / "ran-prose").exists()


@pytest.mark.parametrize(
    ("changed", "expected"),
    [("feature.py", "unused-definitions"), ("feature_test.py", "unused-definitions"), ("feature.txt", "prose")],
)
def test_integration_runs_checks_for_changed_files(
    tmp_path: pathlib.Path, integration: _Integration, changed: str, expected: str
) -> None:
    repo, base = _repository(tmp_path)
    (repo / changed).write_text("def test_feature():\n    pass\n", encoding="utf-8")
    verification_records.record_impact_success(repo, commit_all(repo, "change"))
    base = _merge_advanced_target(repo, base)

    integration(repo, base)
    assert {path.name.removeprefix("ran-") for path in tmp_path.glob("ran-*")} == {expected}
