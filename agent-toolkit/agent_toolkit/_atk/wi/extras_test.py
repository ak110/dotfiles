"""`atk wi`の拡張サブコマンド・オプションのテスト。

`add --source`・`list`/`show`のremote同期・`commit`・`list`の状態に基づく抽出・
エディター経由の`add`・`add`の`--target-repo`の単体テストを集約する。
"""

import pathlib
import re
import subprocess
import typing
from typing import Any

import pytest

from agent_toolkit import atk  # noqa: E402  # pylint: disable=wrong-import-position
from agent_toolkit._testing import git_repository, wi_bodies  # noqa: E402  # pylint: disable=wrong-import-position
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.git_fakes import _FIXED_HEAD_COMMIT  # noqa: E402  # pylint: disable=wrong-import-position

# pylint: disable-next=wrong-import-position,import-error
from agent_toolkit._testing.git_fakes import (
    fake_git_worktree_remote_response as _fake_git_worktree_remote_response,  # noqa: E402
)

# pylint: disable-next=wrong-import-position,import-error
from agent_toolkit._testing.git_fakes import make_git_remote_fake as _make_git_remote_fake  # noqa: E402
from agent_toolkit._testing.wi_entry_files import HELD_LEASE  # noqa: E402  # pylint: disable=wrong-import-position
from agent_toolkit.atk_test import (  # noqa: E402  # pylint: disable=wrong-import-position
    _FIXED_DT,
    _FIXED_TIMESTAMP,
    _setup_notes,
    _setup_notes_with_pending_commit,
    _write_awi_file,
    _write_uwi_file,
)


@pytest.fixture(autouse=True)
def _git_succeeds(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "real_git" not in request.fixturenames:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


@pytest.fixture
def real_git() -> None:
    """実Gitを使う試験が要求し、Gitを成功させる既定の代役を外す。 pyfltr: allow-comment"""


def _add_with_target_repo(home: pathlib.Path, body_file: pathlib.Path) -> None:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "add",
                "--target-repo",
                "github.com/example/otherrepo",
                "--body-file",
                str(body_file),
            ],
            home=home,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0


