import pathlib

import pytest

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._plan import structure as _plan_format
from agent_toolkit._plan.structure import constants as plan_constants
from agent_toolkit._plan.structure import materials as plan_materials
from agent_toolkit._plan.structure import parsing as plan_parsing
from agent_toolkit._plan.structure import references as plan_references
from agent_toolkit._plan.structure import sections as plan_sections
from agent_toolkit._testing import plan_fixture as _plan_fixture
from agent_toolkit._testing.plan_structure_support import (
    _BASE,
    _BUG_FILE_CONTENT,
    _HUMAN_DETAIL_CONTENT,
    _HUMAN_MAIN_CONTENT,
    _VALID_CONTENT,
    _VALID_DETAIL_CONTENT,
    _VALID_MAIN_CONTENT,
    _canonical_main_content,
)

pytestmark = pytest.mark.windows


_RECORD = _plan_fixture.cause_record()
_EXPANSION_LINE = _plan_fixture.cause_record_line("類似見直し")
_RECORD_WITHOUT_EXPANSION = _RECORD.replace(f"{_EXPANSION_LINE}\n", "")
_EXPANSION_CONTENT = _plan_format.CAUSE_RECORD_REQUIRED_LABELS["類似見直し"]
_MISSING_EXPANSION = f"`類似見直し:`の行が無い（書く内容: {_EXPANSION_CONTENT}）"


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
def test_cause_record_accepts_line_forms(line: str) -> None:
    assert not plan_sections.cause_record_errors(_RECORD.replace(_EXPANSION_LINE, line))


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_RECORD_WITHOUT_EXPANSION, _MISSING_EXPANSION),
        (
            _RECORD.replace(_EXPANSION_LINE, "- **類似見直し:**"),
            f"`類似見直し:`の行に本文が無い（同じ行に書く内容: {_EXPANSION_CONTENT}）",
        ),
        (
            f"{_RECORD}\n- 再発:",
            f"`再発:`の行に本文が無い（同じ行に書く内容: {_plan_format.CAUSE_RECORD_OPTIONAL_LABELS['再発']}）",
        ),
        (_RECORD.replace(_EXPANSION_LINE, f"```markdown\n{_EXPANSION_LINE}\n```"), _MISSING_EXPANSION),
    ],
    ids=["missing", "empty", "empty-optional", "fenced-example"],
)
def test_cause_record_reports_missing_and_empty_lines(record: str, expected: str) -> None:
    assert plan_sections.cause_record_errors(record) == [expected]


def test_cause_record_accepts_optional_lines_with_text() -> None:
    record = f"{_RECORD}\n- 再発防止: 自動検出: 検査を足し、同じ文章を消す。"
    assert not plan_sections.cause_record_errors(record)
    assert [line.label for line in plan_sections.cause_record_lines(record)][-1] == "再発防止"


def test_prevention_line_is_required_only_for_new_records() -> None:
    record = _RECORD.replace(f"{_plan_fixture.cause_record_line('再発防止')}\n", "")
    assert "再発防止" not in record
    assert plan_sections.cause_record_errors(record) == [
        f"`再発防止:`の行が無い（書く内容: {_plan_format.CAUSE_RECORD_REQUIRED_LABELS['再発防止']}）"
    ]
    assert not plan_sections.cause_record_errors(record, accept_legacy=True)
    assert not plan_sections.cause_record_errors(record, saved_record=True)
    assert plan_sections.cause_record_errors(f"{record}\n- 再発防止:", saved_record=True)


