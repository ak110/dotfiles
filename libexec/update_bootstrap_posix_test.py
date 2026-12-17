"""起動前準備だけを専用端末で実行し、キャッシュ待ちの中断と期限を区別する。"""

import contextlib
import os
import pathlib
import shutil
import subprocess
import sys
import time

import psutil
import pytest

_BOOTSTRAP = pathlib.Path(__file__).with_name("update_bootstrap.sh")
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linuxの制御端末とflockを使う")


def _write_tools(tmp_path: pathlib.Path, stage: str) -> None:
    """実uvとネットワークを使わず、対象の子と孫だけをテストのロックで待たせる。"""
    uv = tmp_path / "fake-uv"
    uv.write_text(
        f"""#!{sys.executable}
import fcntl, os, pathlib, signal, sys
command = ' '.join(sys.argv[1:]).removesuffix(' 3.15').removesuffix(' --no-cache')
if sys.argv[1:3] == ['python', 'list']:
    if '--only-downloads' in sys.argv:
        print('cpython-3.15.4-linux-x86_64-gnu    <download available>')
    sys.exit(0)
if pathlib.Path(sys.argv[0]).name == 'curl':
    command = 'uv installer'
with open('calls', 'a') as stream:
    print(command, file=stream)
if command == 'python find' and os.environ['STAGE'] == 'python install':
    sys.exit(2)
if command == os.environ['STAGE']:
    if 'FAILURE' in os.environ:
        sys.exit(int(os.environ['FAILURE']))
    def stopped(signum, _frame):
        with open('signal', 'ab', buffering=0) as log:
            log.write(signal.Signals(signum).name.encode() + b'\\n')
        if not os.environ.get('STUBBORN'):
            sys.exit(0)
    signal.signal(signal.SIGINT, stopped)
    signal.signal(signal.SIGTERM, stopped)
    with open('lock', 'rb') as lock:
        pathlib.Path('child').write_text(str(os.getpid()))
        if os.fork() == 0:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            pathlib.Path('grandchild').write_text(str(os.getpid()))
            fcntl.flock(lock, fcntl.LOCK_SH)
            os._exit(0)
        os.wait()
if command == 'uv installer':
    print('ln -s "$PWD/fake-uv" "$UV_INSTALL_DIR/uv"')
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    (tmp_path / "curl").symlink_to(uv)
    if stage != "uv installer":
        (tmp_path / "uv").symlink_to(uv)
    real_timeout = shutil.which("timeout")
    assert real_timeout
    timer = tmp_path / "timeout"
    timer.write_text(
        "#!/bin/bash\nargs=()\nfor arg do\n"
        "  case $arg in 60|300|900) arg=$LIMIT;; --kill-after=10) arg=--kill-after=.2;; esac\n"
        '  args+=("$arg")\ndone\n'
        f'exec "{real_timeout}" "${{args[@]}}"\n',
        encoding="utf-8",
    )
    timer.chmod(0o755)


@pytest.mark.parametrize(
    ("candidate", "installed", "install", "failure"),
    [
        ("3.15.9", "3.15.9", False, 0),
        ("3.15.9", "3.15.10", False, 0),
        ("3.15.10", "3.15.9", True, 0),
        ("3.15.10", "3.15.9", True, 17),
        ("unknown", "3.15.9", False, 1),
        ("3.15.10\ncpython-3.15.11", "3.15.9", False, 1),
        ("3.15.10", "unavailable", False, 19),
    ],
)
def test_update_preserves_installed_python(
    tmp_path: pathlib.Path, candidate: str, installed: str, install: bool, failure: int
) -> None:
    """更新段は既存版を指定せず、一覧の照会や並置の失敗も既存版の検索へつなぐ。"""
    uv = tmp_path / "uv"
    uv.write_text(
        r"""#!/usr/bin/env bash
case "$*" in
    "self update") ;;
    "python list "*--only-downloads) echo "cpython-$CANDIDATE-linux-x86_64-gnu    <download available>" ;;
    "python list "*--only-installed)
        [[ "$INSTALLED" != unavailable ]] || exit 19
        echo "cpython-3.15.1-linux-x86_64-gnu    /old/python"
        echo "cpython-$INSTALLED-linux-x86_64-gnu    /active/python"
        ;;
    "python install "*) echo "$*" > install; exit "$FAILURE" ;;
    "python find "*) echo /active/python ;;
    *) exit 42 ;;
esac
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" "$2"; echo "$python_path"; echo "$UPDATE_DOTFILES_BOOTSTRAP_FAILURES"',
            "bash",
            str(_BOOTSTRAP),
            str(uv),
        ],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "CANDIDATE": candidate,
            "INSTALLED": installed,
            "FAILURE": str(failure),
        },
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    assert result.stdout.splitlines()[0] == "/active/python"
    assert result.stdout.splitlines()[1].split("\t")[0] == (f"管理Pythonの更新: exit={failure}" if failure else "")
    request = tmp_path / "install"
    if install:
        assert request.read_text().strip() == f"python install cpython-{candidate}"
    else:
        assert not request.exists()


