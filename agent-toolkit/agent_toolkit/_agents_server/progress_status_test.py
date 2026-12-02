import json
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_status
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _setup_notes, _write_awi_file


def test_status_defaults_to_local_read_and_pulls_only_on_request(tmp_path, monkeypatch):
    one = git_repository.init_repository(tmp_path / "one", origin="https://example.test/team/one.git")
    two = git_repository.init_repository(tmp_path / "two", origin="https://example.test/team/two.git")
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    one_id, two_id = "example.test/team/one", "example.test/team/two"
    _write_awi_file(notes, "20261123-144500-001.md", target_repo=one_id)
    _write_awi_file(notes, "20261123-144500-002.md", target_repo=two_id)
    git_repository.commit_all(notes, "initial queue")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    publisher = tmp_path / "publisher"
    git_repository.run_git(tmp_path, "clone", "-b", "main", str(remote), str(publisher))
    _write_awi_file(publisher, "20261123-144500-003.md", target_repo=one_id)
    git_repository.commit_all(publisher, "external addition")
    git_repository.run_git(publisher, "push")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps(
            {repo: {"edit": "allow", "path": str(path), "process_loop": True} for repo, path in ((one_id, one), (two_id, two))}
        ),
    )
    monkeypatch.setenv("AI_AGENT", "1")

    def invoke(*args):
        result = subprocess.run(
            [sys.executable, "-m", "agent_toolkit.atk", "status", *args],
            capture_output=True,
            timeout=30,
            encoding="utf-8",
            cwd=one,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    head = git_repository.run_git(notes, "rev-parse", "HEAD").stdout
    result = json.loads(invoke())
    assert {row["repo"]: row["processable"] for row in result["repositories"]} == {one_id: 1, two_id: 1}
    assert result["freshness"]["wi_queue"] == "local"
    assert all(row["live_lanes"] is None for row in result["repositories"])
    assert any(item["source"] == "sessions" for item in result["unconfirmed"])
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout == head

    pulled = json.loads(invoke("--pull", "--target-repo", str(one)))
    assert [(row["repo"], row["processable"]) for row in pulled["repositories"]] == [(one_id, 2)]
    assert pulled["freshness"]["wi_queue"] == "pulled"
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout != head
    monkeypatch.delenv("AI_AGENT")
    text = invoke("--target-repo", str(one))
    assert "要対応:" in text and one_id in text and "処理可能2件" in text and two_id not in text


@pytest.mark.parametrize("worker", [False, True])
def test_quiet_lane_distinguishes_live_commands_from_a_stall(tmp_path, monkeypatch, worker):
    lane = ("gh.test/team/repo@next", "lane-session")
    worktree = pathlib.Path(tmp_path)
    assigned = progress_evidence.Assignments(
        live_sessions=frozenset({lane[1]}),
        lane_worktrees={lane: worktree},
        last_activity={lane[1]: "1970-01-01T00:02:00Z"},
        session_rows={
            lane[1]: {
                "model": "model",
                "updated_at": "1970-01-01T00:02:00Z",
                "context_tokens": 4321,
                "context_usage": 0.1,
            }
        },
        lane_records={lane: progress_evidence.LaneEvidence("lane-01", frozenset({"a.md"}), frozenset())},
    )
    monkeypatch.setattr(progress_evidence, "_last_commit", lambda *_: 100)
    report = progress_status.Report()
    progress_status._sessions(report, assigned, {lane: worker}, 2000)  # noqa: SLF001  # pylint: disable=protected-access
    assert report.lanes[0]["command_active"] is worker
    assert [item["kind"] for item in report.attention] == ([] if worker else ["lane_stalled"])
    assert report.sessions == [{"model": "model", "session_id": lane[1], "seconds_since_activity": 1880}]
