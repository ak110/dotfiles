"""統合先と取り込み元の系統で公開済みのcommitを、統合前と公開前の照合から外すことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest

pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("own_process_tree")]
_REPO_ID = "github.com/test/repo"


def _register(monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path, branches: list[str], merge_from: dict[str, str]) -> None:
    entry = {"edit": "allow", "path": str(repo), "branches": branches, "default_branch": branches[0], "merge_from": merge_from}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO_ID: entry}))


@pytest.mark.parametrize("case", ["upstream", "registered", "merge-from", "unpublished", "unknown-line"])
@pytest.mark.cpu_limit(5.0, reason="公開済みのcommitを取り込んだレーンの統合前検査を、実Gitの系統の構成ごとに通す。")
def test_published_commits_of_idle_wi_do_not_block_integration(flow: _Flow, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wi, stray = (_add_awi(flow, title) for title in ("今回", "公開済み"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "switch", "--detach", "--quiet", base)
    (worktree / "published.txt").write_text("公開済み\n", encoding="utf-8")
    published = git_repository.commit_all(worktree, f"fix: 公開済みの修正\n\nWI: {stray}")
    git_repository.run_git(worktree, "switch", "--quiet", lane["branch"])
    git_repository.run_git(worktree, "merge", "--no-ff", "--no-edit", "--quiet", published)
    head = _implement(flow, lane, wi)

    refs = {"main": base}
    if case == "registered":
        refs = {"main": published}
        _register(monkeypatch, flow.repo, ["main"], {})
    elif case == "merge-from":
        refs = {"main": base, "develop": published}
        _register(monkeypatch, flow.repo, ["main", "develop"], {"main": "develop"})
    elif case in {"upstream", "unknown-line"}:
        refs = {"next": published}
    for name, oid in refs.items():
        git_repository.run_git(flow.repo, "update-ref", f"refs/remotes/origin/{name}", oid)
    if case == "upstream":
        git_repository.run_git(flow.repo, "config", "branch.main.remote", "origin")
        git_repository.run_git(flow.repo, "config", "branch.main.merge", "refs/heads/next")

    manifest = _manifest(flow, [{"name": wi, "commands": [_adopt(flow, wi, head)]}], processed_wis=[wi])
    code, _, err = _integrate(flow, lane, head, manifest, "--check-only")
    if case in {"unpublished", "unknown-line"}:
        assert code == 2 and f"- {stray}（状態 inbox）: {published}" in err, err
        return
    assert code == 0, err
    if case == "merge-from":
        code, _, err = _integrate(flow, lane, head, manifest)
        assert code == 0, err
        assert _published(flow, base, head) == {wi: "adopted"}
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES")
        code, _, err = _check_publication(flow, base, head)
        assert code == 1 and stray in err, err
