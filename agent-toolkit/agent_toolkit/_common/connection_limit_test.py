import pathlib

import pytest

from agent_toolkit._common import connection_limit, mcp_environment, runtime_environment


def test_connection_limit_survives_reconnect_without_leaking_to_another_conversation(tmp_path: pathlib.Path) -> None:
    chosen = {connection_limit.ENV: "claude:payg"}
    assert connection_limit.ENV in mcp_environment.environment_variable_names(())
    assert connection_limit.bind_session("origin", chosen, tmp_path) == chosen
    assert connection_limit.bind_session("origin", {}, tmp_path) == chosen
    assert connection_limit.bind_session("unrelated", {}, tmp_path) == {}
    with pytest.raises(ValueError, match="固定"):
        connection_limit.bind_session("origin", {connection_limit.ENV: "codex:subscription"}, tmp_path)
    with runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path)):
        with pytest.raises(ValueError, match="固定"):
            connection_limit.require_session_scope("origin", tmp_path)
        connection_limit.require_session_scope("unrelated", tmp_path)
    with runtime_environment.bind(runtime_environment.CallerContext(chosen, tmp_path)):
        connection_limit.require_session_scope("origin", tmp_path)
