import logging
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import codex_spawn_diagnostics, service_transport


def test_disabled_trace_does_not_install_an_observer(monkeypatch):
    monkeypatch.delenv(codex_spawn_diagnostics.ENV, raising=False)
    assert codex_spawn_diagnostics.observe("weekly_usage") is None


@pytest.mark.parametrize("query", ["weekly_usage", "limit_model_catalog", "role_model_catalog"])
@pytest.mark.parametrize("exited", [False, True])
def test_spawn_trace_emits_one_safe_record(monkeypatch, caplog, query, exited):
    monkeypatch.setenv(codex_spawn_diagnostics.ENV, "1")
    identity = Mock(return_value="1234:98765", side_effect=FileNotFoundError("private details") if exited else None)
    monkeypatch.setattr(service_transport, "process_identity", identity)
    caplog.set_level(logging.INFO, logger="agent-toolkit.agents-server.codex")

    observe = codex_spawn_diagnostics.observe(query)
    assert observe is not None
    observe(1234)

    identity.assert_called_once_with(1234)
    suffix = "unavailable pid=1234" if exited else "1234:98765"
    assert caplog.messages == [f"codex_query_spawn operation={query} child={suffix}"]
