from agent_toolkit._agents_server import progress_evidence
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.wi import listing


def test_missing_worker_record_keeps_assignment_unknown_without_live_workers() -> None:
    managed_temp.resolve_session_temp("owner")
    snapshot = listing.ProgressWiSnapshot((), (), ())
    state = {"agents_server_sessions": {"missing": {"owner_agent_id": "main"}}}
    assert progress_evidence.assignments("owner", snapshot, {}, 0, environment={}).complete
    result = progress_evidence.assignments("owner", snapshot, state, 0, environment={})
    assert not result.complete
    assert result.for_wi("example.test/team/repo", "20261229-120000-001.md") is None
