import gzip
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


def _vim(
    tmp_path: pathlib.Path, *arguments: str, path: str | None = None, screen: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["vim", *(["-T", "dumb", "--not-a-term"] if screen else ["-e", "-s"]), "-N", "-i", "NONE", "-u", *arguments],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=tmp_path,
        env=os.environ | {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": path or os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("extension", ["c", "cpp"])
def test_vimrc_loads_c_settings_with_windows_runtimepath(tmp_path: pathlib.Path, extension: str) -> None:
    shutil.copytree(SOURCE / "dot_vim", tmp_path / ".vim")
    shutil.copyfile(SOURCE / "dot_vimrc", tmp_path / ".vimrc")
    result = _vim(
        tmp_path,
        ".vimrc",
        "-V1",
        "--cmd",
        "let $HOME = getcwd()",
        "--cmd",
        "set runtimepath=~/vimfiles,$VIMRUNTIME",
        "-c",
        f"edit sample.{extension}",
        "-c",
        "call writefile([string(&expandtab), string(&tabstop), string(&cindent)], 'options')",
        "-c",
        "qall!",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "options").read_text(encoding="utf-8").splitlines() == ["0", "4", "1"]


@pytest.mark.parametrize("extension", ["cs", "java", "php", "rb"])
def test_filetype_plugin_indentation(tmp_path: pathlib.Path, extension: str) -> None:
    shutil.copytree(SOURCE / "dot_vim/ftplugin", tmp_path / "ftplugin")
    result = _vim(
        tmp_path,
        "NONE",
        "-V1",
        "-c",
        "set runtimepath=.,$VIMRUNTIME expandtab tabstop=8 nocindent",
        "-c",
        "filetype plugin on",
        "-c",
        f"edit sample.{extension}",
        "-c",
        "call writefile([string(&expandtab), string(&tabstop), string(&cindent)], 'options')",
        "-c",
        "qall!",
    )
    assert result.returncode == 0, result.stderr
    expandtab = "0" if extension == "cs" else "1"
    assert (tmp_path / "options").read_text(encoding="utf-8").splitlines() == [expandtab, "4", "1"]


@pytest.mark.parametrize("extension", ["c", "cpp", "cs", "java", "php", "rb"])
def test_filetype_settings_stay_in_their_buffer(tmp_path: pathlib.Path, extension: str) -> None:
    shutil.copytree(SOURCE / "dot_vim", tmp_path / ".vim")
    note = tmp_path / "note.txt"
    note.write_bytes("設定の一覧\n".encode("cp932"))
    (tmp_path / "check.vim").write_text(
        f"""
let detection = [&fileencodings, &fileformats]
edit sample.{extension}
call assert_equal(detection, [&fileencodings, &fileformats])
call assert_equal({int(extension in ("php", "rb"))}, !empty(maparg(',l', 'n')))
let language = &filetype
set filetype=text
call assert_equal([1, 8, 0], [&expandtab, &tabstop, &cindent])
call assert_equal('', maparg(',l', 'n'))
let &filetype = language
edit script.sh
call assert_equal([1, 8, 0], [&expandtab, &tabstop, &cindent])
call assert_equal('', maparg(',l', 'n'))
edit note.txt
call assert_equal('設定の一覧', getline(1))
call append('$', '追記')
write
call writefile(v:errors, 'errors')
qall!
""",
        encoding="utf-8",
    )
    result = _vim(tmp_path, str(SOURCE / "dot_vimrc"), "-V1", "--cmd", "let $HOME = getcwd()", "-S", "check.vim")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "errors").read_text(encoding="utf-8")
    assert note.read_bytes().decode("cp932") == "設定の一覧\n追記\n"


@pytest.mark.parametrize(("extension", "function", "command"), [("php", "PHPLint", "php -l"), ("rb", "RubyLint", "ruby -c")])
def test_lint_functions_can_be_called_by_name(tmp_path: pathlib.Path, extension: str, function: str, command: str) -> None:
    shutil.copytree(SOURCE / "dot_vim/ftplugin", tmp_path / "ftplugin")
    program = tmp_path / "bin" / command.split()[0]
    program.parent.mkdir()
    program.write_text(f'#!/bin/sh\necho "{command.split()[0]} $*" >> calls\n', encoding="utf-8")
    program.chmod(0o755)
    result = _vim(
        tmp_path,
        "NONE",
        "-V1",
        "-c",
        "set runtimepath=.,$VIMRUNTIME",
        "-c",
        "filetype plugin on",
        "-c",
        f"edit sample.{extension}",
        "-c",
        f"call {function}()",
        "-c",
        "normal ,l",
        "-c",
        "qall!",
        path=f"{program.parent}{os.pathsep}{os.environ['PATH']}",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == [f"{command} sample.{extension}"] * 2


@pytest.mark.parametrize(("sudo_exit", "modified"), [(0, "0"), (1, "1")])
def test_failed_sudo_write_keeps_buffer_modified(tmp_path: pathlib.Path, sudo_exit: int, modified: str) -> None:
    stub = tmp_path / "bin/sudo"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\n[ "$1" = tee ] || exec "$@"\n[ {sudo_exit} = 0 ] || exit 1\nexec "$@"\n', encoding="utf-8")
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


def _edit_with_sudo(
    tmp_path: pathlib.Path, target: pathlib.Path, *commands: str, script: str = "", screen: bool = False
) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "bin/sudo"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(f'#!/bin/sh\n{script}\nexec "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    return _vim(
        tmp_path,
        str(SOURCE / "dot_vimrc"),
        *([] if screen else ["-V1"]),
        "--cmd",
        f"set runtimepath^={SOURCE / 'dot_vim'}",
        *(argument for command in (f"edit sudo:{target}", *commands, "qall!") for argument in ("-c", command)),
        path=f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
        screen=screen,
    )


_JAPANESE = "設定の一覧\n値は二つ\n"


@pytest.mark.parametrize("screen", [False, True], ids=["ex", "screen"])
@pytest.mark.parametrize(
    "content",
    [
        b"first\nsecond\n",
        b"first\r\nsecond\r\n",
        b"",
        b"\n\n",
        _JAPANESE.encode(),
        _JAPANESE.encode("utf-8-sig"),
        _JAPANESE.encode("cp932"),
        _JAPANESE.replace("\n", "\r\n").encode("cp932"),
        _JAPANESE.encode("euc-jp"),
    ],
    ids=["lf", "crlf", "empty", "blank-lines", "utf-8", "bom", "cp932", "cp932-crlf", "euc-jp"],
)
def test_sudo_changes_only_the_edited_line(tmp_path: pathlib.Path, content: bytes, screen: bool) -> None:
    target = tmp_path / "a 'b' %#.conf"
    target.write_bytes(content)
    link = tmp_path / "target.conf"
    link.symlink_to(target)
    warning = "echo 'sudo: unable to resolve host' >&2"
    _edit_with_sudo(tmp_path, link, "write", script=warning, screen=screen)
    assert target.read_bytes() == content
    if content:
        _edit_with_sudo(tmp_path, link, "call setline(2, 'edited')", "write", script=warning, screen=screen)
        lines = content.splitlines(keepends=True)
        assert target.read_bytes() == lines[0] + b"edited" + (b"\r\n" if b"\r\n" in content else b"\n")


@pytest.mark.parametrize(
    "content", [b"a\nb", b"a\r\nb", b"a\rb", b"a\rb\r", b"a\r\nb\nc\n"], ids=["lf", "crlf", "cr", "cr-end", "mixed"]
)
def test_sudo_saves_line_endings_like_a_plain_edit(tmp_path: pathlib.Path, content: bytes) -> None:
    plain, target = tmp_path / "plain.conf", tmp_path / "target.conf"
    for path, command in ((plain, f"edit {plain}"), (target, f"edit sudo:{target}")):
        path.write_bytes(content)
        _edit_with_sudo(tmp_path, tmp_path / "unused", command, "call setline(1, getline(1) . 'x')", "write")
    assert plain.read_bytes() != content
    assert target.read_bytes() == plain.read_bytes()


def test_sudo_opens_names_with_shell_characters(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "a'b$c.conf"
    target.write_bytes(b"before\n")
    _edit_with_sudo(tmp_path, target, "call setline(1, 'after')", "write")
    assert target.read_bytes() == b"after\n"


def test_file_that_sudo_could_not_read_is_not_overwritten(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "target.conf"
    target.write_bytes(b"first\nsecond\n")
    failure = "[ \"$1\" = tee ] || { echo 'sudo: 3 incorrect password attempts' >&2; exit 1; }"
    result = _edit_with_sudo(tmp_path, target, "write", "call setline(1, 'typed')", "write", script=failure)
    assert "読み込みに失敗しました" in result.stderr and "3 incorrect password attempts" in result.stderr
    assert target.read_bytes() == b"first\nsecond\n"


def test_missing_file_can_be_created_with_sudo(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "new.conf"
    _edit_with_sudo(tmp_path, target, "write")
    assert target.read_bytes() == b""
    _edit_with_sudo(tmp_path, target, "call setline(1, 'created')", "write")
    assert target.read_bytes() == b"created\n"


def test_sudo_reload_keeps_folded_lines(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "target.conf"
    content = b"first\n# {{{\ninside\nlast\n"
    target.write_bytes(content)
    _edit_with_sudo(tmp_path, target, "setlocal foldmethod=marker foldlevel=0", "edit", "write", screen=True)
    assert target.read_bytes() == content


@pytest.mark.parametrize(
    ("name", "content"),
    [("broken.conf", b"\xff\xfe\x81\nvalue\n"), ("archive.gz", gzip.compress(b"value\n", mtime=0))],
    ids=["undecodable", "gzip"],
)
def test_sudo_does_not_change_content_it_cannot_restore(tmp_path: pathlib.Path, name: str, content: bytes) -> None:
    target = tmp_path / name
    target.write_bytes(content)
    _edit_with_sudo(tmp_path, target, "write")
    assert target.read_bytes() == content


@pytest.mark.parametrize("failing", [False, True])
def test_inserting_with_sudo_keeps_the_opened_content(tmp_path: pathlib.Path, failing: bool) -> None:
    target, other = tmp_path / "target.conf", tmp_path / "other.conf"
    target.write_bytes(b"first\nsecond\n")
    other.write_bytes(b"inserted\n")
    script = f'case "$*" in *{other.name}*) exit 1;; esac' if failing else ""
    _edit_with_sudo(tmp_path, target, f"1read sudo:{other}", "write", script=script)
    assert target.read_bytes() == b"first\n" + (b"" if failing else b"inserted\n") + b"second\n"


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
