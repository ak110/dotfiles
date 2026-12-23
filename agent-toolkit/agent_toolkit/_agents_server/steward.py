"""runnerを起動するだけの短命な常駐。  pyfltr: allow-comment

担当の状態は書かず、runnerの要る担当を見つけて起動する。いつ落ちても、動作中の担当は最後まで進む。
仕事のある担当がなくなって一定の時間がたつと自分で終わるため、試し用の保存先での後始末が要らない。
担当が途切れない間に新しい版へ更新されたら、その版の常駐へ替わる。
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
from collections.abc import Generator, Iterable, Mapping

lazy import psutil

from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import (
    agents_db,
    agents_generation_index,
    background_priority,
    loop_cgroup,
    mcp_environment,
    plugin_environment,
    plugin_manifest,
    plugin_root_leases,
    process_tree,
    runtime_environment,
    storage_locations,
    windows_job,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.steward")

LOCK = "steward"
SUCCESSOR_LOCK = "steward-successor"
"""`LOCK`が空くのを待つ後任が持つ。前任はこれを見てから放し、古い版の常駐が始まる隙間を作らない。  pyfltr: allow-comment"""
_SUCCESSOR = "--successor"
POLL_SECONDS = 0.5
RESCAN_SECONDS = 5.0
IDLE_EXIT_SECONDS = 60.0
RESPAWN_SECONDS = 30.0
"""起動したrunnerがロックを取るまで待つ時間。過ぎれば、起動に失敗したものとして起動し直す。  pyfltr: allow-comment"""
REPLACE_RETRY_SECONDS = 60.0
SUCCESSOR_POLL_SECONDS = 0.05

_OWN_ROOT = pathlib.Path(__file__).resolve().parents[2]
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
    root = plugin_root if plugin_root is not None and (plugin_root / "agent_toolkit").is_dir() else _OWN_ROOT
    environment = {**(_environment() if environment is None else environment), **extra, "PYTHONPATH": str(root)}
    command = [_python(root, environment) or sys.executable, "-m", f"agent_toolkit._agents_server.{module}", *arguments]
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


def _python(root: pathlib.Path, environment: Mapping[str, str]) -> str | None:
    """`root`の版の依存がそろったPython。まだ準備されていなければNone。  pyfltr: allow-comment"""
    if root == _OWN_ROOT:
        return sys.executable
    with contextlib.suppress(OSError, ValueError):
        if (python := plugin_environment.prepared_python(root, environment)) is not None:
            return str(python)
    return None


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


@contextlib.contextmanager
def _claim(successor: bool) -> Generator[bool]:
    with contextlib.ExitStack() as waiting:
        if successor:
            if waiting.enter_context(agents_db.hold(SUCCESSOR_LOCK)) is None:
                yield False
                return
            while agents_db.held(LOCK):
                time.sleep(SUCCESSOR_POLL_SECONDS)
        with agents_db.hold(LOCK) as handle:
            waiting.close()
            yield handle is not None


def serve(*, successor: bool = False) -> int:
    with _claim(successor) as claimed:
        if not claimed:
            return 0
        with agents_db.connect() as connection:
            agents_db.prune(connection)
            spawned: dict[str, tuple[subprocess.Popen[bytes], float]] = {}
            version, scanned, busy, replace_after = None, 0.0, time.monotonic(), 0.0
            while True:
                moment = time.monotonic()
                current = connection.execute("PRAGMA data_version").fetchone()[0]
                if current != version or moment - scanned >= RESCAN_SECONDS:
                    version, scanned = current, moment
                    if not agents_db.exists():
                        return 0
                    # 再試行の時刻を待つ担当がある間も残る。  # pyfltr: allow-comment
                    if open_agents := agents_db.runnable(connection, float("inf")):
                        busy = moment
                        if moment >= replace_after and (newer := _newer_release(row["plugin_root"] for row in open_agents)):
                            if _start_successor(newer):
                                return 0
                            replace_after = time.monotonic() + REPLACE_RETRY_SECONDS
                    for agent in agents_db.runnable(connection, time.time()):
                        _start(agent["id"], pathlib.Path(agent["plugin_root"]), spawned)
                spawned = {key: value for key, value in spawned.items() if value[0].poll() is None}
                if moment - busy >= IDLE_EXIT_SECONDS and not spawned:
                    return 0
                time.sleep(POLL_SECONDS)


def _version(root: pathlib.Path) -> tuple[int, ...]:
    """読めない版は、どの版よりも古いとみなす。  pyfltr: allow-comment"""
    with contextlib.suppress(OSError, ValueError):
        return agents_generation_index.version_tuple(plugin_manifest.required_text(root, "version"))
    return ()


def newest_release(roots: Iterable[str]) -> pathlib.Path | None:
    """配布した版のうち、最も新しいもの。作業ツリーは版の名前のディレクトリに置かれないため選ばない。  pyfltr: allow-comment"""
    releases = [root for root in map(pathlib.Path, set(roots)) if (version := _version(root)) and _name(version) == root.name]
    return max(releases, key=_version, default=None)


def _name(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def _newer_release(roots: Iterable[str]) -> pathlib.Path | None:
    """自分より新しい版で起動された担当があれば、その版のroot。依存の準備を終えていなければNone。  pyfltr: allow-comment"""
    newest = newest_release(roots)
    if newest is None or _version(newest) <= _version(_OWN_ROOT) or _python(newest, os.environ) is None:
        return None
    return newest


def _start_successor(root: pathlib.Path) -> bool:
    """`root`の版の常駐を始め、ロックを待ち始めたかを返す。  pyfltr: allow-comment"""
    _LOG.info("steward_successor root=%s", root)
    try:
        process = spawn("steward", _SUCCESSOR, plugin_root=root)
    except OSError as error:
        _LOG.warning("steward_successor_not_started root=%s error=%s", root, error)
        return False
    deadline = time.monotonic() + RESPAWN_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        if agents_db.held(SUCCESSOR_LOCK):
            return True
        time.sleep(POLL_SECONDS)
    _LOG.warning("steward_successor_not_waiting root=%s pid=%d", root, process.pid)
    return False


def replace_older(root: pathlib.Path) -> bool:
    """動いている常駐が`root`より古い版なら替え、替えたかを返す。更新の処理が呼ぶ。  pyfltr: allow-comment

    版を比べる処理のない古い常駐は自分では終わらないため、後任を待たせてから止める。
    常駐だけを止め、それが始めた担当は止めない。
    """
    if not agents_db.exists() or not agents_db.held(LOCK):
        return False
    older = _running_before(_version(root))
    if not older or not _start_successor(root):
        return False
    for process in older:
        with contextlib.suppress(psutil.Error):
            process.terminate()
    return True


def _running_before(version: tuple[int, ...]) -> list[psutil.Process]:
    """同じ保存先で動く、`version`より古い常駐。`spawn`が保存先をcwdに、版をPYTHONPATHにする。  pyfltr: allow-comment"""
    found = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if (
                f"{__package__}.steward" in process.cmdline()
                and pathlib.Path(process.cwd()).samefile(agents_db.directory())
                and _version(pathlib.Path(process.environ().get("PYTHONPATH", ""))) < version
            ):
                found.append(process)
    return found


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
    try:
        with plugin_root_leases.plugin_root_lock(_OWN_ROOT.parent):
            plugin_root_leases.register_plugin_root_use(_OWN_ROOT.parent)
    except OSError as error:
        _LOG.warning("steward_root_use_not_registered error=%s", error)
    return serve(successor=_SUCCESSOR in sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