def test_structure_line_is_required_only_for_new_records() -> None:
    record = _RECORD.replace(f"{_plan_fixture.cause_record_line('構造')}\n", "")
    assert "構造" not in record
    assert plan_sections.cause_record_errors(record) == [
        f"`構造:`の行が無い（書く内容: {_plan_format.CAUSE_RECORD_REQUIRED_LABELS['構造']}）"
    ]
    assert not plan_sections.cause_record_errors(record, saved_record=True)
    # 従来の行頭語（処置・広がり）を読み替える保存済みの記録でも、構造の行は任意である。  pyfltr: allow-comment
    previous = record.replace("対策:", "処置:").replace("類似見直し:", "広がり:")
    previous = previous.replace(f"{_plan_fixture.cause_record_line('回帰防止')}\n", "")
    assert not plan_sections.cause_record_errors(previous, saved_record=True)
    assert plan_sections.cause_record_errors(f"{record}\n- 構造:", saved_record=True)
    assert not plan_sections.cause_record_errors(_RECORD)
    assert not plan_sections.cause_record_errors(_RECORD, saved_record=True)


_KINDLESS = "対策の種類の語で始まらない"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("自動検出: 保存時に検査する。文書: 実例を載せる。", None),
        ("被覆 20261206-215456-001の検査が防ぐ。", None),
        ("**引き継ぎ**: 観測は…。引継先はf844dba55の担当", None),
        ("被覆 既存の検査が防ぐ。", "`被覆`に所在が無い"),
        ("規範に注意を書き足す。", _KINDLESS),
        ("設計書を直す。", _KINDLESS),
    ],
)
def test_prevention_kind_is_required_only_for_new_records(text: str, error: str | None) -> None:
    record = _RECORD.replace(_plan_fixture.cause_record_line("再発防止"), f"- 再発防止: {text}")
    errors = plan_sections.cause_record_errors(record)
    assert not errors if error is None else any(error in found for found in errors)
    assert not plan_sections.cause_record_errors(record, saved_record=True)
    assert not plan_sections.cause_record_errors(record, accept_legacy=True)


def test_cause_record_checks_each_h3_unit() -> None:
    content = f"原因分析の対象を2件に分けた。\n\n### 事象A\n\n{_RECORD}\n\n### 事象B\n\n{_RECORD_WITHOUT_EXPANSION}\n"
    assert plan_sections.cause_record_errors(content) == [f"`### 事象B`: {_MISSING_EXPANSION}"]
    preamble = content.replace("原因分析の対象を2件に分けた。", "- 期待: 前置きに書いた。")
    assert any(error.startswith("最初のH3より前: `原因:`の行が無い") for error in plan_sections.cause_record_errors(preamble))


@pytest.mark.parametrize(
    "variant",
    [
        _plan_fixture.BUG_VARIANT_LEGACY_TABLES,
        _plan_fixture.BUG_VARIANT_LEGACY_STANDALONE,
        _plan_fixture.BUG_VARIANT_LEGACY_SHORT,
        _plan_fixture.BUG_VARIANT_LEGACY_SHORT_LABELED,
    ],
)
def test_saved_legacy_record_is_accepted_only_for_reading(variant: str) -> None:
    content = _plan_fixture.bug_file(variant=variant)
    assert not plan_sections.check_bug_file_structure(content)
    assert plan_sections.has_legacy_cause_record(content)
    errors = plan_sections.cause_record_errors(content)
    assert any("`原因:`の行が無い" in error for error in errors), errors
    assert any("廃止した表" in error for error in errors) is (
        variant in {_plan_fixture.BUG_VARIANT_LEGACY_TABLES, _plan_fixture.BUG_VARIANT_LEGACY_STANDALONE}
    )


def test_saved_previous_action_labels_do_not_require_new_regression_line() -> None:
    record = _RECORD.replace("対策:", "処置:").replace("類似見直し:", "広がり:")
    record = record.replace(f"{_plan_fixture.cause_record_line('回帰防止')}\n", "")
    assert not plan_sections.cause_record_errors(record, saved_record=True)
    assert plan_sections.has_legacy_cause_record(record)
    assert any("`回帰防止:`の行が無い" in error for error in plan_sections.cause_record_errors(record))


