import os
import pathlib

import pytest

from agent_toolkit._common.shell_cwd import CwdResolution
from agent_toolkit._hooks import tool_input
from agent_toolkit._hooks.pretooluse import agent_checks, file_reads, gh_content, shell_checks_backup, shell_checks_git


@pytest.fixture(name="cwd")
def _cwd(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """上限なしで読む形へ戻ってもホストのメモリを使い切らないよう、開いた時点で失敗させる。
    pyfltr: allow-comment(判断の理由)
    """

    def refuse(path: pathlib.Path, *_args: object, **_kwargs: object) -> None:
        pytest.fail(f"読んだ: {path}")

    (tmp_path / "ok.md").write_text("ok\n", encoding="utf-8")
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "pipe")
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "org/public")
    monkeypatch.setattr(gh_content, "private_repository", lambda _repo, _cwd: False)
    monkeypatch.setattr(pathlib.Path, "open", refuse)
    return tmp_path


@pytest.mark.parametrize("path", ["/dev/zero", "/dev/urandom", "pipe"])
def test_endless_files_are_not_opened(path: str, cwd: pathlib.Path) -> None:
    for command in (
        f"gh pr create -t t -F {path}",
        f"head -c 1000 {path} | gh pr create -t t -F -",
        f'gh pr create -t t -b "$(tail -n 5 {path})"',
        f"gh api repos/org/public/issues --input {path}",
        f"gh api graphql -F query=@{path}",
    ):
        refusal, notice = gh_content.check_posts(command, str(cwd))
        assert not refusal
        assert notice is not None, command
    assert not list(shell_checks_git._git_commit_messages(f"git commit -F {path}", cwd=str(cwd)))
    assert shell_checks_backup._warn_backup_copy_outside_temp(f"ssh h bash -s < {path}", str(cwd)) is None
    position = CwdResolution(str(cwd), True)
    assert agent_checks._kill_arguments(["--arguments-file", str(cwd / path)], position) is None


def _edits(path: str, cwd: pathlib.Path) -> list[tool_input.EditOperation]:
    patch = f"*** Begin Patch\n*** Update File: {path}\n@@\n-old\n+new\n*** End Patch"
    calls = (
        ("Write", {"file_path": path, "content": "new\n"}),
        ("Edit", {"file_path": path, "old_string": "old", "new_string": "new"}),
        ("apply_patch", {"command": patch}),
    )
    operations = [tool_input.parse_operations(name, value, str(cwd)) for name, value in calls]
    return [operation for parsed in operations for operation in parsed or []]


@pytest.mark.parametrize("path", ["/dev/zero", "/dev/urandom", "pipe"])
def test_edits_of_endless_files_do_not_open_them(path: str, cwd: pathlib.Path) -> None:
    assert [tool_input.materialize(edit) for edit in _edits(path, cwd)] == [None] * 3


def test_edits_are_inspected_only_for_files_within_the_limit(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "big.py").open("wb") as stream:
        stream.truncate(100 << 20)
    assert [tool_input.materialize(edit) for edit in _edits("big.py", tmp_path)] == [None] * 3

    (tmp_path / "ok.py").write_text("old\n", encoding="utf-8")
    images = [tool_input.materialize(edit) for edit in _edits("ok.py", tmp_path)]
    assert [image and image.after_image for image in images] == ["new\n"] * 3

    written, *updated = [tool_input.materialize(edit) for edit in _edits("missing.py", tmp_path)]
    assert written is not None and written.after_image == "new\n"
    assert updated == [None, None]


@pytest.mark.parametrize(
    "command",
    [
        "head -c 1000 /dev/zero > high.bin",
        "tail -n 5 ok.md | grep high",
        "cat ok.md | gh pr view 1",
        "u=$(cat ok.md); gh pr list",
        "cat ok.md > new.md; gh api repos/org/public/issues",
        "cat ok.md; gh pr create -t t -b ok",
    ],
)
def test_files_outside_the_posted_text_are_not_opened(command: str, cwd: pathlib.Path) -> None:
    assert gh_content.check_posts(command, str(cwd)) == ("", None)


def test_file_over_the_limit_is_not_returned(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "body.md"
    path.write_bytes(b"12345")
    assert file_reads.read_regular_file(path, 5) == b"12345"
    assert file_reads.read_regular_file(path, 4) is None


@pytest.mark.parametrize(
    "command", ["gh pr create -t t -F big.log", "tail -n 5 big.log | gh pr create -t t -F -", "gh gist create big.log"]
)
def test_post_of_a_file_over_the_limit_is_reported(
    command: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (tmp_path / "big.log").open("wb") as stream:
        stream.truncate(100 << 20)
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "")
    refusal, notice = gh_content.check_posts(command, str(tmp_path))
    assert not refusal
    assert notice is not None
