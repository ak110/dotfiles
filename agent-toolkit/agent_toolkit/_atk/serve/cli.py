import argparse
import asyncio
import contextlib
import logging
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import traceback

lazy import hypercorn.asyncio
lazy import hypercorn.config

from agent_toolkit._atk.serve import log_file, versions
from agent_toolkit._common import (
    agents_generation_index,
    log_files,
    runtime_environment,
    service_distribution,
    storage_locations,
)
from agent_toolkit._common import console_title as _console_title
from agent_toolkit._common import next_action as _next_action
lazy from agent_toolkit._atk import config as _config
lazy from agent_toolkit._atk import weekly_command as _weekly_command
lazy from agent_toolkit._atk.serve import app as _atk_serve_app
lazy from agent_toolkit._atk.serve import config as _atk_serve_config
lazy from agent_toolkit._atk.serve import state as _atk_serve_state
lazy from agent_toolkit._atk.serve.agent_routes import AgentListing
lazy from agent_toolkit._atk.wi import sync as _wi_sync

logger = logging.getLogger(__name__)


def _journal_available() -> bool:
    """systemdで起動していない環境（コンテナーなど）では、`journalctl`があってもサービスの記録がない。  pyfltr: allow-comment"""
    return shutil.which("journalctl") is not None and pathlib.Path("/run/systemd/system").is_dir()


def show_logs(*, follow: bool = False, since: str | None = None, priority: str | None = None) -> int:
    if not _journal_available():
        return _show_file_logs(follow=follow, since=since, priority=priority)
    command = [
        "journalctl",
        "--user",
        "_SYSTEMD_USER_UNIT=atk-serve.service",
        "+",
        "USER_UNIT=atk-serve.service",
        "+",
        "SYSLOG_IDENTIFIER=atk-serve-setup",
    ]
    command.extend(["--since", since] if since else ["-n", "100"])
    if priority:
        command.extend(["--priority", priority])
    if follow:
        command.append("-f")
    return subprocess.run(command, check=False).returncode


def _show_file_logs(*, follow: bool, since: str | None, priority: str | None) -> int:
    try:
        log_file.show(follow=follow, since=since, priority=priority)
    except ValueError as error:
        _next_action.report(str(error), next_action="`journalctl`と同じ書式で--sinceか--priorityを指定する")
        return 1
    except OSError as error:
        _next_action.report(
            f"atk serveのログを開けません: {error}",
            next_action=f"このホストで`atk serve`を起動してから、もう一度実行する（保存先: {log_file.path()}）",
        )
        return 1
    except KeyboardInterrupt:
        pass
    return 0


async def _serve(
    private_notes: pathlib.Path,
    config: _atk_serve_config.ServeConfig,
    agent_listing: AgentListing | None = None,
    *,
    weekly: bool = False,
    agents_version: versions.AgentsVersion | None = None,
) -> None:
    """Quartアプリをhypercornで起動し、シグナル受信でgraceful shutdownする。

    シグナル（SIGINT・SIGTERM・SIGHUP）を単一の`shutdown_trigger`へ集約する。
    hypercornが標準で行うシグナル処理はSIGHUPを含まないため、プロセス監視ツール等からの
    SIGHUP到達時も購読中のSSE接続を片付けてから終了できるようにする。
    """
    async with _atk_serve_state.ServeState(private_notes) as state:
        await _serve_with_state(
            private_notes, config, state, agent_listing=agent_listing, weekly=weekly, agents_version=agents_version
        )


async def _serve_with_state(
    private_notes: pathlib.Path,
    config: _atk_serve_config.ServeConfig,
    state: _atk_serve_state.ServeState,
    *,
    agent_listing: AgentListing | None = None,
    weekly: bool = False,
    agents_version: versions.AgentsVersion | None = None,
) -> None:
    repo = versions.package_checkout()
    revision = await asyncio.to_thread(versions.startup_revision, repo) if repo is not None else None
    app = await _atk_serve_app.create_app_async(private_notes, config, state, agent_listing=agent_listing)
    if repo is not None:
        if revision is not None and revision != await asyncio.to_thread(versions.startup_revision, repo):
            revision = None
        _atk_serve_app.register_version_routes(app, repo, revision, agents_version=agents_version)
    hypercorn_config = hypercorn.config.Config()
    hypercorn_config.bind = [f"{config.host}:{config.port}"]

    hypercorn_config.accesslog = None
    # hypercornに専用の出力を作らせず、ほかの記録と同じ書式でコンソールとファイルへ1回ずつ書く。  # pyfltr: allow-comment
    hypercorn_config.errorlog = logging.getLogger("hypercorn.error")

    hypercorn_config.graceful_timeout = 1.0

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown(signal_name: str) -> None:
        logger.info("atk serveの停止シグナルを受信しました: %s", signal_name)
        state.request_shutdown()
        shutdown_event.set()

    for signal_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        received = getattr(signal, signal_name, None)
        if received is None:
            continue
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(received, request_shutdown, signal_name)

    async def shutdown_trigger() -> None:
        await shutdown_event.wait()

    if not weekly:
        await hypercorn.asyncio.serve(app, hypercorn_config, shutdown_trigger=shutdown_trigger)
        return
    task = asyncio.create_task(_weekly_loop(shutdown_event))
    try:
        await hypercorn.asyncio.serve(app, hypercorn_config, shutdown_trigger=shutdown_trigger)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _weekly_loop(stop: asyncio.Event) -> None:
    launcher = _weekly_command.ServeLauncher()
    while not stop.is_set():
        try:
            await asyncio.to_thread(launcher.launch)
        except OSError as error:
            logger.warning("週次の作業の判定を起動できない。次の判定で再試行する: %s", error)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), _weekly_command.SERVE_CHECK_SECONDS)


