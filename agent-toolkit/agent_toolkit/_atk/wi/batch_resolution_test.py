import pathlib

import pytest

from agent_toolkit._atk.wi import batch, frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.wi_batch_support import FIXED_DT as _FIXED_DT
from agent_toolkit._testing.wi_batch_support import FIXED_TIMESTAMP as _FIXED_TIMESTAMP
from agent_toolkit._testing.wi_batch_support import assume_case_insensitive as _assume_case_insensitive
from agent_toolkit._testing.wi_batch_support import batch_args as _batch_args
from agent_toolkit._testing.wi_batch_support import entry_text as _entry_text
from agent_toolkit._testing.wi_batch_support import patch_repo_operations as _patch_repo_operations
from agent_toolkit._testing.wi_batch_support import setup_notes as _setup_notes


@pytest.mark.parametrize("state", ["inbox", "processing", "hold", "adopted", "rejected"])
def test_reimport_of_edited_item_requires_resolution_and_never_duplicates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    state: str,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    draft = _entry_text("same.md", body="起票時の本文")
    batch.add_batch_entries(notes, texts=[draft], now=_FIXED_DT)
    stored = notes / "2024" / "01" / "same.md"
    processed = (
        "---\ntarget_repo: github.com/example/foo\ntype: awi\n"
        f"state: {state}\ndetailed: 'true'\n---\n\n詳細化した本文\n\n## 処理結果\n\n- 採否: {state}\n"
    )
    stored.write_text(processed, encoding="utf-8")

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(notes, texts=[draft], now=_FIXED_DT)
    assert f"same.md（既存: {state}）" in error_info.value.reason

    mapping, skipped, warnings = batch.add_batch_entries(
        notes, texts=[draft], now=_FIXED_DT, resolutions={"same.md": batch.RESOLUTION_SAME}
    )

    assert not mapping
    assert skipped == ["same.md"]
    assert not warnings
    assert len(commits) == 1
    assert sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")) == ["same.md"]
    assert stored.read_text(encoding="utf-8") == processed


@pytest.mark.parametrize(("state", "kept"), [("inbox", True), ("processing", True), ("hold", True), ("adopted", False)])
def test_import_forgets_the_landed_branch_only_of_an_adopted_item(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, state: str, kept: bool
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    merge = "merge_branch: handoff/x\nmerge_local_verification: '1'\nmerge_ci_workflow: ci.yaml\n"
    text = f"### same.md\n---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: {state}\n{merge}---\n\n本文\n"
    batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)
    stored = frontmatter.parse_frontmatter((notes / "2024" / "01" / "same.md").read_text(encoding="utf-8"))
    assert stored is not None and stored[0]["state"] == "inbox"
    assert {key.startswith("merge_") for key in stored[0]} == ({True, False} if kept else {False})
    assert batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)[1] == ["same.md"]


@pytest.mark.parametrize("state", ["processing", "adopted"])
def test_reimport_of_item_matching_stored_text_after_state_change_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    state: str,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    stored_text = f"---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: {state}\n---\n\n本文\n"
    (notes / "2024" / "01" / "same.md").write_text(stored_text, encoding="utf-8")

    mapping, skipped, _warnings = batch.add_batch_entries(
        notes, texts=[f"### same.md [{state}]\n{stored_text}\n"], now=_FIXED_DT
    )

    assert not mapping
    assert skipped == ["same.md"]
    assert not commits


