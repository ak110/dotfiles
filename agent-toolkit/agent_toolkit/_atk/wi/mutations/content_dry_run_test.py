import pathlib
import re
import subprocess
import time
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._testing import isolation
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_content_support import (
    _DRY_RUN_SUCCESS,
    _edit_body_args,
    _git_output,
    _prepare_colloquial_body,
    _prepare_legacy_body,
    _prepare_missing_sections,
    _prepare_reserved_key,
    _prepare_type_change,
    _prepare_undetermined_cause,
    _prepare_user_comment,
    _run_edit,
)
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit.atk_test import (
    _GitCall,
    _make_subprocess_fake,
    _setup_notes,
    _setup_notes_with_pending_commit,
    _write_awi_file,
)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.593秒。"),
)
def test_edit_dry_run_validates_without_changing_notes_or_remote(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes_with_pending_commit(tmp_path, pending=False)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDECODE", "1")
    filename = "20261007-010614-901.md"
    path = _write_awi_file(notes, filename, body=AGENT_AWI_BODY, source="test")
    _git_output(notes, "add", ".")
    _git_output(notes, "-c", "user.name=atk-test", "-c", "user.email=atk-test@example.invalid", "commit", "-m", "awi")
    _git_output(notes, "push", "origin", "main")
    origin = tmp_path / "origin.git"
    before = (_git_output(notes, "rev-parse", "HEAD"), _git_output(origin, "rev-parse", "main"), path.read_bytes())
    args = [*_edit_body_args(tmp_path, filename, AGENT_AWI_BODY + "\n補足の段落。"), "--target-repo=github.com/example/foo"]

    with pytest.raises(SystemExit) as dry_run:
        atk.main([*args, "--dry-run"], home=tmp_path)

    output = capsys.readouterr()
    assert dry_run.value.code == 0, output.err
    assert f"{_DRY_RUN_SUCCESS}: {filename}" in output.out
    assert "冒頭保存先:" in output.out
    assert (_git_output(notes, "rev-parse", "HEAD"), _git_output(origin, "rev-parse", "main"), path.read_bytes()) == before
    assert _git_output(notes, "status", "--porcelain=v1") == ""

    isolation.allow_owned_background_sync(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as saved:
        atk.main(args, home=tmp_path)
    assert saved.value.code == 0, capsys.readouterr().err
    assert "補足の段落。" in path.read_text(encoding="utf-8")
    while _git_output(origin, "rev-parse", "main") == before[1]:
        time.sleep(0.02)


@pytest.mark.parametrize("newline", ["\r\n", "\r", "\n"])
@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
def test_edit_dry_run_opening_and_unchanged_input(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    newline: str,
    entry_type: str,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    expected = "# 表題\n\n問いと理由。  \n推奨回答。\n\n```text\n## 引用\n```\n\n\n".replace("\n", newline)
    body = expected + "## 補足\n確認\n".replace("\n", newline)
    if entry_type == "awi":
        path = _write_awi_file(notes, "opening.md", body=body)
    else:
        path = _write_uwi_entry(notes, "opening.md", question=body)
    args = _edit_body_args(tmp_path, path.name, body)
    source = pathlib.Path(args[args.index("--body-file") + 1])
    source.write_bytes(body.encode())
    before = path.read_bytes()
    for _attempt in range(2):
        with pytest.raises(SystemExit) as finished:
            atk.main([*args, "--dry-run"], home=tmp_path)
        output = capsys.readouterr()
        assert finished.value.code == 0, output.err
        saved = re.search(r"^冒頭保存先: (.+)$", output.out, re.MULTILINE)
        assert saved is not None
        assert pathlib.Path(saved[1]).read_bytes() == expected.encode()
        assert expected in output.out
        assert path.read_bytes() == before
        assert source.read_bytes() == body.encode()


@pytest.mark.parametrize(
    ("prepare", "expected_code"),
    [
        (_prepare_reserved_key, 1),
        (_prepare_type_change, 2),
        (_prepare_user_comment, 1),
        (_prepare_missing_sections, 0),
        (_prepare_undetermined_cause, 0),
        (_prepare_legacy_body, 0),
        (_prepare_colloquial_body, 0),
    ],
)
def test_edit_dry_run_matches_save_judgement(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prepare: Callable[[pathlib.Path, pytest.MonkeyPatch], tuple[str, str]],
    expected_code: int,
) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    results = {}
    for mode in ("save", "dry-run"):
        home = tmp_path / mode
        home.mkdir()
        notes = _setup_notes(home)
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        filename, message = prepare(notes, monkeypatch)
        target = _fixed_path(notes, filename)
        original = target.read_bytes()
        argv = _edit_body_args(home, filename, message)
        code, error, output = _run_edit(home, [*argv, "--dry-run"] if mode == "dry-run" else argv, capsys)
        results[mode] = (code, error)
        if mode == "dry-run" or code != 0:
            assert target.read_bytes() == original
        if mode == "dry-run" and code == 0:
            assert f"{_DRY_RUN_SUCCESS}: {filename}" in output
            assert any(line.startswith("冒頭保存先:") for line in output)

    assert results["save"][0] == expected_code, results["save"][1]
    assert results["dry-run"] == results["save"]
    if expected_code:
        assert "次の操作: " in results["save"][1]


@pytest.mark.parametrize(
    "extra",
    [
        ["--dry-run", "--cooldown-until", "2026-10-08T00:00:00+09:00", "--cooldown-reason", "公開予定日が告知されている"],
        ["--dry-run", "--recheck"],
        ["--dry-run", "--append", "--opening-output", "opening.md"],
    ],
)
def test_edit_dry_run_rejects_unsupported_combinations(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb-001.md")
    original = path.read_bytes()
    calls: list[_GitCall] = []
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(calls))

    for argv in ([*_edit_body_args(tmp_path, "fb-001.md", "編集後"), *extra], ["wi", "edit", "fb-001.md", "--dry-run"]):
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path)
        assert result.value.code == 2
        assert "--dry-run" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert not [call for call in calls if {"commit", "push"} & set(call["cmd"])]


_APPEND_DRY_RUN_SUCCESS = "成功: 追記前の検証が成立した（--dry-runのため保存していない）"
_APPEND_BODY = (
    "# AWI\n\n## 完成条件\n\n- 反映先は計画で決める。\n\n## 処理結果\n\n- 既存の結果\n\n## ユーザーコメント\n\n保持する"
)
_APPEND_DRAFT = "## 追加の完成条件\n\n- 手順は計画で決める。\n"


def _setup_append_queue(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    notes = _setup_notes_with_pending_commit(tmp_path, pending=False)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    _write_awi_file(notes, "append.md", body=_APPEND_BODY, source="test")
    _write_uwi_entry(notes, "question.md")
    _git_output(notes, "add", ".")
    _git_output(notes, "-c", "user.name=atk-test", "-c", "user.email=atk-test@example.invalid", "commit", "-m", "wi")
    _git_output(notes, "push", "origin", "main")
    return notes, tmp_path / "origin.git"


def _push_remote_only_change(tmp_path: pathlib.Path, origin: pathlib.Path) -> str:
    clone = tmp_path / "other-clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    (clone / "remote-only.txt").write_text("remote\n", encoding="utf-8")
    _git_output(clone, "add", ".")
    _git_output(clone, "-c", "user.name=atk-test", "-c", "user.email=atk-test@example.invalid", "commit", "-m", "remote")
    _git_output(clone, "push", "origin", "HEAD:main")
    return _git_output(origin, "rev-parse", "main")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(2.0, reason="実Gitの隔離キューで、検証と保存を通常操作・エージェント操作の両方で照合する結合境界。")
@pytest.mark.parametrize("agent_environment", [False, True])
def test_append_dry_run_matches_save_without_sync(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent_environment: bool,
) -> None:
    notes, origin = _setup_append_queue(tmp_path, monkeypatch)
    if agent_environment:
        monkeypatch.setenv("AI_AGENT", "1")
    path = _fixed_path(notes, "append.md")
    remote_head = _push_remote_only_change(tmp_path, origin)
    before = (_git_output(notes, "rev-parse", "HEAD"), path.read_bytes())
    argv = [*_edit_body_args(tmp_path, "append.md", _APPEND_DRAFT, append=True), "--target-repo=github.com/example/foo"]
    draft_path = pathlib.Path(argv[argv.index("--body-file") + 1]).resolve()

    with pytest.raises(SystemExit) as dry_run:
        atk.main([*argv, "--dry-run"], home=tmp_path)
    raw = capsys.readouterr()
    code, error, dry_output = dry_run.value.code, raw.err, raw.out.splitlines()

    assert code == 0, error
    assert f"{_APPEND_DRY_RUN_SUCCESS}: append.md" in dry_output
    assert f"追記原稿: {draft_path}" in dry_output
    assert (_git_output(notes, "rev-parse", "HEAD"), path.read_bytes()) == before
    assert _git_output(origin, "rev-parse", "main") == remote_head
    assert _git_output(notes, "status", "--porcelain=v1") == ""
    assert not (notes / "remote-only.txt").exists()
    inserted = raw.out.split("挿入される追記本文（append.md）:\n", 1)[1].split("\n追記本文の終わり\n", 1)[0]
    dry_candidates = [line for line in dry_output if line.startswith("情報: 先送りの候補 ")]

    code, error, saved_output = _run_edit(tmp_path, argv, capsys)

    assert code == 0, error
    saved = path.read_text(encoding="utf-8")
    original = before[1].decode("utf-8")
    assert saved.count(inserted) == 1
    assert saved.replace(inserted, "", 1) == original
    assert dry_candidates == [line for line in saved_output if line.startswith("情報: 先送りの候補 ")]
    number = saved.splitlines().index("- 手順は計画で決める。") + 1
    assert dry_candidates == [f"情報: 先送りの候補 {number}行目（一致: 計画で…決め）: - 手順は計画で決める。"]
    assert saved.endswith("## ユーザーコメント\n\n保持する\n")
    assert "- 既存の結果" in saved
    if agent_environment:
        assert saved.index("- 既存の結果") < saved.index("## 追加の完成条件") < saved.index("## ユーザーコメント")
    else:
        assert saved.index("## 追加の完成条件") < saved.index("## 処理結果")


@pytest.mark.parametrize(
    ("filename", "draft", "target_repo", "expected_code"),
    [
        ("append.md", _APPEND_DRAFT, "github.com/example/other", 2),
        ("question.md", _APPEND_DRAFT, "github.com/example/foo", 1),
        ("append.md", "## ユーザーコメント\n\n書き換え\n", "github.com/example/foo", 1),
        ("missing.md", _APPEND_DRAFT, "github.com/example/foo", 2),
    ],
)
@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(2.0, reason="実Gitの隔離キューで、検証と保存の拒否を照合する結合境界。")
def test_append_dry_run_rejects_like_save(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    filename: str,
    draft: str,
    target_repo: str,
    expected_code: int,
) -> None:
    notes, origin = _setup_append_queue(tmp_path, monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    snapshot = {path: path.read_bytes() for path in notes.rglob("*.md")}
    heads = (_git_output(notes, "rev-parse", "HEAD"), _git_output(origin, "rev-parse", "main"))
    argv = [*_edit_body_args(tmp_path, filename, draft, append=True), f"--target-repo={target_repo}"]

    results = []
    for extra in (["--dry-run"], []):
        code, error, _output = _run_edit(tmp_path, [*argv, *extra], capsys)
        results.append(code)
        assert "次の操作: " in error
        assert {path: path.read_bytes() for path in notes.rglob("*.md")} == snapshot
        assert (_git_output(notes, "rev-parse", "HEAD"), _git_output(origin, "rev-parse", "main")) == heads
        assert _git_output(notes, "status", "--porcelain=v1") == ""

    assert results == [expected_code, expected_code]


@pytest.mark.usefixtures("leaf_git_commands")
def test_append_checks_origin_separately_from_the_existing_analysis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes, _ = _setup_append_queue(tmp_path, monkeypatch)
    path = _fixed_path(notes, "append.md")
    original = path.read_text(encoding="utf-8").replace("type: awi", "type: awi\nkind: bug")
    origin = "## 原因分析\n\n- 持ち込んだAWI: 不明\n- 見つかり方: 点検\n- 再発防止: 一覧の件数を検査する。"
    path.write_text(original.replace("## 処理結果", f"{origin}\n\n## 処理結果"), encoding="utf-8")
    draft = "## 追記: 表示の欠落\n\n### 原因分析\n\n- 見つかり方: 使用中に発生\n"
    argv = _edit_body_args(tmp_path, path.name, draft, append=True)
    with pytest.raises(SystemExit) as result:
        atk.main([*argv, "--target-repo=github.com/example/foo", "--dry-run"], home=tmp_path)
    error = capsys.readouterr().err
    assert result.value.code == 0, error
    assert "不具合のAWIに記入がない: 持ち込んだAWI" in error