def test_deferred_log_is_announced_once_if_bootstrap_cannot_start_runtime(tmp_path: pathlib.Path) -> None:
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  "python list "*) [[ "$*" != *--only-downloads ]] || echo cpython-3.15.4-linux-x86_64-gnu; exit 0;;\n'
        '  "python install cpython-3.15.4") echo "error: fixture-upgrade"; exit 17;;\n'
        '  "python "*) echo "error: fixture-bootstrap"; exit 19;;\n'
        "esac\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", 'source "$1" "$2"', "bash", str(_BOOTSTRAP), str(uv)],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    log = tmp_path / ".local/state/agent-toolkit/uv-管理Pythonの更新-failed.log"
    assert result.returncode == 19
    assert result.stderr.count(f"詳細: {log}") == 1
    assert "error: fixture-upgrade" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("stage", "label", "expected"),
    [
        ("uv installer", "uvの導入", 130),
        ("self update", "uvの自己更新", 130),
        ("python install cpython-3.15.4", "管理Pythonの更新", 130),
        ("python find", "管理Pythonの検索", 130),
        ("python install", "管理Pythonの導入", 130),
        ("python install cpython-3.15.4", "管理Pythonの更新", 0),
        ("self update", "uvの自己更新", 0),
        ("python install", "管理Pythonの導入", 124),
    ],
)
def test_locked_bootstrap(tmp_path: pathlib.Path, stage: str, label: str, expected: int) -> None:
    """ロック保持者と無関係な子は残し、中断だけが再試行・後続処理を止める。"""
    import fcntl  # noqa: PLC0415
    import pty  # noqa: PLC0415

    interrupt = expected == 130
    _write_tools(tmp_path, stage)
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "STAGE": stage,
        "STUBBORN": "1" if stage == "self update" else "",
        "LIMIT": "30" if interrupt else "1",
    }
    command = ["bash", "-c", 'source "$1" "$2"; echo later > later', "bash", str(_BOOTSTRAP), str(tmp_path / "uv")]
    master, slave = pty.openpty()
    with (
        os.fdopen(master, "wb", buffering=0) as terminal,
        os.fdopen(slave, "rb", buffering=0) as tty,
        (tmp_path / "lock").open("wb") as holder,
        (tmp_path / "output").open("wb") as output,
        subprocess.Popen(["sleep", "30"], env=env, start_new_session=True) as unrelated,
    ):
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            with subprocess.Popen(
                ["setsid", "--ctty", *command], cwd=tmp_path, env=env, stdin=tty, stdout=output, stderr=output
            ) as process:
                try:
                    deadline = time.monotonic() + 5
                    ready = tmp_path / "grandchild"
                    while not ready.exists() or not ready.stat().st_size:
                        assert process.poll() is None and time.monotonic() < deadline
                        time.sleep(0.01)
                    progress = (tmp_path / "output").read_text().splitlines()[-1]
                    assert label in progress and "Ctrl+C" in progress
                    if stage in {"python install cpython-3.15.4", "python install"}:
                        assert "uvキャッシュの整理中は待つ場合があります" in progress
                    if interrupt:
                        terminal.write(b"\x03")
                    assert process.wait(timeout=5) == expected
                    assert (tmp_path / "later").exists() is (expected == 0)
                    calls = (tmp_path / "calls").read_text().splitlines()
                    if interrupt:
                        assert calls[-1] == stage and calls.count(stage) == 1
                    elif stage == "python install":
                        assert calls[-2:] == [stage, stage]
                    elif stage == "python install cpython-3.15.4":
                        assert "exit=124" in (tmp_path / "output").read_text()
                    for name in ("child", "grandchild"):
                        pid = int((tmp_path / name).read_text())
                        deadline = time.monotonic() + 1
                        with contextlib.suppress(psutil.NoSuchProcess):
                            descendant = psutil.Process(pid)
                            while descendant.status() != psutil.STATUS_ZOMBIE:
                                assert time.monotonic() < deadline, name
                                time.sleep(0.01)
                    if stage in {"python install cpython-3.15.4", "python find", "python install"}:
                        assert ("SIGINT" if interrupt else "SIGTERM") in (tmp_path / "signal").read_text().splitlines()
                    assert unrelated.poll() is None
                    with (tmp_path / "lock").open("rb") as probe, pytest.raises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                finally:
                    fcntl.flock(holder, fcntl.LOCK_UN)
        finally:
            unrelated.terminate()
    # 同じロックの解放後は中断なしで本体への分岐まで戻れる。
    (tmp_path / "later").unlink(missing_ok=True)
    env["STAGE"] = "python install cpython-3.15.4"
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=False, timeout=5)
    assert result.returncode == 0 and (tmp_path / "later").exists(), result.stderr


@pytest.mark.parametrize(("stage", "expected"), [("python install cpython-3.15.4", 0), ("python install", 17)])
def test_ordinary_failure(tmp_path: pathlib.Path, stage: str, expected: int) -> None:
    """通常失敗は更新なら記録して続行し、必須の導入なら再試行して終了値を返す。"""
    _write_tools(tmp_path, stage)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" "$2"; printf "%s" "$UPDATE_DOTFILES_BOOTSTRAP_FAILURES"',
            "bash",
            str(_BOOTSTRAP),
            str(tmp_path / "uv"),
        ],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin", "STAGE": stage, "FAILURE": "17", "LIMIT": "5"},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=5,
    )
    assert result.returncode == expected, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    if expected == 0:
        assert calls[-1] == "python find"
        assert "管理Pythonの更新: exit=17" in result.stdout
    else:
        assert calls[-2:] == [stage, stage]
