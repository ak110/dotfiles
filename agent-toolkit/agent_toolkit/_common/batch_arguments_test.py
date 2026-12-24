"""元の命令の形は、Windows PowerShell 5.1とPowerShell 7.7.1`%CMDCMDLINE%`の実物に合わせる。
pyfltr: allow-comment(外部制約)
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_toolkit._common import batch_arguments
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.isolation import build_host_environ

_CMD = r"C:\WINDOWS\system32\cmd.exe"
_ATK = r"C:\Users\a b\bin\atk.cmd"
_CUT = ["欠けた引数"]


def _implicit(tail: str) -> str:
    return f'{_CMD} /c ""{_ATK}" {tail}"'


@pytest.mark.parametrize(
    ("command_line", "arguments"),
    [
        (_implicit('wi "a b" !x! tail'), ["wi", "a b", "!x!", "tail"]),
        (_implicit(r'"q \"x\" y" "" "c:\a b\\" c:\d\ "a & b"'), ['q "x" y', "", "c:\\a b\\", "c:\\d\\", "a & b"]),
        (_implicit('wi "R&D" "<tag>" "a|b" "x^2" 100%'), ["wi", "R&D", "<tag>", "a|b", "x^2", "100%"]),
        (f"{_CMD} /c atk.cmd wi a", ["wi", "a"]),
        (f'{_CMD} /c ""{_ATK}""', []),
        (f'{_CMD} /c ""{_ATK}" weekly run "', ["weekly", "run"]),
        (_implicit("wi list > out.txt"), ["wi", "list"]),
        (_implicit("wi list 2>&1"), ["wi", "list"]),
        (_implicit("wi list & echo x"), ["wi", "list"]),
        (_implicit('wi list > "out 1.txt" 2>&1 --last && echo a&b'), ["wi", "list", "--last"]),
        (_implicit("wi list 2>nul"), ["wi", "list"]),
        (_implicit("wi list | more"), ["wi", "list"]),
        (f'{_CMD} /c "{_ATK[:3]}atk.cmd wi list& echo x"', _CUT),
        (f'{_CMD}  /S /D /c" "{_ATK}" wi a"', _CUT),
        (f'"{_CMD}" /c "atk wi list>out.txt&echo x"', _CUT),
        (f'"{_CMD}" /c "atk wi list\n"', _CUT),
        (f'"{_CMD}" /c "atk wi "a b"\r\n"', _CUT),
        (f'"{_CMD}" /k "atk wi "a\nb""', _CUT),
        (f'"{_CMD}" /c "atk wi show %OS%"', _CUT),
        (f'cmd.exe /d /s /c ""{_ATK}" wi show %OS%"', _CUT),
        (f'"{_CMD}" ', _CUT),
        (f'{_CMD} /c ""C:\\my.cmd" "a\nb""', _CUT),
    ],
)
def test_complete_arguments_are_accepted(command_line: str, arguments: list[str]) -> None:
    batch_arguments.check_cmd_line(arguments, command_line, batch=True)


_CUT_BY_CMD = [
    f'"{_CMD}" /d /c atk wi "a\nb"',
    f'"{_CMD}" /c "atk wi add \'a\nb\' --last"',
    f'{_CMD} /d /s /c "atk wi add "a\nb""',
    f'{_CMD} /c "atk wi add "a\nb""',
    f'{_CMD} /d /s /c "C:\\bin\\atk.cmd wi add "a\nb""',
    f'{_CMD} /d /s /c "C:\\bin\\atk.exe wi add "a\nb""',
    f'"{_CMD}" /d/r atk wi "a\nb"',
    f'"{_CMD}" /c "atk wi a\rb"',
    f'"{_CMD}" /c "atk wi "a\n""',
    f'"{_CMD}" /c "atk wi list\natk wi show"',
    f'"{_CMD}" /c "cd /d D:\\x && atk {" ".join(_CUT)}\nb"',
    f'"{_CMD}" /k "atk {" ".join(_CUT)}\nb"',
    f'"{_CMD}" /c "cd x & atk wi %OS% {_CUT[0]}\nb"',
    f'{_CMD} /c ""C:\\my.cmd" "{_CUT[0]}\nb""',
]


@pytest.mark.parametrize(
    ("command_line", "arguments"),
    [
        (_implicit('wi "a b\nc" --last'), ["wi", "a b"]),
        (_implicit('wi "a b\n"'), ["wi", "a b"]),
        (_implicit("wi 100%OS% tail"), ["wi", "100Windows_NT", "tail"]),
        (_implicit("wi %OS% > out.txt"), ["wi", "Windows_NT"]),
        (_implicit("wi x^2"), ["wi", "x2"]),
        (_implicit('wi "say "x" y"'), _CUT),
        (_implicit('wi {"a":1}'), _CUT),
        (_implicit(r'wi "c:\a b\" end'), _CUT),
        (_implicit("wi R&D"), _CUT),
        (_implicit("wi a>out"), _CUT),
        (_implicit('wi list & "a\nb"'), ["wi", "list"]),
        (_implicit("wi 100&whoami"), _CUT),
        (_implicit("wi R& tail"), _CUT),
        (_implicit("wi &x tail"), _CUT),
        (_implicit("wi <tag>"), _CUT),
        (_implicit("wi x> tail"), _CUT),
        (_implicit("wi >x"), _CUT),
        (_implicit("wi list > out.txt R&D"), _CUT),
        (_implicit(r'wi "say \"a & b\" c"'), _CUT),
        *((line, _CUT) for line in _CUT_BY_CMD),
    ],
)
def test_changed_or_ambiguous_arguments_are_refused(command_line: str, arguments: list[str]) -> None:
    with pytest.raises(ActionableError) as caught:
        batch_arguments.check_cmd_line(arguments, command_line, batch=True)
    assert "--note-file" in caught.value.next_action
    assert isinstance(caught.value, batch_arguments.WrappedCommandError) is command_line.startswith(f'{_CMD} /c ""{_ATK}"')


@pytest.mark.parametrize("command_line", _CUT_BY_CMD)
def test_executable_is_refused_when_cmd_cut_the_line(command_line: str) -> None:
    environment = {"AGENT_TOOLKIT_COMMAND_LINE": "atk  wi", "AGENT_TOOLKIT_BATCH_COMMAND_LINE": command_line}
    assert batch_arguments.refuse_changed(_CUT, environment) == 2
    assert not environment


_EXE = r'"C:\Users\a b\bin\atk.exe"'


@pytest.mark.parametrize(
    ("own_line", "status"),
    [
        (_EXE, None),
        (f'{_EXE} wi "a b\nc" 100%OS% R&D a|hostname <tag> a>x x^2', None),
        (rf'{_EXE} wi "q \"x\" y" "" "c:\a b\\" c:\d\ {{\"a\":1}}', None),
        ('atk wi --note="a b"', None),
        (f'{_EXE} wi "say "x" y"', 2),
        (f'{_EXE} wi {{"a":1}}', 2),
        (rf'{_EXE} wi "c:\a b\" end', 2),
    ],
)
def test_executable_is_refused_only_for_an_ambiguous_quote(own_line: str, status: int | None) -> None:
    # `for /f`などは、Windowsの置き換えと同じ形のcmd.exeから起動する。 pyfltr: allow-comment(外部制約)
    environment = {"AGENT_TOOLKIT_COMMAND_LINE": own_line, "AGENT_TOOLKIT_BATCH_COMMAND_LINE": f"{_CMD} /c atk wi %OS%"}
    assert batch_arguments.refuse_changed(_CUT, environment) == status


def _shells() -> list[str]:
    return ["powershell.exe", "pwsh.exe"] if os.name == "nt" else ["pwsh"]


@pytest.fixture(name="plugin")
def _plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugin root"
    (root / "scripts").mkdir(parents=True)
    source = Path(batch_arguments.__file__).resolve().parents[2]
    for name in ("atk.cmd", "atk.ps1"):
        shutil.copyfile(source / "scripts" / name, root / "scripts" / name)
    (root / "scripts/launch.py").write_text(
        f"import json, os, sys\nsys.path.insert(0, {str(source)!r})\n"
        "from agent_toolkit._common import batch_arguments\n"
        "arguments = sys.argv[3:]\n"
        "status = batch_arguments.refuse_changed(arguments, os.environ)\n"
        "if status is not None: raise SystemExit(status)\n"
        "stdin = sys.stdin.buffer.read().decode() if '--stdin' in arguments else None\n"
        "print('診断', file=sys.stderr)\n"
        "print(json.dumps([arguments, stdin]))\nraise SystemExit(7)\n",
        encoding="utf-8",
    )
    if os.name != "nt":
        uv = shutil.which("uv", path=build_host_environ()["PATH"])
        assert uv is not None
        launcher = tmp_path / "uv.exe"
        launcher.write_text(
            f'#!{sys.executable}\nimport os, sys\ni = sys.argv.index("python")\n'
            "os.execv(sys.executable, [sys.executable, *sys.argv[i + 1:]])\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    return root


def _run(shell: str, script: str, cwd: Path) -> tuple[int, list[str]]:
    if shutil.which(shell) is None:
        pytest.skip(f"{shell}が必要")
    path = cwd / "invoke.ps1"
    path.write_text(script + "\nexit $LASTEXITCODE\n", encoding="utf-8-sig", newline="\n")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return result.returncode, result.stdout.decode("utf-8", errors="replace").splitlines()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="cmd.exeが引数を読み替える動作を確かめる")
@pytest.mark.parametrize("shell", _shells(), ids=lambda shell: shell.removesuffix(".exe"))
def test_batch_entry_never_runs_with_a_value_changed_by_cmd(plugin: Path, tmp_path: Path, shell: str) -> None:
    atk = f"{plugin}\\scripts\\atk.cmd"
    long = "x" * 7000
    status, lines = _run(shell, f"& '{atk}' wi 'a b' '!a!' '日本語' {long} --last", tmp_path)
    assert (status, json.loads(lines[-1])) == (7, [["wi", "a b", "!a!", "日本語", long, "--last"], None])
    for value in ("1行目\n2行目", "a b\n", "100%OS%", "x^2", "100&hostname"):
        assert _run(shell, f"& '{atk}' wi '{value}' --last", tmp_path) == (2, []), value


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="cmd.exeが命令を分ける動作を確かめる")
def test_batch_entry_never_runs_with_a_cut_value_and_leaves_cmd_syntax_alone(plugin: Path, tmp_path: Path) -> None:
    atk = f"{plugin}\\scripts\\atk.cmd"
    for value in ('say "x & hostname & rem " y', '{"prompt": "a & echo RAN & rem "}', 'say "x" y'):
        assert _run("powershell.exe", f"& '{atk}' wi '{value}'", tmp_path) == (2, [])
    _assert_cmd_syntax(atk, tmp_path)


def _assert_cmd_syntax(atk: str, cwd: Path) -> None:
    for command in (f'cmd /c "`"{atk}`" wi \'a`nb\' --last"', f'cmd /c "cd . && `"{atk}`" wi a`nb"'):
        assert _run("powershell.exe", command, cwd) == (2, [])
    status, lines = _run("powershell.exe", f'cmd /c "`"{atk}`" wi list > out.txt & echo next"', cwd)
    assert (status, lines) == (0, ["next"])
    assert json.loads((cwd / "out.txt").read_text(encoding="utf-8")) == [["wi", "list"], None]


@pytest.fixture(name="atk_exe")
def _atk_exe(plugin: Path) -> str:
    entry = plugin / "scripts" / "atk.exe"
    shutil.copyfile(os.environ["ATK_LAUNCHER_BINARY"], entry)
    return str(entry)


_needs_executable = pytest.mark.skipif(
    os.name != "nt" or "ATK_LAUNCHER_BINARY" not in os.environ, reason="ビルドしたatk-launcher.exeが要る"
)


@pytest.mark.windows
@_needs_executable
@pytest.mark.parametrize("shell", _shells(), ids=lambda shell: shell.removesuffix(".exe"))
def test_executable_receives_every_value_given_by_powershell(atk_exe: str, tmp_path: Path, shell: str) -> None:
    values = ["1行目 100%OS%\n2行目", "a\nb\n", "R&D", "a|hostname", "<tag>", "a>x", "&", "!a!", "x^2", "c:\\d\\", "x" * 7000]
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    script = f"& '{atk_exe}' wi {' '.join(f"'{value}'" for value in values)} --last"
    status, lines = _run(shell, script, cwd)
    assert (status, json.loads(lines[-1])) == (7, [["wi", *values, "--last"], None])
    assert [path.name for path in cwd.iterdir()] == ["invoke.ps1"]


@pytest.mark.windows
@_needs_executable
def test_executable_never_runs_with_a_cut_or_ambiguous_value(atk_exe: str, tmp_path: Path) -> None:
    for value in ('say "x & hostname & rem " y', '{"prompt": "a & echo RAN & rem "}', 'say "x" y', 'a"b'):
        assert _run("powershell.exe", f"& '{atk_exe}' wi '{value}'", tmp_path) == (2, []), value
    _assert_cmd_syntax(atk_exe, tmp_path)
    arguments = ["wi", 'say "x" y', "", "a b\\", "a&b"]
    result = subprocess.run([atk_exe, *arguments], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=60)
    assert (result.returncode, json.loads(result.stdout)) == (7, [arguments, None])


@pytest.mark.linux_vm
@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt" and not shutil.which("pwsh"), reason="PowerShellが必要")
@pytest.mark.parametrize("shell", _shells(), ids=lambda shell: shell.removesuffix(".exe"))
def test_powershell_entry_keeps_values_piped_input_and_output_after_a_diagnostic(
    plugin: Path, tmp_path: Path, shell: str
) -> None:
    value = "'1行目 100%OS% \"q\" a&b\n2行目'"
    entry = f"'日本語','2行目' | & '{plugin}/scripts/atk.ps1' --stdin {value} 2>&1"
    # UTF-8のコンソールの5.1は、パイプの先頭へBOMを足す。端末の設定によらず、その条件で確かめる。
    # pyfltr: allow-comment(外部制約)
    console = "[Console]::InputEncoding = [Text.Encoding]::UTF8"
    status, lines = _run(shell, f"{console}\n$before = $OutputEncoding\n{entry}\n$before -eq $OutputEncoding", tmp_path)
    arguments, stdin = json.loads(next(line for line in lines if line.startswith("[[")))
    assert status == 7
    assert arguments == ["--stdin", '1行目 100%OS% "q" a&b\n2行目']
    assert stdin.splitlines() == ["日本語", "2行目"]
    assert lines[-1] == "True"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Linuxのpwshは、実行できないファイルを例外にせずxdg-openへ渡す")
@pytest.mark.parametrize("shell", _shells(), ids=lambda shell: shell.removesuffix(".exe"))
def test_powershell_entry_fails_when_the_launcher_cannot_start(plugin: Path, tmp_path: Path, shell: str) -> None:
    entry = f"& '{plugin}/scripts/atk.ps1' wi"
    launcher = tmp_path / "home/.local/bin/atk-launcher.exe"
    missing = f"New-Item -Force -Path '{launcher}' -Value broken | Out-Null\n$LASTEXITCODE = 0\n{entry} 2>&1 | Out-Null"
    assert _run(shell, missing, tmp_path)[0] == 1
