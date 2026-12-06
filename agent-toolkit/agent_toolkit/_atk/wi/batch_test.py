# pylint: disable=protected-access

import argparse
import contextlib
import datetime
import pathlib
from collections.abc import Generator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import add_drafts, batch, frontmatter
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import show as show_module
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY

_FIXED_DT = datetime.datetime(2024, 1, 15, 10, 30, 0)
_FIXED_TIMESTAMP = _FIXED_DT.strftime("%Y%m%d-%H%M%S")
_EXISTING_TEXT = "---\nstate: inbox\ntarget_repo: github.com/example/other\ntype: awi\n---\n\n既存\n"


def _setup_notes(tmp_path: pathlib.Path, name: str = "private-notes") -> pathlib.Path:
    notes = tmp_path / name
    (notes / "2024" / "01").mkdir(parents=True)
    return notes


def _patch_repo_operations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """ロック・remote同期・commitを差し替え、commitメッセージ列を返す。"""
    messages: list[str] = []

    @contextlib.contextmanager
    def lock(*_args: object, **_kwargs: object) -> Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda _path, message, _rel, **_kwargs: messages.append(message))
    return messages


def _assume_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    """取り込み先が大文字小文字を区別しないファイルシステムである状況を再現する。

    Linuxの一時ディレクトリでは実際に区別しないファイルシステムを用意できないため、
    実際の判定結果だけを差し替える。プローブ処理そのものは`filenames_test`の該当テストと
    差し替えを行わない他のテストが実際の呼び出しを通して検証する。
    """
    monkeypatch.setattr(_wi_filenames, "is_case_sensitive", lambda _directory: False)


def _entry_text(name: str, *, target_repo: str = "github.com/example/foo", body: str = "本文") -> str:
    return f"### {name} [inbox]\n---\ntarget_repo: {target_repo}\ntype: awi\nstate: inbox\n---\n\n{body}\n\n"


def _batch_args(tmp_path: pathlib.Path, text: str) -> argparse.Namespace:
    body_path = tmp_path / "batch.md"
    body_path.write_text(text, encoding="utf-8")
    return argparse.Namespace(body_file=[str(body_path)])


@pytest.mark.parametrize("incomplete", ["required", "source", "missing-title", "extra-title", None])
def test_batch_checks_all_entries_before_saving(tmp_path, monkeypatch, capsys, incomplete):
    notes = _setup_notes(tmp_path)
    commits = _patch_repo_operations(monkeypatch)
    first = _entry_text("human.md", body="元の依頼")
    legacy = _entry_text("legacy.md", body="旧形式の本文\n\n## 適用範囲\n\n対象").replace(
        "type: awi", "type: awi\nsource: agent"
    )
    prefix = first + legacy

    def draft(body):
        return _entry_text("draft.md", body=body).replace("type: awi", "type: awi\nsource: agent")

    complete = draft("# 題名\n\n本文\n\n## 反映内容と反映先\n\n変更対象\n\n- 原本だけに残る末尾")
    supplied = {
        "required": draft("# 題名\n\n本文だけ"),
        "source": complete.replace("\n\n- 原本だけに残る末尾", ""),
        "missing-title": complete.replace("# 題名\n\n", ""),
        "extra-title": complete.replace("# 題名\n\n", "# 題名\n\n# 余分な見出し\n\n"),
        None: complete,
    }[incomplete]
    args = _batch_args(tmp_path, prefix + supplied)
    if incomplete in (None, "source"):
        source = tmp_path / "independent.md"
        source.write_bytes((prefix + complete).replace("\n", "\r\n").encode())
        args.batch_source_file = [str(source)]
    if incomplete is not None:
        with pytest.raises(SystemExit) as refused:
            batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)
        error = capsys.readouterr().err
        expected = {"required": "非空の必須節", "source": "照合元と本文", "missing-title": "H1", "extra-title": "H1"}[
            incomplete
        ]
        assert refused.value.code == 1 and expected in error and "draft.md" in error
        assert not commits and not list((notes / "2024" / "01").iterdir())
    else:
        batch.cmd_add_batch(args, notes, _FIXED_DT, tmp_path)
        assert commits and {p.name for p in (notes / "2024" / "01").iterdir()} == {"human.md", "legacy.md", "draft.md"}


