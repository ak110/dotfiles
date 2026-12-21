import pathlib
import re

import pytest

from agent_toolkit._common import next_action
from agent_toolkit._plan import review_contract

_FIRST = "20261125-030100-001.md"
_SECOND = "20261125-030100-002.md"
_TABLE = f"""
| WI | 条件番号 | 区分 | 内容 | 出典 |
| --- | --- | --- | --- | --- |
| {_FIRST} | 1 | 補足条件 | 先頭の文。<br>末尾も保つ。 | 完成条件 1 |
| {_FIRST} | 2 | 主要完成状態 | 変更する。 | 反映内容1 |
| {_SECOND} | 1 | 補足条件 | 比較する。 | 完成条件 1 |
| {_SECOND} | 2 | 主要完成状態 | 変更する。 | 反映内容1 |
"""
_DESIGN_QUOTE = (
    "atk serveの画面、さっき言ったラベルの話だけじゃなく、余白の統一感とか"
    "その他もろもろデザインの基本が全然できてない気がする。もろもろ全体的にちゃんとやれるように改善して。"
)
_REQUIRED = {_FIRST: (1, 1), _SECOND: (1, 1)}
_ORIGINALS = {
    _FIRST: "## 完成条件\n\n1. 先頭の文。\n   末尾も保つ。\n",
    _SECOND: "## 完成条件\n\n1. 比較する。\n",
}


@pytest.mark.parametrize("container", ["現行", "旧形式", "引用外"])
def test_origin_fence_is_one_document_without_hiding_real_requirements(container: str) -> None:
    log = "エラーが発生した。再試行を記録した。\n\nERROR. Check failed!"
    attachment = f"```\n{log}\n```"
    requirements = f"表示を保つ。\n\n{attachment}\n\n保存を確かめる。"
    if container == "引用外":
        body = f"> 表示を保つ。\n\n{attachment}\n\n> 保存を確かめる。"
        accepted = f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1\n"
        accepted += f"{_FIRST} 引用照合2: 除外 — 根拠: 添付ログ\n{_FIRST} 引用除外2.1: 背景 — 根拠: 添付ログ\n"
        accepted += f"{_FIRST} 引用照合3: 達成 — 根拠: 原文要求2\n"
        quoted = ["> 表示を保つ。", log, "> 保存を確かめる。"]
    else:
        prefix = "出所: claude:fixture:1（ユーザーの発話）\n\n" if container == "現行" else ""
        body = f"{prefix}````text\n{requirements}\n````"
        offset = 1 if prefix else 0
        accepted = f"{_FIRST} 引用照合{1 + offset}: 達成 — 根拠: 原文要求1・2\n"
        accepted += f"{_FIRST} 引用除外{1 + offset}.2: 背景 — 根拠: 添付ログ\n"
        if prefix:
            accepted += f"{_FIRST} 引用照合1: 除外 — 根拠: 出所\n{_FIRST} 引用除外1.1: 背景 — 根拠: 出所\n"
        quoted = (["出所: claude:fixture:1（ユーザーの発話）"] if prefix else []) + [requirements]
    original = f"## ユーザー発言の逐語引用\n\n{body}\n"
    for index, text in enumerate(("表示を保つ。", "保存を確かめる。"), 1):
        accepted += f"{_FIRST} 原文要求{index}「{text}」: 達成 — 根拠: 受入試験\n"
    assert review_contract.quoted_passages(original) == quoted
    review_contract.validate_origin_verdicts(accepted, {_FIRST: original})
    without_second = "\n".join(line for line in accepted.splitlines() if not line.startswith(f"{_FIRST} 原文要求2"))
    with pytest.raises(ValueError, match="原文要求2"):
        review_contract.validate_origin_verdicts(without_second, {_FIRST: original})


@pytest.mark.parametrize("case", ["category", "numbers", "summary", "summary-spaced-path", "summary-pipe-path", "overlap"])
def test_supplement_diagnostic_explains_the_accepted_form(tmp_path: pathlib.Path, case: str) -> None:
    first = f"| {_FIRST} | 1 | 補足条件 | 先頭の文。<br>末尾も保つ。 | 完成条件 1 |"
    second = f"| {_FIRST} | 2 | 補足条件 | 別の条件。 | 完成条件 2 |"
    original = {**_ORIGINALS, _FIRST: "## 完成条件\n\n- 先頭の文。\n  末尾も保つ。\n- 別の条件。\n"}
    required = {**_REQUIRED, _FIRST: (2, 1)}
    directory = {"summary-spaced-path": "Review  Work", "summary-pipe-path": "Review|Work"}.get(case, "fixture")
    path = tmp_path / directory / _FIRST
    paths = {_FIRST: path}
    table = _TABLE.replace(first, f"{first}\n{second}").replace(
        f"| {_FIRST} | 2 | 主要完成状態", f"| {_FIRST} | R1 | 主要完成状態"
    )
    match case:
        case "category":
            bad = table.replace(first, first.replace("補足条件", "主要完成状態")).replace(
                second, second.replace("補足条件", "主要完成状態")
            )
            expected = "補足条件 0/2件。## 完成条件の各項目から補足条件を1行ずつ、計2行作る"
        case "numbers":
            bad = table.replace(first, first.replace("| 1 |", "| 3 |")).replace(second, second.replace("| 2 |", "| 4 |"))
            expected = "原本にない補足条件 3。使用する補足条件の番号: 1、2"
        case "summary" | "summary-spaced-path" | "summary-pipe-path":
            bad = table.replace("先頭の文。<br>末尾も保つ。", "先頭の文。")
            if case == "summary-spaced-path":
                expected = "折返しには空白1個か <br> を残し、縦棒は \\| とする"
            else:
                escaped_path = str(path).replace("|", r"\|")
                expected = f"参照: {escaped_path}「完成条件」項目1"
        case _:
            bad = table.replace(f"| {_FIRST} | R1 | 主要完成状態", f"| {_FIRST} | 1 | 主要完成状態")
            expected = "条件番号が不正または重複: 1（補足条件、主要完成状態）"
    with pytest.raises(ValueError) as rejected:
        review_contract.validate(bad, required, originals=original, original_paths=paths)
    assert expected in str(rejected.value)
    if case == "numbers":
        assert "原本の補足条件 1 が表にない。使用する補足条件の番号: 1、2" in str(rejected.value)
    if case == "summary-spaced-path":
        assert "参照:" not in str(rejected.value)
    if case in {"summary", "summary-pipe-path"}:
        table = table.replace("先頭の文。<br>末尾も保つ。", expected)
    review_contract.validate(table, required, originals=original, original_paths=paths)


