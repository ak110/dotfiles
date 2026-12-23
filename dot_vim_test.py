"""配布するVimの設定が、編集した内容と文字コードを保つことを、実際のVimで検証する。  pyfltr: allow-comment"""

import os
import pathlib
import shutil
import subprocess

import pytest

SOURCE = pathlib.Path(__file__).resolve().parent / ".chezmoi-source"

pytestmark = pytest.mark.skipif(shutil.which("vim") is None, reason="vimコマンドが存在しない")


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
