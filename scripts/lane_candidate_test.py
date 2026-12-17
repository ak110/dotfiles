"""統合の前の検証が、成功記録・全件が要る時・CIだけの検査の条件で選ぶ操作を確かめる。  pyfltr: allow-comment"""

import pathlib

import ci_candidate
import lane_candidate
import lane_pytest_impact
import pytest
import verification_records
from agent_toolkit._testing.git_repository import commit_all, init_repository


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

    monkeypatch.setattr(lane_pytest_impact, "main", run_impact)
    monkeypatch.setattr(ci_candidate, "main", run_ci)
    assert lane_candidate.main([base]) == expected
    assert seen == calls
