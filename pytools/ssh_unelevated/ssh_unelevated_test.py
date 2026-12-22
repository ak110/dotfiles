"""ssh_unelevatedの試験。

予定タスクを使う接続先の処理はWindowsでしか動かないため、ここでは結果の解釈と、pwshで動かせる部分
（sshの起動部から`remote.ps1`へ引数が届くこと、本文が届かない場合に起動部が上限で終わること、
`runner.ps1`が出力と終了コードを残すこと、予定タスクのジョブの外でスクリプトを起動できない場合に理由を残すこと）を確かめる。
"""

import base64
import codecs
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import psutil
import pytest

from pytools.ssh_unelevated import _cli

pytestmark = pytest.mark.usefixtures("own_process_tree")

_RUN_ID = "0123456789abcdef"
_requires_pwsh = pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未導入")


def test_existing_control_path_changes_only_ssh_transport(tmp_path: pathlib.Path) -> None:
    existing = _cli.build_ssh_command("peer")
    socket = tmp_path / "socket%1"
    shared = _cli.build_ssh_command("peer", control_path=socket)
    assert shared[1:7] == ["-S", str(socket).replace("%", "%%"), "-o", "ControlMaster=no", "-o", "ProxyCommand=false"]
    assert [shared[0], *shared[7:]] == existing


@pytest.mark.skipif(not hasattr(os, "WNOWAIT"), reason="waitidのWNOWAITが必要")
@pytest.mark.parametrize(("exit_code", "inherit"), [(0, False), (23, False), (0, True)])
def test_posix_reclaims_helpers_after_ssh_exits(exit_code: int, inherit: bool) -> None:
    helper_stream = "None" if inherit else "subprocess.DEVNULL"
    fake_ssh = (
        "import subprocess, sys;"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        f"stdout={helper_stream}, stderr={helper_stream});"
        "print(p.pid, flush=True);"
        f"sys.exit({exit_code})"
    )
    with _cli.process_scope(
        [sys.executable, "-c", fake_ssh],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        started = time.monotonic()
        stdout, _ = _cli._communicate_posix(process, b"", 30)
        assert time.monotonic() - started < 30
        assert process.returncode == exit_code
        pid = int(stdout)
        deadline = time.monotonic() + 3
        while psutil.pid_exists(pid):
            try:
                if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.NoSuchProcess:
                break
            if time.monotonic() >= deadline:
                pytest.fail("sshの補助プロセスが残った")
            time.sleep(0.02)


@pytest.mark.skipif(not hasattr(os, "WNOWAIT"), reason="waitidのWNOWAITが必要")
def test_posix_drains_large_output_while_sending_input() -> None:
    size = 1024 * 1024
    fake_ssh = (
        "import sys;"
        f"sys.stdout.buffer.write(b'o' * {size});"
        f"sys.stderr.buffer.write(b'e' * {size});"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())"
    )
    with _cli.process_scope(
        [sys.executable, "-c", fake_ssh],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        stdout, stderr = _cli._communicate_posix(process, b"i" * size, 15)
        assert process.returncode == 0
    assert stdout == b"o" * size + b"i" * size
    assert stderr == b"e" * size


def _remote_stdout(output: bytes, result: dict[str, object], run_id: str = _RUN_ID) -> bytes:
    return output + f"\nSSH_UNELEVATED_RESULT:{run_id} {json.dumps(result)}\n".encode()


@pytest.mark.parametrize(
    ("result", "exit_code", "diagnostic_parts"),
    [
        ({"status": "completed", "exit_code": 0}, 0, None),
        ({"status": "completed", "exit_code": 7}, 7, None),
        ({"status": "completed", "exit_code": 3221225786}, 1, ["3221225786"]),
        ({"status": "timeout"}, 124, ["60秒"]),
        ({"status": "not_logged_on", "user": "STHENO\\ms"}, 125, ["stheno", "STHENO\\ms", "ログオン"]),
        ({"status": "not_started", "task_result": 0x41303}, 125, ["開始しなかった", "0x00041303"]),
        ({"status": "no_result", "task_result": 0x800710E0}, 125, ["残さずに終わった", "0x800710E0"]),
        ({"status": "error", "message": "Access is denied."}, 125, ["Access is denied."]),
    ],
)
def test_interpret_maps_remote_status(result: dict[str, object], exit_code: int, diagnostic_parts: list[str] | None) -> None:
    """接続先の状態ごとに終了コードを決め、スクリプトの出力はLFの改行で返す。"""
    outcome = _cli.interpret(_remote_stdout("日本語\r\n".encode(), result), 0, run_id=_RUN_ID, host="stheno", timeout=60)
    assert outcome.exit_code == exit_code
    assert outcome.output == "日本語\n"
    if diagnostic_parts is None:
        assert outcome.diagnostic is None
    else:
        assert outcome.diagnostic is not None
        assert all(part in outcome.diagnostic for part in diagnostic_parts), outcome.diagnostic


def test_interpret_keeps_result_lines_of_other_runs_in_output() -> None:
    nested = _remote_stdout(b"inner", {"status": "completed", "exit_code": 5}, run_id="ffffffffffffffff")
    outcome = _cli.interpret(
        _remote_stdout(nested, {"status": "completed", "exit_code": 0}), 0, run_id=_RUN_ID, host="stheno", timeout=60
    )
    assert outcome.exit_code == 0
    assert outcome.output == nested.decode()


@pytest.mark.parametrize(("returncode", "exit_code", "part"), [(255, 255, "接続できなかった"), (1, 125, "結果が返らなかった")])
def test_interpret_without_result_line(returncode: int, exit_code: int, part: str) -> None:
    """結果の行が無い場合は、sshの接続失敗とそれ以外を分け、届いた出力は残す。"""
    outcome = _cli.interpret(b"partial", returncode, run_id=_RUN_ID, host="stheno", timeout=60)
    assert outcome.exit_code == exit_code
    assert outcome.output == "partial"
    assert outcome.diagnostic is not None
    assert part in outcome.diagnostic


def test_main_rejects_non_positive_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["--timeout", "0", "stheno", "script.ps1"])
    assert excinfo.value.code == 2
    assert "1以上の秒数" in capsys.readouterr().err