def build_console_title() -> str:
    return "atk serve"


def run(
    *,
    host: str | None = None,
    port: int | None = None,
    home: pathlib.Path | None = None,
    agent_listing: AgentListing | None = None,
    agents_version: versions.AgentsVersion | None = None,
) -> None:

    logging.basicConfig(level=logging.INFO, format=log_file.FORMAT, force=True)
    console = sys.stderr
    journal = log_files.journal_connected(console)
    if journal:
        for output in logging.getLogger().handlers:
            output.setFormatter(log_files.JournalFormatter(log_file.FORMAT))
    handler = log_file.open_handler()
    logging.getLogger().addHandler(handler)
    try:
        with contextlib.redirect_stderr(log_files.StderrRecorder(console, handler, journal=journal)):
            resolved_home = storage_locations.process_home() if home is None else home
            private_notes = _wi_sync.ensure_environment(resolved_home)
            config = _atk_serve_config.resolve_config(host=host, port=port)
            logger.info("atk serveを http://%s:%s/ で配信します", config.host, config.port)
            with _console_title.console_title(build_console_title(), stream=console):
                asyncio.run(_serve(private_notes, config, agent_listing, weekly=True, agents_version=agents_version))
    except Exception:
        # コンソールへは呼び出し元が示すため、ファイルにだけ残す。  # pyfltr: allow-comment
        handler.handle(
            logger.makeRecord(logger.name, logging.ERROR, __file__, 0, "atk serveが異常終了しました", (), sys.exc_info())
        )
        if journal:
            print(log_files.journal_lines(traceback.format_exc().rstrip(), logging.ERROR), file=console, flush=True)
        raise
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def _show_non_accepting_agents() -> None:
    caller = runtime_environment.CallerContext(os.environ, pathlib.Path.cwd())
    directory = service_distribution.normal_namespace(caller)
    observed = agents_generation_index.observe_non_accepting(directory)
    heading = "agents_server: 共有索引で現行受付先ではない世代の生存"
    if observed is None:
        print(f"{heading}は未確認（索引を確認できない）")
        return
    live, unknown = observed
    if unknown and not live:
        print(f"{heading}は未確認（判定不能{len(unknown)}件）")
    else:
        suffix = f"、判定不能{len(unknown)}件" if unknown else ""
        print(f"{heading}を{live}件確認{suffix}")
    for generation in unknown:
        print(f"  判定不能: {generation.name}（{generation.version}）: {generation.reason}")
    if unknown:
        print(f"  索引: {directory / 'generations.json'}")


def show_versions(
    args: argparse.Namespace,
    *,
    home: pathlib.Path,
    agents_version: versions.AgentsVersion | None,
    isolated_agents_version: versions.IsolatedAgentsVersion | None = None,
) -> int:
    if args.published is not None and versions.full_oid(args.published) is None:
        args.serve_parser.error("--publishedには公開コミットの完全OIDを指定してください。")
    if args.published_branch and args.published is None:
        args.serve_parser.error("--published-branchは--publishedとともに指定してください。")
    comparison_json = getattr(args, "comparison_json", False)
    if comparison_json and (
        args.published is None or args.published_branch is None or args.skip_serve or args.skip_agents_server
    ):
        args.serve_parser.error("--comparison-jsonには--publishedと--published-branchが必要です。照合対象は省略できません。")
    excluded_by_config = not args.skip_serve and _config.resolve_mutable_setting("serve_installed") == "false"
    if excluded_by_config and args.skip_agents_server:
        args.serve_parser.error("設定でatk serveが対象外のため、--skip-agents-serverを外してください。")
    repo = versions.comparison_checkout(pathlib.Path.cwd()) if comparison_json else versions.dotfiles_checkout(home)
    if repo is None:
        _next_action.report("dotfilesのcheckoutを特定できません。", next_action="dotfilesの作業ツリーのatkで照会する")
        return 1
    serve_address = None
    if excluded_by_config and not comparison_json:
        print("atk serve: 設定（serve_installed=false）により照合の対象外")
    if not excluded_by_config and not args.skip_serve:
        config = _atk_serve_config.resolve_config(host=args.host, port=args.port)
        serve_address = (config.host, config.port)
    agents = (not args.skip_agents_server, None)
    if not args.skip_agents_server and agents_version:
        agents = agents_version()
        if not agents[0] and not comparison_json:
            print("agents_server: 未起動（MCP接続を持つ会話が無い間は常駐しない）のため照合の対象外")
    if comparison_json:
        return versions.show_versions(
            repo,
            published=args.published,
            published_branch=args.published_branch,
            serve_address=serve_address,
            agents=agents,
            comparison_json=True,
        )
    result = versions.show_versions(
        repo,
        published=args.published,
        published_branch=args.published_branch,
        serve_address=serve_address,
        agents=agents,
        isolated_agents=isolated_agents_version() if not args.skip_agents_server and isolated_agents_version else None,
    )
    if not args.skip_agents_server:
        _show_non_accepting_agents()
    return result
