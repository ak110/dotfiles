r"""update-dotfilesが更新の間に止めた常駐を、更新本体とjobのworkerの終了時に再開する（Windowsだけ）。  pyfltr: allow-comment

止めたことは常駐ごとの目印のファイル（`%LOCALAPPDATA%\dotfiles\update-stopped\<名前>`）で渡し、
再開そのものは`libexec/update_resume_stopped.ps1`（共通の再開`libexec/update_stopped.ps1`）が行う。
本モジュールは目印があるときだけその入口を起動し、Ctrl+Cの後にcmd.exeがバッチを打ち切る回と、
jobの呼び出し元が先に終わる回でも再開されるようにする。標準ライブラリだけを使う。
"""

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
    """目印が残っている常駐の名前を返す。Windows以外と目印がないときは空。  pyfltr: allow-comment"""
    local = os.environ.get("LOCALAPPDATA")
    if not _WINDOWS or not local:
        return []
    directory = pathlib.Path(local, STOPPED_DIRECTORY)
    try:
        return sorted(path.name for path in directory.iterdir() if path.is_file())
    except OSError:
        return []


def resume(run_with_timeout: Callable[..., subprocess.CompletedProcess[Any]] | None = None) -> None:
    """目印が残っていれば共通の再開を起動する。失敗は標準エラーへ伝え、呼び出し元の終了コードは変えない。

    時間上限は子孫まで回収できる`run_with_timeout`を渡せる呼び出し元だけが付ける。
    標準ライブラリだけで動くjobのworkerは上限を付けず、再開の各操作が持つ上限に任せる。
    pyfltr: allow-comment
    """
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
