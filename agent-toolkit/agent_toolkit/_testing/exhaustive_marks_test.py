import importlib

import pytest

from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_TIMEOUT, _CPU_LIMIT = HEAVY_SCENARIO_MARKS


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
            "agent_toolkit._agents_server.service_update_interleaving_test",
            "test_update_preparation_keeps_single_writer_and_progress",
            lambda parameter: (
                parameter.values[0].name
                not in importlib.import_module("agent_toolkit._agents_server.service_update_interleaving_test")._QUICK
            ),  # pylint: disable=protected-access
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
        else:
            assert "timeout" not in names, parameter.id
            assert "cpu_limit" not in names, parameter.id


def test_git_sync_interleavings_disable_whole_test_timeout_for_every_test():
    module = importlib.import_module("agent_toolkit._atk.git_sync_interleaving_test")
    assert _TIMEOUT in module.pytestmark and _CPU_LIMIT in module.pytestmark