def test_incomplete_current_record_is_rejected_for_reading() -> None:
    content = _plan_fixture.bug_file().replace("類似見直し", "近傍")
    assert not plan_sections.has_legacy_cause_record(content)
    assert any("`類似見直し:`の行が無い" in error for error in plan_sections.check_bug_file_structure(content))


_TOOLKIT_PREFIX = "agent-" + "toolkit"


@pytest.mark.parametrize(
    ("section", "target", "expected"),
    [
        ("## 設計・実装方針\n\n", "恒久化・リファクタリング", "`## 設計・実装方針`を空にしない"),
        ("## 設計・実装方針\n\n<!-- 未記入 -->\n\n", "恒久化・リファクタリング", "を空にしない"),
        ("## 設計・実装方針\n\n方式を記載する。\n\n", "要件・外部仕様", "この順序で置く"),
        (
            "## 設計・実装方針\n\n方式を記載する。\n\n## 設計・実装方針\n\n別の方式。\n\n",
            "恒久化・リファクタリング",
            "重複",
        ),
    ],
)
def test_optional_design_section_rejects_invalid_structure(section: str, target: str, expected: str) -> None:
    content = _plan_fixture.eight_section_plan().replace(f"## {target}\n", f"{section}## {target}\n", 1)
    errors = plan_sections.check_plan_eight_section_structure(content)[1]
    assert any(expected in error for error in errors), errors


def test_human_readable_wi_and_units_do_not_expose_internal_ids() -> None:
    metadata, metadata_errors = _plan_format.parse_plan_metadata(_HUMAN_MAIN_CONTENT)
    assert not metadata_errors, metadata_errors
    assert metadata is not None
    assert tuple(filename for filename, _summary in metadata.related_wi) == (
        "20260817-223603-001.md",
        "20260817-223603-002.md",
    )
    units, unit_errors = plan_parsing.parse_plan_implementation_units(_HUMAN_DETAIL_CONTENT)
    assert not unit_errors, unit_errors
    assert units is not None
    assert tuple(unit.unit_id for unit in units) == ("契約境界の更新", "回帰検証の追加")


def test_agent_wi_adopted_action_accepts_rederived_scope() -> None:
    row = (
        f"| 入力の境界を追加確認する | エージェント由来のWI ({_plan_fixture.WI_FILES[0][0]}) | 採用 | "
        "入力経路全体へ適用する。誤りの機構が由来の種類に依存しないため。 |"
    )
    content = _HUMAN_MAIN_CONTENT.replace(_plan_fixture.WI_ACTION_ROW, row, 1)
    assert not plan_sections.check_plan_main_structure(content)[1]


@pytest.mark.parametrize("decision", plan_constants.PLAN_ACTION_DECISIONS)
def test_user_origin_requires_requirement_decomposition(decision: str) -> None:
    """ユーザー指示由来は採否によらず原文の分解結果を要求する。

    分解結果を持たない行は新規作成と改訂を行う場合は失敗させるため、移行の指摘として積む。
    """
    original = _plan_fixture.USER_ACTION_ROW
    decomposed = "原文の「公開契約を直して」が示す要求単位は1つであり、例示の範囲を閉じずに実施範囲とする。"
    if decision == "移管":
        decomposed += f"移管先は{_plan_fixture.WI_FILES[0][0]}。"
    accepted = _HUMAN_MAIN_CONTENT.replace(
        original,
        f"| 公開契約に必要な変更を実装する | ユーザー指示 | {decision} | {decomposed} |",
        1,
    )
    notices: list[str] = []
    assert not plan_sections.check_plan_main_structure(accepted, origin_notices=notices)[1]
    assert not notices

    rejected = _HUMAN_MAIN_CONTENT.replace(
        original,
        f"| 公開契約に必要な変更を実装する | ユーザー指示 | {decision} | - |",
        1,
    )
    notices = []
    errors = plan_sections.check_plan_main_structure(rejected, origin_notices=notices)[1]
    if decision == "移管":
        assert any("WIファイル名が無い" in error for error in errors), errors
    else:
        assert not errors, errors
    assert any("分解結果" in notice for notice in notices), notices