@pytest.mark.parametrize(
    ("source_args", "body", "recorded"),
    [(["--source=session-review"], wi_bodies.AGENT_AWI_BODY, True), ([], "メッセージ", False)],
)
def test_add_records_source_only_when_given(
    source_args: list[str], body: str, recorded: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    notes = _setup_notes(tmp_path)
    myrepo = tmp_path / "myrepo"
    myrepo.mkdir()
    body_file = tmp_path / "body.md"
    body_file.write_text(body, encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(myrepo))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", *source_args, str(myrepo), "--body-file", str(body_file)], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 0
    content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
    assert ("source: session-review" in content) is recorded
    assert ("source:" in content) is recorded


class TestCommitSubcommand:
    @pytest.mark.usefixtures("real_git")
    def test_commit_confirms_plans_only_diff(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes_with_pending_commit(tmp_path)
        table = notes / "plans" / "2026" / "09" / "01-example-1a2b.exec-review.tsv"
        table.parent.mkdir(parents=True)
        table.write_text("round\ttrack\n1\timplementation-review\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "commit"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "外部編集分をcommitした" in output
        assert "2件のcommitをpushした" in output
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=notes,
            check=True,
            capture_output=True,
            text=True,
        )
        assert status.stdout == ""
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", str(table.relative_to(notes))],
            cwd=notes,
            check=False,
            capture_output=True,
        )
        assert tracked.returncode == 0
        assert (
            git_repository.git_output(notes, "show", f"HEAD:{table.relative_to(notes).as_posix()}")
            == table.read_text(encoding="utf-8").strip()
        )
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(notes, "rev-parse", "@{u}")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.566秒。"),
)
@pytest.mark.usefixtures("real_git")
def test_commit_reports_sent_count_then_zero(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes_with_pending_commit(tmp_path)
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "commit"], home=tmp_path)
    assert "1件のcommitをpushした" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "commit"], home=tmp_path)
    assert "pushするcommitは無かった" in capsys.readouterr().out
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
    assert git_repository.git_output(notes, "rev-parse", "@{u}") == before
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.476秒。"),
)
@pytest.mark.usefixtures("real_git")
def test_local_only_commit_reports_skipped_remote_operations(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = git_repository.init_repository(tmp_path / "private-notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    setup = notes / "setup.txt"
    setup.write_text("初期状態\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(notes), "add", setup.name], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(notes), "commit", "-m", "local setup"], check=True, capture_output=True)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "commit"], home=tmp_path)
    clean = capsys.readouterr().out
    assert "外部編集の差分は無い" in clean
    assert "remoteかupstreamが無いためpushしていない" in clean
    (notes / "external.txt").write_text("外部編集\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "commit"], home=tmp_path)
    edited = capsys.readouterr().out
    assert "外部編集分をcommitした" in edited
    assert "remoteかupstreamが無いためpushしていない" in edited
    assert "pushした" not in clean + edited


@pytest.mark.parametrize(
    "argv", [["pull"], ["list", "--pull", "--target-repo=all"], ["show", "--pull", "--all", "--target-repo=all"]]
)
@pytest.mark.usefixtures("real_git")
def test_read_commands_fast_forward_remote_entry(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """別cloneが送った本文を公開pull/list/showが同期し、結果に反映する。"""
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    seed = git_repository.init_repository(
        tmp_path / "seed", initial_branch="main", origin=str(origin), files={".gitkeep": ""}, commit_message="base"
    )
    git_repository.run_git(seed, "push", "-u", "origin", "main")
    notes = tmp_path / "private-notes"
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", str(origin), str(notes))
    git_repository.run_git(tmp_path, "clone", str(origin), str(peer))
    _write_awi_file(peer, "remote.md", body="remote本文")
    git_repository.commit_all(peer, "remote entry")
    git_repository.run_git(peer, "push")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", *argv], home=tmp_path)

    assert (notes / "2026/10/remote.md").exists()
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(peer, "rev-parse", "HEAD")
    assert "remote本文" in (notes / "2026/10/remote.md").read_text(encoding="utf-8")
    output = capsys.readouterr().out
    if argv == ["pull"]:
        assert output == f"成功: private-notesをremoteと同期した: {notes.resolve()}\n"
    else:
        assert "remote.md" in output and "remote本文" in output


def _write_processing_file(
    notes: pathlib.Path,
    filename: str,
    target_repo: str = "github.com/example/foo",
    body: str = "処理中本文",
) -> pathlib.Path:
    processing_dir = notes / "2026" / "10"
    processing_dir.mkdir(parents=True, exist_ok=True)
    path = processing_dir / filename
    path.write_text(
        f"---\nstate: processing\n{HELD_LEASE}type: awi\ntarget_repo: {target_repo}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _write_adopted_file(
    notes: pathlib.Path,
    filename: str,
    target_repo: str = "github.com/example/foo",
    body: str = "採用済み本文",
) -> pathlib.Path:
    adopted_dir = notes / "2026" / "10"
    adopted_dir.mkdir(parents=True, exist_ok=True)
    path = adopted_dir / filename
    path.write_text(
        f"---\nstate: adopted\ntype: awi\ntarget_repo: {target_repo}\n---\n\n{body}\n\n## 処理結果\n\n- 採否: adopted\n",
        encoding="utf-8",
    )
    return path


def _write_state_queue(notes: pathlib.Path) -> None:
    _write_awi_file(notes, "fb-inbox.md", body="in-body")
    _write_processing_file(notes, "fb-proc.md", body="proc-body")
    _write_adopted_file(notes, "fb-adopted.md", body="adopted-body")
    for state in ("hold", "rejected"):
        (notes / "2026" / "10" / f"fb-{state}.md").write_text(
            f"---\nstate: {state}\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n{state}-body\n", encoding="utf-8"
        )


@pytest.mark.parametrize(
    ("status_args", "expected"),
    [
        ([], {"inbox", "proc", "hold"}),
        (["--status=active"], {"inbox", "proc", "hold"}),
        (["--status=processing"], {"proc"}),
        (["--status=adopted"], {"adopted"}),
        (["--status=rejected"], {"rejected"}),
        (["--status=all"], {"inbox", "proc", "hold", "adopted", "rejected"}),
    ],
)
def test_list_status_selects_awi_by_state(
    status_args: list[str], expected: set[str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _write_state_queue(notes)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "list", "--type=awi", *status_args, "--no-jsonl"], home=tmp_path)

    assert exc_info.value.code == 0
    listed = {line.split(":", 1)[0] for line in capsys.readouterr().out.splitlines() if line.startswith("fb-")}
    assert listed == {f"fb-{name}.md" for name in expected}


def test_list_shows_state_priority_and_readiness_labels(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    _write_state_queue(notes)

    with pytest.raises(SystemExit):
        atk.main(["wi", "list", "--type=awi", "--status=all", "--no-jsonl"], home=tmp_path)

    out = capsys.readouterr().out
    assert "fb-inbox.md: github.com/example/foo [inbox/normal/ready] in-body" in out
    assert re.search(
        r"^fb-proc\.md: github\.com/example/foo \[processing/normal/ready\]"
        r" owner=legacy@fixture-host owner_status=other_host elapsed=\d+d\d+h proc-body$",
        out,
        re.MULTILINE,
    )
    assert "fb-hold.md: github.com/example/foo [hold/normal/complete] hold-body" in out
    assert "fb-rejected.md: github.com/example/foo [rejected/normal/complete] rejected-body" in out


def test_default_list_includes_both_uwi_answer_states(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    _write_adopted_file(notes, "fb-adopted.md", body="adopted本文")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり\n")

    with pytest.raises(SystemExit):
        atk.main(["wi", "list", "--no-jsonl"], home=tmp_path)

    out = capsys.readouterr().out
    assert "fb-adopted.md" not in out
    assert f"{_FIXED_TIMESTAMP}-001.md" in out
    assert f"{_FIXED_TIMESTAMP}-002.md" in out


def test_rejected_status_excludes_inbox_uwi_without_notification(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "list", "--status=rejected", "--skip-pull"], home=tmp_path)

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert not captured.out
    assert not captured.err


def _editor_fake_run(
    action: typing.Callable[[pathlib.Path], int],
    myrepo: pathlib.Path | None = None,
    remote_url: str = "https://github.com/example/myrepo.git",
) -> typing.Callable[..., subprocess.CompletedProcess[Any]]:

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        empty: Any = "" if kwargs.get("text") else b""
        if cmd[0] == "fake-editor":
            returncode = action(pathlib.Path(cmd[1]))
            return subprocess.CompletedProcess(cmd, returncode=returncode, stdout=empty, stderr=empty)
        if myrepo is not None and cmd == ["git", "rev-parse", "--show-toplevel"]:
            stdout: Any = f"{myrepo}\n" if kwargs.get("text") else f"{myrepo}\n".encode()
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr=empty)
        if myrepo is not None and cmd == ["git", "-C", str(myrepo), "remote", "get-url", "origin"]:
            remote_stdout: Any = f"{remote_url}\n" if kwargs.get("text") else f"{remote_url}\n".encode()
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=remote_stdout, stderr=empty)
        if myrepo is not None and cmd == ["git", "-C", str(myrepo), "rev-parse", "--is-inside-work-tree"]:
            stdout = "true\n" if kwargs.get("text") else b"true\n"
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr=empty)
        if myrepo is not None and cmd == ["git", "-C", str(myrepo), "rev-parse", "--verify", "HEAD^{commit}"]:
            stdout = f"{_FIXED_HEAD_COMMIT}\n" if kwargs.get("text") else f"{_FIXED_HEAD_COMMIT}\n".encode()
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr=empty)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    return fake_run


class TestAddViaEditor:
    def test_editor_path_generates_file_with_content(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        monkeypatch.setenv("EDITOR", "fake-editor")
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        def write_body(tmp: pathlib.Path) -> int:
            tmp.write_text("エディター経由の本文\n", encoding="utf-8")
            return 0

        monkeypatch.setattr(subprocess, "run", _editor_fake_run(write_body, myrepo=myrepo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0
        files = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
        assert len(files) == 1
        content = files[0].read_text(encoding="utf-8")
        assert "エディター経由の本文" in content

        captured = capsys.readouterr()
        assert "編集する場合:" not in captured.out
        assert f"  atk wi edit {files[0].name}\n" not in captured.out

    def test_editor_missing_env_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.delenv("EDITOR", raising=False)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
            resp = _fake_git_worktree_remote_response(cmd, myrepo, kwargs)
            if resp is not None:
                return resp
            empty: Any = "" if kwargs.get("text") else b""
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "EDITOR" in captured.err

    @pytest.mark.parametrize(
        ("editor_result", "message"),
        [(("   \n\n", 0), "本文が空"), (("", 2), "終了コード2")],
        ids=["blank-save", "nonzero-exit"],
    )
    def test_editor_blank_or_failed_session_aborts_without_saving(
        self,
        editor_result: tuple[str, int],
        message: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        monkeypatch.setenv("EDITOR", "fake-editor")
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        text, returncode = editor_result

        def edit(tmp: pathlib.Path) -> int:
            tmp.write_text(text, encoding="utf-8")
            return returncode

        monkeypatch.setattr(subprocess, "run", _editor_fake_run(edit, myrepo=myrepo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "add"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 1
        assert message in capsys.readouterr().err
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


class TestAddTargetRepoOption:
    def test_target_repo_option_used_as_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        cwd_repo = tmp_path / "cwdrepo"
        cwd_repo.mkdir()
        body_file = tmp_path / "body.md"
        body_file.write_text("本文", encoding="utf-8")

        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(cwd_repo))

        _add_with_target_repo(tmp_path, body_file)
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert "target_repo: github.com/example/otherrepo" in content

    def test_frontmatter_target_repo_overrides_cli_option(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        cwd_repo = tmp_path / "cwdrepo"
        cwd_repo.mkdir()
        body_file = tmp_path / "body.md"

        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(cwd_repo))

        frontmatter_body = "---\ntarget_repo: github.com/example/fmrepo\n---\n\n本文"
        body_file.write_text(frontmatter_body, encoding="utf-8")
        _add_with_target_repo(tmp_path, body_file)
        content = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
        assert "target_repo: github.com/example/fmrepo" in content


class TestUwiAddTargetRepoOption:
    def test_target_repo_option_used_as_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        cwd_repo = tmp_path / "cwdrepo"
        cwd_repo.mkdir()
        body_file = tmp_path / "body.md"
        body_file.write_text("未確認の挙動？", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(cwd_repo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "add",
                    "--type=uwi",
                    "--question-type=yes-no",
                    "--target-repo",
                    "github.com/example/otherrepo",
                    "--body-file",
                    str(body_file),
                ],
                home=tmp_path,
                now=_FIXED_DT,
            )
        assert exc_info.value.code == 0

        files = sorted(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
        content = files[0].read_text(encoding="utf-8")
        assert "target_repo: github.com/example/otherrepo" in content

    def test_legacy_repo_path_takes_priority_over_target_repo_option(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        """旧REPO_PATH位置引数形式が併用された場合、`--target-repo`より優先される。"""
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        body_file = tmp_path / "body.md"
        body_file.write_text("未確認の挙動？", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(myrepo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "add",
                    "--type=uwi",
                    "--question-type=yes-no",
                    str(myrepo),
                    "--target-repo",
                    "github.com/example/otherrepo",
                    "--body-file",
                    str(body_file),
                ],
                home=tmp_path,
                now=_FIXED_DT,
            )
        assert exc_info.value.code == 0

        files = sorted(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
        content = files[0].read_text(encoding="utf-8")
        assert "target_repo: github.com/example/myrepo" in content
