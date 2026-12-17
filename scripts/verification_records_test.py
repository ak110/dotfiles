"""範囲試験と--review-staticの成功記録の保存・照合を実Gitリポジトリで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import subprocess
import sys

import check_plugin_version
import lane_pytest_impact
import pyfltr_precommit
import pytest
import verification_records
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git

_ZERO_OID = "0" * 40


def _head(repo: pathlib.Path) -> str:
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _init_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = init_repository(tmp_path / "repo")
    (repo / "pyproject.toml").write_text("[tool.pyfltr]\n", encoding="utf-8")
    (repo / "README.md").write_text("# title\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    roles = repo / "agent-toolkit" / "skills" / "delegate" / "roles"
    roles.mkdir(parents=True)
    (roles / "example.subagent.md").write_text("# role\n", encoding="utf-8")
    commit_all(repo, "init")
    run_git(repo, "branch", "-M", "develop")
    return repo, _head(repo)


@pytest.mark.parametrize(
    ("rel_path", "content", "requires_record"),
    [
        ("src/mod.py", "VALUE = 2\n", True),
        ("agent-toolkit/skills/delegate/roles/example.subagent.md", "# updated role\n", True),
        ("README.md", "# updated title\n", False),
    ],
)
def test_integration_requires_impact_record_for_python_and_role_docs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rel_path: str,
    content: str,
    requires_record: bool,
) -> None:
    repo, base = _init_repo(tmp_path)
    (repo / rel_path).write_text(content, encoding="utf-8")
    commit_all(repo, "change")
    head = _head(repo)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "_run_pyfltr", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_whole_tree_linters", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_tests", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_marked_tests", lambda *_args, **_kwargs: 0)

    first = pyfltr_precommit.main(["--integration", base])
    stderr = capsys.readouterr().err
    if not requires_record:
        assert first == 0, stderr
        return

    assert first == 1
    assert "uv run --frozen python scripts/lane_pytest_impact.py" in stderr
    assert "scripts/ci_candidate.py" in stderr
    assert "make test" in stderr

    verification_records.record_impact_success(repo, head, source="lane-pytest-impact")
    second = pyfltr_precommit.main(["--integration", base])
    assert second == 0, capsys.readouterr().err


def test_lane_pytest_impact_rejects_uncommitted_and_head_change_during_run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    (repo / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert lane_pytest_impact.main(["--records", str(tmp_path / "records")]) == 1
    assert "未commitの差分" in capsys.readouterr().err
    assert not verification_records.has_impact_success(repo, _head(repo))

    commit_all(repo, "commit change")
    head_before = _head(repo)

    def fake_select(_root, _records, _site):
        return ["src/mod_test.py::test_ok"]

    def run_and_move_head(argv, **_kwargs):
        if "pytest" in argv:
            (repo / "README.md").write_text("# moved during run\n", encoding="utf-8")
            commit_all(repo, "move head")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(lane_pytest_impact, "select", fake_select)
    monkeypatch.setattr(lane_pytest_impact.process_tree, "run_with_timeout", run_and_move_head)
    assert lane_pytest_impact.main(["--records", str(tmp_path / "records")]) == 1
    err = capsys.readouterr().err
    assert "HEADが変わった" in err
    assert not verification_records.has_impact_success(repo, head_before)
    assert not verification_records.has_impact_success(repo, _head(repo))

    head_stable = _head(repo)
    monkeypatch.setattr(
        lane_pytest_impact.process_tree,
        "run_with_timeout",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    assert lane_pytest_impact.main(["--records", str(tmp_path / "records")]) == 0
    assert verification_records.has_impact_success(repo, head_stable)


def test_review_static_record_and_pre_push_enforcement(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _init_repo(tmp_path)
    run_git(repo, "checkout", "-b", "fix/example")
    (repo / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    first_commit = commit_all(repo, "first fix")
    (repo / "src" / "mod.py").write_text("VALUE = 3\n", encoding="utf-8")
    head = commit_all(repo, "second fix")

    worktree = tmp_path / "wt2"
    run_git(repo, "worktree", "add", "--detach", str(worktree), head)

    def run_push(cwd: pathlib.Path, remote_ref: str, local_oid: str, remote_oid: str = _ZERO_OID) -> list[str]:
        return check_plugin_version.check_push(cwd, [f"refs/heads/fix/example {local_oid} {remote_ref} {remote_oid}\n"])

    failures = run_push(repo, "refs/heads/fix/example", head)
    assert len(failures) == 1
    assert "--review-static <着手時の基点>" in failures[0]

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "_run_review_static", lambda *_args, **_kwargs: 1)
    assert pyfltr_precommit.main(["--review-static", base]) == 1
    assert verification_records.matching_review_static_bases(repo, head) == []

    monkeypatch.setattr(pyfltr_precommit, "_run_review_static", lambda *_args, **_kwargs: 0)
    assert pyfltr_precommit.main(["--review-static", head]) == 0
    assert len(run_push(repo, "refs/heads/fix/example", head)) == 1

    assert pyfltr_precommit.main(["--review-static", first_commit]) == 0
    assert len(run_push(repo, "refs/heads/fix/example", head)) == 1

    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert run_push(repo, "refs/heads/fix/example", head) == []
    assert run_push(worktree, "refs/heads/fix/example", head) == []

    (repo / "src" / "mod.py").write_text("VALUE = 4\n", encoding="utf-8")
    newer_head = commit_all(repo, "follow-up fix")
    assert len(run_push(repo, "refs/heads/fix/example", newer_head)) == 1
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert run_push(repo, "refs/heads/fix/example", newer_head) == []

    for exempt_ref, oid in (
        ("refs/heads/ci-candidate/abc123", newer_head),
        ("refs/heads/develop", newer_head),
        ("refs/heads/main", newer_head),
        ("refs/heads/release/v1", newer_head),
        ("refs/heads/fix/example", _ZERO_OID),
        ("refs/heads/fix/example", base),
        ("refs/tags/v1.0.0", newer_head),
    ):
        assert run_push(repo, exempt_ref, oid) == [], (exempt_ref, oid)

    completed = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(__file__).with_name("verification_records.py")),
            "record-impact",
            "--source",
            "make-test",
        ],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0
    assert verification_records.has_impact_success(repo, newer_head)


def _stub_precommit_checks(monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path) -> None:
    monkeypatch.chdir(repo)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "_run_pyfltr", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_whole_tree_linters", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_tests", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_marked_tests", lambda *_args, **_kwargs: 0)


def test_integration_inherits_impact_record_across_clean_non_overlapping_target_merges(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _initial = _init_repo(tmp_path)
    run_git(repo, "checkout", "-b", "lane")
    (repo / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    lane_tip = commit_all(repo, "lane python change")
    verification_records.record_impact_success(repo, lane_tip, source="ci-candidate")

    run_git(repo, "checkout", "develop")
    (repo / "README.md").write_text("# develop advance 1\n", encoding="utf-8")
    develop_1 = commit_all(repo, "develop advance 1")

    run_git(repo, "checkout", "lane")
    run_git(repo, "merge", "--no-ff", "--no-edit", develop_1)
    _stub_precommit_checks(monkeypatch, repo)
    assert pyfltr_precommit.main(["--integration", develop_1]) == 0, capsys.readouterr().err

    # 連続する非重複・手編集なしの取り込みマージでも第一親側をたどって成功記録を引き継ぐ。  # pyfltr: allow-comment
    run_git(repo, "checkout", "develop")
    (repo / "README.md").write_text("# develop advance 2\n", encoding="utf-8")
    develop_2 = commit_all(repo, "develop advance 2")
    run_git(repo, "checkout", "lane")
    run_git(repo, "merge", "--no-ff", "--no-edit", develop_2)
    assert pyfltr_precommit.main(["--integration", develop_2]) == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    "case",
    ["overlapping-files", "manual-edit-in-merge", "no-first-parent-record", "base-mismatch"],
)
def test_integration_rejects_merge_inheritance_when_conditions_fail(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    repo, initial = _init_repo(tmp_path)
    run_git(repo, "checkout", "-b", "lane")
    (repo / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    lane_tip = commit_all(repo, "lane change")
    if case != "no-first-parent-record":
        verification_records.record_impact_success(repo, lane_tip, source="ci-candidate")

    run_git(repo, "checkout", "develop")
    if case == "overlapping-files":
        (repo / "src" / "mod.py").write_text("VALUE = 2\n# comment\n", encoding="utf-8")
    else:
        (repo / "README.md").write_text("# develop advance\n", encoding="utf-8")
    develop_tip = commit_all(repo, "develop advance")

    run_git(repo, "checkout", "lane")
    if case == "overlapping-files":
        merge_result = run_git(repo, "merge", "--no-ff", "--no-edit", develop_tip, check=False)
        if merge_result.returncode != 0:
            (repo / "src" / "mod.py").write_text("VALUE = 2\n# resolved\n", encoding="utf-8")
            run_git(repo, "add", "src/mod.py")
            run_git(repo, "commit", "--no-edit")
    elif case == "manual-edit-in-merge":
        run_git(repo, "merge", "--no-ff", "--no-commit", develop_tip)
        (repo / "src" / "mod.py").write_text("VALUE = 99\n", encoding="utf-8")
        run_git(repo, "add", "src/mod.py")
        run_git(repo, "commit", "-m", "merge with manual edit")
    else:
        run_git(repo, "merge", "--no-ff", "--no-edit", develop_tip)

    _stub_precommit_checks(monkeypatch, repo)
    base_arg = initial if case == "base-mismatch" else develop_tip
    assert pyfltr_precommit.main(["--integration", base_arg]) == 1
    assert "範囲試験の成功記録が無い" in capsys.readouterr().err
