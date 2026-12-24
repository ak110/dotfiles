import pathlib

import pytest
from agent_toolkit._common import task_documents

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent


def test_lane_owner_integrates_without_waiting_for_a_reply() -> None:
    executor = task_documents.read_declaration(task_documents.require_role_document(_PLUGIN_ROOT, "exec"))
    assert isinstance(executor, task_documents.TaskDocumentDeclaration)

    assert [item.instruction for item in executor.continuations] == ["レビュー指摘の対応をせよ"]
    assert {"取り込み完了", "取り込み待ち"} <= set(executor.result_heads)
    with pytest.raises(ValueError, match="役割文書が存在しない"):
        task_documents.require_role_document(_PLUGIN_ROOT, "lane-integration")
