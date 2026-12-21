import pytest

from agent_toolkit._plan.structure import constants as plan_constants
from agent_toolkit._plan.structure import parsing as plan_parsing
from agent_toolkit._testing import plan_fixture as _plan_fixture

pytestmark = pytest.mark.windows

_TOOLKIT_PREFIX = "agent-" + "toolkit"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (f"- ベースコミット: `{'a' * 7}`（`git rev-parse --short=7 HEAD`で実測）", "a" * 7),
        (f"- ベースコミット: `{'a' * 40}`（実測値）。", "a" * 40),
        (f"  - ベースコミット: `{'a' * 40}`", "a" * 40),
        (f"- 基準コミット:  `{'a' * 40}`", "a" * 40),
    ],
)
def test_metadata_reads_base_commit_with_legacy_notations(line: str, expected: str) -> None:
    content = f"## 背景\n\n### 計画メタ情報\n\n{line}\n"
    metadata, errors = plan_parsing.parse_plan_metadata(content)
    assert not errors
    assert metadata is not None
    assert metadata.base_commit_candidates == (expected,)


def test_metadata_falls_back_to_legacy_placement() -> None:
    """正規配置が無い既存計画は旧配置を読み取り互換で解析する。"""
    content = f"## 背景\n\n### 計画メタ情報\n\n- ベースコミット: `{'a' * 40}`\n"
    metadata, errors = plan_parsing.parse_plan_metadata(content)
    assert not errors
    assert metadata is not None
    assert metadata.parent == "背景"
    assert metadata.base_commit_candidates == ("a" * 40,)


def test_metadata_rejects_conflicting_values() -> None:
    """同じ項目に異なる値を持つ計画は競合として拒否する。"""
    content = _plan_fixture.single_file_plan().replace(
        "- 作業種別: 通常変更\n",
        "- 作業種別: 通常変更\n- 作業種別: バグ対応\n",
    )
    metadata, errors = plan_parsing.parse_plan_metadata(content)
    assert metadata is None
    assert any("競合する値" in error for error in errors)


@pytest.mark.parametrize(
    "content",
    [
        f"## 実装契約\n\n### 計画メタ情報\n\n- ベースコミット: `{'a' * 40}`\n\n"
        f"### 計画メタ情報\n\n- ベースコミット: `{'b' * 40}`\n",
        f"## 背景\n\n### 計画メタ情報\n\n- ベースコミット: `{'a' * 40}`\n\n"
        f"## 実装契約\n\n### 計画メタ情報\n\n- ベースコミット: `{'b' * 40}`\n",
    ],
)
def test_metadata_rejects_ambiguous_placement(content: str) -> None:
    metadata, errors = plan_parsing.parse_plan_metadata(content)
    assert metadata is None
    assert errors


def test_metadata_prefers_canonical_placement() -> None:
    content = _plan_fixture.single_file_plan().replace(
        f"### {_plan_fixture.IMPLEMENTATION_H3}",
        f"### 計画メタ情報\n\n- ベースコミット: `{'b' * 40}`\n\n### ファイル群別の変更説明",
    )
    metadata, errors = plan_parsing.parse_plan_metadata(content)
    assert not errors
    assert metadata is not None
    assert metadata.parent == plan_constants.PLAN_H2_OVERVIEW
    assert metadata.values["ベースコミット"] == _plan_fixture.BASE_COMMIT


def test_agent_document_target_paths() -> None:
    assert plan_parsing.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/SKILL.md")
    assert plan_parsing.is_agent_doc_target_file("agent-toolkit/agents/example.md")
    assert plan_parsing.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/roles/exec.subagent.md")
    assert not plan_parsing.is_agent_doc_target_file("agent-toolkit/share/plan-review.parent.md")
    assert plan_parsing.is_agent_doc_target_file(f"{_TOOLKIT_PREFIX}/skills/example/references/review-fix.md")
    assert not plan_parsing.is_agent_doc_target_file("pytools/example.py")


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
    assert plan_parsing.is_agent_doc_target_file(f"{layer}/{kind_path}")


@pytest.mark.parametrize("path", ("AGENTS.md", "CLAUDE.md", "project/AGENTS.md", "project/CLAUDE.md"))
def test_agent_document_target_includes_project_instruction_files(path: str) -> None:
    assert plan_parsing.is_agent_doc_target_file(path)
