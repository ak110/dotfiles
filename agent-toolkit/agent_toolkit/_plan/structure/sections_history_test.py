import pytest

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._plan.structure import constants as plan_constants
from agent_toolkit._plan.structure import sections_history as plan_history

pytestmark = pytest.mark.windows

_PROGRESS = plan_constants.PLAN_H2_PROGRESS
_OVERVIEW = plan_constants.PLAN_H2_OVERVIEW


def test_progress_log_rows_returns_rows_in_document_order() -> None:
    content = (
        "# plan\n\n"
        f"## {_PROGRESS}\n\n"
        "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"
        "| 2026-09-09 10:00 | 先の工程 | 終了コード0 |\n"
        "| 2026-09-09 11:00 | 後の工程 | 警告0件 |\n"
    )

    assert plan_history.progress_log_rows(content) == [
        ("2026-09-09 10:00", "先の工程", "終了コード0"),
        ("2026-09-09 11:00", "後の工程", "警告0件"),
    ]


def test_progress_log_rows_returns_empty_list_for_row_less_table() -> None:
    content = f"# plan\n\n## {_PROGRESS}\n\n| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"

    assert not plan_history.progress_log_rows(content)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (f"# plan\n\n## {_OVERVIEW}\n\n概要だけ。\n", "が無い"),
        (f"# plan\n\n## {_PROGRESS}\n\n表の無い本文。\n", "の固定表が無い"),
        (
            f"# plan\n\n## {_PROGRESS}\n\n"
            "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n| 2026-09-09 10:00 | 工程 |\n",
            "列数が一致しない",
        ),
    ],
)
def test_progress_log_rows_rejects_broken_structure(content: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        plan_history.progress_log_rows(content)


@pytest.mark.parametrize(
    "content",
    [
        f"# plan\n\n## {_OVERVIEW}\n\n概要だけ。\n",
        f"# plan\n\n## {_PROGRESS}\n\n表の無い本文。\n",
    ],
)
def test_progress_log_rows_missing_table_states_next_action(content: str) -> None:
    with pytest.raises(_next_action.ActionableError) as raised:
        plan_history.progress_log_rows(content)
    assert f"`## {_PROGRESS}`見出しと、表頭" in raised.value.next_action
