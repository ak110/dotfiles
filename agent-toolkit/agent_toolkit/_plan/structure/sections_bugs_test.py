import pytest

from agent_toolkit._plan.structure import sections_bugs as plan_bugs

pytestmark = pytest.mark.windows


@pytest.mark.parametrize(
    "line",
    [
        "- 類似見直し: 検索した。",
        "* **類似見直し**: 検索した。",
        "+ **類似見直し:** 検索した。",
        "類似見直し：検索した。",
        "    - 類似見直し: 検索した。",
    ],
)
def test_cause_record_lines_accept_line_forms(line: str) -> None:
    assert plan_bugs.cause_record_lines(line) == [plan_bugs.CauseRecordLine(1, "類似見直し", "検索した。")]
