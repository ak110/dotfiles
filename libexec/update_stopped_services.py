import os
import pathlib
import subprocess
import sys
from collections.abc import Callable
from typing import Any

STOPPED_DIRECTORY = pathlib.PurePath("dotfiles", "update-stopped")
_RESUME_SCRIPT = pathlib.Path(__file__).resolve().with_name("update_resume_stopped.ps1")
_TIMEOUT_SEC = 300
_WINDOWS = sys.platform == "win32"


def stopped_names() -> list[str]:
    local = os.environ.get("LOCALAPPDATA")
    if not _WINDOWS or not local:
        return []
    directory = pathlib.Path(local, STOPPED_DIRECTORY)
    try:
        return sorted(path.name for path in directory.iterdir() if path.is_file())
    except OSError:
        return []


def resume(run_with_timeout: Callable[..., subprocess.CompletedProcess[Any]] | None = None) -> None:
    if not stopped_names():
        return
    command = [
        "powershell",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(_RESUME_SCRIPT),
    ]
    try:
        if run_with_timeout is None:
            result = subprocess.run(command, check=False, stdin=subprocess.DEVNULL)
        else:
            result = run_with_timeout(command, check=False, stdin=subprocess.DEVNULL, timeout=_TIMEOUT_SEC)
        detail = f"exit={result.returncode}" if result.returncode else ""
    except (OSError, subprocess.SubprocessError) as error:
        detail = str(error)
    if detail:
        message = f"更新の間に止めた常駐を再開できません: {detail}。update-dotfilesを再実行してください。"
        print(message, file=sys.stderr, flush=True)
