"""委譲契約の主題別不変条件を検証する。"""

import pathlib
import re

from agent_toolkit._common import task_documents
from agent_toolkit._plan import selection
from agent_toolkit._testing.delegation_contract_support import _h2_section

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent
_SELECTION_FORMAT = "process-wi/references/process-wi-selection-format.md"


def test_selection_template_names_fields_read_by_selection_checks() -> None:
    """選定結果の書式の雛形は、`atk run-script pick-wi-check`が`selection.py`の欄名で読む欄を持つ。  pyfltr: allow-comment

    雛形の欄名が本番の欄名とずれると、雛形どおりに書いた選定結果が検査で拒否される。
    """
    text = (_PLUGIN_ROOT / "skills" / _SELECTION_FORMAT).read_text(encoding="utf-8")
    template = _h2_section(text, "選定結果の書式").split("```yaml\n", maxsplit=1)[1].split("```", maxsplit=1)[0]
    fields = set(re.findall(r"^\s*([^\s:#'-][^:]*):", template, flags=re.MULTILINE))
    expected = {
        selection.WRITE_FILES_KEY,
        selection.PUBLIC_WRITE_FILES_KEY,
        selection.EXCLUDED_PATHS_KEY,
        selection.START_DEPENDENCIES_KEY,
        selection.LANE_OVERLAPS_KEY,
    }
    assert expected <= fields, expected - fields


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
