from agent_toolkit._agents_server import progress_findings
from agent_toolkit._atk.wi.formatters import NewWorkItem


def test_classify_new_wis_uses_merge_branch_regardless_of_source() -> None:
    merge_other_source = NewWorkItem("20261206-000000-001.md", "add-awi-by-user", True)
    merge_implement = NewWorkItem("20261206-000000-002.md", "implement", True)
    regular_implement = NewWorkItem("20261206-000000-003.md", "implement", False)
    regular_other = NewWorkItem("20261206-000000-004.md", "session-review", False)
    tracked = NewWorkItem("20261206-000000-005.md", "process-loop", True, "processing")

    pending, regular, tracked_rows = progress_findings.classify_new_wis(
        [merge_other_source, merge_implement, regular_implement, regular_other, tracked]
    )

    assert pending == [merge_other_source, merge_implement]
    assert regular == [regular_implement, regular_other]
    assert tracked_rows == [tracked]