def test_human_readable_history_rejects_internal_identifier() -> None:
    content = _HUMAN_MAIN_CONTENT.replace(_plan_fixture.HISTORY_REVIEW_BODY, "P-001", 1)
    errors = plan_sections.check_plan_main_structure(content)[1]
    assert any("`## 変更履歴`へ履歴・要求・実装単位の合成ID" in error for error in errors), errors


@pytest.mark.parametrize("external_id", ["TLS P-256", "TLSでP-256", "NIST P-256", "ECDSA P-256"])
def test_human_readable_main_accepts_ambiguous_external_identifier(external_id: str) -> None:
    """外部仕様名と旧素材IDを区別できない完全トークンは誤拒否しない。"""
    content = _HUMAN_MAIN_CONTENT.replace(_plan_fixture.USER_ACTION_SUBJECT, f"{external_id}を維持する", 1)
    assert not plan_sections.check_plan_main_structure(content)[1]


def test_human_readable_units_reject_ambiguous_exact_id() -> None:
    content = _HUMAN_DETAIL_CONTENT.replace("| 契約境界の更新 |", "| P-256 |", 1)
    errors = plan_sections.check_plan_detail_structure(content, "通常変更")
    assert any("合成IDではない説明的な名前" in error for error in errors), errors


def test_bug_file_structure_accepts_canonical_sidecar() -> None:
    assert not plan_sections.check_bug_file_structure(_BUG_FILE_CONTENT)


def test_legacy_plan_accepts_legacy_history_review_identifier() -> None:
    """旧形式の単一ファイルでは既存のレビュー指摘IDを読み取り互換として受理する。"""
    content = _VALID_CONTENT.replace(
        _plan_fixture.HISTORY_USER_ROW,
        "| C-002 | レビュー指摘 | 主要な指摘。 | 1件を採用した。 | `## 実施内容` |",
        1,
    )
    assert not plan_sections.check_plan_structure(content)


def test_permanence_rejects_free_h3() -> None:
    content = _VALID_CONTENT.replace("\n## 実装資料", "\n### 任意の補足\n\n補足する。\n\n## 実装資料")
    assert any("固定見出し以外のH3" in error for error in plan_sections.check_plan_structure(content))


def test_progress_table_rejects_empty_cells_when_a_row_exists() -> None:
    marker = "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"
    content = _VALID_CONTENT.replace(marker, marker + "| 2026-08-09 12:00 | 実装 |  |\n", 1)
    errors = plan_sections.check_plan_structure(content)
    assert any("空cell" in error for error in errors), errors


def test_permanence_table_accepts_no_candidate_phrase_within_finding() -> None:
    row = _plan_fixture.PERMANENCE_ROW
    additional = "| 候補なし表記の検査を追加する | P-001 | 対象ファイル | 誤った記載を拒否するため。 |"
    assert not plan_sections.check_plan_structure(_VALID_CONTENT.replace(row, f"{row}\n{additional}"))


@pytest.mark.parametrize(
    ("row", "expected", "unexpected"),
    [
        (
            "| 更新経路を恒久化する | エージェント提案詳細 |  | 後続の更新でも参照するため。 |",
            "空cell",
            "`\\|`へエスケープ",
        ),
        (
            "| 更新経路を恒久化する | エージェント提案詳細 | 対象ファイル |",
            "列数が一致しない",
            "空cell",
        ),
    ],
)
def test_permanence_table_rejects_empty_cells_and_column_mismatch(
    row: str,
    expected: str,
    unexpected: str,
) -> None:
    original = _plan_fixture.PERMANENCE_ROW
    content = _VALID_CONTENT.replace(original, row)
    errors = plan_sections.check_plan_structure(content)
    assert any(expected in error for error in errors), errors
    assert not any(unexpected in error for error in errors), errors
    lineno = content.splitlines().index(row) + 1
    assert any(f"{lineno}行目: {row}" in error for error in errors), errors