def test_mixed_condition_references_and_table_escaping() -> None:
    name = _FIRST
    original = {name: "## 完成条件\n\n- 先頭の項目の\n  続き。\n\n1. 番号付きの項目。\n\n- `left | right` の両方を保つ。\n"}
    path = pathlib.Path("/fixture/original.md")
    table = (
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {name} | 2 | 補足条件 | 参照: {path}「完成条件」項目2 | 完成条件2 |\n"
        f"| {name} | 1 | 補足条件 | 番号付きの項目。 | 完成条件1 |\n"
        f"| {name} | 3 | 補足条件 | `left \\| right` の両方を保つ。 | 完成条件3 |\n"
    )
    required = review_contract.condition_requirements(original)
    for first in (table, table.replace(f"参照: {path}「完成条件」項目2", "先頭の項目の<br>続き。")):
        review_contract.validate(first, required, originals=original, original_paths={name: path})


@pytest.mark.parametrize("label", ["本人の発話", "ユーザーの発話"])
def test_legacy_quote_list_keeps_only_the_quoted_speech(label: str) -> None:
    original = (
        "---\ntype: awi\n---\n\n# 目的\n\n"
        f"{label}（統括会話 claude:example、2026-11-30）:\n"
        "- 「キャッシュは指定の場所へ置いて。」\n"
        "- 「起動部分を分けて。」\n"
        "- 統括の提案に「OK」。\n"
        "\n- 「別のリストは含めない。」\n"
        "\n## 反映内容と反映先\n\n- 「実装担当の提案。」\n"
        "\n## ユーザー発言の逐語引用\n\n> 正規の引用。\n"
    )
    assert review_contract.quoted_passages(original) == [
        "キャッシュは指定の場所へ置いて。",
        "起動部分を分けて。",
        "> 正規の引用。",
    ]
    assert review_contract.quoted_passages(f"```md\n{original}\n```") == []
    assert review_contract.quoted_passages(f"{label}（統括会話 claude:example）:") == []


@pytest.mark.parametrize(
    ("header", "sections", "expected"),
    [
        ("type: awi", "", None),
        ("type: awi", "## 完成条件\n\n- 確認する。\n", (1, None)),
        ("type: awi\nsource: process-wi", "## 適用範囲\n\n- 対象。\n\n## 完成条件\n\n- 確認する。\n", (1, None)),
        ("type: awi\nsource: process-wi", "## 反映内容と反映先\n\n- 変更する。\n", (0, 1)),
        ("type: uwi", "## 完成条件\n\n- 確認する。\n", None),
    ],
)
def test_condition_counts_follow_the_wi_format(header: str, sections: str, expected: tuple[int, int | None] | None) -> None:
    assert review_contract.required_counts(f"---\n{header}\n---\n\n# 目的\n\n{sections}") == expected


@pytest.mark.parametrize("quote", ["対応したとする。", "根拠の無い要求。", "貼り付けた発話。"])
def test_raw_origin_cannot_be_replaced_by_outcome_or_pasted_text(quote: str) -> None:
    raw = (
        "---\ntype: awi\n---\n\n# 原文\n\n残る作業を確認する。\n"
        "\n```\n貼り付けた発話。\n```\n\n## 処理結果\n\n対応したとする。\n"
    )
    prefix = f"{_FIRST} 原文要求1「"
    suffix = "」: 達成 — 根拠: 作業を確認した。"
    review_contract.validate_origin_verdicts(prefix + "残る作業を確認する。" + suffix, {_FIRST: raw})
    with pytest.raises(ValueError, match="原文形式の本文に一致する原文要求"):
        review_contract.validate_origin_verdicts(prefix + quote + suffix, {_FIRST: raw})


def test_numbered_conditions_preserve_multiline_content_for_each_wi() -> None:
    review_contract.validate(_TABLE, _REQUIRED, originals=_ORIGINALS)


def test_numbered_condition_rejects_truncation_with_same_count_and_number() -> None:
    with pytest.raises(ValueError, match="補足条件 1 が原本の全文と一致しない"):
        review_contract.validate(_TABLE.replace("<br>末尾も保つ。", ""), _REQUIRED, originals=_ORIGINALS)


def test_unescaped_pipe_in_content_is_rejected_with_its_position() -> None:
    table = _TABLE.replace("| 変更する。 | 反映内容1 |", "| 変更 | する。 | 反映内容1 |", 1)
    expected = f"{_FIRST} 2（5行目）: 欄が見出しより多い（6/5）。内容の`|`は`\\|`と書く"
    with pytest.raises(ValueError, match=re.escape(expected)):
        review_contract.validate(table, _REQUIRED, originals=_ORIGINALS)


def test_numbered_conditions_reject_extra_requirement() -> None:
    table = _TABLE + f"| {_SECOND} | 3 | 補足条件 | 比較候補を実装する。 | 背景 |\n"
    with pytest.raises(ValueError, match="原本にない補足条件 3"):
        review_contract.validate(table, _REQUIRED, originals=_ORIGINALS)


