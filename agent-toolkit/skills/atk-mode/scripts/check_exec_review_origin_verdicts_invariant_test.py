import pathlib

from check_exec_review_origin_test import _EXPECTED_CATEGORIES

_VERDICTS_TABLE = pathlib.Path(__file__).resolve().parents[2] / "exec-review-conditions" / "references" / "review-record.md"
_VERDICTS_HEADING = "## 条件別判定の区分"


def _table_categories() -> dict[str, str]:
    categories = {}
    section = _VERDICTS_TABLE.read_text(encoding="utf-8").split(_VERDICTS_HEADING, 1)[1].split("\n## ", 1)[0]
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0].startswith("`") and cells[0].endswith("`"):
            categories[cells[0].strip("`")] = cells[1].strip("`")
    return categories


def test_verdict_table_lists_the_categories_the_check_accepts() -> None:
    assert _table_categories() == {category: verdict for category, (verdict, _) in _EXPECTED_CATEGORIES.items()}
