import json
import pathlib
import re
import shutil

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import attachment_references, attachments, entries, uwi_thread
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.atk_support import _write_awi_file
from agent_toolkit._testing.serve_support import _disable_wi_git
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import entry_path

_UWI = "20261125-101303-001.md"
_AWI = "20261125-101303-002.md"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    _disable_wi_git(monkeypatch)
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return notes


@pytest.fixture(name="drafts")
def _drafts(tmp_path: pathlib.Path) -> pathlib.Path:
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    return drafts


def _atk(notes: pathlib.Path, *args: str) -> object:
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", *args], home=notes.parent)
    return exited.value.code


def _add(notes: pathlib.Path, *args: str) -> object:
    return _atk(notes, "add", "--target-repo=github.com/example/foo", *args)


def _saved(notes: pathlib.Path) -> dict[str, dict[str, bytes]]:
    return {
        path.name: {item.name: item.read_bytes() for item in attachments.paths(notes, path.name)}
        for path in notes.rglob("*.md")
        if "attachments" not in path.parts
    }


def _question(notes: pathlib.Path) -> pathlib.Path:
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("止めますか？", ("止める", "続ける")))
    path = entry_path(notes, _UWI)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/foo"}
    path.write_text(
        wi_frontmatter.serialize_frontmatter(data, uwi_thread.new_question_thread(question).render()), encoding="utf-8"
    )
    return path


@pytest.mark.parametrize("kind", ["body", "question"])
def test_add_saves_the_referenced_file_next_to_the_draft(notes: pathlib.Path, drafts: pathlib.Path, kind: str) -> None:
    (drafts / "screen.png").write_bytes(b"image")
    (drafts / "unused.png").write_bytes(b"unused")
    if kind == "body":
        draft = drafts / "draft.md"
        draft.write_text("# 表題\n\n画面: attachment:screen.png\n", encoding="utf-8")
        arguments = ["--type=awi", f"--body-file={draft}"]
    else:
        draft = drafts / "question.json"
        fields = json.loads(question_json("この形でよいですか？", ("よい", "直す")))
        fields["choices"][0]["description"] = "attachment:screen.pngの形にする。"
        draft.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
        arguments = ["--type=uwi", f"--question-file={draft}"]
    assert _add(notes, *arguments, "--dry-run") == 0
    assert not _saved(notes)
    assert _add(notes, *arguments) == 0
    assert list(_saved(notes).values()) == [{"screen.png": b"image"}]