def test_refactoring_table_accepts_one_row_per_target() -> None:
    additional = "| 表示処理 | 判定が重複する。 | 共通化する。 |"
    content = _VALID_CONTENT.replace(
        _plan_fixture.REFACTORING_ROW,
        f"{_plan_fixture.REFACTORING_ROW}\n{additional}",
        1,
    )

    assert not plan_sections.check_plan_structure(content)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ("| 判定処理 |  | 更新する。 |", "空cell"),
        ("| 判定処理 | 契約が旧い。 |", "列数が一致しない"),
    ],
)
def test_refactoring_table_rejects_empty_cells_and_column_mismatch(row: str, expected: str) -> None:
    content = _VALID_CONTENT.replace(_plan_fixture.REFACTORING_ROW, row, 1)
    errors = plan_sections.check_plan_structure(content)

    assert any(expected in error for error in errors), errors


def test_legacy_refactoring_table_remains_readable() -> None:
    """旧2列4行表を既存計画の読み取り互換として受理する。"""
    legacy = """| 項目 | 内容 |
| --- | --- |
| 対象 | 判定処理 |
| 現状の問題 | 契約が旧い。 |
| 対応 | 更新する。 |
| 本計画に含めるか | 含める |"""
    content = _VALID_CONTENT.replace(_plan_fixture.REFACTORING_TABLE, legacy, 1)

    assert plan_sections.has_legacy_refactoring_table(content)
    assert not plan_sections.check_plan_structure(content)


def test_new_material_tables_take_priority_over_legacy_fence() -> None:
    legacy_tail = """
P-999:

```text
旧形式の本文。
```
"""
    content = _VALID_CONTENT.replace("\n## 変更履歴", f"{legacy_tail}\n## 変更履歴", 1)
    materials, errors = plan_materials.parse_plan_materials(content)
    assert not errors
    assert materials is not None
    assert not materials.is_legacy
    assert materials.material_ids == frozenset({"P-001", "P-002"})


def test_action_decision_rejects_unknown_value() -> None:
    content = _VALID_CONTENT.replace(
        _plan_fixture.TWO_FILE_ACTION_ROW,
        "| 診断件数を2件から1件へ減らす | 未定義 | 指示どおり | R-P-001-001 |",
        1,
    )
    errors = plan_sections.check_plan_structure(content)
    assert any("採否" in error and "未定義" in error for error in errors), errors


def test_non_adopted_action_may_reference_rejected_requirement_in_reason() -> None:
    content = _VALID_CONTENT.replace(
        _plan_fixture.TWO_FILE_ACTION_ROW,
        "| 診断件数を2件から1件へ減らす | 不採用 | 非該当 | R-P-001-002を不採用とする理由を記載する。 |",
        1,
    )
    content = content.replace(
        "| 公開契約を維持する | 対象の公開API | P-002, R-P-002-001 |",
        "| 公開契約を維持する | 対象の公開API | P-002, R-P-002-001, R-P-001-001 |",
        1,
    )
    errors = plan_sections.check_plan_structure(content)
    assert not errors, errors


def test_structured_material_contract_rejects_duplicate_feedback_queue_id() -> None:
    content = _VALID_CONTENT.replace(
        "| P-002 | 利用者合意 | 非該当 | 本セッション | 全文 |",
        "| P-002 | フィードバック | 20260817-223603-001.md | 値なし | 本文全文 |",
        1,
    )
    _materials, errors = plan_materials.parse_plan_materials(content)
    assert any("フィードバック素材のキューIDが重複している" in error for error in errors), errors


