import pytest

from agent_toolkit._testing.process_flow_support import _add_awi, _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = pytest.mark.cpu_limit(4.0, reason="WIの投入とレーンの作成を実Gitと公開CLIで通す。")


def _set_branch(flow: _Flow, wi: str, branch: str) -> None:
    (path,) = flow.notes.rglob(wi)
    body = path.read_text(encoding="utf-8").replace("---\n", f"---\nmerge_branch: {branch}\n", 1)
    path.write_text(body, encoding="utf-8")


def test_create_requires_complete_group(flow: _Flow) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "second", "third")]
    for wi in wis:
        _set_branch(flow, wi, "feat/group")
    (path,) = flow.notes.rglob(wis[2])
    path.write_text(
        path.read_text(encoding="utf-8").replace("github.com/test/repo", "https://GitHub.com/Test/Repo.git"), encoding="utf-8"
    )
    flow.ok("wi", "commit")
    code, _, err = flow.atk(
        "lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", "lane-01", "--wi", wis[0], "--wi", wis[1]
    )
    assert code != 0 and wis[2] in err and "merge_branch" in err
