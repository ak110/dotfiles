import pathlib

import pytest

from agent_toolkit._atk import lane_merge_preflight

_REST = "- 確認: 直った\n"


def _check(prevention: str, source: str = "process-loop") -> None:
    text = (
        f"---\ntarget_repo: example.com/a/b\nkind: bug\nsource: {source}\nmerge_branch: handoff/x\n---\n\n{prevention}{_REST}"
    )
    lane_merge_preflight.preflight(text, pathlib.Path.cwd(), "develop")


@pytest.fixture(autouse=True)
def _no_shared_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_merge_preflight, "shared_branches", lambda *_args: {"develop"})


@pytest.mark.parametrize(
    "line",
    [
        "- 再発防止: 別の入口 → 共通の検査\n",
        "- **再発防止:** `別の入口` → 共通の検査\n",
        "- 再発防止:\n  - 別の入口 → 共通の検査\n",
    ],
)
def test_accepts_written_prevention(line: str) -> None:
    _check(line)


@pytest.mark.parametrize("line", ["", "- 再発防止:\n", "- **再発防止:** \n", "- 再発防止: ``\n"])
def test_rejects_missing_or_empty_prevention(line: str) -> None:
    with pytest.raises(ValueError, match="再発防止"):
        _check(line)


def test_reverts_need_no_prevention() -> None:
    _check("", source="revert")