@pytest.mark.parametrize("material_type", ["参考素材", "処理対象資料", "起動事実"])
def test_structured_material_types_may_be_unreferenced(material_type: str) -> None:
    row = {
        "参考素材": "| P-002 | 参考素材 | 非該当 | docs/reference.md | 節1 |",
        "処理対象資料": "| P-002 | 処理対象資料 | 非該当 | input.json | $.items |",
        "起動事実": "| P-002 | 起動事実 | 非該当 | 常駐自動起動 | 非該当 |",
    }[material_type]
    content = _VALID_CONTENT.replace(
        "| P-002 | 利用者合意 | 非該当 | 本セッション | 全文 |",
        row,
        1,
    )
    content = content.replace("P-001, P-002", "P-001", 1)
    content = content.replace(
        "| R-P-002-001 | P-002 | 公開契約を維持する。 | 採用 | 公開APIの維持 | 非該当 | 利用者合意を反映するため。 |\n",
        "",
        1,
    )
    materials, errors = plan_materials.parse_plan_materials(content)
    assert not errors
    assert materials is not None


def test_metadata_prefers_canonical_placement() -> None:
    content = _VALID_CONTENT.replace(
        f"### {_plan_fixture.IMPLEMENTATION_H3}",
        f"### 計画メタ情報\n\n- ベースコミット: `{'b' * 40}`\n\n### ファイル群別の変更説明",
    )
    metadata, errors = _plan_format.parse_plan_metadata(content)
    assert not errors
    assert metadata is not None
    assert metadata.parent == _plan_format.PLAN_H2_OVERVIEW
    assert metadata.values["ベースコミット"] == _BASE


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
    headings = [line for _lineno, line in _plan_format.iter_markdown_body_lines(content) if line.startswith("## ")]
    assert headings == ["## 実在"]


def test_agent_document_target_paths() -> None:
    assert _plan_format.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/SKILL.md")
    assert _plan_format.is_agent_doc_target_file("agent-toolkit/agents/example.md")
    assert _plan_format.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/roles/exec.subagent.md")
    assert not _plan_format.is_agent_doc_target_file("agent-toolkit/share/plan-review.parent.md")
    assert _plan_format.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/references/review-fix.md")
    assert not _plan_format.is_agent_doc_target_file("pytools/example.py")


@pytest.mark.parametrize("layer", (_TOOLKIT_PREFIX, "project/.claude", ".claude"))
@pytest.mark.parametrize(
    "kind_path",
    ("rules/example.md", "skills/example/SKILL.md", "skills/example/references/detail.md", "agents/example.md"),
)
def test_agent_document_target_covers_every_layer_and_kind(layer: str, kind_path: str) -> None:
    """ルール・SKILL.md・references・サブエージェント定義を、配布物と任意プロジェクトの両層で判定する。

    ある種類を片方の層へだけ加えると、レーン統合の`agent_rule_changes`に他方の層の同じ種類が含まれなくなる。
    配布物は常時の規範を持たず、規範をスキルの役割文書（`roles/`）などへ置くため、配布物の層ではその所在で判定する。
    """
    if layer == _TOOLKIT_PREFIX and kind_path.startswith("rules/"):
        kind_path = f"skills/example/roles/{kind_path.removeprefix('rules/')}"
    assert _plan_format.is_agent_doc_target_file(f"{layer}/{kind_path}")


@pytest.mark.parametrize("path", ("AGENTS.md", "CLAUDE.md", "project/AGENTS.md", "project/CLAUDE.md"))
def test_agent_document_target_includes_project_instruction_files(path: str) -> None:
    assert _plan_format.is_agent_doc_target_file(path)


def test_main_structure_requires_none_when_no_agent_proposal_exists() -> None:
    judgment = f"## {_plan_format.PLAN_H2_AGENT_JUDGMENT}"
    content = _canonical_main_content().replace(f"{judgment}\n\nなし", f"{judgment}\n\n調査結果を記載する", 1)
    _work_type, errors = plan_sections.check_plan_main_structure(content)
    assert any("エージェント提案が無い場合は`なし`" in error for error in errors), errors


