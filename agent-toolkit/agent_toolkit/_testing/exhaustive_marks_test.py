import importlib
import sys

import pytest

from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_TIMEOUT, _CPU_LIMIT, _HEAVY = HEAVY_SCENARIO_MARKS
_GIT_SYNC_MODE = "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS"
_RUNNER_MODE = "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS"


def _parameters(module_name: str, function_name: str) -> list:
    function = getattr(importlib.import_module(module_name), function_name)
    (parametrize,) = [mark for mark in function.pytestmark if mark.name == "parametrize"]
    return list(parametrize.args[1])


@pytest.mark.parametrize(
    ("module_name", "function_name", "heavy"),
    [
        (
            "agent_toolkit._atk.wi.operation_permissions_interleaving_test",
            "test_every_interleaving_keeps_approval_contract",
            lambda parameter: parameter.values[0].revoke,
        ),
        (
            "agent_toolkit._atk.lane_allocation_interleaving_test",
            "test_every_interleaving_keeps_lane_allocation_contract",
            lambda _parameter: True,
        ),
        (
            "agent_toolkit._agents_server.runner_interleaving_test",
            "test_every_kill_and_arrival_keeps_requests_and_results",
            lambda _parameter: True,
        ),
    ],
)
def test_heavy_scenarios_disable_whole_test_timeout_and_light_ones_keep_default(module_name, function_name, heavy):
    parameters = _parameters(module_name, function_name)
    heavy_parameters = [parameter for parameter in parameters if heavy(parameter)]
    assert heavy_parameters
    for parameter in parameters:
        names = {mark.name for mark in parameter.marks}
        if heavy(parameter):
            assert _TIMEOUT in parameter.marks, parameter.id
            assert _CPU_LIMIT in parameter.marks, parameter.id
            assert _HEAVY in parameter.marks, parameter.id
        else:
            assert "timeout" not in names, parameter.id
            assert "cpu_limit" not in names, parameter.id


@pytest.mark.parametrize(
    "module_name",
    ["agent_toolkit._atk.git_sync_interleaving_test", "agent_toolkit._atk.loop.message_box_interleaving_test"],
)
def test_git_sync_interleavings_disable_whole_test_timeout(module_name):
    marks = importlib.import_module(module_name).pytestmark
    assert _TIMEOUT in marks and _CPU_LIMIT in marks


@pytest.mark.parametrize(
    ("module_name", "variable", "value"),
    [
        ("agent_toolkit._atk.git_sync_interleaving_test", _GIT_SYNC_MODE, "all"),
        ("agent_toolkit._atk.loop.message_box_interleaving_test", _GIT_SYNC_MODE, "all"),
        ("agent_toolkit._agents_server.runner_interleaving_test", _RUNNER_MODE, "all"),
        ("agent_toolkit._agents_server.runner_interleaving_test", _RUNNER_MODE, "short"),
    ],
)
def test_interleavings_run_only_when_selected(module_name, variable, value, monkeypatch):
    modules = {"agent_toolkit._atk.git_sync_interleaving_test", module_name}
    for name in modules:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delenv(variable, raising=False)
    with pytest.raises(pytest.skip.Exception):
        importlib.import_module(module_name).pytest_generate_tests(None)
    for name in modules:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setenv(variable, value)
    importlib.import_module(module_name).pytest_generate_tests(None)
