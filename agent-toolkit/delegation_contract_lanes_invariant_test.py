"""委譲契約の主題別不変条件を検証する。"""

import pathlib

import pytest
from agent_toolkit._common import task_documents

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent


def test_lane_owner_integrates_without_waiting_for_a_reply() -> None:
    """レーン担当は計画から統合か引き渡しまで返事を待たないため、許可と統合入力を送る継続を持たない。  pyfltr: allow-comment

    統合の入力はレーン担当が自分で決めて自分で統合するので、統合を別の担当へ任せる役割文書を置かない。
    """
    executor = task_documents.read_declaration(task_documents.require_role_document(_PLUGIN_ROOT, "exec"))
    assert isinstance(executor, task_documents.TaskDocumentDeclaration)

    assert [item.instruction for item in executor.continuations] == ["レビュー指摘の対応をせよ"]
    assert {"統合完了", "引き渡し完了"} <= set(executor.result_heads)
    with pytest.raises(ValueError, match="役割文書が存在しない"):
        task_documents.require_role_document(_PLUGIN_ROOT, "lane-integration")