def test_main_rejects_non_utf8_script(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = tmp_path / "script.ps1"
    script.write_bytes("日本語".encode("cp932"))
    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["stheno", str(script)])
    assert excinfo.value.code == 2
    assert "UTF-8" in capsys.readouterr().err


@_requires_pwsh
@pytest.mark.skipif(sys.platform == "win32", reason="偽のsshをPOSIXのシェルスクリプトで作る")
def test_main_delivers_large_script_to_remote(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """数十KBのスクリプトでも、起動部がremote.ps1を引数付きで実行し、その結果の行を読み取る。

    Linuxのpwshにはタスクスケジューラーへ接続するCOMが無いため、remote.ps1はその失敗を結果の行で返す。
    引数が届かない場合や起動部が本文を復元できない場合は、結果の行が無い失敗になる。
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ssh = bin_dir / "ssh"
    # 最後の引数（接続先で実行するコマンド行）を、Windowsのsshdの代わりにpwshで実行する。
    fake_ssh.write_text("#!/bin/sh\nfor command; do :; done\nexec pwsh ${command#powershell }\n", encoding="utf-8")
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    script = tmp_path / "large.ps1"
    script.write_text("\n".join(f"'{i}-日本語-''quote''-`tick-$notvar'" for i in range(3000)), encoding="utf-8")
    assert script.stat().st_size > 50_000

    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["--timeout", "30", "stheno", str(script)])

    stderr = capsys.readouterr().err
    assert excinfo.value.code == 125
    assert "sthenoでの準備か後始末に失敗した" in stderr
    assert "ComObject" in stderr


@_requires_pwsh
@pytest.mark.skipif(sys.platform == "win32", reason="偽のsshをshebangのPythonスクリプトで作る")
def test_main_reports_stdin_not_arriving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """標準入力の本文が届かない場合、接続先のPowerShellは上限で自ら終了し、診断付きの終了コード125を返す。

    偽のsshは、起動部のpwshの標準入力を開いたまま何も書かない。
    手元の上限（--timeoutとsshの余裕の和）より先に終わることで、接続先のプロセスが残らないことを確かめる。
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ssh = bin_dir / "ssh"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys\n"
        "process = subprocess.Popen(['pwsh', *sys.argv[-1].split()[1:]], stdin=subprocess.PIPE)\n"
        "sys.exit(process.wait())\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(_cli, "_STDIN_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(_cli, "_SSH_MARGIN_SECONDS", 60)
    script = tmp_path / "script.ps1"
    script.write_text("Write-Output 'script-ran'", encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["--timeout", "1", "stheno", str(script)])

    captured = capsys.readouterr()
    assert excinfo.value.code == 125
    assert "script-ran" not in captured.out
    assert "標準入力から本文を3秒以内に読み終えられなかった" in captured.err
    assert "結果が返らなかった" in captured.err


_SHELLS = [
    pytest.param("pwsh", marks=_requires_pwsh),
    pytest.param(
        "powershell",
        marks=[
            pytest.mark.windows,
            pytest.mark.skipif(
                sys.platform != "win32" or shutil.which("powershell") is None, reason="Windows PowerShellが必要"
            ),
        ],
    ),
]


def _run_runner(tmp_path: pathlib.Path, script: str, shell: str = "pwsh", stdin: int | None = None) -> tuple[str, str]:
    runner = tmp_path / "runner.ps1"
    runner.write_bytes(pathlib.Path(_cli.__file__).with_name("runner.ps1").read_bytes())
    (tmp_path / "script.ps1").write_bytes(codecs.BOM_UTF8 + script.encode("utf-8"))
    command = [shell, "-NoProfile", "-NonInteractive", "-File", str(runner), "-RunId", _RUN_ID]
    subprocess.run(command, check=True, timeout=60, stdin=stdin)
    output = (tmp_path / "output.txt").read_text(encoding="utf-8-sig")
    assert (tmp_path / "started.txt").read_text(encoding="ascii").strip() == _RUN_ID
    run_id, code = (tmp_path / "exit.txt").read_text(encoding="ascii").split()
    assert run_id == _RUN_ID
    return output, code


@pytest.mark.timeout(60)
@_requires_pwsh
@pytest.mark.parametrize(
    ("script", "expected_output", "expected_exit"),
    [
        ("Write-Output '日本語'\nexit 7", "日本語", "7"),
        ("Write-Output 'before'\nthrow '意図した失敗'", "意図した失敗", "1"),
        ("& (Get-Process -Id $PID).Path -NoProfile -Command 'exit 3'", "", "3"),
        # PowerShellの既定のとおり、エラーで止めず、未定義の変数も参照できる。
        ("Get-Item -LiteralPath '/nonexistent/path'\nWrite-Output \"after=$undefinedVariable.\"", "after=.", "0"),
    ],
)
def test_runner_records_output_and_exit_code(
    tmp_path: pathlib.Path, script: str, expected_output: str, expected_exit: str
) -> None:
    output, exit_code = _run_runner(tmp_path, script)
    assert expected_output in output
    assert exit_code == expected_exit


@pytest.mark.timeout(60)
@pytest.mark.parametrize("shell", _SHELLS)
def test_runner_gives_the_script_an_ended_standard_input(tmp_path: pathlib.Path, shell: str) -> None:
    """入力を待つプログラムは、runnerの標準入力が開いたままでも、空の入力の終わりを読んで終わる。  pyfltr: allow-comment"""
    reader = tmp_path / "reader.py"
    reader.write_text("import sys\nprint('read', repr(sys.stdin.buffer.read()))\n", encoding="utf-8")
    read_end, write_end = os.pipe()
    try:
        output, exit_code = _run_runner(tmp_path, f"& '{sys.executable}' '{reader}'", shell, stdin=read_end)
    finally:
        os.close(read_end)
        os.close(write_end)
    assert "read b''" in output
    assert exit_code == "0"


@pytest.mark.timeout(60)
@pytest.mark.parametrize("shell", _SHELLS)
def test_runner_keeps_stop_script_running_on_native_stderr(tmp_path: pathlib.Path, shell: str) -> None:
    """Stopのスクリプトが、リダイレクトを書かずに標準エラーへ出力する外部コマンドを呼んでも最後まで進む。  pyfltr: allow-comment

    runnerがスクリプトの出力をPowerShellのリダイレクトで受けると、Windows PowerShell 5.1では最初の1行で例外になる。
    """
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "& (Get-Process -Id $PID).Path -NoProfile -Command \"[Console]::Error.WriteLine('native-progress'); exit 0\"\n"
        "Write-Output 'after-native'"
    )
    output, exit_code = _run_runner(tmp_path, script, shell)
    assert "native-progress" in output
    assert "after-native" in output
    assert "NativeCommandError" not in output
    assert exit_code == "0"