def test_background_cannot_create_an_implementation_obligation() -> None:
    table = _TABLE + f"| {_SECOND} | 3 | 主要完成状態 | 比較候補を実装する。 | 調査結果と判断根拠の比較候補 |\n"
    with pytest.raises(ValueError, match="実装義務の出典"):
        review_contract.validate(table, _REQUIRED, originals=_ORIGINALS)


def test_explicit_non_adoption_is_not_a_major_requirement() -> None:
    original = {
        **_ORIGINALS,
        _SECOND: _ORIGINALS[_SECOND] + "\n## 反映内容と反映先\n\n1. 変更する。\n\n採らないもの:\n\n- 新しい基盤を作る。\n",
    }
    required = {**_REQUIRED, _SECOND: (1, 2)}
    table = _TABLE + f"| {_SECOND} | 3 | 主要完成状態 | 新しい基盤を作る。 | 反映内容2 |\n"
    with pytest.raises(ValueError, match="実装義務の出典"):
        review_contract.validate(table, required, originals=original)
    review_contract.validate(table.replace("新しい基盤を作る。", "対象外: 新しい基盤は不要"), required, originals=original)


def test_numbered_reference_must_name_the_registered_original_and_item(tmp_path: pathlib.Path) -> None:
    source = tmp_path / _SECOND
    paths = {_SECOND: source}
    table = _TABLE.replace("比較する。", f"参照: `{source}#完成条件1`")
    review_contract.validate(table, _REQUIRED, originals=_ORIGINALS, original_paths=paths)
    review_contract.validate(
        table.replace(f"参照: `{source}#完成条件1`", f"{source}「完成条件」項目1"),
        _REQUIRED,
        originals=_ORIGINALS,
        original_paths=paths,
    )
    with pytest.raises(ValueError, match="原本の全文と一致しない"):
        review_contract.validate(
            table.replace("#完成条件1", "#完成条件2"), _REQUIRED, originals=_ORIGINALS, original_paths=paths
        )


@pytest.mark.parametrize("second_marker", ["-", "4."])
def test_bulleted_conditions_are_compared_with_the_assigned_number(tmp_path: pathlib.Path, second_marker: str) -> None:
    number = "2" if second_marker == "-" else "4"
    first = f"| {_FIRST} | 1 | 補足条件 | 先頭の文。<br>末尾も保つ。 | 完成条件 1 |"
    second = f"| {_FIRST} | {number} | 補足条件 | 別の条件。 | 完成条件 {number} |"
    table = _TABLE.replace(first, f"{first}\n{second}").replace(
        f"| {_FIRST} | 2 | 主要完成状態", f"| {_FIRST} | 3 | 主要完成状態"
    )
    originals = {
        **_ORIGINALS,
        _FIRST: f"## 完成条件\n\n- 先頭の文。\n  末尾も保つ。\n\n{second_marker} 別の条件。\n",
    }
    required = {**_REQUIRED, _FIRST: (2, 1)}
    source = tmp_path / _FIRST
    paths = {_FIRST: source}
    for content in ("先頭の文。<br>末尾も保つ。", f"参照: `{source}#完成条件1`"):
        review_contract.validate(
            table.replace("先頭の文。<br>末尾も保つ。", content), required, originals=originals, original_paths=paths
        )
    incorrect = [
        (table.replace("<br>末尾も保つ。", ""), "補足条件 1 が原本の全文と一致しない"),
        (table.replace("先頭の文。<br>末尾も保つ。", "別の条件。"), "補足条件 1 が原本の全文と一致しない"),
        (table.replace(second, second.replace(f"| {number} |", "| 1 |")), "条件番号が不正または重複"),
        (table + f"| {_FIRST} | 5 | 補足条件 | 新しい要件。 | 背景 |\n", "原本にない補足条件 5"),
        (table.replace("先頭の文。<br>末尾も保つ。", f"参照: `{source}#完成条件{number}`"), "補足条件 1 が原本"),
    ]
    for text, diagnostic in incorrect:
        with pytest.raises(ValueError, match=diagnostic):
            review_contract.validate(text, required, originals=originals, original_paths=paths)


def test_automatically_numbered_conditions_follow_item_order() -> None:
    originals = {**_ORIGINALS, _FIRST: _ORIGINALS[_FIRST] + "1. 後続の文。\n   最後まで保つ。\n"}
    table = _TABLE.replace(
        f"| {_FIRST} | 2 | 主要完成状態 |",
        f"| {_FIRST} | 2 | 補足条件 | 1. 後続の文。<br>最後まで保つ。 | 完成条件 2 |\n| {_FIRST} | 3 | 主要完成状態 |",
    )
    required = {**_REQUIRED, _FIRST: (2, 1)}
    review_contract.validate(table, required, originals=originals)

    with pytest.raises(ValueError, match="補足条件 2 が原本の全文と一致しない"):
        review_contract.validate(table.replace("<br>最後まで保つ。", ""), required, originals=originals)


@pytest.mark.parametrize("second_marker", ["3.", "4.", "9."])
def test_preserve_the_start_number_of_a_markdown_ordered_list(second_marker: str) -> None:
    original = f"## 完成条件\n\n3. 第三の条件。\n{second_marker} 第四の条件。\n"
    table = _TABLE.replace(
        f"| {_FIRST} | 1 | 補足条件 | 先頭の文。<br>末尾も保つ。 | 完成条件 1 |",
        f"| {_FIRST} | 3 | 補足条件 | 第三の条件。 | 完成条件 3 |\n"
        f"| {_FIRST} | 4 | 補足条件 | {second_marker} 第四の条件。 | 完成条件 4 |",
    )
    required = {**_REQUIRED, _FIRST: (2, 1)}
    originals = {**_ORIGINALS, _FIRST: original}
    review_contract.validate(table, required, originals=originals)
    with pytest.raises(ValueError, match="補足条件 4 が原本の全文と一致しない"):
        review_contract.validate(table.replace("第四の条件。", "省略。"), required, originals=originals)


