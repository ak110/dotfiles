"""POSIXでは親を失った子がinitへ付け替わり、どの列挙方式でも起点から辿れない（`process_tree`の保証境界）。
pyfltr: allow-comment(外部制約)
"""

import contextlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from typing import Any

import psutil

from agent_toolkit._common import process_identity, process_scan, process_tree
from agent_toolkit._testing import helpers

_SCRIPT = r"""
import os, pathlib, runpy, subprocess, sys, time

role, directory = sys.argv[1], pathlib.Path(sys.argv[2])

def hold():
    deadline = time.monotonic() + 120
    while not (directory / (role + ".release")).exists():
        assert time.monotonic() < deadline, "解放指示が届かない"
        time.sleep(0.01)

def launch(child_role):
    # 起動元の標準入出力（App Serverのpipeなど）を引き継がせず、起動の失敗は診断ファイルへ残す。
    with open(directory / (child_role + ".err"), "ab") as error:
        subprocess.Popen(
            [sys.executable, __file__, child_role, str(directory)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=error,
        )

if role == "holder":
    with open(directory / "held" / "held.txt", "w", encoding="utf-8"):
        # PIDと起動時刻を一時ファイルへ書いてから置き換え、読み手が書きかけの内容を読まないようにする。
        import psutil
        from agent_toolkit._common import process_identity
        record = directory / "holder.pid.tmp"
        observed = process_identity.ProcessIdentity.capture(psutil.Process())
        record.write_text(f"{observed.pid} {observed.create_time} {observed.start_id or '-'}", encoding="utf-8")
        os.replace(record, directory / "holder.pid")
        hold()
    sys.exit(0)
if role == "spawner":
    # holderと同じく、一時ファイルへ書いてから置き換えて書きかけを読ませない。
    (directory / "spawner.pid.tmp").write_text(str(os.getpid()), encoding="utf-8")
    os.replace(directory / "spawner.pid.tmp", directory / "spawner.pid")
    while not (directory / "trigger").exists():
        time.sleep(0.01)
    launch("holder")
    while not (directory / "holder.pid").exists():
        time.sleep(0.01)
    if os.name == "nt":
        # snapshotと親の終了を別の同期点にする試験だけが、このgateを作る。
        while (directory / "retain-spawner").exists() and not (directory / "exit-spawner").exists():
            time.sleep(0.01)
        sys.exit(0)
    hold()
    sys.exit(0)
# role == "cli": spawnerを起動し、残りの引数があればそのスクリプトを本来の処理として実行する。
launch("spawner")
if len(sys.argv) > 3:
    sys.argv = sys.argv[3:]
    runpy.run_path(sys.argv[0], run_name="__main__")
else:
    hold()
"""

READY_TIMEOUT_SECONDS = 30.0


def held_source(release: pathlib.Path) -> str:
    return (
        "import pathlib,time; "
        f"release=pathlib.Path({str(release)!r}); "
        "release.with_suffix('.ready').touch(); deadline=time.monotonic()+120; "
        "exec('while not release.exists():\\n assert time.monotonic()<deadline\\n time.sleep(0.01)')"
    )


@contextlib.contextmanager
def held_process(directory: pathlib.Path, *extra: str, **kwargs: Any) -> Generator[subprocess.Popen]:
    with tempfile.TemporaryDirectory(dir=directory, prefix="held-") as temporary:
        release = pathlib.Path(temporary) / "child.release"
        with process_tree.process_scope([sys.executable, "-c", held_source(release), *extra], **kwargs) as process:
            try:
                deadline = time.monotonic() + READY_TIMEOUT_SECONDS
                while not release.with_suffix(".ready").exists():
                    assert process.poll() is None and time.monotonic() < deadline, "子が準備へ到達しない"
                    time.sleep(0.01)
                yield process
            finally:
                release.touch()


def prepare(directory: pathlib.Path) -> pathlib.Path:
    (directory / "held").mkdir(parents=True, exist_ok=True)
    script = directory / "late_descendant_cli.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    return script


def cli_command(directory: pathlib.Path, *inner: str) -> list[str]:
    return [sys.executable, str(prepare(directory)), "cli", str(directory), *inner]


def wait_spawner(directory: pathlib.Path) -> None:
    _wait_file(directory / "spawner.pid", "spawnerの起動を確認できませんでした", directory / "spawner.err")


def arm(
    directory: pathlib.Path, setattr_: Callable[[Any, str, Any], None], *, thread_name: str | None = None
) -> threading.Event:
    original = process_scan.scan_descendants
    fired = threading.Event()

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        if not fired.is_set() and (thread_name is None or threading.current_thread().name == thread_name):
            fired.set()
            spawner = int((directory / "spawner.pid").read_text(encoding="utf-8"))
            roots = [parent.pid for parent in args[0]]
            observation = {
                "thread": threading.current_thread().name,
                "roots": roots,
                "spawner_pid": spawner,
                "spawner_alive": psutil.pid_exists(spawner),
                "found": [process.pid for process in result],
            }
            (directory / "trigger-observation.json").write_text(json.dumps(observation), encoding="utf-8")
            trigger(directory)
        return result

    setattr_(process_scan, "scan_descendants", wrapper)
    return fired


def trigger(directory: pathlib.Path) -> None:
    (directory / "trigger").touch()
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while helpers.read_published(directory / "holder.pid") is None and time.monotonic() < deadline:
        time.sleep(0.01)


def assert_released(directory: pathlib.Path) -> None:
    holder_file = directory / "holder.pid"
    observation = directory / "trigger-observation.json"
    detail = observation.read_text(encoding="utf-8") if observation.exists() else "同期点の観測なし"
    print(f"late_descendant: trigger={detail}")
    assert holder_file.exists(), "終了処理の最初の列挙の後にholderが起動しませんでした"
    pid_text, created_text, start_id = holder_file.read_text(encoding="utf-8").split()
    holder, created = int(pid_text), float(created_text)
    while _holds(holder, created, start_id):
        time.sleep(0.05)
    released = not _holds(holder, created, start_id)
    print(f"late_descendant: holder pid={holder} created_at={created} released={released}")
    try:
        assert released, f"列挙の後に起動したholder（pid {holder}、起動時刻 {created}）が残っています: {detail}"
        shutil.rmtree(directory / "held")
    finally:
        if _holds(holder, created, start_id):
            psutil.Process(holder).kill()


def _holds(pid: int, created: float, start_id: str) -> bool:
    try:
        process = psutil.Process(pid)
        return process_identity.matches(process, created, None if start_id == "-" else start_id) and process.status() not in (
            psutil.STATUS_ZOMBIE,
            psutil.STATUS_DEAD,
        )
    except psutil.Error, OSError:
        return False


def _wait_file(path: pathlib.Path, message: str, diagnostics: pathlib.Path) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while helpers.read_published(path) is None:
        if time.monotonic() >= deadline:
            detail = "（診断ファイルなし）"
            if diagnostics.exists():
                detail = diagnostics.read_text(encoding="utf-8", errors="replace")
            raise AssertionError(f"{message}: {detail}")
        time.sleep(0.01)
