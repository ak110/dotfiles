"""オーケストレーターと担当の起動・送信・待機・WIの着手はスーパーバイザーの会話ID（`supervisor_id`）を呼出元の会話として
渡し、agents_serverのルートとWIのリースの所有者を1つにそろえる。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from typing import Any

from agent_toolkit._atk import orchestrator
from agent_toolkit._common import plugin_environment, process_tree, service_distribution
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
STATUS_HOST_ENV = "AGENT_TOOLKIT_STATUS_HOST_SESSION"
KILL_WAIT_SECONDS = 270
KILL_SECONDS = KILL_WAIT_SECONDS + 30
_CRASH_HEADER = "Fatal Python error: "
_CRASH_LIMIT = 2000
"""落ちたPythonの関数と行はfaulthandlerの出力の先頭にあるため、先頭からこの長さを残す。
pyfltr: allow-comment(判断の理由)
"""
_service_scope: str | None = None


def pin_service_scope(scope: str) -> None:
    global _service_scope  # noqa: PLW0603
    _service_scope = scope


def environment(session_id: str | None, *, status_host: str | None = None) -> dict[str, str]:
    env = plugin_environment.direct_environment(PLUGIN_ROOT, orchestrator.child_env())
    if session_id:
        env[SESSION_ENV] = session_id
    if status_host:
        env[STATUS_HOST_ENV] = status_host
    if _service_scope is not None:
        env[service_distribution.SCOPE_ENV] = _service_scope
    return env


def argv(args: Sequence[str]) -> list[str]:
    return [sys.executable, "-X", "faulthandler", "-m", "agent_toolkit.atk", *args]


def atk(
    args: Sequence[str],
    *,
    session_id: str | None,
    timeout: float,
    cwd: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    result = process_tree.run_with_timeout(
        argv(args),
        cwd=cwd,
        env=environment(session_id),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    report_crash(args, result.returncode, result.stderr)
    return result


def report_crash(args: Sequence[str], returncode: int, output: str) -> None:
    _, header, frames = output.partition(_CRASH_HEADER)
    if returncode < 0 and header:
        name = " ".join(args[:2])
        print(f"ERROR process-loop: 子のatk {name}が終了{returncode}で落ちた: {(header + frames)[:_CRASH_LIMIT]}", flush=True)


def json_output(result: subprocess.CompletedProcess[str]) -> Any:
    text = result.stdout
    start = text.find("{")
    if start < 0:
        raise ValueError("JSONの出力が無い")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def tail(result: subprocess.CompletedProcess[str], limit: int = 600) -> str:
    return f"終了{result.returncode}: " + diagnostic_excerpt(result.stderr.strip() or result.stdout.strip(), tail_chars=limit)


def outcome(result: subprocess.CompletedProcess[str], limit: int = 300) -> tuple[bool, str]:
    lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.startswith(("成功:", "失敗:"))]
    detail = diagnostic_excerpt(" / ".join(lines), prefix_chars=limit) or diagnostic_excerpt(
        (result.stderr or result.stdout).strip(), tail_chars=limit
    )
    return result.returncode == 0, detail


@dataclasses.dataclass(frozen=True)
class AgentsServer:
    journal: Callable[[str], Iterable[Mapping[str, Any]]]
    deliver: Callable[[str, str, str, str | None], str]
    backlog: Callable[[str, str], tuple[str, ...]]


_server: AgentsServer | None = None


@contextlib.contextmanager
def bind_agents_server(server: AgentsServer) -> Generator[None]:
    global _server  # noqa: PLW0603
    previous, _server = _server, server
    try:
        yield
    finally:
        _server = previous


def agents_server() -> AgentsServer:
    if _server is None:
        raise RuntimeError("agents_serverの部品が渡されていない（atk wi process-loop runから起動する）")
    return _server
