from __future__ import annotations

import concurrent.futures
import pathlib
import threading

import check_plugin_version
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
        ("agent-toolkit/agent_toolkit/_atk/serve/static/app.js", "const value = 2;\n", True),
        ("README.md", "# updated title\n", False),
    ],
)
def test_integration_requires_impact_record_for_changes_ci_must_run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rel_path: str,
    content: str,
    requires_record: bool,
) -> None:
    repo, base = _init_repo(tmp_path)
    (repo / rel_path).parent.mkdir(parents=True, exist_ok=True)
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
    assert "uv run --frozen python scripts/ci_candidate.py" in stderr

    verification_records.record_impact_success(repo, head)
    second = pyfltr_precommit.main(["--integration", base])
    assert second == 0, capsys.readouterr().err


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
    assert run_push(repo, "refs/heads/handoff/lane-01-abc123", head) == []
    assert run_push(repo, "refs/heads/tmp/failing-check", head) == []

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "_run_review_static", lambda *_args, **_kwargs: 1)
    assert pyfltr_precommit.main(["--review-static", base]) == 1
    assert verification_records.matching_review_static_bases(repo, head) == []
    assert verification_records.review_static_unfinished(repo, head)

    monkeypatch.setattr(pyfltr_precommit, "_run_review_static", lambda *_args, **_kwargs: 0)
    assert pyfltr_precommit.main(["--review-static", head]) == 0
    assert len(run_push(repo, "refs/heads/fix/example", head)) == 1

    assert pyfltr_precommit.main(["--review-static", first_commit]) == 0
    assert len(run_push(repo, "refs/heads/fix/example", head)) == 1

    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert run_push(repo, "refs/heads/fix/example", head) == []
    assert run_push(worktree, "refs/heads/fix/example", head) == []
    assert not verification_records.review_static_unfinished(worktree, head)

    (repo / "src" / "mod.py").write_text("VALUE = 4\n", encoding="utf-8")
    newer_head = commit_all(repo, "follow-up fix")
    assert len(run_push(repo, "refs/heads/fix/example", newer_head)) == 1
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert len(run_push(repo, "refs/heads/fix/example", newer_head)) == 1, "絞った実行は成功記録を作らない"
    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 0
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


def test_simultaneous_successes_survive_in_both_worktrees(tmp_path: pathlib.Path) -> None:
    repo, base = _init_repo(tmp_path)
    run_git(repo, "checkout", "-b", "lane")
    other = tmp_path / "other"
    run_git(repo, "worktree", "add", "-b", "other", str(other), base)
    heads = {}
    for tree in (repo, other):
        (tree / "README.md").write_text(tree.name, encoding="utf-8")
        heads[tree] = commit_all(tree, tree.name)

    start = threading.Barrier(2)

    def record(tree: pathlib.Path) -> None:
        start.wait()
        try:
            verification_records.record_impact_success(tree, heads[tree])
        except Exception:
            start.abort()
            raise
        start.wait()
        verification_records.record_review_static_success(tree, heads[tree], base)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(record, heads))
    for tree, head in heads.items():
        assert not verification_records.needs_review_static(tree, head)
        assert verification_records.previous_review_static_head(tree, base) == head
        assert verification_records.ci_passed(tree, base)


def test_success_survives_other_lanes_until_expiry(tmp_path: pathlib.Path) -> None:
    repo, base = _init_repo(tmp_path)
    run_git(repo, "checkout", "-b", "lane")
    (repo / "src/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    head = commit_all(repo, "change")
    verification_records.record_review_static_success(repo, head, base, now=0)
    verification_records.record_impact_success(repo, head, now=0)
    other = tmp_path / "other"
    run_git(repo, "worktree", "add", "-b", "other", str(other), base)
    for i in range(100):
        verification_records.record_review_static_success(other, f"{i:040x}", base, now=i + 1)
        verification_records.record_impact_success(other, f"{i:040x}", now=i + 1)
    assert not verification_records.needs_review_static(repo, head)
    assert verification_records.previous_review_static_head(repo, base) == head
    assert verification_records.ci_passed(repo, base)
    run_git(other, "checkout", "-b", "same-head", head)
    verification_records.record_review_static_success(other, head, base, now=101)
    assert verification_records.previous_review_static_head(repo, base) == head
    assert verification_records.previous_review_static_head(other, base) == head
    expired = 14 * 86400 + 102
    verification_records.record_review_static_success(other, base, base, now=expired)
    verification_records.record_impact_success(other, base, now=expired)
    assert verification_records.needs_review_static(repo, head)
    assert not verification_records.ci_passed(repo, base)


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
    verification_records.record_impact_success(repo, lane_tip)

    run_git(repo, "checkout", "develop")
    (repo / "README.md").write_text("# develop advance 1\n", encoding="utf-8")
    develop_1 = commit_all(repo, "develop advance 1")

    run_git(repo, "checkout", "lane")
    run_git(repo, "merge", "--no-ff", "--no-edit", develop_1)
    _stub_precommit_checks(monkeypatch, repo)
    assert pyfltr_precommit.main(["--integration", develop_1]) == 0, capsys.readouterr().err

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
        verification_records.record_impact_success(repo, lane_tip)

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
    assert "候補のCIの成功記録が無い" in capsys.readouterr().err
