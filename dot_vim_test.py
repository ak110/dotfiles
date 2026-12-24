"""配布するVimの設定が、編集した内容と文字コードを保つことを、実際のVimで検証する。  pyfltr: allow-comment"""

import os
import pathlib
import shutil
import subprocess

import pytest

SOURCE = pathlib.Path(__file__).resolve().parent / ".chezmoi-source"

pytestmark = [
    pytest.mark.linux_vm,
    pytest.mark.skipif(shutil.which("vim") is None, reason="vimコマンドが存在しない"),
]


def _vim(tmp_path: pathlib.Path, *arguments: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["vim", "-e", "-s", "-N", "-i", "NONE", "-u", *arguments],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=tmp_path,
        env=os.environ | {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": path or os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(("sudo_exit", "modified"), [(0, "0"), (1, "1")])
def test_failed_sudo_write_keeps_buffer_modified(tmp_path: pathlib.Path, sudo_exit: int, modified: str) -> None:
    stub = tmp_path / "bin/sudo"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\n[ "$1" = cat ] && exec "$@"\n[ {sudo_exit} = 0 ] || exit 1\nexec "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    target = tmp_path / "target.conf"
    target.write_text("before\n", encoding="utf-8")
    _vim(
        tmp_path,
        "NONE",
        "-S",
        str(SOURCE / "dot_vim/plugin/sudo.vim"),
        "-c",
        f"edit sudo:{target}",
        "-c",
        "call setline(1, 'after')",
        "-c",
        "silent! write",
        "-c",
        "call writefile([string(&modified)], 'modified')",
        "-c",
        "qall!",
        path=f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
    )
    assert (tmp_path / "modified").read_text(encoding="utf-8").strip() == modified
    assert target.read_text(encoding="utf-8") == ("before\n" if sudo_exit else "after\n")


@pytest.mark.parametrize("encoding", ["utf-8", "cp932", "euc-jp", "iso-2022-jp"])
def test_appending_japanese_keeps_file_encoding(tmp_path: pathlib.Path, encoding: str) -> None:
    before = "設定の一覧\n" if encoding != "utf-8" else "# 値\n"
    target = tmp_path / "note.txt"
    target.write_bytes(before.encode(encoding))
    _vim(
        tmp_path,
        str(SOURCE / "dot_vimrc"),
        str(target),
        "-c",
        "call append('$', '追記')",
        "-c",
        "write",
        "-c",
        "qall!",
    )
    assert target.read_bytes().decode(encoding) == before + "追記\n"
