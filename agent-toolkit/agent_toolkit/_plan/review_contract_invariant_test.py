import pathlib

from agent_toolkit._plan import review_contract


def test_documented_bullet_condition_table_is_accepted() -> None:
    name = "20261203-000000-001.md"
    guide = pathlib.Path(__file__).parents[2] / "skills/exec-review-conditions/references/review-contract.md"
    example = guide.read_text(encoding="utf-8").split("例えば、原本に逐語引用1件", 1)[1]
    _intro, conditions, table = example.split("```", 2)
    original = (
        "---\ntype: awi\nsource: fix\n---\n\n"
        "## 反映内容と反映先\n\n- 入力を検査する。\n\n"
        "## ユーザー指摘の逐語引用\n\n> 入力を検査して。\n\n" + conditions.removeprefix("markdown\n")
    )
    originals = {name: original}
    review_contract.validate(table, review_contract.condition_requirements(originals), originals=originals)