def test_import_renumbers_entry_matching_existing_name_with_different_body_when_resolved_as_distinct(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    batch.add_batch_entries(notes, texts=[_entry_text("same.md")], now=_FIXED_DT)

    mapping, skipped, _warnings = batch.add_batch_entries(
        notes,
        texts=[_entry_text("same.md", body="別の本文")],
        now=_FIXED_DT,
        resolutions={"same.md": batch.RESOLUTION_DISTINCT},
    )

    assert mapping == [("same.md", f"{_FIXED_TIMESTAMP}-001.md")]
    assert not skipped


_PROCESSED_CLASH = (
    "---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: human\nstate: adopted\n---\n\n移行先で処理した別の項目\n"
)
_CLASH_INPUT = (
    "### clash.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: human\nstate: inbox\n---\n\n"
    "移行元で作った別の項目\n\n"
    "### plan.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\ndepends_on:\n- clash.md\n---\n\n本文\n\n"
)


def test_import_rejects_same_origin_collision_with_different_text_until_resolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(_PROCESSED_CLASH, encoding="utf-8")

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(notes, texts=[_CLASH_INPUT], now=_FIXED_DT)

    assert "clash.md" in error_info.value.reason
    assert "--batch-distinct" in error_info.value.next_action
    assert "--batch-same" in error_info.value.next_action
    assert not commits
    assert sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")) == ["clash.md"]
    assert stored.read_text(encoding="utf-8") == _PROCESSED_CLASH


def test_import_keeps_both_items_when_collision_is_resolved_as_distinct(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(_PROCESSED_CLASH, encoding="utf-8")

    mapping, skipped, warnings = batch.add_batch_entries(
        notes, texts=[_CLASH_INPUT], now=_FIXED_DT, resolutions={"clash.md": batch.RESOLUTION_DISTINCT}
    )

    renamed = f"{_FIXED_TIMESTAMP}-001.md"
    assert mapping == [("clash.md", renamed), ("plan.md", "plan.md")]
    assert not skipped
    assert not warnings
    assert stored.read_text(encoding="utf-8") == _PROCESSED_CLASH
    assert "移行元で作った別の項目" in (notes / "2024" / "01" / renamed).read_text(encoding="utf-8")
    plan = frontmatter.parse_frontmatter((notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8"))
    assert plan is not None
    assert plan[0]["depends_on"] == [renamed]


def test_import_skips_collision_resolved_as_same_and_keeps_dependents_on_existing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(_PROCESSED_CLASH, encoding="utf-8")

    mapping, skipped, warnings = batch.add_batch_entries(
        notes, texts=[_CLASH_INPUT], now=_FIXED_DT, resolutions={"clash.md": batch.RESOLUTION_SAME}
    )

    assert mapping == [("plan.md", "plan.md")]
    assert skipped == ["clash.md"]
    assert not warnings
    assert stored.read_text(encoding="utf-8") == _PROCESSED_CLASH
    assert "- clash.md\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")


def test_import_rewrites_dependency_differing_only_by_case_to_entry_resolved_as_distinct(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    _assume_case_insensitive(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(_PROCESSED_CLASH, encoding="utf-8")

    mapping, _skipped, warnings = batch.add_batch_entries(
        notes,
        texts=[_CLASH_INPUT.replace("- clash.md\n", "- CLASH.md\n")],
        now=_FIXED_DT,
        resolutions={"clash.md": batch.RESOLUTION_DISTINCT},
    )

    renamed = f"{_FIXED_TIMESTAMP}-001.md"
    assert mapping == [("clash.md", renamed), ("plan.md", "plan.md")]
    assert not warnings
    assert stored.read_text(encoding="utf-8") == _PROCESSED_CLASH
    plan = frontmatter.parse_frontmatter((notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8"))
    assert plan is not None
    assert plan[0]["depends_on"] == [renamed]


def test_import_keeps_dependency_differing_only_by_case_on_case_sensitive_filesystem(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(_PROCESSED_CLASH, encoding="utf-8")

    mapping, _skipped, warnings = batch.add_batch_entries(
        notes,
        texts=[_CLASH_INPUT.replace("- clash.md\n", "- CLASH.md\n")],
        now=_FIXED_DT,
        resolutions={"clash.md": batch.RESOLUTION_DISTINCT},
    )

    assert mapping == [("clash.md", f"{_FIXED_TIMESTAMP}-001.md"), ("plan.md", "plan.md")]
    assert warnings == ["plan.mdのdepends_onが参照するCLASH.mdは取り込み先に実在しません"]
    assert "- CLASH.md\n" in (notes / "2024" / "01" / "plan.md").read_text(encoding="utf-8")
    assert stored.read_text(encoding="utf-8") == _PROCESSED_CLASH


@pytest.mark.parametrize(
    ("stored_text", "resolution", "reason"),
    [
        (
            _PROCESSED_CLASH.replace("github.com/example/foo", "github.com/example/bar"),
            batch.RESOLUTION_SAME,
            "対象・種類・作成元が違い",
        ),
        (
            "---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: human\nstate: inbox\n---\n\n移行元で作った別の項目\n",
            batch.RESOLUTION_DISTINCT,
            "保存内容が一致し",
        ),
    ],
)
def test_import_rejects_resolution_for_collision_that_is_not_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stored_text: str,
    resolution: str,
    reason: str,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    stored = notes / "2024" / "01" / "clash.md"
    stored.write_text(stored_text, encoding="utf-8")

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(notes, texts=[_CLASH_INPUT], now=_FIXED_DT, resolutions={"clash.md": resolution})

    assert f"clash.md（既存項目と{reason}" in error_info.value.reason
    assert not commits
    assert sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")) == ["clash.md"]
    assert stored.read_text(encoding="utf-8") == stored_text


@pytest.mark.parametrize("name", ["missing.md", "plan.md"])
def test_import_rejects_resolution_for_name_without_collision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    name: str,
) -> None:
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_PROCESSED_CLASH, encoding="utf-8")

    with pytest.raises(WebInputError) as error_info:
        batch.add_batch_entries(
            notes,
            texts=[_CLASH_INPUT],
            now=_FIXED_DT,
            resolutions={"clash.md": batch.RESOLUTION_DISTINCT, name: batch.RESOLUTION_SAME},
        )

    assert name in error_info.value.reason
    assert not commits


def test_cmd_add_batch_passes_resolutions_and_reports_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_PROCESSED_CLASH, encoding="utf-8")
    args = _batch_args(tmp_path, _CLASH_INPUT)

    with pytest.raises(SystemExit):
        batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)
    assert "clash.md" in capsys.readouterr().err

    args.batch_distinct = ["clash.md"]
    batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)

    out = capsys.readouterr().out
    assert f"clash.md -> {_FIXED_TIMESTAMP}-001.md" in out


def test_cmd_add_batch_imports_undelivered_policy_with_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    head = (
        "---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: process-wi\n---\n\n"
        "# 要求\n\n## 反映内容と反映先\n\n変更する。\n\n"
    )
    policy = "### 先行適用\n\n- 対象: target_repo\n- 根拠: a\n- 指示: b\n- 解除: c\n"
    text = f"### valid.md\n{head}{policy}\n### incomplete.md\n{head}{policy.replace('- 根拠: a\n', '')}"

    batch.cmd_add_batch(_batch_args(tmp_path, text), notes, _FIXED_DT, tmp_path)

    assert _saved_names(notes) == ["incomplete.md", "valid.md"]
    error = capsys.readouterr().err
    assert "incomplete.mdの`### 先行適用`" in error and "- 解除: <1行>" in error
    assert "valid.md" not in error


def _saved_names(notes: pathlib.Path) -> list[str]:
    return sorted(path.name for path in (notes / "2024" / "01").glob("*.md"))


def _assert_single_submission_hint(out: str) -> None:
    (hint,) = [line for line in out.splitlines() if line.startswith("  別の項目として残すなら")]
    assert "入力全体は再投入しない" in hint
    assert "その見出し1件だけを未使用の新しいファイル名へ変え" in hint
    assert "`atk wi add --batch --body-file <ファイル>`" in hint
    assert "`atk wi set-dependencies <その項目> --depends-on <依存先>`" in hint
    assert "--batch-distinct" not in hint
    assert "--batch-same" not in hint


def test_cmd_add_batch_skip_of_matching_input_guides_single_submission_without_duplicating_siblings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    batch.add_batch_entries(notes, texts=[_entry_text("other.md", target_repo="github.com/example/other")], now=_FIXED_DT)
    args = _batch_args(tmp_path, _entry_text("same.md") + _entry_text("other.md"))
    batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)
    capsys.readouterr()

    batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)
    out = capsys.readouterr().out
    assert "1件スキップ（同名の既存項目と保存内容が一致）:\n  same.md\n" in out
    _assert_single_submission_hint(out)
    assert "atk wi return-to-inbox" in out

    saved_before = _saved_names(notes)
    single = _batch_args(tmp_path, _entry_text("same-copy.md"))
    batch.cmd_add_batch(single, notes, _FIXED_DT, tmp_path)
    assert "1件をinboxへ取り込んだ" in capsys.readouterr().out
    assert _saved_names(notes) == sorted([*saved_before, "same-copy.md"])


def test_cmd_add_batch_skip_resolved_as_same_guides_single_submission_without_duplicating_distinct_item(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_PROCESSED_CLASH, encoding="utf-8")
    (notes / "2024" / "01" / "other.md").write_text(_PROCESSED_CLASH, encoding="utf-8")
    other_input = _CLASH_INPUT.split("### plan.md", 1)[0].replace("### clash.md", "### other.md")
    args = _batch_args(tmp_path, _CLASH_INPUT + other_input)
    args.batch_same = ["clash.md"]
    args.batch_distinct = ["other.md"]

    batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)

    out = capsys.readouterr().out
    assert f"other.md -> {_FIXED_TIMESTAMP}-001.md" in out
    assert "1件スキップ（--batch-sameで同じ項目と指定）:\n  clash.md\n" in out
    _assert_single_submission_hint(out)
    assert "保存内容が一致" not in out
    saved_before = _saved_names(notes)

    clash_alone = _CLASH_INPUT.split("### plan.md", 1)[0].replace("### clash.md", "### clash-distinct.md")
    batch.cmd_add_batch(_batch_args(tmp_path, clash_alone), notes, _FIXED_DT, tmp_path)

    out = capsys.readouterr().out
    assert "1件をinboxへ取り込んだ" in out
    assert "スキップ" not in out
    assert _saved_names(notes) == sorted([*saved_before, "clash-distinct.md"])


