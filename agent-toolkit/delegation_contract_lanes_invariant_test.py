"""委譲契約の主題別不変条件を検証する。"""

import pathlib

from agent_toolkit._common import task_documents

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent


def test_lane_owner_integrates_without_waiting_for_a_reply() -> None:
    """レーン担当は計画から統合か引き渡しまで返事を待たないため、許可と統合入力を送る継続を持たない。  pyfltr: allow-comment

    統合の入力（`lane-integration.subagent.md`）はレーン担当が自分で決めるので、委譲元から送る継続の契約にしない。
    """
    executor = task_documents.read_declaration(task_documents.require_role_document(_PLUGIN_ROOT, "exec"))
    integration_path = task_documents.require_role_document(_PLUGIN_ROOT, "lane-integration")
    integration = task_documents.read_declaration(integration_path)
    assert isinstance(executor, task_documents.TaskDocumentDeclaration)
    assert isinstance(integration, task_documents.TaskDocumentDeclaration)

    assert [item.instruction for item in executor.continuations] == ["レビュー指摘の対応をせよ"]
    assert task_documents.continuation_owner(integration_path, integration) is None
    assert {"統合完了", "引き渡し完了"} <= set(executor.result_heads)