def test_legacy_history_keeps_old_track_compatibility_but_rejects_unknown_track() -> None:
    accepted = _VALID_CONTENT.replace(
        _plan_fixture.HISTORY_USER_ROW,
        "| R1-conformance | レビュー指摘 | 主要な指摘。 | 1件を採用した。 | `## 実施内容` |",
        1,
    )
    assert not plan_sections.check_plan_structure(accepted)

    rejected = accepted.replace("R1-conformance", "R1-unknown-track", 1)
    errors = plan_sections.check_plan_structure(rejected)
    assert any("系統名は" in error and "正規値" not in error for error in errors), errors


def test_detail_structure_accepts_multiple_units_with_dependency() -> None:
    second = "| U-002 | 回帰検証を追加する | U-001 | 2 | `pytest check_plan_file_test.py` |\n"
    content = _VALID_DETAIL_CONTENT.replace(
        f"{_plan_fixture.TWO_FILE_UNIT_ROW}\n",
        f"{_plan_fixture.TWO_FILE_UNIT_ROW}\n" + second,
    )
    assert not plan_sections.check_plan_detail_structure(content, "通常変更")


def test_detail_structure_rejects_dependency_not_preceding_integration_order() -> None:
    first = "| U-001 | 診断件数を更新する | U-002 | 1 | `pytest _plan_format_test.py` |\n"
    second = "| U-002 | 回帰検証を追加する | なし | 2 | `pytest check_plan_file_test.py` |\n"
    content = _VALID_DETAIL_CONTENT.replace(
        f"{_plan_fixture.TWO_FILE_UNIT_ROW}\n",
        first + second,
    )
    errors = plan_sections.check_plan_detail_structure(content, "通常変更")
    assert any("`統合順`より前にない" in error for error in errors), errors


def test_main_structure_accepts_termination_placeholder() -> None:
    assert "\n## 公開工程\n\nなし\n" in _VALID_MAIN_CONTENT
    _work_type, errors = plan_sections.check_plan_main_structure(_VALID_MAIN_CONTENT)
    assert not any(f"`## {_plan_format.PLAN_H2_TERMINATION}`は" in error for error in errors), errors


def test_detail_structure_rejects_bug_section_for_normal_work_type() -> None:
    content = "## バグ調査結果\n\n未使用。\n\n" + _VALID_DETAIL_CONTENT
    errors = plan_sections.check_plan_detail_structure(content, "通常変更")
    assert any(f"`## {_plan_format.PLAN_H2_BUG}`は置かない" in error for error in errors), errors


def test_progress_log_rows_returns_rows_in_document_order() -> None:
    content = (
        "# plan\n\n"
        f"## {_plan_format.PLAN_H2_PROGRESS}\n\n"
        "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"
        "| 2026-09-09 10:00 | 先の工程 | 終了コード0 |\n"
        "| 2026-09-09 11:00 | 後の工程 | 警告0件 |\n"
    )

    assert _plan_format.progress_log_rows(content) == [
        ("2026-09-09 10:00", "先の工程", "終了コード0"),
        ("2026-09-09 11:00", "後の工程", "警告0件"),
    ]


