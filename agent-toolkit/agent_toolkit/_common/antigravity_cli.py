"""Antigravity CLIの非対話引数と、stream-jsonの会話識別を共有する。"""

import shutil
import sys
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import windows_job

AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"

CAPTURED_CREATIONFLAGS = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def binary(environment: Mapping[str, str]) -> str:
    executable = shutil.which("agy", path=environment.get("PATH", ""))
    if executable is None:
        raise FileNotFoundError("agyが見つかりません")
    return executable


def launch_environment(environment: Mapping[str, str], *, windows: bool = sys.platform == "win32") -> dict[str, str]:
    """agyを起動する環境を返す。Windowsでだけ自動更新の確認を止める。  pyfltr: allow-comment

    Windowsの更新確認（`agy --bg-updater`）はコンソールを持たずに`agy --version`を起動し、そのコンソールが
    既定の端末（Windows Terminal）へ引き渡されて前面に出る。起動フラグは孫へ届かないため環境変数で止める。
    値は`true`に限る（`1`では止まらない）。止めた分の更新は`update-dotfiles`が行う。
    """
    result = dict(environment)
    if windows:
        result[AUTO_UPDATE_ENV] = "true"
    return result


def build_command(
    prompt: str, model: str | None, effort: str | None, conversation_id: str | None, *, timeout: int = 3600
) -> list[str]:
    command = ["agy", "-p", prompt, "--output-format", "stream-json", "--print-timeout", f"{timeout}s"]
    if model is not None:
        command += ["--model", model]
    if effort is not None:
        command += ["--effort", effort]
    if conversation_id is not None:
        command += ["--conversation", conversation_id]

    command.append("--dangerously-skip-permissions")
    return command


def event_session_id(payload: dict[str, Any]) -> str | None:
    if (payload.get("type") or payload.get("event")) != "init":
        return None
    value = payload.get("conversation_id") or payload.get("conversationId")
    return value if isinstance(value, str) and value else None