@_requires_pwsh
def test_runner_reports_failure_to_leave_task_job(tmp_path: pathlib.Path) -> None:
    """ジョブの外で起動し直せない場合は、スクリプトを実行せずに理由を出力へ残し、終了コードを残さない。

    remote.ps1は終了コードが無いことを結果なし（終了コード125）として返し、出力の理由をユーザーへ見せる。
    Linuxのpwshにはプロセスを生成するWMIが無いため、起動し直しが失敗する。
    """
    runner = tmp_path / "runner.ps1"
    runner.write_bytes(pathlib.Path(_cli.__file__).with_name("runner.ps1").read_bytes())
    (tmp_path / "script.ps1").write_bytes(codecs.BOM_UTF8 + b"Write-Output 'script-ran'")

    completed = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(runner), "-LeaveTaskJob", "-RunId", _RUN_ID],
        check=False,
        timeout=60,
    )

    assert completed.returncode == 1
    output = (tmp_path / "output.txt").read_text(encoding="utf-8-sig")
    assert "予定タスクのジョブの外でスクリプトを起動できなかった" in output
    assert "script-ran" not in output
    assert not (tmp_path / "exit.txt").exists()


@pytest.mark.parametrize("result_fragment", [b"", b'{"status":', b'{"status":"completed","exit_code":0}'])
def test_interpret_disconnect_after_start_reports_unknown(result_fragment: bytes) -> None:
    stdout = f"SSH_UNELEVATED_STARTED:{_RUN_ID}\n".encode()
    stdout += _remote_stdout(b"partial", {"status": "completed", "exit_code": 0}, run_id="ffffffffffffffff")
    if result_fragment:
        stdout += f"\nSSH_UNELEVATED_RESULT:{_RUN_ID} ".encode() + result_fragment
    outcome = _cli.interpret(stdout, 255, run_id=_RUN_ID, host="stheno", timeout=60)
    assert outcome.exit_code != 0
    assert outcome.diagnostic is not None and "実行結果は不明" in outcome.diagnostic
    assert "partial" in outcome.output


