"""統合の前の検証が、変更の種類と成功記録で、候補のCIの通し方を選ぶことを確かめる。  pyfltr: allow-comment"""

import pathlib

import ci_candidate
import lane_candidate
import pyfltr_precommit
import pytest
import verification_records
from agent_toolkit._git.commit_format import verify_publication_candidate
from agent_toolkit._testing.git_repository import commit_all, init_bare_repository, init_repository, run_git


@pytest.mark.parametrize(
    ("name", "recorded", "expected"),
    [
        ("mod.py", False, "ci"),
        ("mod.py", True, "--required-only"),
        ("README.md", False, "--required-only"),
    ],
)
def test_candidate_runs_only_what_is_missing(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    recorded: bool,
    expected: str,
) -> None:
    repo = init_repository(tmp_path / "repo")
    (repo / "base.txt").write_text("1\n", encoding="utf-8")
    base = commit_all(repo, "base")
    (repo / name).write_text("2\n", encoding="utf-8")
    head = commit_all(repo, "change")
    if recorded:
        verification_records.record_impact_success(repo, head)
    monkeypatch.chdir(repo)
    seen: list[str] = []

    def run_ci(argv: list[str]) -> int:
        assert argv[-1] == base
        seen.append(argv[0] if len(argv) > 1 else "ci")
        return 0

    def quick(argv: list[str]) -> int:
        assert argv == ["--review-static", base]
        seen.append("quick")
        return 0

    monkeypatch.setattr(pyfltr_precommit, "main", quick)
    monkeypatch.setattr(ci_candidate, "main", run_ci)
    assert lane_candidate.main([base]) == 0
    assert seen == ["quick", expected]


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

    def ci(_argv: list[str]) -> int:
        calls.append("ci")
        return 0

    monkeypatch.setattr(pyfltr_precommit, "main", quick)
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
        assert code == 0 and calls == ["quick", "ci"]


@pytest.mark.parametrize(
    ("ci_code", "expected"),
    [(0, 0), (1, 1), (2, 75), (3, 75), (4, 75), (5, 5), (6, 6), (7, 7), (8, 8)],
)
def test_candidate_distinguishes_pending_ci_from_test_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ci_code: int, expected: int
) -> None:
    monkeypatch.setattr(ci_candidate, "main", lambda _argv: ci_code)
    assert lane_candidate._candidate_ci(["base"]) == expected
    assert ("`ci-candidate:`の案内に従い、同じ検証を再実行する" in capsys.readouterr().err) is (expected == 75)
