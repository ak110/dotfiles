import pathlib

import pytest

from agent_toolkit._atk import config_repositories, lane_merge_preflight, lane_records
from agent_toolkit._atk.wi import branches

_REST = "- 確認: 直った\n"


def _check(prevention: str, source: str = "process-loop") -> lane_merge_preflight.Problem | None:
    text = (
        f"---\ntarget_repo: example.com/a/b\nkind: bug\nsource: {source}\nmerge_branch: handoff/x\n---\n\n{prevention}{_REST}"
    )
    return lane_merge_preflight.problem("20261226-000000-001.md", text, pathlib.Path.cwd(), "develop")


@pytest.fixture(autouse=True)
def _no_shared_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_records, "git", lambda *_args: "")


def test_registered_branch_is_protected_for_remote_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = config_repositories.BranchSettings(("stable",), "stable", {})
    monkeypatch.setattr(branches, "registry", lambda: {"github.com/test/repo": settings})
    text = "---\ntarget_repo: https://GitHub.com/Test/Repo.git\nmerge_branch: stable\n---\n"
    problem = lane_merge_preflight.problem("20261226-000000-001.md", text, pathlib.Path.cwd(), "develop")
    assert problem is not None and "共有ブランチ: stable" in problem.reason


@pytest.mark.parametrize(
    "line",
    [
        "- 再発防止: 別の入口 → 共通の検査\n",
        "- **再発防止:** `別の入口` → 共通の検査\n",
        "- 再発防止:\n  - 別の入口 → 共通の検査\n",
    ],
)
def test_accepts_written_prevention(line: str) -> None:
    assert _check(line) is None


@pytest.mark.parametrize("line", ["", "- 再発防止:\n", "- **再発防止:** \n", "- 再発防止: ``\n"])
def test_rejects_missing_or_empty_prevention(line: str) -> None:
    problem = _check(line)
    assert problem is not None
    assert problem.reason.startswith("20261226-000000-001.md: ") and "再発防止" in problem.reason


def test_reverts_need_no_prevention() -> None:
    assert _check("", source="revert") is None