@_requires_pwsh
def test_cleanup_skips_owned_and_running_requests(tmp_path: pathlib.Path) -> None:
    remote_source = pathlib.Path(_cli.__file__).with_name("remote.ps1")
    test_script = tmp_path / "test-stale.ps1"
    test_script.write_text(
        r"""
param([string] $Remote, [string] $Parent)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$null = $tokens = $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Remote, [ref] $tokens, [ref] $errors)
if ($errors) { throw ($errors | Out-String) }
$definition = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Clear-StaleRun'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))
$namePattern = '^ssh-unelevated-(\d+)-[0-9a-f]+$'
$now = 2
$taskStateQueued = 2
$taskStateRunning = 4
function Get-ScheduledTask { param($TaskPath, $TaskName, $ErrorAction) }
function Get-RunTask([string] $Name) {
    if ($Name -eq 'ssh-unelevated-1-bbbb') { @{ State = 4 } }
}
function Get-RunProcessId([string] $Dir) {
    if ($Dir.EndsWith('cccc')) { 20 }
}
function Clear-OutputWriter([string] $Dir) {
    -not $Dir.EndsWith('ffff')
}
function Clear-Run([string] $Name) {
    if ($Name -eq 'ssh-unelevated-1-dddd') { throw 'cleanup raced' }
    Write-Output $Name
}
foreach ($id in 'aaaa', 'bbbb', 'cccc', 'dddd', 'eeee') {
    $dir = Join-Path $Parent "ssh-unelevated-1-$id"
    New-Item -ItemType Directory -Path $dir | Out-Null
    New-Item -ItemType File -Path (Join-Path $dir 'owner.lock') | Out-Null
}
# 0000は所有者のロックが無い残骸、ffffは切り離した常駐プロセスが出力を開いている残骸。
foreach ($id in '0000', 'ffff') {
    New-Item -ItemType Directory -Path (Join-Path $Parent "ssh-unelevated-1-$id") | Out-Null
}
$owner = [IO.File]::Open((Join-Path $Parent 'ssh-unelevated-1-aaaa/owner.lock'), 'Open', 'ReadWrite', 'None')
try {
    Clear-StaleRun $Parent
} finally {
    $owner.Dispose()
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(test_script), str(remote_source), str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.stdout.splitlines() == ["ssh-unelevated-1-0000", "ssh-unelevated-1-eeee"]
    assert "cleanup raced" in result.stderr


_STOP_WRITER_SCRIPT = r"""
param([string] $Remote, [string] $Dir)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$null = $tokens = $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Remote, [ref] $tokens, [ref] $errors)
foreach ($name in '$outputFileSource', 'Clear-OutputWriter') {
    $found = $ast.Find({
        param($node)
        ($node -is [System.Management.Automation.Language.AssignmentStatementAst] -and $node.Left.Extent.Text -eq $name) -or
        ($node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name)
    }, $false)
    . ([scriptblock]::Create($found.Extent.Text))
}
$sleep = '-NoProfile -Command Start-Sleep 50'
$starter = Join-Path $Dir 'starter.ps1'
Set-Content -LiteralPath $starter -Value @"
`$writer = Start-Process powershell '$sleep' -NoNewWindow -PassThru
`$daemon = Start-Process powershell '$sleep' -NoNewWindow -PassThru -RedirectStandardOutput '$Dir\daemon.txt' ``
    -RedirectStandardError '$Dir\daemon-error.txt'
