import os
import pathlib
import shutil
import subprocess
import sys

import pytest
from agent_toolkit._testing import git_repository

_BIN = pathlib.Path(__file__).resolve().parent
_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="BashのコマンドはLinuxで検証する")


def _run(name: str, *arguments: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_BIN / name), *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=os.environ | {"PATH": f"{cwd / 'stubs'}{os.pathsep}{os.environ['PATH']}"},
    )


def _stub(directory: pathlib.Path, name: str, exit_code: int = 0) -> None:
    path = directory / "stubs" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@"\nexit {exit_code}\n', encoding="utf-8")
    path.chmod(0o755)


@_POSIX
@pytest.mark.parametrize("packed", [False, True])
def test_git_find_big_lists_objects_from_any_directory(tmp_path: pathlib.Path, packed: bool) -> None:
    files = {"sub/big file.txt": "".join(map(str, range(5000))), "small.txt": "x"}
    repository = git_repository.init_repository(tmp_path / "repo", files=files, commit_message="初回")
    git_repository.run_git(repository, "worktree", "add", "--quiet", "--detach", str(tmp_path / "tree"))
    if packed:
        git_repository.run_git(repository, "gc", "--quiet")
    for cwd in (repository, repository / "sub", tmp_path / "tree"):
        result = _run("git-find-big", cwd=cwd)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[2].split()[-2:] == ["sub/big", "file.txt"]
    assert _run("git-find-big", cwd=tmp_path).returncode != 0


@_POSIX
def test_countfiles_follows_given_link_and_reports_missing_path(tmp_path: pathlib.Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real/a").touch()
    (tmp_path / "link").symlink_to("real")
    result = _run("countfiles", "link", "real", cwd=tmp_path)
    assert (result.returncode, result.stdout) == (0, "link: 1\nreal: 1\n")
    result = _run("countfiles", "missing", "real", cwd=tmp_path)
    assert (result.returncode, result.stdout) == (1, "real: 1\n")
    assert "missing" in result.stderr


@_POSIX
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="rootユーザーは権限のないディレクトリも読める")
def test_countfiles_shows_count_when_part_is_unreadable(tmp_path: pathlib.Path) -> None:
    denied = tmp_path / "cf/denied"
    denied.mkdir(parents=True)
    for path in (tmp_path / "cf/a", tmp_path / "cf/b", denied / "c"):
        path.touch()
    denied.chmod(0)
    try:
        result = _run("countfiles", "cf", cwd=tmp_path)
    finally:
        denied.chmod(0o700)
    assert (result.returncode, result.stdout) == (1, "cf: 2\n")
    assert "denied" in result.stderr


@_POSIX
def test_ipy_passes_arguments(tmp_path: pathlib.Path) -> None:
    _stub(tmp_path, "ipython")
    assert _run("ipy", "a b.py", "-i", cwd=tmp_path).stdout.splitlines() == ["--profile=ipy", "a b.py", "-i"]


@_POSIX
@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:o/r.git",
        "https://github.com/o/r.git",
        "https://user@github.com/o/r.git",
        "https://user:t@github.com:443/o/r.git",
        "https://GitHub.com/o/r.git",
        "git@GITHUB.COM:o/r.git",
    ],
)
def test_open_repo_recognizes_host(tmp_path: pathlib.Path, url: str) -> None:
    git_repository.init_repository(tmp_path, origin=url)
    _stub(tmp_path, "gh", 3)
    result = _run("open-repo", "a b", cwd=tmp_path)
    assert (result.returncode, result.stdout) == (3, "browse\na b\n"), result.stderr


@_POSIX
def test_open_repo_guides_when_origin_is_missing(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    result = _run("open-repo", cwd=tmp_path)
    assert result.returncode == 1
    assert "次の操作" in result.stderr and "git remote add origin" in result.stderr


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exeの終了コードの挙動を検証する")
def test_open_repo_returns_exit_code_on_windows(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path, origin="https://github.com/o/r.git")
    (tmp_path / "stubs").mkdir()
    shutil.copy2(pathlib.Path(os.environ["SYSTEMROOT"]) / "System32/where.exe", tmp_path / "stubs/gh.exe")
    assert _run("open-repo.cmd", cwd=tmp_path).returncode == 1


def _assert_ssh_keygen_default_behavior(cmd_prefix: list[str], tmp_path: pathlib.Path) -> None:
    p384 = tmp_path / "id_default"
    r1 = subprocess.run(
        [*cmd_prefix, "-q", "-N", "", "-f", str(p384)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    pub = p384.with_suffix(".pub")
    assert pub.read_text(encoding="utf-8").startswith("ecdsa-sha2-nistp384 ")

    for option, value, key_type in (("-t", "ed25519", "ssh-ed25519"), ("-b", "521", "ecdsa-sha2-nistp521")):
        key = tmp_path / f"id_{value}"
        result = subprocess.run(
            [*cmd_prefix, "-q", option, value, "-N", "", "-f", str(key)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert key.with_suffix(".pub").read_text(encoding="utf-8").startswith(f"{key_type} ")

    lf_wrap = subprocess.run(
        [*cmd_prefix, "-lf", str(pub)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    lf_raw = subprocess.run(
        ["ssh-keygen", "-lf", str(pub)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert lf_wrap.returncode == 0 and lf_wrap.stdout == lf_raw.stdout


@_POSIX
def test_ssh_keygen_default_generates_keys_and_lists_fingerprint(tmp_path: pathlib.Path) -> None:
    _assert_ssh_keygen_default_behavior([str(_BIN / "ssh-keygen-default")], tmp_path)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exeでのssh-keygen-defaultの動作を検証する")
def test_ssh_keygen_default_works_on_windows_cmd(tmp_path: pathlib.Path) -> None:
    cmd = ["cmd.exe", "/c", str(_BIN / "ssh-keygen-default.cmd")]
    _assert_ssh_keygen_default_behavior(cmd, tmp_path)