def test_original_request_cannot_be_replaced_by_the_completion_conditions() -> None:
    originals = {
        **_ORIGINALS,
        _FIRST: _ORIGINALS[_FIRST] + f"\n## ユーザー発言の逐語引用\n\n> {_DESIGN_QUOTE}\n",
    }
    with pytest.raises(ValueError, match="引用1"):
        review_contract.validate(_TABLE, _REQUIRED, originals=originals)


@pytest.mark.parametrize(
    ("evidence", "valid"),
    [
        ("", False),
        (f"{_FIRST} 引用照合1: 未達 — 根拠: 一覧以外の画面が小さく読みにくい", False),
        (f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1・原文要求2", False),
        (f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1", False),
        (f"{_FIRST} 引用照合1: 除外 — 根拠: 割当外 — 20261125-030100-002.md#反映内容と反映先", False),
    ],
)
def test_quote_receipt_requires_live_original_requirement(evidence: str, valid: bool) -> None:
    originals = {_FIRST: f"## ユーザー発言の逐語引用\n\n> {_DESIGN_QUOTE}\n"}
    result = (
        f"{_FIRST} 完成条件1: 達成 — 根拠: 画面はすべて共通部品を使っている\n"
        f"{_FIRST} 原文要求1「もろもろ全体的にちゃんとやれるように改善して。」: 達成 — 根拠: 実機で全画面が読めた\n"
        f"{evidence}\n"
    )
    if valid:
        review_contract.validate_origin_verdicts(result, originals)
    else:
        with pytest.raises(ValueError, match="引用照合1"):
            review_contract.validate_origin_verdicts(result, originals)


@pytest.mark.parametrize("heading", ["ユーザー発言の逐語引用", "ユーザーコメント", "回答"])
@pytest.mark.parametrize("second", ["達成", "未達", "根拠不足", "欠落", "割当外"])
def test_two_requests_in_one_passage_are_checked_against_original(heading: str, second: str) -> None:
    original = f"## {heading}\n\n> 受入時に保存を実行する。受入時に再読込を実行する。\n"
    first = f"{_FIRST} 原文要求1「受入時に保存を実行する。」: 達成 — 根拠: 保存は成功"
    lines = [f"{_FIRST} 完成条件1: 達成 — 根拠: 保存済み", first]
    cited = "原文要求1"
    if second == "割当外":
        lines.append(f"{_FIRST} 引用除外1.2: 割当外 — 根拠: {_SECOND}#反映内容と反映先")
    elif second != "欠落":
        lines.append(f"{_FIRST} 原文要求2「受入時に再読込を実行する。」: {second} — 根拠: 再読込の観測")
        if second == "達成":
            cited += "・原文要求2"
    lines.append(f"{_FIRST} 引用照合1: 達成 — 根拠: {cited}")
    if second in {"達成", "割当外"}:
        review_contract.validate_origin_verdicts("\n".join(lines), {_FIRST: original})
    else:
        with pytest.raises(ValueError, match="引用照合1.2"):
            review_contract.validate_origin_verdicts("\n".join(lines), {_FIRST: original})


@pytest.mark.parametrize("unit", ["`続けますか? はい` を表示する。", "``例: `x`。 次。`` を表示する。"])
@pytest.mark.parametrize("heading", ["ユーザー発言の逐語引用", "ユーザーコメント", "回答"])
def test_inline_code_punctuation_is_not_a_requirement_boundary(unit: str, heading: str) -> None:
    original = f"## {heading}\n\n> {unit}受入時に保存する。\n"
    result = (
        f"{_FIRST} 原文要求1「{unit}」: 達成 — 根拠: 表示した\n"
        f"{_FIRST} 原文要求2「受入時に保存する。」: 達成 — 根拠: 保存した\n"
        f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1・原文要求2\n"
    )
    review_contract.validate_origin_verdicts(result, {_FIRST: original})


@pytest.mark.parametrize(
    ("passage_template", "first", "second", "unit_with_closer"),
    [
        (
            "```text\n{first} {second}\n```",
            "方針に賛成だけど、見直しはこのセッションで最後まで済ませるんだよ？",
            "(add-awi-by-userってそういうものだよね？)",
            2,
        ),
        ("> {first}{second}", "「設定を読む（確認する！）」", "結果を保存する。", 1),
        ("- {first} {second}", "(Read settings!)", "[Save the result?]", 2),
        (
            "{first} {second}",
            "(example.testのreport.mdとv2.3.1、mode(!)test、``例: `x`? 次!`` を確認する.)",
            "結果を保存する。",
            1,
        ),
    ],
    ids=["original-fence", "blockquote", "list", "paragraph"],
)
def test_sentence_closers_stay_in_the_verbatim_requirement(
    passage_template: str, first: str, second: str, unit_with_closer: int
) -> None:
    passage = passage_template.format(first=first, second=second)
    originals = {_FIRST: f"## ユーザー発言の逐語引用\n\n{passage}\n"}
    first_row = f"{_FIRST} 原文要求1「{first}」: 達成 — 根拠: 第1の要求を確認した\n"
    second_row = f"{_FIRST} 原文要求2「{second}」: 達成 — 根拠: 第2の要求を確認した\n"
    result = first_row + second_row + f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1・原文要求2\n"
    review_contract.validate_origin_verdicts(result, originals)

    with pytest.raises(ValueError, match=r"引用照合1\.2: 原文要求の達成または除外の判定が無い"):
        review_contract.validate_origin_verdicts(result.replace(second_row, "").replace("・原文要求2", ""), originals)

    unit = (first, second)[unit_with_closer - 1]
    with pytest.raises(ValueError, match=f"原文要求{unit_with_closer}の逐語・達成判定を照合できない"):
        review_contract.validate_origin_verdicts(result.replace(f"「{unit}」", f"「{unit[:-1]}」"), originals)


@pytest.mark.parametrize("same_block", [True, False])
def test_duplicate_exclusion_applies_only_to_its_occurrence(*, same_block: bool) -> None:
    unit = "受入時に保存を実行する。"
    separator = "" if same_block else "\n\n> "
    original = f"## ユーザー発言の逐語引用\n\n> {unit}{separator}{unit}\n"
    result = f"{_FIRST} 原文要求1「{unit}」: 達成 — 根拠: 保存は成功\n{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1\n"
    if not same_block:
        result += f"{_FIRST} 引用照合2: 除外 — 根拠: 原文要求1と同一\n"
    with pytest.raises(ValueError, match=r"原文要求の達成または除外の判定が無い|原文単位ごとの除外が無い"):
        review_contract.validate_origin_verdicts(result, {_FIRST: original})
    if same_block:
        repeated_reference = result.replace("根拠: 原文要求1", "根拠: 原文要求1・原文要求1")
        with pytest.raises(ValueError, match=r"引用照合1\.2"):
            review_contract.validate_origin_verdicts(repeated_reference, {_FIRST: original})
    address = "1.2" if same_block else "2.1"
    review_contract.validate_origin_verdicts(
        result + f"{_FIRST} 引用除外{address}: 重複 — 根拠: 原文要求1と同一\n", {_FIRST: original}
    )


def test_consecutive_background_quotes_are_excluded_once_by_range() -> None:
    original = "## ユーザー発言の逐語引用\n\n> 経緯の一文。別の経緯。\n\n> 背景の二。\n\n> 保存を確かめる。\n"
    accepted = (
        f"{_FIRST} 引用照合1-2: 除外 — 根拠: 経緯だけの引用\n"
        f"{_FIRST} 引用除外1-2: 背景 — 根拠: 経緯だけの引用\n"
        f"{_FIRST} 引用照合3: 達成 — 根拠: 原文要求1\n"
        f"{_FIRST} 原文要求1「保存を確かめる。」: 達成 — 根拠: 受入試験\n"
    )
    review_contract.validate_origin_verdicts(accepted, {_FIRST: original})
    partial = accepted.replace("引用除外1-2: 背景", "引用除外1.1-1: 背景")
    with pytest.raises(ValueError, match="範囲の指定が不正"):
        review_contract.validate_origin_verdicts(partial, {_FIRST: original})
    one_unit = accepted.replace("引用除外1-2: 背景", "引用除外2: 背景")
    with pytest.raises(ValueError, match=r"引用照合1\.2: 原文要求の達成または除外の判定が無い"):
        review_contract.validate_origin_verdicts(one_unit, {_FIRST: original})
    requirement_in_range = accepted.replace("引用照合1-2: 除外", "引用照合1-3: 除外").replace("引用除外1-2", "引用除外1-3")
    with pytest.raises(ValueError, match="引用照合3"):
        review_contract.validate_origin_verdicts(requirement_in_range, {_FIRST: original})
    with pytest.raises(ValueError, match="範囲は同じ理由で除外"):
        review_contract.validate_origin_verdicts(accepted.replace("引用照合1-2: 除外", "引用照合1-2: 達成"), {_FIRST: original})


def test_condition_table_accepts_one_range_row_only_for_excluded_quotes() -> None:
    originals = {
        **_ORIGINALS,
        _FIRST: _ORIGINALS[_FIRST] + "\n## ユーザー発言の逐語引用\n\n> 経緯。\n\n> 背景。\n\n> 保存する。\n",
    }
    rows = (
        f"| {_FIRST} | Q1 | 原文照合 | 経緯だけの引用は背景として除外 | 引用1-2 |\n"
        f"| {_FIRST} | Q2 | 原文照合 | 保存する | 引用3 |\n"
    )
    review_contract.validate(_TABLE + rows, _REQUIRED, originals=originals)
    with pytest.raises(ValueError, match="引用1-2 の範囲"):
        review_contract.validate(_TABLE + rows.replace("背景として除外", "背景"), _REQUIRED, originals=originals)
    with pytest.raises(ValueError, match="引用2 に対応する原文照合行が無いか重複"):
        review_contract.validate(
            _TABLE + rows + f"| {_FIRST} | Q3 | 原文照合 | 背景 | 引用2 |\n", _REQUIRED, originals=originals
        )


_APPENDIX_HEADER = "---\ntype: awi\nsource: fix\n---\n\n# 要求\n\n"
_APPENDIX_BODY = (
    "## 反映内容と反映先\n\n1. 入力を検査する。\n- 試験: 検査の試験を足す。\n\n"
    "## 完成条件\n\n1. 有効な入力を受理する。\n\n## ユーザー発言の逐語引用\n\n> 入力を検査して。\n\n"
    "## 処理結果\n\n採否は未記録。\n\n"
)
_ITEMIZED_APPENDIX = (
    "## 追記: 記録を足す\n\n### 反映内容と反映先（追加）\n\n2. 出力を記録する。\n3. 記録を表示する。\n\n"
    "### 原因分析（追加）\n\n- 原因: 記録が無い。\n\n### 完成条件（追加）\n\n2. 記録が残る。\n\n"
    "### ユーザー発言の逐語引用（追加）\n\n> 記録も残して。\n"
)


def test_appendix_items_continue_the_body_numbers() -> None:
    original = _APPENDIX_HEADER + _APPENDIX_BODY + _ITEMIZED_APPENDIX

    assert review_contract.required_counts(original) == (2, 4)
    assert review_contract.completion_conditions(original) == [(1, "1. 有効な入力を受理する。"), (2, "2. 記録が残る。")]
    assert [
        (number, label is None) for number, _item, label in review_contract.numbered_items(original, "反映内容と反映先")
    ] == [
        (1, True),
        (4, True),
        (2, False),
        (3, False),
    ]
    assert review_contract.quoted_passages(original) == ["> 入力を検査して。", "> 記録も残して。"]
    assert [len(units) for units in review_contract.origin_units(original)] == [1, 1]


_SPLIT_CONDITIONS = "## 完成条件\n\n### 1. 警告\n\n1. 出ない。\n2. 残る。\n\n### 2. 番号\n\n1. 受理する。\n"


def test_conditions_restarted_under_subheadings_are_numbered_in_document_order() -> None:
    reflection = "## 反映内容と反映先\n\n1. 直す。\n\n"
    original = _APPENDIX_HEADER + reflection + _SPLIT_CONDITIONS
    expected = [(1, "1. 出ない。"), (2, "2. 残る。"), (3, "1. 受理する。")]

    assert review_contract.completion_conditions(original) == expected
    assert review_contract.required_counts(original) == (3, 1)

    appendix = "\n## 追記: 足す\n\n### 完成条件（追加）\n\n{}. 記録する。\n"
    assert review_contract.completion_conditions(original + appendix.format(4))[-1] == (4, "4. 記録する。")
    with pytest.raises(ValueError, match="完成条件に同じ表示番号がある: 3"):
        review_contract.completion_conditions(original + appendix.format(3))


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("### 1. 警告\n\n1. 出ない。\n\n### 2. 番号\n\n2. 受理する。\n", [1, 2]),
        ("### 1. 警告\n\n1. 出ない。\n\n補足。\n\n1. 残る。\n\n### 2. 番号\n\n1. 受理する。\n", None),
        ("1. 出ない。\n\n補足。\n\n1. 残る。\n", None),
    ],
)
def test_condition_numbers_repeated_in_one_section_are_still_rejected(body: str, expected: list[int] | None) -> None:
    original = "## 完成条件\n\n" + body
    if expected is None:
        with pytest.raises(ValueError, match="完成条件に同じ表示番号がある: 1"):
            review_contract.completion_conditions(original)
    else:
        assert [number for number, _item in review_contract.completion_conditions(original)] == expected


