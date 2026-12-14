# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access,subprocess-run-check

import pathlib
import re
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.wi import add_reports, uwi_thread
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file, _write_uwi_file


@pytest.mark.parametrize("operation", ["add", "edit"])
@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_public_dry_run_extracts_received_opening(tmp_path, monkeypatch, capsys, operation, entry_type, newline):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    opening = "# 表題\n\n質問と理由。  \n\n```text\n## 引用\n```\n\n\n".replace("\n", newline)
    body = tmp_path / "draft.md"
    rest = f"## 判断材料\n\n{UWI_DECISION_FIELDS}\n" if entry_type == "uwi" else "## 反映内容と反映先\n対象\n"
    body.write_bytes((opening + rest.replace("\n", newline)).encode())
    argv = ["wi", operation, "--target-repo", "github.com/example/repo", "--body-file", str(body), "--dry-run"]
    stored = None
    original = b""
    if operation == "edit":
        stored = (
            _write_awi_file(notes, "draft.md", target_repo="github.com/example/repo")
            if entry_type == "awi"
            else _write_uwi_file(notes, "draft.md", target_repo="github.com/example/repo", answer=uwi_module.ANSWER_MARKER)
        )
        original = stored.read_bytes()
        argv.insert(2, "draft.md")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    elif entry_type == "uwi":
        argv.extend(["--type=uwi", "--question-type=yes-no"])
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0
    output = capsys.readouterr()
    saved = re.search(r"^冒頭保存先: (.+)$", output.out, re.MULTILINE)
    assert saved is not None
    assert pathlib.Path(saved[1]).read_bytes() == opening.encode()
    if stored is not None:
        assert stored.read_bytes() == original
    else:
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("operation", ["add", "edit"])
def test_public_dry_run_updates_same_opening_output(tmp_path, monkeypatch, capsys, operation):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    body = tmp_path / "draft.md"
    saved = tmp_path / "opening.md"
    argv = ["wi", operation, "--target-repo", "github.com/example/repo", "--body-file", str(body), "--dry-run"]
    if operation == "edit":
        _write_awi_file(notes, "draft.md", target_repo="github.com/example/repo")
        argv.insert(2, "draft.md")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    for heading in ("初回", "修正"):
        body.write_text(f"# {heading}\n\n説明。\n", encoding="utf-8")
        with pytest.raises(SystemExit) as result:
            atk.main([*argv, "--opening-output", str(saved)], home=tmp_path)
        assert result.value.code == 0
        assert saved.read_bytes().startswith(f"# {heading}".encode())
        capsys.readouterr()
    before = body.read_bytes()
    with pytest.raises(SystemExit) as result:
        atk.main([*argv, "--opening-output", str(body)], home=tmp_path)
    assert result.value.code != 0
    assert body.read_bytes() == before


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
def test_dry_run_opening_preserves_raw_input(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    newline: str,
    entry_type: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "", entry_type=entry_type, dry_run=True)
    expected = "# 質問の表題\n\n問いと理由。  \n推奨回答は了承。\n\n```text\n## 引用\n```\n\n\n".replace("\n", newline)
    rest = f"## 判断材料\n\n{UWI_DECISION_FIELDS}\n" if entry_type == "uwi" else "## 反映内容と反映先\n対象\n"
    # エージェントの質問はJSONで受けるため、Markdownを受けるユーザー自身の質問で確かめる。  pyfltr: allow-comment
    header = "---\ncustom_key: 値\n---\n\n" if entry_type == "uwi" else "---\nsource: test\n---\n\n"
    raw = header.replace("\n", newline) + expected + rest.replace("\n", newline)
    sources = [tmp_path / "body.md", tmp_path / "other.md"]
    for source in sources:
        source.write_bytes(raw.encode())
    args.body_file = [str(source) for source in sources]
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    output = capsys.readouterr().out
    saved = re.findall(r"^冒頭保存先: (.+)$", output, re.MULTILINE)
    assert len(saved) == 2 and saved[0] != saved[1]
    for source, saved_path in zip(sources, saved, strict=True):
        assert f"原稿: {source}" in output
        assert pathlib.Path(saved_path).read_bytes() == expected.encode()
        assert source.read_bytes() == raw.encode()
    assert output.count(expected) == 2
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("failure", ["write", "prepare"])
def test_dry_run_opening_save_failure_has_no_valid_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    """一時保存不能は失敗し、修復後には新しい抽出を取得できる。"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "# 表題\n\n説明\n", dry_run=True)
    blocked = tmp_path / "blocked"
    blocked.write_text("通常ファイル", encoding="utf-8")

    def fail_prepare(*_args: object, **_kwargs: object) -> pathlib.Path:
        raise ManagedTempError("保存領域を準備できない")

    with monkeypatch.context() as patch:
        patch.setattr(
            add_reports, "create_output_temp", fail_prepare if failure == "prepare" else lambda *_args, **_kwargs: blocked
        )
        with pytest.raises(SystemExit) as failed:
            _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert failed.value.code != 0
    output = capsys.readouterr()
    assert "冒頭保存先:" not in output.out
    assert "一時保存に失敗" in output.err
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert "冒頭保存先:" in capsys.readouterr().out


@pytest.mark.parametrize("operation", ["add", "edit"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_wrapped_uwi_preview_matches_saved_question(tmp_path, monkeypatch, capsys, operation, newline):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _root: None)
    opening = "反映してよいですか。\n\n変更の内容を説明します。\n"
    body = tmp_path / "draft.md"
    body.write_bytes((f"## 質問\n\n{opening}\n## 判断材料\n\n{UWI_DECISION_FIELDS}\n").replace("\n", newline).encode())
    preview = tmp_path / "opening.md"
    argv = ["wi", operation, "--target-repo", "github.com/example/repo", "--body-file", str(body)]
    if operation == "edit":
        _write_uwi_file(notes, "draft.md", target_repo="github.com/example/repo", answer=uwi_module.ANSWER_MARKER)
        argv.insert(2, "draft.md")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    else:
        argv.extend(["--type=uwi", "--question-type=post-approval"])
    with pytest.raises(SystemExit) as dry_run:
        atk.main([*argv, "--dry-run", "--opening-output", str(preview)], home=tmp_path)
    assert dry_run.value.code == 0, capsys.readouterr().err
    assert preview.read_bytes() == (opening + "\n").replace("\n", newline).encode()
    with pytest.raises(SystemExit) as save:
        atk.main(argv, home=tmp_path)
    assert save.value.code == 0, capsys.readouterr().err
    if operation == "edit":
        expected_question = "## 質問\n\n" + opening
        saved = [path for path in notes.rglob("*.md") if expected_question in path.read_text(encoding="utf-8")]
        assert len(saved) == 1
        return
    # 新しいUWIはスレッド形式で保存し、冒頭の1行目を表題、残りを1件目の投稿にする。  pyfltr: allow-comment
    threads = [uwi_thread.parse_or_none(uwi_thread.body_of(path.read_text(encoding="utf-8"))) for path in notes.rglob("*.md")]
    saved_threads = [thread for thread in threads if thread is not None]
    assert len(saved_threads) == 1
    title, rest = opening.split("\n\n", 1)
    assert saved_threads[0].title == title
    assert saved_threads[0].posts[0].body.startswith(rest.rstrip("\n"))


@pytest.mark.parametrize("mode", ["dry-run", "save"])
def test_uwi_with_empty_opening_is_rejected_before_save(tmp_path, monkeypatch, capsys, mode):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    body = tmp_path / "draft.md"
    body.write_text("## 質問\n\n## 詳細\n根拠だけがある。\n", encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--question-type=post-approval",
        "--target-repo",
        "github.com/example/repo",
        "--body-file",
        str(body),
    ]
    if mode == "dry-run":
        argv.append("--dry-run")
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code != 0
    error = capsys.readouterr().err
    assert "UWIの質問の冒頭が空です" in error
    assert "最初のH2見出しより前" in error and "は`atk`が付ける" in error
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_wrapped_uwi_does_not_discard_answer_after_crlf_blank_lines():
    question = "反映してよいですか。\r\n\r\n"
    answered = "## 回答" + "\r\n" * 100 + "回答済み。"
    assert uwi_module.strip_unanswered_uwi_wrapper("## 質問\r\n\r\n" + question + answered) == question + answered
