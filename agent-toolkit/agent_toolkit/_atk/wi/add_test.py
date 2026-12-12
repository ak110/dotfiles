# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access,subprocess-run-check

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.config_repositories import BranchSettings
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_add_support import _patch_add_editor, _patch_add_git
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.parametrize("approval", [False, True])
def test_registration_keeps_new_staged_item_when_git_identity_is_missing(tmp_path, monkeypatch, capsys, approval):
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.delenv("GIT_AUTHOR_NAME", raising=False)
    monkeypatch.delenv("GIT_COMMITTER_NAME", raising=False)
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    (notes / "unrelated.txt").write_text("別の作業\n", encoding="utf-8")
    git_repository.run_git(notes, "add", "unrelated.txt")
    git_repository.run_git(notes, "config", "user.name", "")
    target = ["--target-repo", "github.com/example/repo"]
    marker = "診断に表示してはいけない原稿"
    if approval:
        argv = ["config", "approval-request", *target, "--reason", marker, "--", "set", "claude_code_mode", "false"]
    else:
        body = tmp_path / "body.md"
        body.write_text(f"# {marker}\n", encoding="utf-8")
        argv = ["wi", "add", *target, "--body-file", str(body)]

    with pytest.raises(SystemExit) as failure:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failure.value.code == 1
    output = capsys.readouterr()
    staged = git_repository.git_output(notes, "diff", "--cached", "--name-only").splitlines()
    (entry,) = set(staged) - {"unrelated.txt"}
    assert (notes / entry).is_file()
    assert f"`{entry}`" in output.err
    assert "失敗: Gitの著者設定" in output.err and "ローカルcommitに失敗" in output.err
    assert "未commit・未同期" in output.err and "再投入しない" in output.err
    assert "Traceback" not in output.err and marker not in output.err
    assert "成功:" not in output.out and "claude_code_mode" not in output.out
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head

    git_repository.run_git(notes, "config", "user.name", "Test Author")
    git_repository.run_git(notes, "commit", "-m", "Recover the existing item", "--", entry)
    assert git_repository.git_output(notes, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == entry
    assert git_repository.git_output(notes, "diff", "--cached", "--name-only") == "unrelated.txt"


def test_approval_request_keeps_local_commit_when_push_fails(tmp_path, monkeypatch, capsys):
    origin = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        _setup_notes(tmp_path), initial_branch="main", origin=str(origin), commit_message="notes"
    )
    git_repository.run_git(notes, "push", "--set-upstream", "origin", "main")
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    git_repository.run_git(notes, "config", "remote.origin.pushurl", str(tmp_path / "unavailable.git"))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    argv = [
        "config",
        "approval-request",
        "--target-repo",
        "github.com/example/repo",
        "--reason",
        "隔離試験",
        "--",
        "set",
        "claude_code_mode",
        "false",
    ]
    with pytest.raises(SystemExit) as failure:
        atk.main(argv, home=tmp_path)
    assert failure.value.code == 1
    output = capsys.readouterr()
    assert "pushに失敗" in output.err and "ローカルcommitに失敗" not in output.err
    assert "承認依頼を出し直さない" in output.out and "成功:" not in output.out
    assert git_repository.git_output(notes, "rev-parse", "HEAD^") == before
    assert git_repository.git_output(origin, "rev-parse", "HEAD") == before
    (entry,) = git_repository.git_output(notes, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
    assert (notes / entry).is_file()


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize(
    "case", ["upstream", "rewound", "missing-upstream", "local", "other-repo", "other-branch", "other-line"]
)
def test_draft_base_is_checked_on_dry_run_and_add(tmp_path, capsys, monkeypatch, case, short):
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    older = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/example/draft-base.git")
    isolated = tmp_path / "advanced"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(isolated))
    (isolated / "upstream.txt").write_text("取得した上流\n", encoding="utf-8")
    latest = git_repository.commit_all(isolated, "upstream")
    if case != "local":
        git_repository.run_git(repo, "config", "branch.main.remote", "origin")
        git_repository.run_git(repo, "config", "branch.main.merge", "refs/heads/main")
        if case != "missing-upstream":
            git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", latest)
    base = older if case in {"local", "other-branch", "other-line"} else latest
    branch = "feature" if case in {"other-branch", "other-line"} else "main"
    if case in {"other-branch", "other-line"}:
        git_repository.run_git(repo, "branch", branch, older)
    if case == "other-line":
        monkeypatch.setattr(
            config,
            "repository_branch_settings",
            lambda: {"github.com/example/draft-base": BranchSettings(("main", "feature"), "main", {})},
        )
    body = tmp_path / "body.md"
    text = "# 調査した要求\n\n## 反映内容と反映先\n\n上流の記述を読んで本文を更新する。\n"
    if case == "other-repo":
        text = "---\ntarget_repo: github.com/example/another\n---\n\n" + text
    body.write_text(text, encoding="utf-8")
    args = [
        "wi",
        "add",
        "--target-repo",
        str(repo),
        "--body-file",
        str(body),
        "--source",
        "human",
        "--draft-base",
        branch if short else f"refs/heads/{branch}",
        base,
    ]

    def add(options):
        with pytest.raises(SystemExit) as status:
            atk.main([*args, *options], home=tmp_path, now=_FIXED_DT)
        return status.value.code

    if case in {"missing-upstream", "other-repo", "other-branch", "other-line"}:
        # 基点の食い違いだけならdry-runは警告にして原稿の検証を続け、保存は拒否する。  pyfltr: allow-comment
        assert add(["--dry-run"]) == (0 if case in {"other-branch", "other-line"} else 1)
        assert add([]) != 0
        expected = {
            "missing-upstream": "宛先refを解決できない",
            "other-repo": "別repoまたは別系統",
            "other-branch": "リポジトリ相対パスが無く",
            "other-line": "リポジトリ相対パスが無く",
        }[case]
        assert expected in capsys.readouterr().err
        assert not tuple(notes.rglob("*.md"))
        return

    assert add(["--dry-run"]) == 0
    assert not tuple(notes.rglob("*.md"))
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == older
    if case == "rewound":
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", older)
        assert add([]) == 1
        err = capsys.readouterr().err
        assert "起草の基点が取得済みの宛先refの祖先でない" in err
        assert "--force" in err
        assert not tuple(notes.rglob("*.md"))
        assert add(["--force"]) == 0
        assert "起草の基点が取得済みの宛先refの祖先でない" in capsys.readouterr().err
        (saved,) = notes.rglob("*.md")
        assert f"target_commit: {base}" in saved.read_text(encoding="utf-8")
    else:
        assert add([]) == 0
        (saved,) = notes.rglob("*.md")
        assert f"target_commit: {base}" in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("branch", "candidate"),
    [("unknown", None), ("origin/main", "refs/heads/main"), ("feature/x", "refs/heads/feature/x")],
)
def test_draft_base_branch_diagnostic(tmp_path, capsys, branch, candidate):
    _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    oid = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/example/draft-base.git")
    git_repository.run_git(repo, "branch", "feature/x")
    body = tmp_path / "body.md"
    body.write_text("# 調査した要求\n\n## 反映内容と反映先\n\n上流の記述を読んで本文を更新する。\n", encoding="utf-8")

    with pytest.raises(SystemExit) as status:
        atk.main(
            ["wi", "add", str(repo), "--body-file", str(body), "--source", "human", "--draft-base", branch, oid, "--dry-run"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert status.value.code == 1
    message = capsys.readouterr().err
    assert "refs/heads/<ブランチ>" in message
    assert "を含まないブランチ名" in message
    if candidate:
        assert f"{candidate} を指定する" in message


class TestAddEmptyBodyRejection:
    @pytest.mark.parametrize("body", ["", "-", "-\n-\n"])
    def test_empty_body_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        body: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        _patch_add_git(monkeypatch, myrepo)
        body_path = tmp_path / "body.md"
        body_path.write_text(body, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", str(myrepo), "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "実質空" in captured.err
        assert "\n次の操作: 本文を記入して再投入する" in captured.err
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))

    def test_valid_body_with_content_still_accepted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        _patch_add_git(monkeypatch, myrepo)
        body_path = tmp_path / "body.md"
        body_path.write_text("- 理由: 動作確認済みのため採用", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", str(myrepo), "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        assert list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))

    def test_editor_confirmed_empty_body_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        _patch_add_git(monkeypatch, myrepo)
        _patch_add_editor(monkeypatch, "-\n")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 1