def test_body_without_appendix_keeps_the_appearance_order() -> None:
    original = (
        _APPENDIX_HEADER + "## 反映内容と反映先\n\n- 先に置いた箇条。\n2. 番号付きの項目。\n\n## 完成条件\n\n1. 受理する。\n"
    )

    assert [number for number, _item, _label in review_contract.numbered_items(original, "反映内容と反映先")] == [1, 2]


@pytest.mark.parametrize(
    ("numbers", "message"),
    [
        ("1.", "反映内容と反映先に同じ表示番号がある: 1"),
        ("3.", "反映内容と反映先と追記の### 反映内容と反映先（追加）の番号に欠けがある: 2"),
    ],
)
def test_appendix_number_overlap_and_gap_are_rejected(numbers: str, message: str) -> None:
    original = (
        _APPENDIX_HEADER
        + "## 反映内容と反映先\n\n1. 入力を検査する。\n\n## 完成条件\n\n1. 受理する。\n\n"
        + f"## 追記: 足す\n\n### 反映内容と反映先（追加）\n\n{numbers} 出力を記録する。\n"
    )

    with pytest.raises(ValueError, match=message):
        review_contract.required_counts(original)


def _appendix_table(*rows: str) -> str:
    header = "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
    return header + "\n".join(f"| {_FIRST} | {row} |" for row in rows) + "\n"


