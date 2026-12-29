import argparse
import pathlib
import re
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import background_sync, cli, uwi_thread
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi.constants import UNDECIDED_REPO, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import private_notes
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _setup_notes_with_pending_commit
from agent_toolkit._testing.git_fakes import _FIXED_HEAD_COMMIT
from agent_toolkit._testing.git_fakes import fake_git_worktree_remote_response as _fake_git_worktree_remote_response
from agent_toolkit._testing.git_sync_support import UPSTREAM
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_add_support import _patch_add_editor, _patch_add_git, _prepare_notes
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import question_message
from agent_toolkit._testing.wi_entry_files import write_awi
from agent_toolkit._testing.wi_sync_workers import _sync_workers as _sync_workers
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "destination", ["default", "explicit", "uninitialized", "symlink", "worktree", "clone", "clone-default", "separate"]
)
def test_run_skill_invalid_report_checks_queue_before_any_save(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], destination: str
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_PRIVATE_NOTES")
    normal = tmp_path / "private-notes"
    notes = private_notes.implicit_private_notes(tmp_path) if destination == "uninitialized" else normal
    cases = tmp_path / "cases"
    cases.mkdir()
    remote = cases / "remote.git"
    if destination != "uninitialized":
        git_repository.init_bare_repository(remote)
        git_repository.init_repository(normal, origin=str(remote), initial_branch="main", commit_message="initial")
        git_repository.run_git(normal, "push", "-u", "origin", "main")
    if destination == "symlink":
        notes = cases / "alias"
        try:
            notes.symlink_to(normal, target_is_directory=True)
        except OSError:
            pytest.skip("ディレクトリのシンボリックリンクを作成できない")
    elif destination == "worktree":
        notes = cases / "worktree"
        git_repository.run_git(normal, "worktree", "add", "-b", "other", str(notes))
    elif destination in {"clone", "clone-default"}:
        notes = cases / "clone"
        origin = remote if destination == "clone" else normal
        git_repository.run_git(cases, "clone", origin.as_uri(), str(notes))
    elif destination == "separate":
        notes = git_repository.init_repository(cases / "isolated", commit_message="initial")
    if destination not in {"default", "uninitialized"}:
        monkeypatch.setenv(private_notes.PRIVATE_NOTES_ENV, str(notes))
    first = cases / "first.md"
    first.write_text("# 報告: 通常の報告\n", encoding="utf-8")
    second = cases / "second.md"
    second.write_text(
        "---\nsource: run-skill\ntarget_repo: https://ExAmPle.InVaLiD./owner/repo.git\n---\n# 報告: 合成報告\n",
        encoding="utf-8",
    )

    def snapshot(repo: pathlib.Path) -> tuple:
        if not repo.exists():
            return ()
        return (
            git_repository.git_output(repo, "show-ref"),
            git_repository.git_output(repo, "ls-files", "--stage"),
            git_repository.git_output(repo, "status", "--porcelain"),
            (repo / ".git/info/exclude").read_bytes() if (repo / ".git/info/exclude").is_file() else None,
        )

    before = snapshot(normal), snapshot(notes)
    argv = ["wi", "add", "--type=uwi", "--question-type=report", "--target-repo=example.test/owner/repo", "--scope=sample"]
    argv += ["--body-file", str(first), "--body-file", str(second)]
    code = 0 if destination == "separate" else 1
    with pytest.raises(SystemExit) as checked:
        atk.main([*argv, "--dry-run"], home=tmp_path, now=_FIXED_DT)
    assert checked.value.code == code
    assert (".invalid宛て" in capsys.readouterr().err) == bool(code)
    assert (snapshot(normal), snapshot(notes)) == before
    with pytest.raises(SystemExit) as saved:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert saved.value.code == code
    if destination == "separate":
        assert len(list(notes.glob("2024/*/*.md"))) == 2
        assert snapshot(normal) == before[0]
    else:
        assert ".invalid宛て" in capsys.readouterr().err
        assert (snapshot(normal), snapshot(notes)) == before


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("host", "source", "kind"),
    [
        ("example.test", "run-skill", "report"),
        ("localhost", "run-skill", "report"),
        ("unregistered.example.com", "run-skill", "report"),
        ("example.invalid", "human", "report"),
        ("example.invalid", "run-skill", "yes-no"),
    ],
)
def test_run_skill_invalid_guard_preserves_other_wi(host: str, source: str, kind: str) -> None:
    notes = git_repository.init_repository(pathlib.Path.home() / "private-notes", commit_message="initial")
    assert add_module.add_entries(
        notes,
        messages=["# 報告: 対照\n" if kind == "report" else question_message("表示順を決めますか？", ("はい", "いいえ"))],
        target_repo=f"{host}/owner/repo",
        source=source,
        now=_FIXED_DT,
        entry_type=WI_TYPE_UWI,
        question_type=kind,
    )


