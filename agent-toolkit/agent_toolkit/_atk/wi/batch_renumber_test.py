# pylint: disable=protected-access

import pathlib

import pytest

from agent_toolkit._atk.wi import batch
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.wi_batch_support import EXISTING_TEXT as _EXISTING_TEXT
from agent_toolkit._testing.wi_batch_support import FIXED_DT as _FIXED_DT
from agent_toolkit._testing.wi_batch_support import FIXED_TIMESTAMP as _FIXED_TIMESTAMP
from agent_toolkit._testing.wi_batch_support import assume_case_insensitive as _assume_case_insensitive
from agent_toolkit._testing.wi_batch_support import entry_text as _entry_text
from agent_toolkit._testing.wi_batch_support import patch_repo_operations as _patch_repo_operations
from agent_toolkit._testing.wi_batch_support import setup_notes as _setup_notes


def test_import_renumbers_only_colliding_names(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    text = _entry_text("clash.md") + _entry_text("keep.md")

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert mapping == [("clash.md", f"{_FIXED_TIMESTAMP}-001.md"), ("keep.md", "keep.md")]
    assert (notes / "2024" / "01" / "clash.md").read_text(encoding="utf-8") == _EXISTING_TEXT
    assert (notes / "2024" / "01" / f"{_FIXED_TIMESTAMP}-001.md").is_file()


def test_import_avoids_renumbering_onto_kept_original_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    kept = f"{_FIXED_TIMESTAMP}-001.md"
    (notes / "2024" / "01" / "clash.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    text = _entry_text("clash.md") + _entry_text(kept)

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert mapping == [("clash.md", f"{_FIXED_TIMESTAMP}-002.md"), (kept, kept)]
    assert (notes / "2024" / "01" / kept).read_text(encoding="utf-8").endswith("本文\n")


@pytest.mark.parametrize("includes_state", [False, True])
def test_import_skips_entry_matching_existing_name_and_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    includes_state: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    text = _entry_text("same.md")
    if not includes_state:
        text = text.replace("state: inbox\n", "")
    batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    mapping, skipped, warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert not mapping
    assert skipped == ["same.md"]
    assert not warnings
    assert len(commits) == 1
    assert sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")) == ["same.md"]


@pytest.mark.parametrize(
    ("field", "imported_value"),
    [("target_repo", "github.com/example/bar"), ("type", "uwi"), ("source", None)],
)
def test_import_renumbers_processed_name_collision_with_different_item_and_rewrites_dependents(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    field: str,
    imported_value: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    existing = "---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: human\nstate: adopted\n---\n\n既存\n"
    (notes / "2024" / "01" / "clash.md").write_text(existing, encoding="utf-8")
    fields = {"target_repo": "github.com/example/foo", "type": "awi", "source": "human", field: imported_value}
    body = "## 質問\n\n別の項目\n\n## 回答\n" if fields["type"] == "uwi" else "別の項目"
    colliding = (
        "### clash.md [inbox]\n---\n"
        + "".join(f"{key}: {value}\n" for key, value in fields.items() if value is not None)
        + f"state: inbox\n---\n\n{body}\n\n"
    )
    dependent = (
        "### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\ndepends_on:\n- clash.md\n---\n\n本文\n\n"
    )

    mapping, skipped, warnings = batch.add_batch_entries(notes, texts=[colliding + dependent], now=_FIXED_DT)

    renamed = f"{_FIXED_TIMESTAMP}-001.md"
    assert mapping == [("clash.md", renamed), ("plan.md", "plan.md")]
    assert not skipped
    assert not warnings
    assert f"- {renamed}\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")
    assert (notes / "2024" / "01" / "clash.md").read_text(encoding="utf-8") == existing


def test_import_keeps_names_differing_only_by_case_on_case_sensitive_filesystem(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "Clash.md").write_text(_EXISTING_TEXT, encoding="utf-8")

    mapping, _skipped, _warnings = batch.add_batch_entries(
        notes,
        texts=[_entry_text("clash.md"), _entry_text("Same.md"), _entry_text("same.md")],
        now=_FIXED_DT,
    )

    assert mapping == [("clash.md", "clash.md"), ("Same.md", "Same.md"), ("same.md", "same.md")]
    assert (notes / "2024" / "01" / "Clash.md").read_text(encoding="utf-8") == _EXISTING_TEXT


def test_import_renumbers_name_colliding_only_by_case(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    _assume_case_insensitive(monkeypatch)
    (notes / "2024" / "01" / "Clash.md").write_text(_EXISTING_TEXT, encoding="utf-8")

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[_entry_text("clash.md")], now=_FIXED_DT)

    assert mapping == [("clash.md", f"{_FIXED_TIMESTAMP}-001.md")]
    assert not (notes / "2024" / "01" / "clash.md").exists()
    assert (notes / "2024" / "01" / "Clash.md").read_text(encoding="utf-8") == _EXISTING_TEXT


def test_import_rejects_original_names_duplicated_only_by_case(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    _assume_case_insensitive(monkeypatch)

    with pytest.raises(WebInputError):
        batch.add_batch_entries(notes, texts=[_entry_text("Same.md"), _entry_text("same.md")], now=_FIXED_DT)

    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_import_rejects_duplicated_original_names_across_texts(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(notes, texts=[_entry_text("same.md"), _entry_text("same.md")], now=_FIXED_DT)

    assert "重複した見出し" in error_info.value.next_action

    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_import_rejects_invalid_original_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)

    with pytest.raises(WebInputError):
        batch.add_batch_entries(notes, texts=[_entry_text("../evil.md")], now=_FIXED_DT)


def test_import_rewrites_only_renamed_depends_on_element_lines(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    (notes / "2024" / "01" / "outside.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        "### plan.md [inbox]\n"
        "---\n"
        'target_repo: "github.com/example/foo"\n'
        "type: awi\n"
        "# 依存先のコメント\n"
        "depends_on:\n"
        "- dep.md\n"
        '- "outside.md"\n'
        "---\n\n本文\n\n"
    )
    text = _entry_text("dep.md") + dependent

    mapping, _skipped, warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    renamed = dict(mapping)["dep.md"]
    saved = (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")
    assert renamed == f"{_FIXED_TIMESTAMP}-001.md"
    assert f"- {renamed}\n" in saved
    assert '- "outside.md"\n' in saved
    assert "# 依存先のコメント\n" in saved
    assert 'target_repo: "github.com/example/foo"\n' in saved
    assert not warnings


def test_import_keeps_trailing_comment_of_rewritten_depends_on_element(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        "### plan.md [inbox]\n"
        "---\n"
        "target_repo: github.com/example/foo\n"
        "type: awi\n"
        "depends_on:\n"
        "- dep.md  # 依存の由来\n"
        "---\n\n本文\n\n"
    )

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[_entry_text("dep.md") + dependent], now=_FIXED_DT)

    renamed = dict(mapping)["dep.md"]
    assert f"- {renamed}  # 依存の由来\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")


def test_import_rewrites_depends_on_with_commented_heading_line(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`depends_on:`見出し行に行末コメントがあっても後続のブロック形式を読み替える。"""
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        "### plan.md [inbox]\n"
        "---\n"
        "target_repo: github.com/example/foo\n"
        "type: awi\n"
        "depends_on:  # 依存の由来\n"
        "- dep.md\n"
        "---\n\n本文\n\n"
    )

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[_entry_text("dep.md") + dependent], now=_FIXED_DT)

    renamed = dict(mapping)["dep.md"]
    saved = (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")
    assert f"depends_on:  # 依存の由来\n- {renamed}\n" in saved


def test_import_rejects_quoted_depends_on_element_needing_rewrite(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        '### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\ndepends_on:\n- "dep.md"\n---\n\n本文\n\n'
    )

    with pytest.raises(WebInputError):
        batch.add_batch_entries(notes, texts=[_entry_text("dep.md") + dependent], now=_FIXED_DT)

    assert not (notes / "2024" / "01" / "plan.md").exists()


def test_import_rejects_non_canonical_depends_on_needing_rewrite(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        "### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\ndepends_on: [dep.md]\n---\n\n本文\n\n"
    )

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(notes, texts=[_entry_text("dep.md") + dependent], now=_FIXED_DT)

    # flow形式は読み替えられないため、ブロック形式での書き直しを次の操作として返す。
    assert "`- <ファイル名>`" in error_info.value.next_action
    assert "ブロック形式で書き直して再投入する" in error_info.value.next_action

    assert not (notes / "2024" / "01" / "plan.md").exists()


@pytest.mark.parametrize("depends_on", ["depends_on:\n- missing.md", "depends_on: missing.md"])
def test_import_warns_for_missing_dependency(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    depends_on: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    dependent = f"### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\n{depends_on}\n---\n\n本文\n\n"

    _mapping, _skipped, warnings = batch.add_batch_entries(notes, texts=[dependent], now=_FIXED_DT)

    assert warnings == ["plan.mdのdepends_onが参照するmissing.mdは取り込み先に実在しません"]


def test_import_does_not_warn_for_dependency_differing_only_by_case(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    _assume_case_insensitive(monkeypatch)
    (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    dependent = (
        "### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\ndepends_on:\n- Dep.md\n---\n\n本文\n\n"
    )

    _mapping, _skipped, warnings = batch.add_batch_entries(notes, texts=[dependent], now=_FIXED_DT)

    assert not warnings
    assert "- Dep.md\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")


def test_import_does_not_warn_for_dependency_on_renumbered_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_EXISTING_TEXT, encoding="utf-8")
    renumbered = f"{_FIXED_TIMESTAMP}-001.md"
    dependent = (
        "### plan.md [inbox]\n"
        "---\n"
        "target_repo: github.com/example/foo\n"
        "type: awi\n"
        "depends_on:\n"
        f"- {renumbered}\n"
        "---\n\n本文\n\n"
    )

    mapping, _skipped, warnings = batch.add_batch_entries(notes, texts=[_entry_text("clash.md") + dependent], now=_FIXED_DT)

    assert dict(mapping)["clash.md"] == renumbered
    assert not warnings
    assert f"- {renumbered}\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")