def test_condition_table_must_cover_itemized_appendix() -> None:
    original = _APPENDIX_HEADER + _APPENDIX_BODY + _ITEMIZED_APPENDIX
    body_rows = (
        "Q1 | 原文照合 | 入力を検査する。 | 引用1",
        "R1 | 主要完成状態 | 入力を検査する。 | 反映内容1、反映内容4",
        "1 | 補足条件 | 有効な入力を受理する。 | 完成条件1",
    )
    required = review_contract.condition_requirements({_FIRST: original})

    with pytest.raises(ValueError) as rejected:
        review_contract.validate(_appendix_table(*body_rows), required, originals={_FIRST: original})
    assert "追記1「## 追記: 記録を足す」の項目に対応する行が無い: 反映内容2・3、完成条件2、引用2" in str(rejected.value)
    assert "補足条件は条件番号Nと`完成条件N`" in str(rejected.value)

    appendix_rows = (
        "Q2 | 原文照合 | 記録も残す。 | 引用2",
        "R2 | 主要完成状態 | 出力を記録して表示する。 | 反映内容2、反映内容3",
        "2 | 補足条件 | 記録が残る。 | 完成条件2",
    )
    review_contract.validate(_appendix_table(*body_rows, *appendix_rows), required, originals={_FIRST: original})


