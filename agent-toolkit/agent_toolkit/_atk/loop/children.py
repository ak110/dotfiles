"""常駐スケジューラーが起動する子プロセス（atkの操作、判断のrun-skill、待機）の環境と生死。  pyfltr: allow-comment

atkの操作はスケジューラーと同じ配布物のコードで動かす。担当の起動・送信・待機・WIの着手はスケジューラーの会話ID
（`scheduler_id`）を呼出元の会話として渡し、agents_serverのルートとWIのリースの所有者を1つにそろえる。
判断の子は会話IDを渡さず、run-skillが自分の会話として起動する。
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from agent_toolkit._common import process_tree
from agent_toolkit._common.process_identity import ProcessIdentity

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
# 会話・委譲・判断の印。スケジューラーを起動した端末やテストの環境から子へ漏らさない。  # pyfltr: allow-comment
_MARKERS = (
    "CLAUDE",
    "CODEX_",
    "AI_AGENT",
    "ANTIGRAVITY_",
    "AGENT_TOOLKIT_OWNER",
    "AGENT_TOOLKIT_DELEGATED",
    "AGENT_TOOLKIT_RUN_SKILL",
    "AGENT_TOOLKIT_HANDOFF",
    "AGENT_TOOLKIT_PROCESS_LOOP",
    "AGENT_TOOLKIT_LOOP_JUDGMENT",
)


def environment(session_id: str | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(_MARKERS)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(PLUGIN_ROOT), os.environ.get("PYTHONPATH"))))
    if session_id:
        env[SESSION_ENV] = session_id
    return env


def argv(args: Sequence[str]) -> list[str]:
    return [sys.executable, "-m", "agent_toolkit.atk", *args]


def atk(
    args: Sequence[str], *, session_id: str | None, timeout: float = 900, cwd: pathlib.Path | None = None
) -> subprocess.CompletedProcess[str]:
    return process_tree.run_with_timeout(
        argv(args),
        env=environment(session_id),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def json_output(result: subprocess.CompletedProcess[str]) -> Any:
    text = result.stdout
    start = text.find("{")
    if start < 0:
        raise ValueError("JSONの出力が無い")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def tail(result: subprocess.CompletedProcess[str], limit: int = 600) -> str:
    return f"終了{result.returncode}: " + (result.stderr.strip() or result.stdout.strip())[-limit:]


def spawn(args: Sequence[str], *, session_id: str | None, log: pathlib.Path, cwd: pathlib.Path | None = None) -> dict[str, Any]:
    """スケジューラーの終了と無関係に動き続ける子を起動し、生死を確かめるためのプロセス識別を返す。  pyfltr: allow-comment"""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stream:
        process = subprocess.Popen(
            argv(args),
            env=environment(session_id),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    identity = ProcessIdentity.of(process.pid)
    return identity.payload() if identity else {"pid": process.pid}


def alive(payload: object) -> bool:
    try:
        return ProcessIdentity.parse(payload).exists()
    except ValueError:
        return False


def stop(payload: object) -> None:
    if alive(payload) and isinstance(payload, dict) and isinstance(payload.get("pid"), int):
        process_tree.stop_tree_by_pid(payload["pid"])
