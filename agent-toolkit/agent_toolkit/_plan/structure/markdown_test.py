import pytest

from agent_toolkit._common import markdown_headings
from agent_toolkit._plan.structure import markdown as plan_markdown

pytestmark = pytest.mark.windows


def test_markdown_table_keeps_first_and_last_row_locations() -> None:
    source = "| 項目 | 内容 |\n| --- | --- |\n| 先頭 | 一。 |\n| 末尾 | 二。 |"
    lines: list[tuple[int, str]] = list(enumerate(source.splitlines(), start=7))

    table = plan_markdown.extract_tables(lines)[0]

    assert table.row_location(0) == "9行目: | 先頭 | 一。 |"
    assert table.row_location(1) == "10行目: | 末尾 | 二。 |"


@pytest.mark.parametrize(
    "content",
    [
        "# 主題\n本文中\ufeffの文字\n",
        "## 節\n本文\n",
        "---\nkey: value\n---\n# 主題\n",
        "```text\n# 偽見出し\n```\n# 主題\n",
    ],
)
def test_bom_structure_matches_plain_input(content: str) -> None:
    """見出し・管理情報・先頭フェンスで同じ行位置を認識し、文中のBOMは保持する。"""
    marked = "\ufeff" + content
    assert plan_markdown.extract_headings(marked) == plan_markdown.extract_headings(content)
    assert plan_markdown.markdown_body_start_index(marked) == plan_markdown.markdown_body_start_index(content)
    assert list(plan_markdown.iter_markdown_body_lines(marked)) == list(plan_markdown.iter_markdown_body_lines(content))
    for level in (1, 2):
        before = [(token.map, title) for token, title in markdown_headings.top_level_atx_headings(content, level)]
        after = [(token.map, title) for token, title in markdown_headings.top_level_atx_headings(marked, level)]
        assert after == before


@pytest.mark.parametrize("index", [-1, 2])
def test_markdown_table_returns_empty_location_for_out_of_range_index(index: int) -> None:
    table = plan_markdown.MarkdownTable(1, ("項目",), (("値",),), (3,), ("| 値 |",))

    assert table.row_location(index) == ""


@pytest.mark.parametrize(
    "table",
    [
        "| 項目 | 内容 |\n| --- | --- |\n| 母集団 | 全体。 |",
        "| 項目 | 内容 |\n| - | - |\n| 母集団 | 全体。 |",
        "| 項目 | 内容 |\n|:-:|:-:|\n| 母集団 | 全体。 |",
        "項目 | 内容\n--- | ---\n母集団 | 全体。",
    ],
)
def test_extract_tables_accepts_gfm_notations(table: str) -> None:
    lines: list[tuple[int, str]] = list(enumerate(table.splitlines(), start=1))
    assert plan_markdown.extract_tables(lines) == [
        plan_markdown.MarkdownTable(
            1,
            ("項目", "内容"),
            (("母集団", "全体。"),),
            (3,),
            (table.splitlines()[2],),
        )
    ]


def test_extract_tables_keeps_row_column_count() -> None:
    table = "| A | B |\n| --- | --- |\n| 1 | 2 | 3 |\n| 4 |"
    lines: list[tuple[int, str]] = list(enumerate(table.splitlines(), start=1))
    assert plan_markdown.extract_tables(lines)[0].rows == (("1", "2", "3"), ("4",))


def test_markdown_body_lines_exclude_frontmatter_fences_and_comments() -> None:
    content = """---
title: x
---
## 実在

```text
## フェンス内
```

<!--
## コメント内
-->
"""
    headings = [line for _lineno, line in plan_markdown.iter_markdown_body_lines(content) if line.startswith("## ")]
    assert headings == ["## 実在"]
