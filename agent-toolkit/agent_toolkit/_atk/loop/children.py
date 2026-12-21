"""スーパーバイザーが起動する子プロセス（atkの操作と待機）の環境。  pyfltr: allow-comment

atkを子で呼ぶ部品はここだけに置く。

atkの操作はスーパーバイザーと同じ配布物のコードで動かす。スーパーバイザーは公開中の配布物（ローカル導入用marketplaceの`source`が指す
`releases/<ID>/agent-toolkit`）へ移って動くので（`runner.py`）、`PLUGIN_ROOT`とagents_serverの導入元もその配布物になる。
オーケストレーターと担当の起動・送信・待機・WIの着手はスーパーバイザーの会話ID
（`supervisor_id`）を呼出元の会話として渡し、agents_serverのルートとWIのリースの所有者を1つにそろえる。
子へ渡すagents_serverの管理領域は、スーパーバイザーが記録した値（`pin_service_scope`）に固定する。
管理領域を呼出元のコードの位置から決めると、作業ツリーから公開中の配布物へ移ったときに、同じ会話の状態を持たない領域へつながるためである。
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
from agent_toolkit._common.runtime_environment import CallerContext

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
STATUS_HOST_ENV = "AGENT_TOOLKIT_STATUS_HOST_SESSION"
KILL_WAIT_SECONDS = 270
"""`atk agents kill`でagents_serverに担当の終了を待たせる上限（`timeout`の引数で渡す）。  pyfltr: allow-comment"""
KILL_SECONDS = KILL_WAIT_SECONDS + 30
"""`atk agents kill`の子の上限。agents_serverが待つ上限より長くし、応答を受け取る前に打ち切らない。  pyfltr: allow-comment"""
_CRASH_HEADER = "Fatal Python error: "
_CRASH_LIMIT = 2000
"""落ちたPythonの関数と行はfaulthandlerの出力の先頭にあるため、先頭からこの長さを残す。  pyfltr: allow-comment"""
_service_scope: str | None = None


def pin_service_scope(scope: str) -> None:
    global _service_scope  # noqa: PLW0603
    _service_scope = scope


def environment(session_id: str | None, *, status_host: str | None = None) -> dict[str, str]:
    # 起動した端末の会話・委譲の印を子へ漏らさず、呼出元の会話はスーパーバイザーの会話IDにする。  # pyfltr: allow-comment
    # `status_host`は、agents_serverの状態の書込主体を`<status_host>.json`にする（既定は`root.json`）。  # pyfltr: allow-comment
    env = plugin_environment.direct_environment(PLUGIN_ROOT, orchestrator.child_env())
    if session_id:
        env[SESSION_ENV] = session_id
    if status_host:
        env[STATUS_HOST_ENV] = status_host
    if _service_scope is not None:
        env[service_distribution.SCOPE_ENV] = _service_scope
    return env


def argv(args: Sequence[str]) -> list[str]:
    # 子がシグナルで落ちた時、落ちた位置を標準エラーへ残す。  pyfltr: allow-comment
    return [sys.executable, "-X", "faulthandler", "-m", "agent_toolkit.atk", *args]


def atk(
    args: Sequence[str],
    *,
    session_id: str | None,
    timeout: float,
    cwd: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """atkを子で呼ぶ。上限（timeout）は必須にする。  pyfltr: allow-comment"""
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
    """子がシグナルで落ちた時、終了コードと落ちた位置をjournald（標準出力）へ残す。  pyfltr: allow-comment"""
    _, header, frames = output.partition(_CRASH_HEADER)
    if returncode < 0 and header:
        # 引数の本文には依頼文が入りうるため、操作の名前だけを出す。  pyfltr: allow-comment
        name = " ".join(args[:2])
        print(f"ERROR process-loop: 子のatk {name}が終了{returncode}で落ちた: {(header + frames)[:_CRASH_LIMIT]}", flush=True)


def json_output(result: subprocess.CompletedProcess[str]) -> Any:
    text = result.stdout
    start = text.find("{")
    if start < 0:
        raise ValueError("JSONの出力が無い")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def tail(result: subprocess.CompletedProcess[str], limit: int = 600) -> str:
    """終了コードと、秘匿値を伏せた出力の末尾。  pyfltr: allow-comment"""
    return f"終了{result.returncode}: " + diagnostic_excerpt(result.stderr.strip() or result.stdout.strip(), tail_chars=limit)


def outcome(result: subprocess.CompletedProcess[str], limit: int = 300) -> tuple[bool, str]:
    """終了コードと、atkが書く`成功:`・`失敗:`の行（なければ出力の末尾）を秘匿値を伏せて返す。  pyfltr: allow-comment"""
    lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.startswith(("成功:", "失敗:"))]
    detail = diagnostic_excerpt(" / ".join(lines), prefix_chars=limit) or diagnostic_excerpt(
        (result.stderr or result.stdout).strip(), tail_chars=limit
    )
    return result.returncode == 0, detail


@dataclasses.dataclass(frozen=True)
class AgentsServer:
    """agents_serverの層の部品。`_atk`からimportできないため、起動層（`atk.py`）が渡す。  pyfltr: allow-comment"""

    ensure: Callable[[CallerContext], object]
    journal: Callable[[str], Iterable[Mapping[str, Any]]]
    delivery: Callable[[str, str, str], dict[str, str] | None]
    scope: Callable[[CallerContext], str]
    """呼出元が今つながる管理領域の値（通常領域は`service_distribution.NORMAL_SCOPE`）。  pyfltr: allow-comment"""
    backlog: Callable[[str, str], tuple[str, ...]]
    """rootと書込主体を受け、その書込主体の宛先に残る待機の材料の識別を返す（空なら待っても回収できない）。

    pyfltr: allow-comment
    """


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


def current_scope(session_id: str) -> str:
    """固定する前に、子のatkが今つながる管理領域の値を求める。  pyfltr: allow-comment"""
    return agents_server().scope(CallerContext(environment(session_id), pathlib.Path.cwd()))


def ensure_service(session_id: str) -> None:
    agents_server().ensure(CallerContext(environment(session_id), pathlib.Path.cwd()))