@pytest.mark.parametrize(
    "appendix",
    [
        "- 観測: 拒否は3件。\n- 処理担当への依頼: 拒否の理由も記録する。\n",
        "### 反映内容3への追加: 理由\n\n- 拒否の理由も記録する。\n",
    ],
)
def test_unitemized_appendix_requires_a_row_per_section(appendix: str) -> None:
    original = _APPENDIX_HEADER + _APPENDIX_BODY + f"## 追記（2026-12-05）: 観測\n\n{appendix}"
    rows = (
        "Q1 | 原文照合 | 入力を検査する。 | 引用1",
        "R1 | 主要完成状態 | 入力を検査する。 | 反映内容1、反映内容2",
        "1 | 補足条件 | 有効な入力を受理する。 | 完成条件1",
    )
    required = review_contract.condition_requirements({_FIRST: original})

    with pytest.raises(ValueError, match="出典を`追記1`とする行"):
        review_contract.validate(_appendix_table(*rows), required, originals={_FIRST: original})
    review_contract.validate(
        _appendix_table(*rows, "A1 | 主要完成状態 | 拒否の理由を記録する。 | 追記1"), required, originals={_FIRST: original}
    )


def test_appendix_heading_problems_name_only_nonconforming_requirement_headings() -> None:
    text = (
        "## 追記: 足す\n\n### 反映内容3への追加: 理由\n\n- 足す。\n\n### 完成条件\n\n1. 残る。\n\n"
        "### 原因分析（追加）\n\n- 原因。\n\n### 完成条件（追加）\n\n2. 残る。\n\n## 経緯\n\n### 反映内容の補足\n"
    )

    assert review_contract.appendix_heading_problems(text) == [
        "「## 追記: 足す」の下の「### 反映内容3への追加: 理由」",
        "「## 追記: 足す」の下の「### 完成条件」",
    ]


@pytest.mark.parametrize(
    ("verdict", "evidence", "hinted"),
    [
        ("根拠不足", "延期-後続の観測で確かめる", True),
        ("根拠不足", "公開後（反映の後に確かめる）", True),
        ("根拠不足", "延期: 後続の観測で確かめる", False),
        ("根拠不足", "公開後 反映の後に確かめる", False),
        ("根拠不足", "観測なし", False),
        ("未達", "延期-後続", False),
    ],
)
def test_pending_separator_hint_only_for_misseparated_deferrals(verdict: str, evidence: str, hinted: bool) -> None:
    """区切りを誤った延期・公開後の行だけに直し方を示し、受理される行と他の区分には示さない。  pyfltr: allow-comment"""
    hint = review_contract.pending_separator_hint(verdict, evidence)
    assert bool(hint) is hinted
    if hinted:
        assert not review_contract.pending_observation_verdict(verdict, evidence)


@pytest.mark.parametrize("pending_observation", [True, False])
def test_origin_rejection_hints_separator_only_when_deferral_is_accepted(pending_observation: bool) -> None:
    """延期を受理する検査でだけ、区切りを誤った原文要求の行の拒否に直し方を添える。  pyfltr: allow-comment"""
    original = "## ユーザー発言の逐語引用\n\n> 表示を保つ。\n"
    result = (
        f"{_FIRST} 引用照合1: 達成 — 根拠: 原文要求1\n{_FIRST} 原文要求1「表示を保つ。」: 根拠不足 — 根拠: 延期、統合後のCI\n"
    )
    with pytest.raises(ValueError, match="原文要求1") as raised:
        review_contract.validate_origin_verdicts(result, {_FIRST: original}, pending_observation=pending_observation)
    assert ("コロン、空白、句点" in str(raised.value)) is pending_observation


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_wi_show_envelope_preserves_the_saved_review_requirements(newline):
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    assert review_contract.normalize_wi_original(display.replace("\n", newline), _FIRST) == saved
    assert review_contract.required_counts(display) == review_contract.required_counts(saved) == (1, 1)
    with pytest.raises(ValueError, match="対象WI名"):
        review_contract.normalize_wi_original(display, _SECOND)
    with pytest.raises(ValueError, match="表示見出し"):
        review_contract.normalize_wi_original(display + "\n" + display)
    with pytest.raises(ValueError, match="frontmatter"):
        review_contract.required_counts("余分な行\n" + saved)


def _show_warning(message: str) -> str:
    return (
        next_action.with_next_action(f"{next_action.WARNING_PREFIX}{message}", "最新の一覧が必要なら --pull を指定する") + "\n"
    )


def test_wi_show_output_with_atk_warnings_before_the_heading_is_normalized() -> None:
    """標準エラーをまとめて受け取った`atk wi show`の出力の、見出しの前の警告と次の操作の組だけを除く。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    stale = _show_warning("ローカルのWIを表示するため、結果が古い可能性がある。裏の最終取得: 未取得")
    unhealthy = _show_warning("以前のprivate-notes同期が未回復")
    for prelude in (stale, stale + unhealthy):
        for newline in ("\n", "\r\n"):
            assert review_contract.normalize_wi_original((prelude + display).replace("\n", newline), _FIRST) == saved
    assert review_contract.required_counts(stale + display) == (1, 1)
    with pytest.raises(ValueError, match="対象WI名"):
        review_contract.normalize_wi_original(stale + display, _SECOND)


@pytest.mark.parametrize(
    "prelude",
    [
        "余分な行\n",
        "警告: 次の操作の行が無い\n",
        "次の操作: 警告の行が無い\n",
        "{warning}余分な行\n",
        "余分な行\n{warning}",
    ],
)
def test_prelude_other_than_atk_warnings_still_fails(prelude: str) -> None:
    """警告と次の操作の組以外の行が見出しの前にあれば、原本の取り違えとして今と同じく失敗する。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    original = prelude.format(warning=_show_warning("古い可能性がある")) + display
    with pytest.raises(ValueError, match="frontmatterが本文の先頭に無い"):
        review_contract.normalize_wi_original(original, _FIRST)


@pytest.mark.parametrize("pairs", [1, 2])
@pytest.mark.parametrize("trailing_newline", [True, False])
def test_atk_warnings_only_original_returns_unchanged(pairs: int, trailing_newline: bool) -> None:
    """警告と次の操作の組だけで見出しの無い原本は、添字の範囲外で落ちずに元の文字列のまま扱う。  pyfltr: allow-comment"""
    original = _show_warning("古い可能性がある") * pairs
    if not trailing_newline:
        original = original.removesuffix("\n")
    assert review_contract.normalize_wi_original(original, _FIRST) == original


