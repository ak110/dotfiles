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
    delegated_session,
    loop_cgroup,
    mcp_environment,
    module_launch,
    plugin_environment,
    plugin_manifest,
    plugin_root_leases,
    process_tree,
    runtime_environment,
    storage_locations,
    windows_job,
)
lazy from agent_toolkit._agents_server import plugin_root as plugin_roots
lazy from agent_toolkit._atk import managed_temp

_LOG = logging.getLogger("agent-toolkit.agents-server.steward")

LOCK = "steward"
SUCCESSOR_LOCK = "steward-successor"
_SUCCESSOR = "--successor"
POLL_SECONDS = 0.5
RESCAN_SECONDS = 5.0
IDLE_EXIT_SECONDS = 60.0
RESPAWN_SECONDS = 30.0
REPLACE_RETRY_SECONDS = 60.0
_RELEASE_NUMBERS = 4
SUCCESSOR_POLL_SECONDS = 0.05

_OWN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_MODULE = f"{__package__}.steward"


def _environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    caller = runtime_environment.environment()
    environment = {
        name: value
        for name, value in (os.environ if source is None else source).items()
        if name not in storage_locations.RESOLUTION_ENVIRONMENT_NAMES
    }
    environment |= {name: caller[name] for name in storage_locations.RESOLUTION_ENVIRONMENT_NAMES if name in caller}
    environment = mcp_environment.shared_service_environment(
        environment, retained=(*storage_locations.RESOLUTION_ENVIRONMENT_NAMES, "AGENT_TOOLKIT_RUNTIME_DATA")
    )
    for name in agents_db.RUNNER_ENV_NAMES:
        environment.pop(name, None)
    return environment


def spawn(
    module: str,
    *arguments: str,
    plugin_root: pathlib.Path | None = None,
    withheld: Mapping[str, str] | None = None,
    environment: Mapping[str, str] | None = None,
    extra_environment: Mapping[str, str] | None = None,
) -> windows_job.IndependentProcess:
    extra = {**(extra_environment or {}), **({agents_db.WITHHELD_ENV: json.dumps(withheld)} if withheld else {})}
    root = plugin_root if plugin_root is not None and (plugin_root / "agent_toolkit").is_dir() else _OWN_ROOT
    if root.parent.name.startswith("claude-plugin-input-"):
        # 終了フック自体が止められる前に切り離すため、担当の起動時に確保した配布物を使う。 pyfltr: allow-comment(判断の理由)
        runtime = pathlib.Path(os.environ.get(delegated_session.PLUGIN_ROOT_ENV, ""))
        if (
            not runtime.is_absolute()
            or runtime.parent.name.startswith("claude-plugin-input-")
            or not (runtime / "agent_toolkit" / "_agents_server" / f"{module}.py").is_file()
        ):
            raise FileNotFoundError(f"担当の起動時に保持した配布物から{module}を起動できません: {runtime}")
        root = runtime
    environment = {**(_environment() if environment is None else environment), **extra}
    command = module_launch.command(
        root, f"agent_toolkit._agents_server.{module}", *arguments, python=_python(root, environment)
    )
    yields = module == "runner" and _yields_cpu(arguments[0])
    if yields and _agent_scopes_work(environment):
        command = [*loop_cgroup.AGENT_SCOPE, *command]
    elif loop_cgroup.in_service(os.getpid()) or (loop_cgroup.in_agent_scope(os.getpid()) and _agent_scopes_work(environment)):
        command = [*loop_cgroup.SCOPE, *command]
    log = agents_db.directory() / f"{module}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stderr:
        process = windows_job.start_independent_process(
            command,
            windows=os.name == "nt",
            cwd=agents_db.directory(),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
    if yields:
        background_priority.lower_delegate(process.pid)
    return process


def _python(root: pathlib.Path, environment: Mapping[str, str]) -> str | None:
    if root == _OWN_ROOT:
        return sys.executable
    with contextlib.suppress(OSError, ValueError):
        if (python := plugin_environment.prepared_python(root, environment)) is not None:
            return str(python)
    return None


def _agent_scopes_work(environment: Mapping[str, str]) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    keys = ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "PATH", "HOME", "XDG_CONFIG_HOME")
    with contextlib.suppress(OSError, subprocess.SubprocessError, process_tree.ReclaimError):
        _probe_scope(tuple((name, environment[name]) for name in keys if name in environment))
        return True
    return False


