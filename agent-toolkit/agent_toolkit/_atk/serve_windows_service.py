"""Windowsのタスクスケジューラから`pythonw.exe`で起動され、`atk serve`を画面なしで動かし続ける。

- `pythonw.exe`は画面を持たないため、`python.exe`の子を直接起こすと新しい画面が開く。
  画面に出ないコンソールを1つ作って子へ継がせ、子が起こす`git`や`ssh`の画面も出さない。
- `atk.exe`・`atk-launcher.exe`・`uv.exe`を通らない。
  通ると、常駐している間それらを置き換えられず、更新のたびに止めることになる。
- 起動のたびに公開中の配布物を選び直す。
- 異常終了では起動し直す。タスクスケジューラの再試行は、起動した後の異常終了を扱わない。
pyfltr: allow-comment(外部制約)
"""

import os
import pathlib
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._common import published_distribution, storage_locations
from agent_toolkit._common.next_action import ActionableError

_RETRY_SECONDS = (5.0, 15.0, 60.0)
_STABLE_SECONDS = 600.0
_CREATE_NO_WINDOW = 0x08000000


def launch_log() -> pathlib.Path:
    return service_state.directory() / "service-launch.log"


def _command(root: pathlib.Path) -> list[str]:
    python = pathlib.Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    return [str(python), str(root / "scripts" / "launch.py"), "--prepare-if-missing", "agent_toolkit/atk.py", "serve"]


def _environment() -> dict[str, str]:
    environment = dict(os.environ)
    environment[service_state.SERVICE_ENV] = "1"
    tools = str(storage_locations.process_home() / ".local" / "bin")
    environment["PATH"] = os.pathsep.join([tools, environment.get("PATH", "")])
    return environment


def _run_once(launched: pathlib.Path) -> int:
    root = published_distribution.serving_root(launched)
    with launch_log().open("wb") as log:
        return subprocess.run(
            _command(root),
            cwd=storage_locations.process_home(),
            env=_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            check=False,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).returncode


def run(launched: pathlib.Path) -> int:
    failures = 0
    while True:
        started = time.monotonic()
        code = _run_once(launched)
        if code == 0 or service_state.is_stopped():
            return 0
        failures = 0 if time.monotonic() - started >= _STABLE_SECONDS else failures + 1
        deadline = time.monotonic() + _RETRY_SECONDS[min(max(failures - 1, 0), len(_RETRY_SECONDS) - 1)]
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if service_state.is_stopped():
                return 0


def main(arguments: list[str]) -> int:
    if arguments:
        os.environ[storage_locations.STORAGE_ROOT_ENV] = arguments[0]
    try:
        with service_state.hold(
            service_state.launcher_record(),
            started=time.time(),
            service=True,
            subject="atk serveのサービス",
            next_action="そのまま使う",
        ):
            # 止めた指定は、次のログオンか`atk serve start`までとする。 pyfltr: allow-comment(判断の理由)
            service_state.clear_stopped()
            return run(pathlib.Path(__file__).resolve().parents[2])
    except ActionableError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
