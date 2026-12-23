"""runnerを起動するだけの短命な常駐。  pyfltr: allow-comment

担当の状態は書かず、runnerの要る担当を見つけて起動する。いつ落ちても、動作中の担当は最後まで進む。
仕事のある担当がなくなって一定の時間がたつと自分で終わるため、更新での入れ替えと、試し用の保存先での後始末が要らない。
次の担当の起動か`atk agents wait`などの操作が、必要な時にまた起動する。
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping

from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import (
    agents_db,
    background_priority,
    loop_cgroup,
    mcp_environment,
    plugin_root_leases,
    process_tree,
    runtime_environment,
    storage_locations,
    windows_job,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.steward")

LOCK = "steward"
POLL_SECONDS = 0.5
RESCAN_SECONDS = 5.0
IDLE_EXIT_SECONDS = 60.0
RESPAWN_SECONDS = 30.0
"""起動したrunnerがロックを取るまで待つ時間。過ぎれば、起動に失敗したものとして起動し直す。  pyfltr: allow-comment"""

_INHERITED_JOB = (
    "起動元のWindows Jobが離脱を許可していないため、そのJobに所属したまま起動した。"
    "起動元（端末・IDE・サービス）が終わると、このプロセスも止まることがある。"
)


def _environment() -> dict[str, str]:
    # 管理サービスは自分の環境でなく呼出元の環境で保存先を決めるため、同じDBを見る値を渡す。  # pyfltr: allow-comment
    caller = runtime_environment.environment()
    environment = {
        name: value for name, value in os.environ.items() if name not in storage_locations.RESOLUTION_ENVIRONMENT_NAMES
    }
    environment |= {name: caller[name] for name in storage_locations.RESOLUTION_ENVIRONMENT_NAMES if name in caller}
    environment = mcp_environment.shared_service_environment(
        environment, retained=(*storage_locations.RESOLUTION_ENVIRONMENT_NAMES, "AGENT_TOOLKIT_RUNTIME_DATA")
    )
    for name in (agents_db.AGENT_ENV, agents_db.RUN_ENV, agents_db.WITHHELD_ENV):
        environment.pop(name, None)
    return environment


def spawn(
    module: str,
    *arguments: str,
    plugin_root: pathlib.Path | None = None,
    withheld: Mapping[str, str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    """起動した側の終了・端末・サービスの停止に巻き込まれないプロセスを始める。  pyfltr: allow-comment

    `environment`を渡さなければ、呼出元の会話の値を除いた環境で始める。
    """
    extra = {agents_db.WITHHELD_ENV: json.dumps(withheld)} if withheld else {}
    own_root = pathlib.Path(__file__).resolve().parents[2]
    root = plugin_root if plugin_root is not None and (plugin_root / "agent_toolkit").is_dir() else own_root
    command = [sys.executable, "-m", f"agent_toolkit._agents_server.{module}", *arguments]
    environment = {**(_environment() if environment is None else environment), **extra, "PYTHONPATH": str(root)}
    yields = module == "runner" and _yields_cpu(arguments[0])
    if yields and _agent_scopes_work(environment):
        command = [*loop_cgroup.AGENT_SCOPE, *command]
    elif loop_cgroup.in_service(os.getpid()) or loop_cgroup.in_agent_scope(os.getpid()):
        # 担当の中から始めた常駐とオーケストレーターを、その担当の重みの下に置かない。  # pyfltr: allow-comment
        command = [*loop_cgroup.SCOPE, *command]
    log = agents_db.directory() / f"{module}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stderr:
        start = functools.partial(
            windows_job.start_independent_process,
            command,
            windows=os.name == "nt",
            cwd=agents_db.directory(),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        try:
            process = start()
        except PermissionError:
            if os.name != "nt":
                raise
            # 離脱を許さないJobの中では、管理サービスの起動と同じく、Jobに所属したまま動かす。  # pyfltr: allow-comment
            process = start(breakaway=False)
            stderr.write(f"{_INHERITED_JOB} module={module} pid={process.pid} launcher={os.getpid()}\n".encode())
    if yields:
        background_priority.lower_delegate(process.pid)
    return process


def _agent_scopes_work(environment: Mapping[str, str]) -> bool:
    """担当をscopeで始められるか。ユーザーのsystemdがないホストでは、scopeなしで始める。  pyfltr: allow-comment"""
    if not sys.platform.startswith("linux"):
        return False
    with contextlib.suppress(OSError, subprocess.SubprocessError, process_tree.ReclaimError):
        process_tree.run_with_timeout(
            [*loop_cgroup.AGENT_SCOPE, "true"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
            env=dict(environment),
        )
        return True
    return False


def _yields_cpu(agent_id: str) -> bool:
    """niceとscopeの重みを下げる担当か。優先度を下げる相手は、ここだけで決める。  pyfltr: allow-comment

    担当の終了を取り込んで枠を空けるオーケストレーターと、Linux以外は下げない。
    読めない時は下げずに続ける。優先度のために、始めた担当を失敗にしない。
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        with agents_db.connect() as connection:
            agent = agents_db.agent(connection, agent_id)
        return agent is not None and json.loads(agent["row"] or "{}").get("model_type") != "orchestrate"
    except sqlite3.Error, OSError, ValueError:
        return False