class TestAddOrderEditorFirst:
    def test_message_preserved_when_remote_sync_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        _patch_add_git(monkeypatch, myrepo, failing_prefix=["git", "merge"])
        scheduled: list[pathlib.Path] = []
        monkeypatch.setattr(background_sync, "schedule", scheduled.append)
        monkeypatch.setattr(git_sync, "sharing", lambda _notes: UPSTREAM)
        _patch_add_editor(monkeypatch, "消失させたくない本文")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        assert scheduled == [notes]
        assert "成功:" in capsys.readouterr().out


class TestAddRepoPathOverrideCli:
    @pytest.mark.parametrize("type_args", [[], ["--type=uwi", "--question-type=yes-no"]], ids=["awi", "uwi"])
    def test_repo_path_omitted_resolves_from_cwd(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        type_args: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        cwd_repo = tmp_path / "cwdrepo"
        cwd_repo.mkdir()

        def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
            resp = _fake_git_worktree_remote_response(cmd, cwd_repo, kwargs)
            if resp is not None:
                return resp
            empty: Any = "" if kwargs.get("text") else b""
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

        monkeypatch.setattr(subprocess, "run", fake_run)

        body_path = tmp_path / "body.md"
        body_path.write_text("本文", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", *type_args, "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")

        assert "target_repo: github.com/example/myrepo" in content
        if type_args:
            assert "target_commit:" not in content
        else:
            assert f"target_commit: {_FIXED_HEAD_COMMIT}" in content

    @pytest.mark.parametrize("type_args", [[], ["--type=uwi", "--question-type=yes-no"]], ids=["awi", "uwi"])
    def test_message_only_directory_errors(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        type_args: list[str],
    ) -> None:
        _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", *type_args, str(myrepo)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "使い方: atk wi add" in captured.err
        error_line = captured.err.rstrip("\n").splitlines()[-1]
        assert "パスの指定は不要です" in error_line
        assert "REPO_PATH" not in error_line
        assert "MESSAGE" not in error_line

    @pytest.mark.parametrize("type_args", [[], ["--type=uwi", "--question-type=yes-no"]], ids=["awi", "uwi"])
    def test_directory_followed_by_body_file_uses_compat_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        type_args: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        _patch_add_git(monkeypatch, myrepo)

        body_path = tmp_path / "body.md"
        body_path.write_text("本文", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", *type_args, str(myrepo), "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert "target_repo: github.com/example/myrepo" in content
        if type_args:
            assert "target_commit:" not in content
        else:
            assert f"target_commit: {_FIXED_HEAD_COMMIT}" in content
        assert "本文" in content

    def test_directory_followed_by_option_and_body_file_uses_compat_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        _patch_add_git(monkeypatch, myrepo)

        body_path = tmp_path / "body.md"
        body_path.write_text(_AGENT_AWI_BODY, encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "add",
                    str(myrepo),
                    "--source",
                    "session-review",
                    "--body-file",
                    str(body_path),
                ],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 0
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert "target_repo: github.com/example/myrepo" in content
        assert "本文" in content
        assert "source: session-review" in content

    def test_positional_message_is_rejected_without_writing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        cwd_repo = tmp_path / "cwdrepo"
        cwd_repo.mkdir()

        def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
            resp = _fake_git_worktree_remote_response(cmd, cwd_repo, kwargs)
            if resp is not None:
                return resp
            empty: Any = "" if kwargs.get("text") else b""
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", "本文"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 2
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("options", [["--dry-run"], []], ids=["dry-run", "save"])
def test_cli_add_rejects_undecided_destination(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    notes = _setup_notes(tmp_path)
    body_path = tmp_path / "body.md"
    body_path.write_text(_AGENT_AWI_BODY, encoding="utf-8")
    with pytest.raises(SystemExit) as rejected:
        atk.main(
            ["wi", "add", "--source=test", "--target-repo", UNDECIDED_REPO, "--body-file", str(body_path), *options],
            home=tmp_path,
            now=_FIXED_DT,
        )
    assert rejected.value.code == 1
    assert "行き先が未定" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    ("option", "values"), [("--draft-base", ["docs", "0" * 40]), ("--target-branch", ["docs"]), ("--opening-output", ["docs"])]
)
@pytest.mark.parametrize("legacy", [False, True])
def test_option_value_named_like_a_directory_is_not_taken_as_the_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, option: str, values: list[str], legacy: bool
) -> None:
    (tmp_path / "docs").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(tmp_path)
    parser = argparse.ArgumentParser()
    cli.build_parser(parser, "add", process_loop=lambda _parser: None)
    args = parser.parse_args(["add", option, *values, *([str(repo)] if legacy else []), "--body-file", "a.md"])
    assert args.repo_path_override == (str(repo) if legacy else None)
    value = getattr(args, option.removeprefix("--").replace("-", "_"))
    assert value in (values, values[0])


def test_cli_add_omits_target_commit_for_url_only_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    with pytest.raises(SystemExit) as registered:
        atk.main(["config", "repos", "add", "github.com/example/remote", "--edit", "awi"], home=tmp_path)
    assert registered.value.code == 0
    git_commands: list[list[str]] = []

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        if cmd[0] == "git":
            git_commands.append(list(cmd))
        empty: Any = "" if kwargs.get("text") else b""
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)
    body_path = tmp_path / "body.md"
    body_path.write_text("本文", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "add", "--target-repo", "github.com/example/remote", "--body-file", str(body_path)],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
    assert "target_repo: github.com/example/remote" in content
    assert "target_commit:" not in content
    assert not any("HEAD^{commit}" in command for command in git_commands)


def test_non_origin_target_warning_is_marked_for_add_dry_run_and_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    origin = "https://github.com/example/origin.git"
    upstream = "github.com/example/upstream"
    worktree = git_repository.init_repository(tmp_path / "repo", origin=origin)
    git_repository.run_git(worktree, "remote", "add", "upstream", f"https://{upstream}.git")
    monkeypatch.chdir(worktree)
    body = tmp_path / "input.md"
    body.write_text(f"---\ntarget_repo: {upstream}\n---\n\n# 更新する本文\n", encoding="utf-8")
    path = write_awi(notes, "entry.md", target_repo="github.com/example/origin")
    remote = git_repository.init_bare_repository(tmp_path / "notes-remote.git")
    git_repository.init_repository(notes, initial_branch="main", origin=str(remote), commit_message="編集対象を保存")
    git_repository.run_git(notes, "push", "--set-upstream", "origin", "main")

    for command in (
        ["add", "--dry-run", "--target-repo", upstream, "--body-file", str(body)],
        ["edit", path.name, "--body-file", str(body)],
    ):
        with pytest.raises(SystemExit) as completed:
            atk.main(["wi", *command], home=tmp_path, now=_FIXED_DT)
        stderr = capsys.readouterr().err
        assert completed.value.code == 0, stderr
        diagnostics = stderr.count("警告: target_repoがorigin以外のリモートupstreamに一致する")
        assert diagnostics >= 1
        assert stderr.count('<atk-auto source="wi-non-origin-target" kind="warn">') == diagnostics


def test_cli_add_rejects_existing_path_outside_worktree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    bare_repo = tmp_path / "bare.git"
    bare_repo.mkdir()
    git_commands: list[list[str]] = []

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        git_commands.append(list(cmd))
        empty: Any = "" if kwargs.get("text") else b""
        if cmd == ["git", "-C", str(bare_repo), "rev-parse", "--is-inside-work-tree"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="false\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)
    body_path = tmp_path / "body.md"
    body_path.write_text("本文", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", str(bare_repo), "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert "ローカルworktreeではない" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert not any(command[-3:] == ["rev-parse", "--verify", "HEAD^{commit}"] for command in git_commands)


@pytest.mark.parametrize(("returncode", "stdout"), [(1, ""), (0, "short")])
def test_cli_add_rejects_unresolved_head_commit(
    returncode: int,
    stdout: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    myrepo = tmp_path / "myrepo"
    myrepo.mkdir()

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        empty: Any = "" if kwargs.get("text") else b""
        if cmd == ["git", "-C", str(myrepo), "rev-parse", "--is-inside-work-tree"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="true\n", stderr="")
        if cmd == ["git", "-C", str(myrepo), "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="https://github.com/example/myrepo.git\n",
                stderr="",
            )
        if cmd == ["git", "-C", str(myrepo), "rev-parse", "--verify", "HEAD^{commit}"]:
            return subprocess.CompletedProcess(cmd, returncode=returncode, stdout=stdout, stderr="取得失敗")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)
    body_path = tmp_path / "body.md"
    body_path.write_text("本文", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", str(myrepo), "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert "HEADコミット" in capsys.readouterr().err


def test_editor_body_is_preserved_when_head_resolution_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("EDITOR", "fake-editor")
    myrepo = tmp_path / "myrepo"
    myrepo.mkdir()

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        empty: Any = "" if kwargs.get("text") else b""
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=f"{myrepo}\n", stderr="")
        if cmd == ["git", "-C", str(myrepo), "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="https://github.com/example/myrepo.git\n",
                stderr="",
            )
        if cmd[0] == "fake-editor":
            pathlib.Path(cmd[1]).write_text("失いたくない本文", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)
        if cmd == ["git", "-C", str(myrepo), "rev-parse", "--verify", "HEAD^{commit}"]:
            return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="HEADなし")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    kept = re.search(r"編集内容の控えを(.+\.md)に残した", captured.err)
    assert kept is not None
    assert pathlib.Path(kept[1]).read_text(encoding="utf-8") == "失いたくない本文"
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_entries_accepts_plain_uwi_body(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)
    generated = add_module.add_entries(
        notes,
        messages=["どちらの案を採用しますか？判定根拠は次のとおり。"],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
        entry_type=WI_TYPE_UWI,
        question_type="yes-no",
    )
    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")
    assert content.count(uwi_thread.POST_MARKER_PREFIX) == 1
    assert content.count(uwi_thread.THREAD_END_MARKER) == 1
    thread = uwi_thread.parse(uwi_thread.body_of(content))
    assert thread.title == "どちらの案を採用しますか？判定根拠は次のとおり。"
    assert [choice.label for choice in thread.posts[0].choices] == list(uwi_thread.YES_NO_CHOICES)


def test_add_entries_uses_frontmatter_target_repo_when_omitted(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)

    generated = add_module.add_entries(
        notes,
        messages=["---\ntarget_repo: github.com/Example/Repo\n---\n\n本文"],
        target_repo=None,
        source=None,
        now=_FIXED_DT,
    )

    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")
    assert "target_repo: github.com/example/repo" in content


@pytest.mark.parametrize(
    "message",
    [
        "本文のみ",
        "---\ntarget_repo:\n- github.com/example/repo\n---\n\n本文",
        "---\ntarget_repo: ''\n---\n\n本文",
        "---\ntarget_repo: 解決できない値\n---\n\n本文",
    ],
)
def test_add_entries_rejects_missing_or_invalid_frontmatter_target_repo(
    message: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)

    with pytest.raises(WebInputError):
        add_module.add_entries(
            notes,
            messages=[message],
            target_repo=None,
            source=None,
            now=_FIXED_DT,
        )

    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_validate_rejects_unresolvable_frontmatter_target_repo_in_one_failure(tmp_path: pathlib.Path) -> None:
    _setup_notes(tmp_path)
    message = "---\ntarget_repo: not-a-repository\nsource: test\n---\n\n" + _AGENT_AWI_BODY

    with pytest.raises(WebInputError, match="target_repoを解決できません: not-a-repository") as error_info:
        add_module._validate_add_entries(
            messages=[message],
            target_repo=None,
            entry_type="awi",
            question_type=None,
            choices=None,
            target_commit=None,
        )

    assert "`--target-repo`へローカルworktreeのパス、リモートURL、登録済みの短縮名" in error_info.value.next_action


@pytest.mark.parametrize(
    ("question_type", "choices", "expected"),
    [
        ("unknown", None, "`--question-file`"),
        ("free-form", None, "`--question-file`"),
        ("choice", None, "choicesへ"),
    ],
)
def test_validate_uwi_question_type_errors_name_accepted_values(
    tmp_path: pathlib.Path, question_type: str, choices: tuple[str, ...] | None, expected: str
) -> None:
    _setup_notes(tmp_path)

    with pytest.raises(WebInputError) as error_info:
        add_module._validate_add_entries(
            messages=["どちらを選びますか？"],
            target_repo="github.com/example/repo",
            entry_type=WI_TYPE_UWI,
            question_type=question_type,
            choices=choices,
            target_commit=None,
        )

    assert expected in error_info.value.next_action


def test_read_saved_entry_details_mismatch_guides_show_and_edit(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "20260101-000000-001.md"
    path.write_text("---\ntarget_repo: github.com/example/repo\ntype: awi\n---\n\n保存本文\n", encoding="utf-8")

    with pytest.raises(WebInputError, match="保存本文が送信元本文と一致しない") as error_info:
        add_module.read_saved_entry_details(
            path, expected_body="---\ntarget_repo: github.com/example/repo\ntype: awi\n---\n\n送信本文\n"
        )

    next_action = error_info.value.next_action
    assert next_action.startswith("保存は済んでいる。")
    assert f"atk wi show {path.name}" in next_action
    assert f"atk wi edit {path.name} --body-file" in next_action


def test_editor_nonzero_exit_guides_body_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del tmp_path
    monkeypatch.setenv("EDITOR", "false")

    assert _wi_cli_input.collect_message_via_editor() is None

    stderr = capsys.readouterr().err
    assert stderr.startswith("失敗: エディターが終了コード1で終了した\n次の操作: 本文は保存していない。")
    assert "--body-file" in stderr


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.351秒。"),
)
@pytest.mark.parametrize("input_kind", ["editor", "body-file"])
def test_add_preserves_remote_entry_and_draft(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    input_kind: str,
    sync_workers: list[subprocess.Popen[bytes]],
) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main", origin=str(origin), commit_message="base")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", str(origin), str(peer))
    target = git_repository.init_repository(tmp_path / "target", commit_message="target")
    git_repository.run_git(target, "remote", "add", "origin", "https://github.com/example/target.git")
    draft = "消失させない新規原稿"
    published = False

    def publish_peer() -> None:
        nonlocal published
        write_awi(peer, "remote.md")
        git_repository.commit_all(peer, "remote entry")
        git_repository.run_git(peer, "push")
        published = True

    if input_kind == "editor":
        original_run = subprocess.run
        monkeypatch.setenv("EDITOR", "fake-editor")

        def run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            if cmd[0] == "fake-editor":
                pathlib.Path(cmd[1]).write_text(draft, encoding="utf-8")
                publish_peer()
                return subprocess.CompletedProcess(cmd, 0)
            return original_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        extra: list[str] = []
    else:
        body = tmp_path / "draft.md"
        body.write_text(draft, encoding="utf-8")
        publish_peer()
        extra = ["--body-file", str(body)]
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "add", "--target-repo", str(target), *extra], home=tmp_path, now=_FIXED_DT)
    assert result.value.code == 0
    assert published
    assert len(sync_workers) == 1, f"今回起動した同期ワーカー: {len(sync_workers)}件"
    returncode = sync_workers[0].wait()
    assert returncode == 0, f"同期ワーカーが異常終了した: 終了コード {returncode}"
    sync_workers.clear()
    status = background_sync.read_status(notes)
    assert status.get("state") == "synced", f"同期ワーカー終了後の状態が不正: {status}"
    saved = notes / "2024/01" / f"{_FIXED_DT:%Y%m%d-%H%M%S}-001.md"
    assert draft in saved.read_text(encoding="utf-8")
    assert (notes / "2026/10/remote.md").read_bytes() == (peer / "2026/10/remote.md").read_bytes()
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert head == git_repository.git_output(notes, "rev-parse", "@{u}"), "同期完了後も追跡refがHEADと不一致"
    assert head == git_repository.git_output(origin, "rev-parse", "refs/heads/main"), "同期完了後もベアのrefがHEADと不一致"
    assert draft in git_repository.git_output(origin, "show", f"main:{saved.relative_to(notes).as_posix()}")
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        pytest.param(None, "作業ツリーにoriginが設定されていない", id="no-origin"),
        pytest.param("bare", "作業ツリーのoriginを対象リポジトリの識別子へ変換できない", id="local-bare-origin"),
    ],
)
@pytest.mark.parametrize("directory", ["repo", "repo path", "R&D"], ids=["plain", "with-space", "with-ampersand"])
def test_add_local_worktree_diagnoses_origin_instead_of_reasking_the_path(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], origin: str | None, expected: str, directory: str
) -> None:
    _setup_notes(tmp_path)
    bare = git_repository.init_bare_repository(tmp_path / "target.git")
    worktree = git_repository.init_repository(
        tmp_path / directory, origin=None if origin is None else str(bare), commit_message="initial"
    )
    body = tmp_path / "input.md"
    body.write_text(_AGENT_AWI_BODY, encoding="utf-8")
    command = ["wi", "add", "--dry-run", "--target-repo", str(worktree), "--body-file", str(body)]

    with pytest.raises(SystemExit) as completed:
        atk.main(command, home=tmp_path)

    stderr = capsys.readouterr().err
    assert completed.value.code == 2
    assert f"失敗: {expected}" in stderr
    next_action = next(line for line in stderr.splitlines() if line.startswith("次の操作: "))
    assert "--target-repo" not in next_action
    assert f"作業ツリー（{worktree}）の中で" in next_action
    suggested = next_action.split("`")[1]
    assert suggested.startswith("git remote ") and suggested.endswith(" origin <URL>")
    assert str(worktree) not in suggested, "コマンドへパスを埋め込むとシェルごとの引用が要る"
    subprocess.run(  # noqa: S603
        suggested.replace("<URL>", "https://github.com/example/verify").split(), cwd=worktree, check=True
    )

    with pytest.raises(SystemExit) as retried:
        atk.main(command, home=tmp_path)

    assert retried.value.code == 0, capsys.readouterr().err


@pytest.mark.usefixtures("leaf_git_commands")
def test_add_local_worktree_uses_identifying_origin_and_head_with_local_push_url(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes_with_pending_commit(tmp_path, pending=False)
    bare = git_repository.init_bare_repository(tmp_path / "target.git")
    worktree = git_repository.init_repository(
        tmp_path / "repo", origin="https://github.com/example/verify", commit_message="initial"
    )
    git_repository.run_git(worktree, "config", "remote.origin.pushurl", str(bare))
    head = git_repository.run_git(worktree, "rev-parse", "HEAD").stdout.strip()
    body = tmp_path / "input.md"
    body.write_text(_AGENT_AWI_BODY, encoding="utf-8")

    with pytest.raises(SystemExit) as completed:
        atk.main(["wi", "add", "--target-repo", str(worktree), "--body-file", str(body)], home=tmp_path, now=_FIXED_DT)

    captured = capsys.readouterr()
    assert completed.value.code == 0, captured.err
    saved = next(notes.rglob("*.md")).read_text(encoding="utf-8")
    assert "target_repo: github.com/example/verify" in saved
    assert f"target_commit: {head}" in saved
