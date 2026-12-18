"""統合の前の検証が、成功記録・全件が要る時・CIだけの検査の条件で選ぶ操作を確かめる。  pyfltr: allow-comment"""

import pathlib

import ci_candidate
import lane_candidate
import lane_pytest_impact
import pyfltr_precommit
import pytest
import verification_records
from agent_toolkit._git.commit_format import verify_publication_candidate
from agent_toolkit._testing.git_repository import commit_all, init_bare_repository, init_repository, run_git


@pytest.mark.parametrize(
    ("name", "recorded", "impact", "expected", "calls"),
    [
        ("mod.py", False, 0, 0, ["impact", "--required-only"]),
        ("mod.py", False, 1, 1, ["impact"]),
        ("mod.py", False, lane_pytest_impact.FULL_RUN_EXIT, 0, ["impact", "ci"]),
        ("mod.py", True, 1, 0, ["--required-only"]),
        ("README.md", False, 1, 0, ["--required-only"]),
    ],
)
def test_candidate_runs_only_what_is_missing(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    recorded: bool,
    impact: int,
    expected: int,
    calls: list[str],
) -> None:
    repo = init_repository(tmp_path / "repo")
    (repo / "base.txt").write_text("1\n", encoding="utf-8")
    base = commit_all(repo, "base")
    (repo / name).write_text("2\n", encoding="utf-8")
    head = commit_all(repo, "change")
    if recorded:
        verification_records.record_impact_success(repo, head, source="lane-pytest-impact")
    monkeypatch.chdir(repo)
    seen: list[str] = []

    def run_impact(_argv: list[str]) -> int:
        seen.append("impact")
        return impact

    def run_ci(argv: list[str]) -> int:
        assert argv[-1] == base
        seen.append(argv[0] if len(argv) > 1 else "ci")
        return 0

    def quick(argv: list[str]) -> int:
        assert argv == ["--review-static", base]
        seen.append("quick")
        return 0

    monkeypatch.setattr(pyfltr_precommit, "main", quick)
    monkeypatch.setattr(lane_pytest_impact, "main", run_impact)
    monkeypatch.setattr(ci_candidate, "main", run_ci)
    assert lane_candidate.main([base]) == expected
    assert seen == ["quick", *calls]


@pytest.mark.parametrize("failure", ["format", "quick", "pass"])
def test_candidate_stops_at_first_failed_gate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    remote = init_bare_repository(tmp_path / "remote", initial_branch="release-test")
    repo = init_repository(tmp_path / "repo", initial_branch="release-test", origin=str(remote), commit_message="base")
    base = lane_candidate.git.output(["rev-parse", "HEAD"], repo)
    run_git(repo, "push", "-u", "origin", "release-test")
    run_git(repo, "switch", "-c", "topic")
    (repo / "mod.py").touch()
    subject = "change 20260101-000000-001.md" if failure == "format" else "change"
    head = commit_all(repo, subject + "\n\nCo-Authored-By: Example <noreply@example.org>")
    monkeypatch.chdir(repo)
    calls: list[str] = []

    def quick(_argv: list[str]) -> int:
        calls.append("quick")
        return 7 if failure == "quick" else 0

    def impact(_argv: list[str]) -> int:
        calls.append("impact")
        return lane_pytest_impact.FULL_RUN_EXIT

    def ci(_argv: list[str]) -> int:
        calls.append("ci")
        return 0

    monkeypatch.setattr(pyfltr_precommit, "main", quick)
    monkeypatch.setattr(lane_pytest_impact, "main", impact)
    monkeypatch.setattr(ci_candidate, "main", ci)
    code = lane_candidate.main(["--target-branch", "release-test", base])
    if failure == "format":
        with pytest.raises(ValueError, match="作業項目のファイル名") as rejected:
            verify_publication_candidate(repo, head, "release-test")
        detail = capsys.readouterr().err
        assert code == 1 and head[:12] in detail and str(rejected.value) in detail
        assert calls == []
    elif failure == "quick":
        assert code == 7 and calls == ["quick"]
    else:
        assert verify_publication_candidate(repo, head, "release-test")["status"] == "passed"
        assert code == 0 and calls == ["quick", "impact", "ci"]


@pytest.mark.parametrize(
    ("ci_code", "expected"),
    [(0, 0), (1, 1), (2, 75), (3, 75), (4, 75), (5, 5), (6, 6), (7, 7), (8, 8)],
)
def test_candidate_distinguishes_pending_ci_from_test_failure(
    monkeypatch: pytest.MonkeyPatch, ci_code: int, expected: int
) -> None:
    monkeypatch.setattr(ci_candidate, "main", lambda _argv: ci_code)
    assert lane_candidate._candidate_ci(["base"]) == expected
