"""委譲契約の主題別不変条件を検証する。"""

import pathlib

from agent_toolkit._common import task_documents

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent


def test_integration_start_sends_only_lane_integration_inputs() -> None:
    executor = task_documents.read_declaration(task_documents.require_role_document(_PLUGIN_ROOT, "exec"))
    integration = task_documents.read_declaration(task_documents.require_role_document(_PLUGIN_ROOT, "lane-integration"))
    assert isinstance(executor, task_documents.TaskDocumentDeclaration)
    assert isinstance(integration, task_documents.TaskDocumentDeclaration)
    start = next(item for item in executor.continuations if item.instruction == "統合開始")

    assert set(start.required) == set(integration.required)
    assert set(start.optional) == set(integration.optional)
    lane_owner_inputs = set(executor.required_for({"担当種別": "レーン担当"})) - set(executor.required)
    assert lane_owner_inputs
    assert not lane_owner_inputs & start.accepted