def ensure() -> None:
    """runnerを待つ担当があるのに常駐がいなければ始める。二重に始めても、ロックを取れない方が終わる。  pyfltr: allow-comment"""
    if agents_db.exists() and not agents_db.held(LOCK):
        spawn("steward")


def ensure_for_open_agents() -> None:
    """動かすプロセスのいない未終了の担当がある時だけ、常駐を始める。  pyfltr: allow-comment"""
    if not agents_db.exists() or agents_db.held(LOCK):
        return
    with agents_db.connect() as connection:
        waiting = [row["id"] for row in agents_db.runnable(connection, float("inf"))]
    if any(not agents_db.held(agents_db.lock_name(agent_id)) for agent_id in waiting):
        spawn("steward")


def serve() -> int:
    with agents_db.hold(LOCK) as handle:
        if handle is None:
            return 0
        with agents_db.connect() as connection:
            agents_db.prune(connection)
            spawned: dict[str, tuple[subprocess.Popen[bytes], float]] = {}
            version, scanned, busy = None, 0.0, time.monotonic()
            while True:
                moment = time.monotonic()
                current = connection.execute("PRAGMA data_version").fetchone()[0]
                if current != version or moment - scanned >= RESCAN_SECONDS:
                    version, scanned = current, moment
                    if not agents_db.exists():
                        return 0
                    # 再試行の時刻を待つ担当がある間も残る。  # pyfltr: allow-comment
                    if agents_db.runnable(connection, float("inf")):
                        busy = moment
                    for agent in agents_db.runnable(connection, time.time()):
                        _start(agent["id"], pathlib.Path(agent["plugin_root"]), spawned)
                spawned = {key: value for key, value in spawned.items() if value[0].poll() is None}
                if moment - busy >= IDLE_EXIT_SECONDS and not spawned:
                    return 0
                time.sleep(POLL_SECONDS)


def _start(agent_id: str, root: pathlib.Path, spawned: dict[str, tuple[subprocess.Popen[bytes], float]]) -> None:
    if agents_db.held(agents_db.lock_name(agent_id)):
        return
    if (previous := spawned.get(agent_id)) is not None and previous[0].poll() is None:
        if time.monotonic() - previous[1] < RESPAWN_SECONDS:
            return
        _LOG.warning("runner_lock_not_taken agent=%s pid=%d", agent_id, previous[0].pid)
    spawned[agent_id] = spawn("runner", agent_id, plugin_root=root), time.monotonic()


def main() -> int:
    logging_config.configure_logging()
    root = pathlib.Path(__file__).resolve().parents[2]
    try:
        with plugin_root_leases.plugin_root_lock(root.parent):
            plugin_root_leases.register_plugin_root_use(root.parent)
    except OSError as error:
        _LOG.warning("steward_root_use_not_registered error=%s", error)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