@pytest.mark.parametrize("extra", [[], ["--dry-run"]], ids=["save", "dry-run"])
def test_add_refuses_a_missing_reference(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    draft = drafts / "draft.md"
    draft.write_text("# 表題\n\nattachment:missing.png\n", encoding="utf-8")
    assert _add(notes, f"--body-file={draft}", *extra) == 1
    shown = capsys.readouterr().err
    assert "missing.png" in shown and str(drafts) in shown
    assert not _saved(notes)


def test_add_refuses_references_in_grouped_drafts(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (drafts / "a.png").write_bytes(b"image")
    first, second = drafts / "1.md", drafts / "2.md"
    first.write_text("# 1件目\n\nattachment:a.png\n", encoding="utf-8")
    second.write_text("# 2件目\n\n本文\n", encoding="utf-8")
    assert _add(notes, f"--body-file={first}", f"--body-file={second}") == 1
    assert "1件ずつ" in capsys.readouterr().err
    assert not _saved(notes)


def test_reply_saves_the_referenced_file_and_accepts_a_saved_one(notes: pathlib.Path, drafts: pathlib.Path) -> None:
    path = _question(notes)
    body = drafts / "reply.md"
    body.write_text("直した画面: attachment:fixed.png\n", encoding="utf-8")
    before = path.read_bytes()
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 1
    assert path.read_bytes() == before and not attachments.paths(notes, _UWI)

    image = drafts / "fixed.png"
    image.write_bytes(b"first")
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 0
    assert attachments.read_attachment(notes, _UWI, "fixed.png")[0] == b"first"

    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 0
    image.unlink()
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 0

    image.write_bytes(b"second")
    before = path.read_bytes()
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 1
    assert path.read_bytes() == before
    assert attachments.read_attachment(notes, _UWI, "fixed.png")[0] == b"first"


def test_reply_accepts_the_same_file_saved_with_a_hidden_secret(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _question(notes)
    body = drafts / "reply.md"
    body.write_text("結果: attachment:log.txt\n", encoding="utf-8")
    (drafts / "log.txt").write_text(f"password={'k7Qz' * 5}\n", encoding="utf-8")
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 0
    assert capsys.readouterr().err.count("秘匿値を伏せて保存した: log.txt") == 1
    assert b"k7Qz" not in attachments.read_attachment(notes, _UWI, "log.txt")[0]
    assert _atk(notes, "reply", _UWI, f"--body-file={body}") == 0


def test_asking_again_saves_the_referenced_file(notes: pathlib.Path, drafts: pathlib.Path) -> None:
    _question(notes)
    (drafts / "plan.png").write_bytes(b"plan")
    fields = json.loads(question_json("これでよいですか？", ("よい", "直す")))
    fields["body"] = "案:\n\nattachment:plan.png"
    question = drafts / "question.json"
    question.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
    assert _atk(notes, "reply", _UWI, f"--question-file={question}") == 0
    assert attachments.read_attachment(notes, _UWI, "plan.png")[0] == b"plan"
    assert entries.entry_path(notes, _UWI).is_file()


def _awi(notes: pathlib.Path, body: str) -> pathlib.Path:
    path = entry_path(notes, _AWI)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"state": "inbox", "type": "awi", "target_repo": "github.com/example/foo"}
    path.write_text(wi_frontmatter.serialize_frontmatter(data, f"\n{body}\n"), encoding="utf-8")
    return path


@pytest.mark.parametrize("extra", [[], ["--append"]], ids=["replace", "append"])
def test_edit_saves_the_referenced_file_or_refuses(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    path = _awi(notes, "# 表題\n\n本文")
    draft = drafts / "draft.md"
    draft.write_text("# 表題\n\n画面: attachment:screen.png\n", encoding="utf-8")
    before = path.read_bytes()
    for dry_run in (["--dry-run"], []):
        assert _atk(notes, "edit", _AWI, "--target-repo=github.com/example/foo", f"--body-file={draft}", *extra, *dry_run) == 1
        assert "screen.png" in capsys.readouterr().err
    assert path.read_bytes() == before and not attachments.paths(notes, _AWI)

    image = drafts / "screen.png"
    image.write_bytes(b"image")
    assert _atk(notes, "edit", _AWI, "--target-repo=github.com/example/foo", f"--body-file={draft}", *extra, "--dry-run") == 0
    assert not attachments.paths(notes, _AWI)
    assert _atk(notes, "edit", _AWI, "--target-repo=github.com/example/foo", f"--body-file={draft}", *extra) == 0
    assert _saved(notes) == {_AWI: {"screen.png": b"image"}}

    image.unlink()
    draft.write_text("# 表題\n\n直した説明: attachment:screen.png\n", encoding="utf-8")
    assert _atk(notes, "edit", _AWI, "--target-repo=github.com/example/foo", f"--body-file={draft}", *extra) == 0
    assert "直した説明" in path.read_text(encoding="utf-8")


def test_append_is_not_stopped_by_a_reference_already_missing(notes: pathlib.Path, drafts: pathlib.Path) -> None:
    path = _awi(notes, "# 表題\n\nattachment:lost.png")
    draft = drafts / "draft.md"
    draft.write_text("確かめた。\n", encoding="utf-8")
    assert _atk(notes, "edit", _AWI, "--target-repo=github.com/example/foo", "--append", f"--body-file={draft}") == 0
    assert "確かめた。" in path.read_text(encoding="utf-8")


def _batch_entry(name: str, body: str) -> str:
    return f"### {name}\n---\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n# 表題\n\n{body}\n\n"


def test_batch_saves_the_referenced_file_or_refuses(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    referring, plain = _batch_entry(_AWI, "attachment:screen.png"), _batch_entry("20261125-101303-003.md", "本文")
    draft = drafts / "batch.md"
    draft.write_text(plain + referring, encoding="utf-8")
    assert _atk(notes, "add", "--batch", f"--body-file={draft}") == 1
    shown = capsys.readouterr().err
    assert _AWI in shown and "screen.png" in shown

    (drafts / "screen.png").write_bytes(b"image")
    assert _atk(notes, "add", "--batch", f"--body-file={draft}") == 1
    shown = capsys.readouterr().err
    assert _AWI in shown and "1件ずつ" in shown
    assert not _saved(notes)

    draft.write_text(referring, encoding="utf-8")
    assert _atk(notes, "add", "--batch", f"--body-file={draft}") == 0
    assert _saved(notes) == {_AWI: {"screen.png": b"image"}}


def test_batch_moves_shown_items_before_their_attachments(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "20261125-101303-003.md"
    for name in (_AWI, other):
        _write_awi_file(notes, name, body="# 表題\n\nattachment:screen.png\n")
        folder = notes / "attachments" / pathlib.Path(name).stem
        folder.mkdir(parents=True)
        (folder / "screen.png").write_bytes(name.encode())
    assert _atk(notes, "show", _AWI, other) == 0
    exported = drafts / "exported.md"
    exported.write_text(capsys.readouterr().out, encoding="utf-8")
    for path in [*notes.rglob("*.md")]:
        path.unlink()
    shutil.rmtree(notes / "attachments")

    assert _atk(notes, "add", "--batch", f"--body-file={exported}") == 0
    shown = capsys.readouterr().err
    assert {path.name for path in notes.rglob("*.md")} == {_AWI, other}
    assert f"atk wi attach {_AWI}" in shown and f"atk wi attach {other}" in shown


@pytest.mark.parametrize(
    "text",
    [
        "書式は`attachment:name.png`と書く。",
        "```text\nattachment:name.png\n```",
        "書式は`改行を\nまたいで attachment:name.png`と書く。",
        "[リンク](attachment:name.png)",
        "attachment:ファイル名と書く。",
        "my-attachment:name.png",
        "書式は`![画面](attachment:name.png)`ではない。",
        "![画面](https://example.com/name.png)",
    ],
)
def test_text_that_is_not_a_reference_is_ignored(tmp_path: pathlib.Path, text: str) -> None:
    assert attachment_references.changes(text, tmp_path) is None


def test_unpaired_backticks_do_not_hide_a_reference(tmp_path: pathlib.Path) -> None:
    with pytest.raises(WebInputError, match=r"none\.png"):
        attachment_references.changes("壊れた ` の文。\n\nattachment:none.png\n\n次も ` がある。", tmp_path)


@pytest.mark.parametrize("exists", [False, True])
def test_image_notation_is_refused_with_the_right_notation(tmp_path: pathlib.Path, exists: bool) -> None:
    if exists:
        (tmp_path / "screen.png").write_bytes(b"image")
    with pytest.raises(WebInputError, match=r"attachment:screen\.png") as refused:
        attachment_references.changes("![画面](attachment:screen.png)", tmp_path)
    assert "そのまま書いて" in refused.value.next_action


def test_reference_in_inline_code_is_saved_when_the_file_exists(tmp_path: pathlib.Path) -> None:
    (tmp_path / "screen.png").write_bytes(b"image")
    found = attachment_references.changes("画面は`attachment:screen.png`にある。", tmp_path)
    assert found is not None and list(found.added) == [("screen.png", b"image")]


def test_attachment_is_checked_before_saving(tmp_path: pathlib.Path) -> None:
    (tmp_path / "large.bin").write_bytes(b"x" * (attachments.SCREEN_LIMITS["file"] + 1))
    with pytest.raises(WebInputError, match="上限超過"):
        attachment_references.changes("attachment:large.bin", tmp_path)


def test_reference_notation_matches_the_screen() -> None:
    script = pathlib.Path(attachment_references.__file__).parents[1] / "serve/static/wi_attachments.js"
    found = re.search(r"export const REFERENCE = /(.+)/g;", script.read_text(encoding="utf-8"))
    assert found is not None
    assert found[1] == attachment_references.REFERENCE.pattern


@pytest.mark.parametrize("append", [False, True])
def test_edit_with_a_remade_file_guides_to_the_replacement(
    notes: pathlib.Path, drafts: pathlib.Path, capsys: pytest.CaptureFixture[str], append: bool
) -> None:
    _write_awi_file(notes, _AWI, body="# 表題\n\nattachment:a.png\n")
    remade = drafts / "a.png"
    remade.write_bytes(b"old")
    assert _atk(notes, "attach", _AWI, str(remade)) == 0
    remade.write_bytes(b"new")
    draft = drafts / "draft.md"
    draft.write_text(f"{'## 追記: 画面' if append else '# 表題'}\n\nattachment:a.png\n", encoding="utf-8")
    edit = ["edit", _AWI, "--target-repo=github.com/example/foo", f"--body-file={draft}", *(["--append"] if append else [])]

    capsys.readouterr()
    assert _atk(notes, *edit) == 1
    assert _saved(notes)[_AWI] == {"a.png": b"old"}
    shown = capsys.readouterr().err
    assert f"atk wi attach --replace {_AWI} " in shown and "a.png" in shown

    assert _atk(notes, "attach", "--replace", _AWI, str(remade)) == 0
    assert _atk(notes, *edit) == 0
    assert _saved(notes)[_AWI] == {"a.png": b"new"}