Set-Content '$Dir\ids.txt' "`$(`$writer.Id) `$(`$daemon.Id)"
"@
cmd.exe /d /s /c "powershell -NoProfile -ExecutionPolicy Bypass -File `"$starter`" > `"$Dir\output.txt`" 2>&1"
$writer, $daemon = (Get-Content "$Dir\ids.txt").Split(' ')
$free = Clear-OutputWriter $Dir
$alive = { param($id) [bool](Get-Process -Id $id -ErrorAction SilentlyContinue) }
"free=$free writer=$(& $alive $writer) daemon=$(& $alive $daemon)"
Stop-Process -Id $daemon -Force
Wait-Process -Id $daemon -Timeout 10 -ErrorAction SilentlyContinue
"free=$(Clear-OutputWriter $Dir)"
"""


@pytest.mark.windows
@pytest.mark.timeout(120)
@pytest.mark.skipif(sys.platform != "win32" or shutil.which("powershell") is None, reason="Windows PowerShellが必要")
def test_leftover_output_writer_is_stopped_and_redirected_daemon_is_kept(tmp_path: pathlib.Path) -> None:
    """親が終わって残ったプロセスのうち、output.txtへ書くものだけを止める。  pyfltr: allow-comment

    出力を別へつないで切り離したプロセスも、引き継いだハンドルでoutput.txtを開いたままにする。
    """
    script = tmp_path / "test-writer.ps1"
    script.write_bytes(codecs.BOM_UTF8 + _STOP_WRITER_SCRIPT.encode("utf-8"))
    remote = pathlib.Path(_cli.__file__).with_name("remote.ps1")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        + ["-File", str(script), str(remote), str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert result.stdout.splitlines() == ["free=False writer=False daemon=True", "free=True"], result.stderr


def test_emit_request_prints_the_ssh_command_and_input_without_running_ssh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    script = tmp_path / "script.ps1"
    script.write_text("Write-Output 'x'", encoding="utf-8")
    monkeypatch.setattr(_cli, "process_scope", lambda *_args, **_kwargs: pytest.fail("sshを起動した"))
    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["--emit-request", "--timeout", "60", "stheno", str(script)])
    assert excinfo.value.code == 0
    request = json.loads(capsys.readouterr().out)
    assert request["command"] == _cli.build_ssh_command("stheno")[-1]
    assert request["limit"] == 60 + _cli._SSH_MARGIN_SECONDS
    assert request["stdin"].encode() == base64.b64encode(_cli.build_payload("Write-Output 'x'", request["run_id"], 60))


@pytest.mark.parametrize(
    ("relayed", "exit_code", "part"),
    [
        ({"returncode": 0, "timed_out": False}, 23, None),
        ({"returncode": 255, "timed_out": False, "stdout": ""}, 255, "接続できなかった"),
        ({"timed_out": True}, 124, "打ち切った"),
    ],
)
def test_interpret_result_matches_the_direct_ssh_outcome(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relayed: dict[str, object],
    exit_code: int,
    part: str | None,
) -> None:
    stdout = f"SSH_UNELEVATED_STARTED:{_RUN_ID}\n".encode() + _remote_stdout(b"out", {"status": "completed", "exit_code": 23})
    relayed = {"stdout": _cli._b64(stdout), "stderr": _cli._b64(b"ssh says\n"), **relayed}
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(json.dumps(relayed).encode())})())
    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["--interpret-result", _RUN_ID, "--timeout", "60", "stheno"])
    assert excinfo.value.code == exit_code
    captured = capsys.readouterr()
    assert "ssh says" in captured.err
    if part is None:
        assert captured.out == "out"
        assert "ssh-unelevated:" not in captured.err
    else:
        assert part in captured.err