def test_cmd_add_batch_reports_matching_and_designated_skips_separately(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    batch.add_batch_entries(notes, texts=[_entry_text("same.md")], now=_FIXED_DT)
    (notes / "2024" / "01" / "clash.md").write_text(_PROCESSED_CLASH, encoding="utf-8")
    args = _batch_args(tmp_path, _entry_text("same.md") + _CLASH_INPUT)
    args.batch_same = ["clash.md"]

    batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)

    matched_part, designated_part = capsys.readouterr().out.split("1件スキップ（--batch-sameで同じ項目と指定）:")
    assert "1件スキップ（同名の既存項目と保存内容が一致）:\n  same.md\n" in matched_part
    _assert_single_submission_hint(matched_part)
    assert "atk wi return-to-inbox" in matched_part
    assert designated_part.startswith("\n  clash.md\n")
    _assert_single_submission_hint(designated_part)
    assert "atk wi return-to-inbox" not in designated_part


def test_cmd_add_batch_ambiguous_collision_keeps_cli_resolution_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    (notes / "2024" / "01" / "clash.md").write_text(_PROCESSED_CLASH, encoding="utf-8")

    with pytest.raises(SystemExit) as error_info:
        batch.cmd_add_batch(_batch_args(tmp_path, _CLASH_INPUT), notes, _FIXED_DT, tmp_path)

    assert error_info.value.code == 1
    captured = capsys.readouterr()
    assert "--batch-same <名前>" in captured.err
    assert "--batch-distinct <名前>" in captured.err
    assert "スキップ" not in captured.out


def test_cmd_add_batch_renumbered_collision_of_different_origin_shows_no_skip_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    batch.add_batch_entries(notes, texts=[_entry_text("clash.md", target_repo="github.com/example/other")], now=_FIXED_DT)

    batch.cmd_add_batch(_batch_args(tmp_path, _entry_text("clash.md")), notes, _FIXED_DT, tmp_path)

    out = capsys.readouterr().out
    assert f"clash.md -> {_FIXED_TIMESTAMP}-001.md" in out
    assert "スキップ" not in out
    assert "--batch-" not in out
