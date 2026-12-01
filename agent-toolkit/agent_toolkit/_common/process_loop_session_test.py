import pytest

from agent_toolkit._common.process_loop_session import (
    claim_process_loop_session,
    is_identified_process_loop_session,
    is_process_loop_session,
    prepare_rotation_launch,
    rotation_predecessors,
)
from agent_toolkit._common.state_paths import state_dir


@pytest.mark.parametrize(
    ("session_id", "environ", "expected"),
    [
        ("parent", {}, False),
        ("parent", {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "0"}, False),
        ("parent", {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1"}, True),
        (
            "parent",
            {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent"},
            True,
        ),
        (
            "nested",
            {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent"},
            False,
        ),
        (
            None,
            {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent"},
            False,
        ),
        (
            "parent",
            {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": ""},
            False,
        ),
    ],
)
def test_process_loop_session_identity(session_id: str | None, environ: dict[str, str], expected: bool) -> None:
    assert is_process_loop_session(session_id, environ) is expected


_CLAIM = {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM": "launch-1"}


def test_first_session_start_claims_coordinator_id() -> None:
    assert is_process_loop_session("nested", _CLAIM)
    assert not is_identified_process_loop_session("coordinator", _CLAIM)

    claim_process_loop_session("coordinator", _CLAIM)
    claim_process_loop_session("nested", _CLAIM)

    assert is_process_loop_session("coordinator", _CLAIM)
    assert is_identified_process_loop_session("coordinator", _CLAIM)
    assert not is_process_loop_session("nested", _CLAIM)
    assert not is_identified_process_loop_session("nested", _CLAIM)
    assert not is_identified_process_loop_session("coordinator", {**_CLAIM, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "0"})


@pytest.mark.parametrize(
    "environ",
    [
        {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1"},
        {**_CLAIM, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent"},
        {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM": "launch-1"},
    ],
)
def test_claim_is_ignored_without_claim_token_or_with_passed_id(environ: dict[str, str]) -> None:
    claim_process_loop_session("other", environ)
    assert not is_identified_process_loop_session("other", environ)


def test_identified_requires_passed_or_claimed_id() -> None:
    environ = {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1"}
    assert is_process_loop_session("any", environ)
    assert not is_identified_process_loop_session("any", environ)
    assert is_identified_process_loop_session("parent", {**environ, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent"})


def test_rotation_lineage_is_bound_to_the_first_session_start() -> None:
    env = {**_CLAIM, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM": "launch-2"}
    prepare_rotation_launch(env, "predecessor")
    claim_process_loop_session("successor", env)
    claim_process_loop_session("nested", env)

    assert rotation_predecessors("successor", state_root=state_dir()) == {"predecessor"}
    assert not rotation_predecessors("nested")
    assert not rotation_predecessors("../successor")