@pytest.mark.parametrize("agent_environment", [False, True])
def test_batch_cli_omits_queue_overview_in_both_environments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    agent_environment: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    existing = notes / "2024" / "01" / "existing.md"
    existing.write_text("---\nstate: inbox\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n既存\n", encoding="utf-8")
    body = tmp_path / "batch.md"
    body.write_text(_entry_text("imported.md"), encoding="utf-8")
    if agent_environment:
        monkeypatch.setenv("AI_AGENT", "1")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "add", "--batch", "--body-file", str(body)], home=tmp_path, now=_FIXED_DT)
    captured = capsys.readouterr()
    assert captured.out.splitlines()[0] == "成功: 1件をinboxへ取り込んだ"
    assert "inbox: 計" not in captured.out
    assert "編集する場合:" not in captured.out
    assert not captured.err
    assert existing.is_file()
    assert (notes / "2024" / "01" / "imported.md").is_file()


def test_add_batch_rejects_reserved_user_comment_heading_in_agent_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    text = _entry_text("awi.md", body="本文\n\n## ユーザーコメント\n\nユーザーの記入")

    with pytest.raises(SystemExit) as exc_info:
        batch.cmd_add_batch(_batch_args(tmp_path, text), notes, _FIXED_DT, tmp_path)

    assert exc_info.value.code == 1
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    stderr = capsys.readouterr().err
    assert "ユーザーコメント節を含む本文を投入できません" in stderr
    assert "\n次の操作: " in stderr


def test_add_batch_accepts_reserved_user_comment_heading_outside_agent_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    text = _entry_text("awi.md", body="本文\n\n## ユーザーコメント\n\nユーザーの記入")

    batch.cmd_add_batch(_batch_args(tmp_path, text), notes, _FIXED_DT, tmp_path)

    assert "## ユーザーコメント" in (notes / "2024" / "01" / "awi.md").read_text(encoding="utf-8")


def test_parse_collects_entries_and_ignores_structural_headings() -> None:
    text = "# awi\n## target_repo: github.com/example/foo\n" + _entry_text("a.md") + _entry_text("b.md", body="本文2")

    entries = batch.parse_show_batch(text)

    assert [entry.original_name for entry in entries] == ["a.md", "b.md"]
    assert entries[0].raw_text == "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n本文\n"
    assert entries[1].raw_text.endswith("\n\n本文2\n")


def test_parse_ignores_answered_label_of_uwi() -> None:
    text = (
        "# uwi\n## target_repo: github.com/example/foo\n"
        "### q.md [inbox/unanswered]\n"
        "---\ntarget_repo: github.com/example/foo\ntype: uwi\n---\n\n## 質問\n\n内容\n\n"
    )

    entries = batch.parse_show_batch(text)

    assert [entry.original_name for entry in entries] == ["q.md"]
    assert entries[0].frontmatter["type"] == "uwi"


def test_parse_accepts_crlf_line_endings() -> None:
    """CRLF改行の入力でも境界を検出し、保存対象の生テキストをLFへ正規化する。"""
    text = ("# awi\n## target_repo: github.com/example/foo\n" + _entry_text("a.md")).replace("\n", "\r\n")

    entries = batch.parse_show_batch(text)

    assert [entry.original_name for entry in entries] == ["a.md"]
    assert entries[0].raw_text == "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n本文\n"