class TestAddBodyFile:
    def test_body_file_content_becomes_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        repo = tmp_path / "myrepo"
        repo.mkdir()
        _patch_add_git(monkeypatch, repo)

        body = '### 見出し\n\n- `バッククォート` と $変数 と "引用符" を含む本文\n'
        body_path = tmp_path / "body.md"
        body_path.write_text(body, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert body.strip() in content

    def test_body_file_repeats_for_multiple_entries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        repo = tmp_path / "myrepo"
        repo.mkdir()
        _patch_add_git(monkeypatch, repo)
        first = tmp_path / "first.md"
        second = tmp_path / "second.md"
        first.write_text("1件目の本文\n", encoding="utf-8")
        second.write_text("2件目の本文\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "add", "--body-file", str(first), "--body-file", str(second)],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 0
        bodies = sorted(path.read_text(encoding="utf-8") for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
        assert len(bodies) == 2
        assert any("1件目の本文" in body for body in bodies)
        assert any("2件目の本文" in body for body in bodies)

    def test_body_file_accepts_existing_file_path_as_content(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        repo = tmp_path / "myrepo"
        repo.mkdir()
        _patch_add_git(monkeypatch, repo)
        message_file = tmp_path / "message.txt"
        message_file.write_text("本文ファイルが参照する既存ファイル", encoding="utf-8")
        body_path = tmp_path / "body.md"
        body_path.write_text(str(message_file), encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert f"\n{message_file}\n" in content

    def test_positional_message_is_rejected(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        body_path = tmp_path / "body.md"
        body_path.write_text("本文\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", "--body-file", str(body_path), "本文"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "余った位置引数:" in captured.err

    def test_body_file_missing_path_rejected(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """読み込みに失敗するパスを指定した場合は投入せず非ゼロ終了する。"""
        _setup_notes(tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add", "--body-file", str(tmp_path / "missing.md")], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "--body-file" in captured.err


@pytest.mark.parametrize(
    ("context", "timing", "defaulted"),
    [
        ("source", None, True),
        ("frontmatter", None, True),
        ("source", "this-run", False),
        ("source", "next-run", False),
        ("source", "later", False),
        ("ordinary", "this-run", False),
        ("ordinary", None, False),
    ],
)
def test_process_wi_timing_at_add_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    context: str,
    timing: str | None,
    defaulted: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    myrepo = tmp_path / "myrepo"
    myrepo.mkdir()
    _patch_add_git(monkeypatch, myrepo)
    extra = []
    if context == "source":
        extra = ["--source", "process-wi"]
    body = "# 既存の処理結果を確認する\n\n## 反映内容と反映先\n\n今の条件で照合する。\n"
    if context == "frontmatter":
        body = f"---\nsource: process-wi\n---\n{body}"
    body_path = tmp_path / "timing.md"
    body_path.write_text(body, encoding="utf-8")

    if timing is not None:
        extra.extend(["--process-wi-timing", timing])
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", str(myrepo), "--body-file", str(body_path), *extra], home=tmp_path, now=_FIXED_DT)

    captured = capsys.readouterr()
    saved = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    accepted = timing != "later"
    assert exc_info.value.code == (0 if accepted else 2), captured.err
    assert bool(saved) == accepted
    assert ("情報:" in captured.out and "next-run" in captured.out) == defaulted
    joins = timing == "this-run"
    assert ("pick-wi-check --merge" in captured.err) == joins
    if not accepted:
        assert "--process-wi-timing" in captured.err
    if joins:
        assert "start-processing" in captured.err
        assert "担当へ追送" in captured.err


def test_batch_rejects_process_wi_timing(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", "--batch", "--process-wi-timing", "this-run"], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert "--process-wi-timingは--batchと併用できません" in capsys.readouterr().err


def test_process_wi_dry_run_reports_same_default_as_save(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    body = tmp_path / "body.md"
    body.write_text("---\nsource: process-wi\n---\n# 見出し\n\n## 反映内容と反映先\n\n前提を確認する。\n", encoding="utf-8")
    second = tmp_path / "second.md"
    second.write_text(body.read_text(encoding="utf-8").replace("# 見出し", "# 別の見出し"), encoding="utf-8")
    notices = []
    for dry_run in (True, False):
        with pytest.raises(SystemExit) as status:
            atk.main(
                [
                    "wi",
                    "add",
                    "--target-repo",
                    "github.com/example/repo",
                    "--body-file",
                    str(body),
                    "--body-file",
                    str(second),
                    *(["--dry-run"] if dry_run else []),
                ],
                home=tmp_path,
                now=_FIXED_DT,
            )
        assert status.value.code == 0
        captured = capsys.readouterr()
        (notice,) = [line for line in captured.out.splitlines() if "next-run" in line]
        notices.append(notice)
        assert "pick-wi-check --merge" not in captured.err
        assert len(tuple(notes.rglob("*.md"))) == (0 if dry_run else 2)
    assert notices[0] == notices[1]


def test_legacy_submission_bindings_do_not_block_add(tmp_path, capsys):
    """撤去した投入受付が書いた`wi_submit_bindings`を含む原稿も、process-wi由来の保存として扱う。  pyfltr: allow-comment"""
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    target = "github.com/example/repo"
    body = tmp_path / "body.md"
    body.write_text(
        f"---\ntarget_repo: {target}\nsource: process-wi\nwi_submit_bindings: {json.dumps({'a' * 32: ['receipt-1']})}\n---\n"
        "# 受付からの変更\n\n## 反映内容と反映先\n\n受付が確認した要件を保存する。\n",
        encoding="utf-8",
    )
    for options in (["--dry-run"], []):
        with pytest.raises(SystemExit) as status:
            atk.main(["wi", "add", "--body-file", str(body), *options], home=tmp_path, now=_FIXED_DT)
        captured = capsys.readouterr()
        assert status.value.code == 0, captured.err
        assert "next-run" in captured.out
    (saved,) = notes.rglob("*.md")
    assert "source: process-wi" in saved.read_text(encoding="utf-8")