def test_atk_warnings_before_a_saved_body_still_fail() -> None:
    """表示見出しの無い保存本文の前の警告は除かず、今と同じく失敗する。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    with pytest.raises(ValueError, match="frontmatterが本文の先頭に無い"):
        review_contract.normalize_wi_original(_show_warning("古い可能性がある") + saved, _FIRST)


def test_original_without_frontmatter_can_quote_a_yaml_example():
    original = "# 原文\n```yaml\n---\ntype: awi\n---\n```\n## 完成条件\n- 確認\n"
    assert review_contract.required_counts(original) == (1, None)


@pytest.mark.parametrize(
    ("contract", "numbers"),
    [
        ("## 条項1", ["1"]),
        ("## 条項1\n## 条項2", ["1", "2"]),
        ("## 判定対象外commit\n\n```\n## 条項0\n```", []),
    ],
)
def test_clause_numbers_only_count_clause_headings(contract, numbers):
    assert review_contract.clause_numbers(contract) == numbers


@pytest.mark.parametrize(
    "contract",
    ["## 条項1: 説明", "## 条項1 説明", "## 条項1（説明）", "## 条項0", "## 条項１", "## 条項1\n## 条項2: 説明"],
)
def test_invalid_clause_heading_reports_the_heading_and_repair(contract):
    with pytest.raises(ValueError) as rejected:
        review_contract.clause_numbers(contract)
    message = str(rejected.value)
    assert contract.splitlines()[-1] in message
    assert "## 条項N" in message
    assert "1以上の半角数字" in message
    assert "- 条項:" in message


@pytest.mark.parametrize("numbering", [[], ["2"], ["2", "3", "3"], ["2", "3", "4"]])
def test_clause_verdicts_require_exactly_the_contract_numbers(numbering):
    contract = "## 条項2\n本文\n## 条項3\n本文\n```\n## 条項1\n```\n"
    verdict = "未達 — 根拠: 未反映"
    with pytest.raises(ValueError, match="条項の判定行の過不足"):
        review_contract.validate_clause_verdicts(contract, [f"条項{number}: {verdict}" for number in numbering])
    review_contract.validate_clause_verdicts(contract, [f"条項2: {verdict}", "条項3: 達成 — 根拠: 観測済み"])


def test_wi_show_envelope_with_target_branch():
    body = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    show = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing] target_branch=develop\n{body}"
    assert review_contract.normalize_wi_original(show, _FIRST) == body


def test_integration_requires_achieved_clauses():
    contract = "## 条項1\n本文\n"
    lines = ["条項1: 未達 — 根拠: 条件が残る"]
    review_contract.validate_clause_verdicts(contract, lines)
    with pytest.raises(ValueError, match="達成していない条項"):
        review_contract.validate_clause_verdicts(contract, lines, require_achieved=True)
    review_contract.validate_clause_verdicts(contract, ["条項1: 達成 — 根拠: 確認済み"], require_achieved=True)


def test_direct_clause_has_the_same_verdict_contract_as_numbered_clause():
    direct = "- 条項: データを確認\n- 内容: 読取だけを実行\n- 出典: 計画外の契約"
    assert review_contract.contract_text(direct) == direct
    numbered = f"## 条項1\n\n{direct}"
    for contract in (direct, numbered):
        assert review_contract.clause_numbers(contract) == ["1"]
        review_contract.validate_clause_verdicts(contract, ["条項1: 未達 — 根拠: 未確認"])
        with pytest.raises(ValueError, match="達成していない条項"):
            review_contract.validate_clause_verdicts(contract, ["条項1: 未達 — 根拠: 未確認"], require_achieved=True)


def test_contract_text_accepts_existing_file(tmp_path):
    path = tmp_path / "review.md"
    contract = "## 条項2\n本文\n"
    path.write_text(contract, encoding="utf-8")
    assert review_contract.contract_text(str(path)) == contract
    with pytest.raises(ValueError, match="実在する契約ファイル"):
        review_contract.contract_text(str(path.with_name("missing.md")))


def test_leading_paragraphs_count_in_document_order_with_reserved_numbers() -> None:
    original = (
        "## 完成条件\n\n最初の条件。\n\n二つ目の条件。\n\n1. 番号付きの条件。\n\n"
        "   項目の内側の段落。\n\nリスト後の段落。\n\n- 既存の箇条書き。\n"
    )
    assert review_contract.completion_conditions(original) == [
        (2, "最初の条件。"),
        (3, "二つ目の条件。"),
        (1, "1. 番号付きの条件。\n\n   項目の内側の段落。"),
        (4, "- 既存の箇条書き。"),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("段落だけ。\n\nもう一段落。", [(1, "段落だけ。"), (2, "もう一段落。")]),
        ("- 箇条書き。\n\nリスト後の段落。", [(1, "- 箇条書き。")]),
        ("段落。\n\n- 箇条書き。", [(1, "段落。"), (2, "- 箇条書き。")]),
        ("5. 既存の番号は出現順。", [(1, "5. 既存の番号は出現順。")]),
        ("条件の段落。\n\n5. 元の表示番号。", [(1, "条件の段落。"), (5, "5. 元の表示番号。")]),
    ],
)
def test_standalone_reflection_preserves_unmixed_numbering(text: str, expected: list[tuple[int, str]]) -> None:
    original = f"## 反映内容と反映先\n\n{text}\n"
    assert [(n, item) for n, item, _ in review_contract.numbered_items(original, "反映内容と反映先")] == expected
