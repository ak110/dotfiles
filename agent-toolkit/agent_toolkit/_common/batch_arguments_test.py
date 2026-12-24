"""元の命令の形は、Windows PowerShell 5.1とPowerShell 7.7.1`%CMDCMDLINE%`の実物に合わせる。  pyfltr: allow-comment"""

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
    ("command_line", "expected"),
    [
        (_implicit('wi "a b\nc" 100%OS% !x! x^2 tail'), ["wi", "a b\nc", "100%OS%", "!x!", "x^2", "tail"]),
        (_implicit(r'"q \"x\" y" "" "c:\a b\\" c:\d\ "a & b"'), ['q "x" y', "", "c:\\a b\\", "c:\\d\\", "a & b"]),
        (f"{_CMD} /c atk.cmd wi a\nb", ["wi", "a\nb"]),
        (f'{_CMD} /c ""{_ATK}""', []),
        (f'{_CMD} /c ""{_ATK}" weekly run "', ["weekly", "run"]),
        (_implicit("wi list > out.txt"), _CUT),
        (_implicit("wi list 2>&1"), _CUT),
        (_implicit("wi list & echo x"), _CUT),
        (_implicit('wi list > "out 1.txt" 2>&1 --last && echo a&b'), _CUT),
        (_implicit("wi list 2>nul"), _CUT),
        (_implicit("wi list | more"), _CUT),
        (_implicit('wi "R&D" "<tag>" "a|b"'), ["wi", "R&D", "<tag>", "a|b"]),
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
def test_arguments_are_restored_only_when_windows_wrapped_the_launch(command_line: str, expected: list[str]) -> None:
    assert batch_arguments.recover(_CUT, command_line) == expected


@pytest.mark.parametrize(
    "command_line",
    [
        _implicit('wi "say "x" y"'),
        _implicit('wi {"a":1}'),
        _implicit(r'wi "c:\a b\" end'),
        _implicit("wi R&D"),
        _implicit("wi a>out"),
        _implicit('wi list & "a\nb"'),
        _implicit("wi 100&whoami"),
        _implicit("wi R& tail"),
        _implicit("wi &x tail"),
        _implicit("wi <tag>"),
        _implicit("wi x> tail"),
        _implicit("wi >x"),
        _implicit("wi list > out.txt R&D"),
        _implicit(r'wi "say \"a & b\" c"'),
        f'"{_CMD}" /d /c atk wi "a\nb"',
        f'"{_CMD}" /c "atk wi add \'a\nb\' --last"',
        f'{_CMD} /d /s /c "atk wi add "a\nb""',
        f'{_CMD} /c "atk wi add "a\nb""',
        f'{_CMD} /d /s /c "C:\\bin\\atk.cmd wi add "a\nb""',
        f'"{_CMD}" /d/r atk wi "a\nb"',
        f'"{_CMD}" /c "atk wi a\rb"',
        f'"{_CMD}" /c "atk wi "a\n""',
        f'"{_CMD}" /c "atk wi list\natk wi show"',
        f'"{_CMD}" /c "cd /d D:\\x && atk {" ".join(_CUT)}\nb"',
        f'"{_CMD}" /k "atk {" ".join(_CUT)}\nb"',
        f'"{_CMD}" /c "cd x & atk wi %OS% {_CUT[0]}\nb"',
        f'{_CMD} /c ""C:\\my.cmd" "{_CUT[0]}\nb""',
    ],
)
def test_ambiguous_or_cut_values_are_refused(command_line: str) -> None:
    with pytest.raises(ActionableError) as caught:
        batch_arguments.recover(_CUT, command_line)
    assert "--note-file" in caught.value.next_action
    # Windowsが置き換えた命令では、断る理由によらずcmd.exeごと終える。  # pyfltr: allow-comment
    assert isinstance(caught.value, batch_arguments.WrappedCommandError) is command_line.startswith(f'{_CMD} /c ""{_ATK}"')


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
        "arguments, line = sys.argv[3:], os.environ.get('AGENT_TOOLKIT_BATCH_COMMAND_LINE')\n"
        "try:\n    if line is not None: arguments = batch_arguments.recover(arguments, line)\n"
        "except batch_arguments.WrappedCommandError: raise SystemExit(batch_arguments.STOP_CMD)\n"
        "except ValueError: raise SystemExit(2)\n"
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
    # 導入済みのランチャーを使わず、環境で変わらない起動の経路だけを確かめる。  # pyfltr: allow-comment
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
def test_batch_entry_keeps_values_given_by_powershell(plugin: Path, tmp_path: Path, shell: str) -> None:
    long = "x" * 7000
    status, lines = _run(
        shell, f"& '{plugin}\\scripts\\atk.cmd' wi \"1行目 100%OS%`n2行目\" '!a!' 'x^2' {long} --last", tmp_path
    )
    assert (status, json.loads(lines[-1])) == (7, [["wi", "1行目 100%OS%\n2行目", "!a!", "x^2", long, "--last"], None])


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="cmd.exeが命令を分ける動作を確かめる")
def test_batch_entry_never_runs_with_a_cut_value_and_leaves_cmd_syntax_alone(plugin: Path, tmp_path: Path) -> None:
    atk = f"{plugin}\\scripts\\atk.cmd"
    # 値の`&`から後ろは実行されず、断ったことが終了コードで呼び出し元へ届く。  # pyfltr: allow-comment
    for value in ("100&hostname", 'say "x & hostname & rem " y', '{"prompt": "a & echo RAN & rem "}', 'say "x" y'):
        assert _run("powershell.exe", f"& '{atk}' wi '{value}'", tmp_path) == (2, [])
    for command in (f'cmd /c "`"{atk}`" wi \'a`nb\' --last"', f'cmd /c "cd . && `"{atk}`" wi a`nb"'):
        assert _run("powershell.exe", command, tmp_path) == (2, [])
    status, lines = _run("powershell.exe", f'cmd /c "`"{atk}`" wi list > out.txt & echo next"', tmp_path)
    assert (status, lines) == (0, ["next"])
    assert json.loads((tmp_path / "out.txt").read_text(encoding="utf-8")) == [["wi", "list"], None]


@pytest.mark.linux_vm
@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt" and not shutil.which("pwsh"), reason="PowerShellが必要")
@pytest.mark.parametrize("shell", _shells(), ids=lambda shell: shell.removesuffix(".exe"))
def test_powershell_entry_keeps_values_piped_input_and_output_after_a_diagnostic(
    plugin: Path, tmp_path: Path, shell: str
) -> None:
    value = "'1行目 100%OS% \"q\" a&b\n2行目'"
    entry = f"'日本語','2行目' | & '{plugin}/scripts/atk.ps1' --stdin {value} 2>&1"
    # UTF-8のコンソールの5.1は、パイプの先頭へBOMを足す。端末の設定によらず、その条件で確かめる。  # pyfltr: allow-comment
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
