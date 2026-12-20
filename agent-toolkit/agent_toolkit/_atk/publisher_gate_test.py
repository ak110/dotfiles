"""場所と呼び出し元による統合先の保護。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import lane_integration, publisher, publisher_gate
from agent_toolkit._atk.loop import place_status
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke

_LOCAL = publisher.Publisher("host", "user", "Linux")
_OTHER = publisher.Publisher("host", "user", "Windows")


@pytest.mark.parametrize("state", ["running", "stopped", "unanswered", None])
@pytest.mark.parametrize("local", [False, True])
def test_only_publisher_status_matters(monkeypatch, state, local) -> None:
    monkeypatch.setattr(publisher, "here", lambda: _LOCAL)
    monkeypatch.setattr(publisher_gate.state_file, "is_running", lambda _: local)
    remote = place_status.RemoteState("alias", "user@host", state, "Windows")
    unrelated = place_status.RemoteState("other", "user@host", "stopped", "Linux")
    monkeypatch.setattr(place_status, "remote_states", lambda: [unrelated, remote] if state else [unrelated])
    assert publisher_gate._allowed(_LOCAL, "interactive")
    assert publisher_gate._allowed(_LOCAL, "standalone") is not local
    assert publisher_gate._allowed(None, "standalone")
    assert not publisher_gate._allowed(_OTHER, "service")
    assert publisher_gate._allowed(_OTHER, "standalone") == (state == "stopped")
    assert publisher_gate._allowed(_OTHER, "interactive") == (state == "stopped")


@pytest.mark.usefixtures("own_process_tree")
def test_other_service_cannot_fast_forward(tmp_path, monkeypatch, capsys) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    tree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    (tree / "change").write_text("reviewed", encoding="utf-8")
    head = git_repository.commit_all(tree, "公開候補")
    args = _integration_args(record, repo, _write_empty_finalization_manifest(tmp_path), head)
    monkeypatch.setattr(lane_integration.git_remote, "resolve_repo_identifier", lambda _: "github.com/example/repo")
    monkeypatch.setattr(publisher_gate, "_caller", lambda: "service")
    monkeypatch.setattr(publisher, "here", lambda: _LOCAL)
    monkeypatch.setattr(publisher, "claim_publisher", lambda _: _OTHER)
    code, _, error = _invoke(capsys, *args)
    assert code and "user@host (Windows)" in error and "lane handoff" in error
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    monkeypatch.setattr(publisher, "claim_publisher", lambda _: _LOCAL)
    code, _, error = _invoke(capsys, *args)
    assert not code, error
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("active", [True, False])
def test_delegate_inherits_launch_route(monkeypatch, active) -> None:
    monkeypatch.setattr(publisher_gate.lease_owner, "holder_sessions", lambda _: ("child",))
    monkeypatch.setattr(
        publisher_gate.session_launchers, "read_launcher", lambda path: "parent" if path.stem == "child" else None
    )
    monkeypatch.setattr(publisher_gate.state_file, "read", lambda _: {"orchestrator": "parent" if active else "other"})
    monkeypatch.setattr(
        publisher_gate.session_state,
        "read_state",
        lambda name: {publisher_gate.session_state.PROCESS_WI_STATE_KEY: name == "parent"},
    )
    assert publisher_gate._caller() == ("service" if active else "standalone")