def test_progress_log_rows_returns_empty_list_for_row_less_table() -> None:
    content = f"# plan\n\n## {_plan_format.PLAN_H2_PROGRESS}\n\n| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"

    assert not _plan_format.progress_log_rows(content)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (f"# plan\n\n## {_plan_format.PLAN_H2_OVERVIEW}\n\n概要だけ。\n", "が無い"),
        (f"# plan\n\n## {_plan_format.PLAN_H2_PROGRESS}\n\n表の無い本文。\n", "の固定表が無い"),
        (
            f"# plan\n\n## {_plan_format.PLAN_H2_PROGRESS}\n\n"
            "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n| 2026-09-09 10:00 | 工程 |\n",
            "列数が一致しない",
        ),
    ],
)
def test_progress_log_rows_rejects_broken_structure(content: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        _plan_format.progress_log_rows(content)


@pytest.mark.parametrize(
    "content",
    [
        f"# plan\n\n## {_plan_format.PLAN_H2_OVERVIEW}\n\n概要だけ。\n",
        f"# plan\n\n## {_plan_format.PLAN_H2_PROGRESS}\n\n表の無い本文。\n",
    ],
)
def test_progress_log_rows_missing_table_states_next_action(content: str) -> None:
    with pytest.raises(_next_action.ActionableError) as raised:
        _plan_format.progress_log_rows(content)
    assert f"`## {_plan_format.PLAN_H2_PROGRESS}`見出しと、表頭" in raised.value.next_action


@pytest.mark.parametrize("human_format", [False, True])
@pytest.mark.parametrize(
    ("reason", "registered", "notes_exist", "rejected"),
    [
        ("後続計画で扱う", False, True, True),
        ("後続WIへ移管する", False, True, True),
        ("20261027-162634-999.mdへ移管する", False, True, True),
        ("20261027-162634-999.mdへ移管する", True, True, False),
        ("20261027-162634-999.mdへ移管する", False, False, False),
    ],
)
def test_transferred_action_requires_registered_wi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    registered: bool,
    notes_exist: bool,
    rejected: bool,
    *,
    human_format: bool,
) -> None:
    notes = tmp_path / "notes"

    monkeypatch.setattr(plan_references, "_deleted_registration", lambda *_args, **_kwargs: None)
    if notes_exist:
        notes.mkdir()
    if registered:
        directory = notes / "2026" / "10"
        directory.mkdir(parents=True)
        (directory / "20261027-162634-999.md").write_text("# 後続要求\n", encoding="utf-8")
    if human_format:
        content = _plan_fixture.eight_section_plan().replace(
            _plan_fixture.USER_ACTION_ROW,
            f"| 公開契約に必要な変更を実装する | ユーザー指示 | 移管 | {reason} |",
            1,
        )
        start = content.index("### 受入シナリオ")
        end = content.index("\n## ", start)
        content = content[:start] + "### 受入シナリオ\n\nなし\n" + content[end:]
    else:
        content = _VALID_MAIN_CONTENT.replace(
            _plan_fixture.TWO_FILE_ACTION_ROW,
            f"| 診断件数を2件から1件へ減らす | 移管 | 非該当 | {reason} |",
            1,
        )
        content = content.replace(
            "| R-P-001-001 | P-001 | 診断件数を2件から1件へ減らす。 | 採用 | 診断件数の更新 | 非該当 |",
            "| R-P-001-001 | P-001 | 診断件数を2件から1件へ減らす。 | 不採用 | 非該当 | 後続へ移管する |",
            1,
        )
    skips: list[str] = []
    check = plan_sections.check_plan_eight_section_structure if human_format else plan_sections.check_plan_main_structure
    errors = check(content, private_notes=notes, origin_skips=skips)[1]
    assert bool(errors) is rejected, errors
    if not notes_exist:
        assert any("private-notesが実在しない" in skip for skip in skips), skips


@pytest.mark.parametrize(
    ("text", "valid"),
    [
        ("確認項目として dir-870 を記録しました。", False),
        ("確認項目: dir-870を記録（回帰試験は未実施）", False),
        ("確認項目: dir-870 を後任に伝える", False),
        ("自動検出: 判断記録だけの対策を配布版CLIで拒否する", True),
    ],
)
def test_new_prevention(text, valid):
    record = _RECORD.replace(_plan_fixture.cause_record_line("再発防止"), f"- 再発防止: {text}")
    assert bool(plan_sections.cause_record_errors(record)) is not valid