# 例外は保存されないため、一時の失敗は次の起動で確かめ直す。 pyfltr: allow-comment(判断の理由)
@functools.lru_cache(maxsize=8)
def _probe_scope(environment: tuple[tuple[str, str], ...]) -> None:
    process_tree.run_with_timeout(
        [*loop_cgroup.AGENT_SCOPE, "true"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=True,
        env=dict(environment),
    )


def _yields_cpu(agent_id: str) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        with agents_db.connect(create=False) as connection:
            agent = agents_db.agent(connection, agent_id)
        return agent is not None and json.loads(agent["row"] or "{}").get("model_type") != "orchestrate"
    except sqlite3.Error, OSError, ValueError:
        return False


@functools.cache
def _copied_root() -> pathlib.Path:
    try:
        return plugin_roots.resolve_stable_plugin_root(_OWN_ROOT, independent=True)
    except (OSError, ValueError, managed_temp.ManagedTempError) as error:
        _LOG.warning("runner_root_not_retained error=%s", error)
        return _OWN_ROOT


def retained_root() -> pathlib.Path:
    """ホストのプラグインの置き場所は更新で消えるため、保持する複製を使う。
    起動の引数に配布ルートが載るので、作業ツリーから直接始めた常駐は、その作業ツリーの削除を妨げる。
    pyfltr: allow-comment(判断の理由)
    """
    root = _copied_root()
    return root if root.is_dir() else _OWN_ROOT


def ensure() -> None:
    if agents_db.exists() and not agents_db.held(LOCK):
        spawn("steward", plugin_root=retained_root())


def ensure_for_open_agents(connection: sqlite3.Connection) -> None:
    if agents_db.held(LOCK):
        return
    waiting = [row["id"] for row in agents_db.runnable(connection, float("inf"))]
    if any(not agents_db.held(agents_db.lock_name(agent_id)) for agent_id in waiting):
        spawn("steward", plugin_root=retained_root())


@contextlib.contextmanager
def _claim(successor: bool) -> Generator[bool | None]:
    if not successor:
        if agents_db.held(SUCCESSOR_LOCK):
            yield False
            return
        with agents_db.hold(LOCK) as handle:
            yield handle is not None
        return
    with contextlib.ExitStack() as waiting:
        if waiting.enter_context(agents_db.hold(SUCCESSOR_LOCK)) is None:
            yield False
            return
        deadline = time.monotonic() + REPLACE_RETRY_SECONDS
        while True:
            with agents_db.hold(LOCK) as handle:
                if handle is not None:
                    waiting.close()
                    yield True
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(SUCCESSOR_POLL_SECONDS)
    yield None


def serve(*, successor: bool = False) -> int:
    with _claim(successor) as claimed:
        if claimed is None:
            _LOG.warning("steward_successor_timed_out")
            return 1
        if not claimed:
            return 0
        database = agents_db.database_path()
        try:
            original = database.stat()
        except FileNotFoundError:
            return 0

        def same_database() -> bool:
            try:
                return os.path.samestat(original, database.stat())
            except FileNotFoundError:
                return False

        with contextlib.ExitStack() as stack:
            try:
                connection = stack.enter_context(agents_db.connect(create=False))
            except sqlite3.OperationalError:
                if not same_database():
                    return 0
                raise
            if not same_database():
                return 0
            agents_db.prune(connection)
            spawned: dict[str, tuple[windows_job.IndependentProcess, float]] = {}
            retry_after: dict[str, float] = {}
            version, scanned, busy, replace_after = None, 0.0, time.monotonic(), 0.0
            while True:
                moment = time.monotonic()
                current = connection.execute("PRAGMA data_version").fetchone()[0]
                if current != version or moment - scanned >= RESCAN_SECONDS:
                    version, scanned = current, moment
                    if not same_database():
                        return 0
                    if open_agents := agents_db.runnable(connection, float("inf")):
                        busy = moment
                        if moment >= replace_after and (newer := _newer_release(row["plugin_root"] for row in open_agents)):
                            if _start_successor(newer):
                                return 0
                            replace_after = time.monotonic() + REPLACE_RETRY_SECONDS
                    retry_after = {key: deadline for key, deadline in retry_after.items() if deadline > moment}
                    for agent in agents_db.runnable(connection, time.time()):
                        agent_id = agent["id"]
                        if agent_id in retry_after:
                            continue
                        if not same_database():
                            return 0
                        try:
                            _start(agent_id, pathlib.Path(agent["plugin_root"]), spawned)
                        except OSError as error:
                            retry_after[agent_id] = time.monotonic() + RESPAWN_SECONDS
                            _LOG.warning("runner_not_spawned agent=%s error=%s", agent_id, error)
                spawned = {key: value for key, value in spawned.items() if _running(value[0])}
                if moment - busy >= IDLE_EXIT_SECONDS and not spawned:
                    return 0
                time.sleep(POLL_SECONDS)


def _version(root: pathlib.Path) -> tuple[int, ...]:
    with contextlib.suppress(OSError, ValueError):
        return agents_generation_index.version_tuple(plugin_manifest.required_text(root, "version"))
    return ()


def newest_release(roots: Iterable[str]) -> pathlib.Path | None:
    releases = [root for root in map(pathlib.Path, set(roots)) if len(_version(root)) == _RELEASE_NUMBERS]
    return max(releases, key=_version, default=None)


def _newer_release(roots: Iterable[str]) -> pathlib.Path | None:
    newest = newest_release(roots)
    if newest is None or _version(newest) <= _version(_OWN_ROOT) or _python(newest, os.environ) is None:
        return None
    return newest


def _start_successor(root: pathlib.Path, environment: Mapping[str, str] | None = None) -> bool:
    _LOG.info("steward_successor root=%s", root)
    try:
        process = spawn("steward", _SUCCESSOR, plugin_root=root, environment=environment)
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


def replace_older(root: pathlib.Path, *, environment: Mapping[str, str]) -> bool:
    if not agents_db.exists() or not agents_db.held(LOCK):
        return False
    older = _running_before(_version(root))
    if not older or not _start_successor(root, _environment(environment)):
        return False
    for process in older:
        with contextlib.suppress(psutil.Error):
            process.terminate()
    return True


def _running_before(version: tuple[int, ...]) -> list[psutil.Process]:
    found = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if (
                _MODULE in (argv := process.cmdline())
                and pathlib.Path(process.cwd()).samefile(agents_db.directory())
                # 旧いバージョンの常駐は、配布ルートを`PYTHONPATH`で受け取っている。 pyfltr: allow-comment(判断の理由)
                and _version(
                    module_launch.launched_root(argv, _MODULE) or pathlib.Path(process.environ().get("PYTHONPATH", ""))
                )
                < version
            ):
                found.append(process)
    return found


def _running(process: windows_job.IndependentProcess) -> bool:
    status = process.poll()
    if status:
        _probe_scope.cache_clear()
    return status is None


def _start(agent_id: str, root: pathlib.Path, spawned: dict[str, tuple[windows_job.IndependentProcess, float]]) -> None:
    if agents_db.held(agents_db.lock_name(agent_id)):
        return
    if (previous := spawned.get(agent_id)) is not None and _running(previous[0]):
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
