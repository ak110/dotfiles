import json
import os
import pathlib
import subprocess
import sys

import pytest
import verification_records
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git

_SCRIPT = pathlib.Path(__file__).with_name("pyfltr_precommit.py")


def _repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    """起動した検査が自分の名前のファイルを残す2つの検査を持つ。  pyfltr: allow-comment"""
    repo = init_repository(tmp_path / "repo")
    commands = "".join(
        f'[tool.pyfltr.custom-commands.{name}]\ntype = "linter"\npath = {json.dumps(sys.executable)}\n'
        f'args = ["-c", "import pathlib; pathlib.Path({str(tmp_path / f"ran-{name}")!r}).touch()"]\ntargets = ["{pattern}"]\n'
        for name, pattern in (("unused-definitions", "*.py"), ("prose", "*.txt"))
    )
    (repo / "pyproject.toml").write_text(f"[tool.pyfltr]\ntypos = false\nprek = false\n{commands}", encoding="utf-8")
    return repo, commit_all(repo, "init")


def _integration(repo: pathlib.Path, base: str, *options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--integration", base, *options],
        cwd=repo,
        env={**os.environ, "PATH": os.pathsep.join([str(pathlib.Path(sys.executable).parent), os.environ["PATH"]])},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _merge_advanced_target(repo: pathlib.Path, base: str) -> str:
    """統合先を1つ進めて取り込み、進んだ統合先を返す。HEADは取り込み前のCIの成功を引き継ぐ。  pyfltr: allow-comment"""
    branch = run_git(repo, "branch", "--show-current").stdout.strip()
    run_git(repo, "checkout", "-b", "target", base)
    (repo / "target.md").write_text("x\n", encoding="utf-8")
    advanced = commit_all(repo, "advance")
    run_git(repo, "checkout", branch)
    run_git(repo, "merge", "--no-ff", "--no-edit", advanced)
    return advanced


@pytest.mark.parametrize("state", ["exact", "not-recorded", "target-advanced", "merged-after-ci", "untracked"])
def test_only_the_exact_head_that_passed_ci_skips_the_checks(tmp_path: pathlib.Path, state: str) -> None:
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

    listed = _integration(repo, base, "--list-checks")
    result = _integration(repo, base)

    assert listed.returncode == 0, listed.stderr
    if state == "exact":
        assert json.loads(listed.stdout) == []
        assert result.returncode == 0, result.stderr
        [line] = result.stdout.splitlines()
        assert "impact.json" in line
        assert not list(tmp_path.glob("ran-*"))
        return
    assert "prose" in json.loads(listed.stdout)
    assert (tmp_path / "ran-prose").exists()


@pytest.mark.parametrize(
    ("changed", "expected", "preconditions"),
    [
        ("feature.py", "unused-definitions", {"ci-candidate-record"}),
        ("feature_test.py", "unused-definitions", {"ci-candidate-record", "pytest"}),
        ("feature.txt", "prose", set()),
    ],
)
def test_listed_checks_match_the_checks_integration_runs(
    tmp_path: pathlib.Path, changed: str, expected: str, preconditions: set[str]
) -> None:
    repo, base = _repository(tmp_path)
    (repo / changed).write_text("def test_feature():\n    pass\n", encoding="utf-8")
    verification_records.record_impact_success(repo, commit_all(repo, "change"))
    base = _merge_advanced_target(repo, base)

    listed = _integration(repo, base, "--list-checks")

    assert listed.returncode == 0, listed.stderr
    names = set(json.loads(listed.stdout))
    assert not list(tmp_path.glob("ran-*"))
    # pyfltr: allow-comment pyfltrの計画の外から加える検査も、差分に当たるものだけが載る。
    assert names & {"pytest", "statusline-version", "ci-candidate-record"} == preconditions
    _integration(repo, base)
    ran = {path.name.removeprefix("ran-") for path in tmp_path.glob("ran-*")}
    assert ran == {expected} == names & {"unused-definitions", "prose"}


@pytest.mark.parametrize("ci_passed", [False, True])
def test_listed_checks_include_the_statusline_version_when_its_source_changes(tmp_path: pathlib.Path, ci_passed: bool) -> None:
    repo, base = _repository(tmp_path)
    changed = repo / "rust/claude-statusline/feature.txt"
    changed.parent.mkdir(parents=True)
    changed.write_text("x\n", encoding="utf-8")
    head = commit_all(repo, "change")
    if ci_passed:
        verification_records.record_impact_success(repo, head)

    listed = _integration(repo, base, "--list-checks")

    assert listed.returncode == 0, listed.stderr
    assert set(json.loads(listed.stdout)) == {"statusline-version"} | (set() if ci_passed else {"prose"})
