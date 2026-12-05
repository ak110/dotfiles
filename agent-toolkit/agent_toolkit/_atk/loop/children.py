"""常駐スケジューラーが起動する子プロセス（atkの操作・待機・判断）の環境。  pyfltr: allow-comment

atkを子で呼ぶ部品はここだけに置く。

atkの操作はスケジューラーと同じ配布物のコードで動かす。担当の起動・送信・待機・WIの着手はスケジューラーの会話ID
（`scheduler_id`）を呼出元の会話として渡し、agents_serverのルートとWIのリースの所有者を1つにそろえる。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable, Generator, Iterable, Sequence
from typing import Any

from agent_toolkit._atk import orchestrator
from agent_toolkit._atk.loop import jobs
from agent_toolkit._common import plugin_environment, process_tree
from agent_toolkit._common.runtime_environment import CallerContext

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
KILL_SECONDS = 300
"""`atk agents kill`の上限。agents_serverが担当の終了を待つ上限（270秒）より長くする。  pyfltr: allow-comment"""


def environment(session_id: str | None) -> dict[str, str]:
    # 起動した端末の会話・委譲の印を子へ漏らさず、呼出元の会話はスケジューラーの会話IDにする。  # pyfltr: allow-comment
    env = plugin_environment.direct_environment(PLUGIN_ROOT, orchestrator.child_env())
    if session_id:
        env[SESSION_ENV] = session_id
    return env


def argv(args: Sequence[str]) -> list[str]:
    return [sys.executable, "-m", "agent_toolkit.atk", *args]


def atk(
    args: Sequence[str],
    *,
    session_id: str | None,
    timeout: float,
    cwd: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """atkを子で呼ぶ。上限（timeout）は必須で、周期のスレッドからは呼ばず`jobs.Jobs`の仕事の中で呼ぶ。  pyfltr: allow-comment

    停止で仕事が中止されたら（`jobs.cancelled`）、子を止めて回収し`ProcessCancelled`で戻る。
    """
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
        cancelled=jobs.cancelled(),
    )


def json_output(result: subprocess.CompletedProcess[str]) -> Any:
    text = result.stdout
    start = text.find("{")
    if start < 0:
        raise ValueError("JSONの出力が無い")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def tail(result: subprocess.CompletedProcess[str], limit: int = 600) -> str:
    return f"終了{result.returncode}: " + (result.stderr.strip() or result.stdout.strip())[-limit:]


def outcome(result: subprocess.CompletedProcess[str], limit: int = 300) -> tuple[bool, str]:
    """終了コードと、atkが書く`成功:`・`失敗:`の行（無ければ出力の末尾）を返す。  pyfltr: allow-comment"""
    lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.startswith(("成功:", "失敗:"))]
    detail = " / ".join(lines)[:limit] or (result.stderr or result.stdout).strip()[-limit:]
    return result.returncode == 0, detail


@dataclasses.dataclass(frozen=True)
class AgentsServer:
    """agents_serverの層の部品。`_atk`からimportできないため、起動層（`atk.py`）が渡す。  pyfltr: allow-comment"""

    ensure: Callable[[CallerContext], object]
    journal: Callable[[str], Iterable[dict[str, Any]]]


_server: AgentsServer | None = None


@contextlib.contextmanager
def bind_agents_server(server: AgentsServer) -> Generator[None]:
    global _server  # noqa: PLW0603  # pylint: disable=global-statement
    previous, _server = _server, server
    try:
        yield
    finally:
        _server = previous


def agents_server() -> AgentsServer:
    if _server is None:
        raise RuntimeError("agents_serverの部品が渡されていない（atk wi process-loop runから起動する）")
    return _server


def ensure_service(session_id: str) -> None:
    agents_server().ensure(CallerContext(environment(session_id), pathlib.Path.cwd()))