@pytest.mark.parametrize("kind", ["awi", "uwi"])
@pytest.mark.parametrize(("file_bom", "body_bom"), [(True, False), (False, True), (True, True)])
def test_batch_cli_bom_matches_plain_import(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    file_bom: bool,
    body_bom: bool,
) -> None:
    """ファイルと各本文の先頭BOMを受理し、再採番と依存先の読替えを同じ保存結果へ導く。"""
    _patch_repo_operations(monkeypatch)
    body = "表\ufeff題" if kind == "awi" else "## 質問\n\n表\ufeff題\n\n## 回答\n"
    first = _entry_text("dep.md", body=body).replace("type: awi", f"type: {kind}")
    second = _entry_text("plan.md", body=body).replace("type: awi", f"type: {kind}\ndepends_on:\n- dep.md")
    plain = "# awi\n" + first + second
    changed = plain.replace("\n---\n", "\n\ufeff---\n") if body_bom else plain

    changed = changed.replace(f"type: {kind}\n\ufeff---", f"type: {kind}\n---")
    changed = changed.replace("- dep.md\n\ufeff---", "- dep.md\n---")
    changed = changed.replace("state: inbox\n\ufeff---", "state: inbox\n---")
    changed = ("\ufeff" if file_bom else "") + changed
    assert batch.is_show_batch_format(changed)
    saved = []
    for index, text in enumerate((plain, changed)):
        notes = _setup_notes(tmp_path, f"notes-{index}")
        (notes / "2024" / "01" / "dep.md").write_text(_EXISTING_TEXT, encoding="utf-8")
        monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home, _notes=notes, **_kwargs: _notes)
        source = tmp_path / f"batch-{index}.md"
        source.write_text(text, encoding="utf-8")
        with pytest.raises(SystemExit) as raised:
            atk.main(["wi", "add", "--batch", "--body-file", str(source)], home=tmp_path, now=_FIXED_DT)
        assert raised.value.code == 0
        assert not capsys.readouterr().err
        saved.append({path.name: path.read_bytes() for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")})
    assert saved[0] == saved[1]
    assert f"- {_FIXED_TIMESTAMP}-001.md\n".encode() in saved[1]["plan.md"]
    assert "表\ufeff題".encode() in saved[1]["plan.md"]


@pytest.mark.parametrize(
    "text",
    [
        "本文だけのテキスト\n",
        "先頭の余計な行\n" + _entry_text("a.md"),
        "### a.md [inbox]\n本文\n",
    ],
)
def test_parse_rejects_non_show_format(text: str) -> None:
    with pytest.raises(WebInputError) as error_info:
        batch.parse_show_batch(text)

    assert "最小例: `### 20260101-000000-001.md`" in error_info.value.next_action


@pytest.mark.parametrize(
    "header",
    [
        "target_repo: github.com/example/foo\n",
        "target_repo: github.com/example/foo\ntype: plan\n",
        "type: awi\n",
        "target_repo: ''\ntype: awi\n",
        "target_repo:\n- github.com/example/foo\ntype: awi\n",
    ],
)
def test_parse_rejects_invalid_frontmatter(header: str) -> None:
    text = f"### a.md [inbox]\n---\n{header}---\n\n本文\n\n"

    with pytest.raises(WebInputError):
        batch.parse_show_batch(text)


def test_parse_rejects_effectively_empty_awi_body() -> None:
    with pytest.raises(WebInputError) as error_info:
        batch.parse_show_batch(_entry_text("a.md", body="-"))

    assert error_info.value.next_action == "本文を記入して再投入する"


def test_import_keeps_original_names_and_raw_text(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    messages = _patch_repo_operations(monkeypatch)
    raw = (
        "---\n"
        'target_repo: "github.com/example/foo"\n'
        "type: uwi\n"
        f"target_commit: {'a' * 40}\n"
        "choices: [A, B]\n"
        "queue_schedule:\n  carry_count: 2\n"
        "---\n\n## 質問\n\n内容\n\n## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n既存回答\n"
    )
    text = f"# uwi\n## target_repo: github.com/example/foo\n### keep.md [inbox/answered]\n{raw}\n"

    mapping, _skipped, warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert mapping == [("keep.md", "keep.md")]
    assert not warnings
    assert (notes / "2024" / "01" / "keep.md").read_text(encoding="utf-8") == "---\nstate: inbox\n" + raw[4:]
    assert messages == ["chore: add 1 imported item"]


def test_batch_restore_keeps_free_form_question_type(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新規作成で受理しないfree-formの回答形式も、移行・復元では保存済みの値のまま取り込む。

    廃止前に保存したUWIを別環境へ移すと、取り込みで拒否された項目だけが失われる。
    """
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    raw = (
        "---\n"
        "target_repo: github.com/example/foo\n"
        "type: uwi\n"
        "question_type: free-form\n"
        "---\n\n## 質問\n\nログを貼ってもらえますか？\n\n## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n"
    )
    text = f"# uwi\n## target_repo: github.com/example/foo\n### legacy.md [inbox/unanswered]\n{raw}\n"

    mapping, _skipped, _warnings = batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert mapping == [("legacy.md", "legacy.md")]
    assert (notes / "2024" / "01" / "legacy.md").read_text(encoding="utf-8") == "---\nstate: inbox\n" + raw[4:]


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


def test_import_keeps_unresolvable_legacy_target_repo(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    text = _entry_text("legacy.md", target_repo="/home/other/absent-repo")

    batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    assert "target_repo: /home/other/absent-repo\n" in (notes / "2024" / "01" / "legacy.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "plan_file",
    ["$(atk config get private_notes)/plans/2026/08/30-計画保存先移行-d4f9.md", "/home/user/.claude/plans/missing.md"],
)
def test_import_keeps_plan_file_verbatim(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    plan_file: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    text = (
        f"### imported.md [adopted]\n---\ntarget_repo: github.com/example/foo\ntype: awi\nplan_file: {plan_file}\n---\n\n"
        "本文\n\n"
    )

    batch.add_batch_entries(notes, texts=[text], now=_FIXED_DT)

    stored = (notes / "2024/01/imported.md").read_text(encoding="utf-8")
    assert f"plan_file: {plan_file}\n" in stored


def test_import_skips_entry_matching_existing_after_plan_file_normalization(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_repo_operations(monkeypatch)
    plan = notes / "plans/2026/08/30-計画保存先移行-d4f9.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# 計画\n", encoding="utf-8")
    absolute = (
        "### same.md [inbox]\n---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n"
        f"plan_file: {plan}\n---\n\n本文\n\n"
    )
    batch.add_batch_entries(notes, texts=[absolute], now=_FIXED_DT)

    mapping, skipped, _warnings = batch.add_batch_entries(notes, texts=[absolute], now=_FIXED_DT)

    assert not mapping
    assert skipped == ["same.md"]
    assert sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")) == ["same.md"]


def _show_all_output(notes: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> str:
    args = argparse.Namespace(
        filenames=[],
        all=True,
        type="all",
        status="active",
        answered="all",
        source=None,
        target_repo=None,
        skip_pull=True,
        subparser=None,
    )
    capsys.readouterr()
    show_module.cmd_show(args, notes)
    return capsys.readouterr().out


def test_show_all_output_round_trips_into_another_repository(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_notes = _setup_notes(tmp_path, "source-notes")
    target_notes = _setup_notes(tmp_path, "target-notes")
    _patch_repo_operations(monkeypatch)
    _patch_repo_operations(monkeypatch)
    monkeypatch.setattr(add_module, "resolve_repo_id_or_raise", lambda value, **_kwargs: value)
    generated = add_module.add_entries(
        source_notes,
        messages=["AWI本文", f"---\nsource: session-review\nscope_alignment: sha256:old\n---\n\n{AGENT_AWI_BODY}\n"],
        target_repo="github.com/example/foo",
        source=None,
        now=_FIXED_DT,
        target_commit="b" * 40,
        draft_namespace="work-contract",
    )
    originals = {name: (source_notes / "2024" / "01" / name).read_text(encoding="utf-8") for name in generated}
    for text in originals.values():
        parsed = frontmatter.parse_frontmatter(text)
        assert parsed is not None and add_drafts.RETRY_FINGERPRINT in parsed[0]

    mapping, _skipped, warnings = batch.add_batch_entries(
        target_notes,
        texts=[_show_all_output(source_notes, capsys)],
        now=_FIXED_DT,
    )

    assert [original for original, _saved in mapping] == generated
    assert not warnings
    for original, saved in mapping:
        assert (target_notes / "2024" / "01" / saved).read_text(encoding="utf-8") == originals[original]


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
