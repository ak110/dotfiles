"""着手後のWIの更新と、撤去したWIの版の照合の旧い入力で、統合・採否・表示が止まらないことを公開CLIで通す。

準備と操作は`agent_toolkit/_testing/process_flow_support.py`を`process_flow_e2e_test.py`と共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import types

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _generate as _generate
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _other_notes as _other_notes
from agent_toolkit._testing.process_flow_support import _push_wi_update as _push_wi_update
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)

_STALE = "0" * 40


@pytest.mark.parametrize("old_inputs", [False, True])
def test_integration_adopts_wi_updated_after_start(flow: _Flow, old_inputs: bool) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    flow.ok("wi", "commit")
    flow.assert_notes_synced()
    record = _create_lane(flow, selection, "lane-01")
    first_commit = _implement(flow, record, first)
    head = _implement(flow, record, second)
    # 旧い手順が着手時に控えた版（そのWIを最後に変えたcommit）を、更新の前に取っておく。  pyfltr: allow-comment
    started = {wi: git_repository.git_output(flow.notes, "log", "-1", "--format=%H", "--", f"*/{wi}") for wi in (first, second)}
    other = _other_notes(flow)
    _push_wi_update(other, first)
    git_repository.run_git(flow.notes, "pull", "--quiet", "--ff-only")
    wis = [
        {"name": wi, "commands": [_adopt(flow, wi, commit, legacy_revision=started[wi] if old_inputs else None)]}
        for wi, commit in ((first, first_commit), (second, head))
    ]
    extra = {"wi_revisions": started} if old_inputs else {}
    manifest = _manifest(flow, wis, **extra)

    code, state, err = _integrate(flow, record, head, manifest)

    assert code == 0 and state["phase"] == "finalized", err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
    assert _state(flow, first) == _state(flow, second) == "adopted"
    assert "別の環境からの追記。" in flow.ok("wi", "show", first)


def test_removed_revision_options_show_and_transition_as_usual(flow: _Flow) -> None:
    name = _add_awi(flow, "show")
    synced, skipped = (_add_awi(flow, title) for title in ("synced", "skipped"))
    flow.ok("wi", "commit")
    ordinary = flow.ok("wi", "show", name)
    assert f"### {name}" in ordinary
    for flags in (("--with-revision",), ("--revision-only",), ("--revision-only", "--expect-revision", _STALE)):
        assert flow.ok("wi", "show", name, *flags) == ordinary, flags
    code, out, err = flow.atk("wi", "show", "--expect-revisions", json.dumps({name: _STALE}))
    assert (code, out) == (0, ""), err
    flow.ok("wi", "start-processing", synced, skipped, "--target-repo", str(flow.repo))
    for wi, flags in ((synced, ()), (skipped, ("--skip-push",))):
        flow.ok("wi", "reject", wi, "--expect-revision", _STALE, *flags, "--target-repo", str(flow.repo))
        assert _state(flow, wi) == "rejected"


@pytest.mark.parametrize("peer_change", ["none", "other-file"])
def test_leased_state_transition_resends_after_temporary_rejection(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, peer_change: str
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    name = _add_awi(flow, "retry")
    flow.ok("wi", "commit")
    flow.ok("wi", "start-processing", name, "--target-repo", str(flow.repo))
    remote = flow.tmp / "notes-remote.git"
    advanced = None
    if peer_change != "none":
        other = _other_notes(flow)
        (other / "unrelated.md").write_text("別の主体\n", encoding="utf-8")
        advanced = git_repository.commit_all(other, "別の主体の更新")
        git_repository.run_git(other, "push", "--quiet", "origin", "HEAD:refs/heads/peer")
    rejections = reject_pushes(remote, "incorrect old value provided", advance_to=advanced)
    waits: list[float] = []
    monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(sleep=waits.append), raising=False)

    code, _out, err = flow.atk("wi", "reject", name, "--target-repo", str(flow.repo), "--note=再送の確認")

    assert code == 0, err
    assert waits == ([] if advanced else [2.0]), (err, rejections.read_text(encoding="utf-8"))
    assert rejections.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
    assert _state(flow, name) == "rejected"
    flow.assert_notes_synced()
