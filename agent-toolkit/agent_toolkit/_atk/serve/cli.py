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
import time
import traceback
from collections.abc import Callable

lazy import hypercorn.asyncio
lazy import hypercorn.config

from agent_toolkit._atk import child_atk, logs_since
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import log_file, stop_report
from agent_toolkit._common import (
    agents_generation_index,
    log_files,
    runtime_environment,
    service_distribution,
    storage_locations,
)
from agent_toolkit._common import console_title as _console_title
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.next_action import for_error
lazy from agent_toolkit._atk import serve_config as _atk_serve_config
lazy from agent_toolkit._atk import weekly_command as _weekly_command
lazy from agent_toolkit._atk.serve import app as _atk_serve_app
lazy from agent_toolkit._atk.serve import state as _atk_serve_state
lazy from agent_toolkit._atk.serve.agent_routes import AgentListing
lazy from agent_toolkit._atk.wi import sync as _wi_sync

logger = logging.getLogger(__name__)

_STOP_MARKER_SECONDS = 0.5

_SWITCH_INTERVAL_SECONDS = 0.0005
"""既定の5ミリ秒では、起動の直後に、ファイルを1件調べるたびに計算の多いスレッドからGILを取り戻すまで待ち、設定の画面が
遅れる。 pyfltr: allow-comment(判断の理由)
"""


def _journal_available() -> bool:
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
    command.extend(logs_since.journal_filter(since, default_lines=100))
    if priority:
        command.extend(["--priority", priority])
    if follow:
        command.append("-f")
    try:
        return subprocess.run(command, check=False).returncode
    except KeyboardInterrupt:
        return 0


def _show_file_logs(*, follow: bool, since: str | None, priority: str | None) -> int:
    try:
        log_file.show(follow=follow, since=since, priority=priority)
    except ValueError as error:
        _next_action.report(
            str(error), next_action=for_error(error, known="`journalctl`と同じ書式で--sinceか--priorityを指定する")
        )
        return 1
    except log_file.UnreadableLogError as error:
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
    stop_by_marker: bool = False,
    bind: str | None = None,
) -> None:
    """hypercornが標準で行うシグナル処理はSIGHUPを含まないため、プロセス監視ツール等からのSIGHUP到達時も購読中のSSE接続
    を片付けてから終了できるようにする。 pyfltr: allow-comment(判断の理由)
    """
    async with _atk_serve_state.ServeState(private_notes) as state:
        await _serve_with_state(
            private_notes, config, state, agent_listing=agent_listing, weekly=weekly, stop_by_marker=stop_by_marker, bind=bind
        )


def server_config(bind: str) -> hypercorn.config.Config:
    config = hypercorn.config.Config()
    config.bind = [bind]
    config.accesslog = None
    config.errorlog = logging.getLogger("hypercorn.error")
    config.graceful_timeout = 1.0
    return config


async def _serve_with_state(
    private_notes: pathlib.Path,
    config: _atk_serve_config.ServeConfig,
    state: _atk_serve_state.ServeState,
    *,
    agent_listing: AgentListing | None = None,
    weekly: bool = False,
    stop_by_marker: bool = False,
    bind: str | None = None,
) -> None:
    repo = versions.package_checkout()
    running = await asyncio.to_thread(versions.RunningCode, child_atk.PLUGIN_ROOT) if repo is not None else None
    app = await _atk_serve_app.create_app_async(private_notes, config, state, agent_listing=agent_listing)
    if repo is not None and running is not None:
        _atk_serve_app.register_version_routes(app, repo, running)
    hypercorn_config = server_config(bind or f"{config.host}:{config.port}")

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown(signal_name: str) -> None:
        logger.info("atk serveの停止シグナルを受信しました: %s", signal_name)
        if not shutdown_event.is_set():
            stop_report.arm(loop)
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

    tasks = [asyncio.create_task(_weekly_loop(shutdown_event))] if weekly else []
    if stop_by_marker:
        tasks.append(asyncio.create_task(_wait_for_stop_marker(lambda: request_shutdown("サービスの停止の指定"))))
    try:
        await hypercorn.asyncio.serve(app, hypercorn_config, shutdown_trigger=shutdown_trigger)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for_stop_marker(request_shutdown: Callable[[], None]) -> None:
    while not service_state.is_stopped():
        await asyncio.sleep(_STOP_MARKER_SECONDS)
    request_shutdown()


async def _weekly_loop(stop: asyncio.Event) -> None:
    launcher = _weekly_command.ServeLauncher()
    while not stop.is_set():
        try:
            await asyncio.to_thread(launcher.launch)
        except OSError as error:
            logger.warning("週次の作業の判定を起動できない。次の判定で再試行する: %s", error)
        except Exception:
            logger.exception("週次の作業の判定で想定外の例外が起きた。次の判定で再試行する")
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
) -> None:

    logging.basicConfig(level=logging.INFO, format=log_file.FORMAT, force=True)
    console = sys.stderr
    journal = log_files.journal_connected(console)
    if journal:
        for output in logging.getLogger().handlers:
            output.setFormatter(log_files.JournalFormatter(log_file.FORMAT))
    handler = log_file.open_handler()
    # 子へ継がせると、子が起こす`atk serve`もサービスとして振る舞う。 pyfltr: allow-comment(判断の理由)
    service = os.environ.pop(service_state.SERVICE_ENV, None) == "1"
    if service and not journal:
        # 画面のないサービスの標準エラーは回転しないファイルなので、起動の失敗だけを残す。 pyfltr: allow-comment(判断の理由)
        logging.getLogger().handlers.clear()
    logging.getLogger().addHandler(handler)
    if service and os.name != "nt":
        # 止めた指定は、次のPCの起動か`atk serve start`までとする。 pyfltr: allow-comment(判断の理由)
        service_state.clear_stopped()
    sys.setswitchinterval(_SWITCH_INTERVAL_SECONDS)
    try:
        with contextlib.redirect_stderr(log_files.StderrRecorder(console, handler, journal=journal)):
            resolved_home = storage_locations.process_home() if home is None else home
            private_notes = _wi_sync.ensure_environment(resolved_home)
            config = _atk_serve_config.resolve_config(host=host, port=port)
            logger.info("atk serveを http://%s:%s/ で配信します", config.host, config.port)
            hold = service_state.hold(
                service_state.server_record(config.port),
                started=time.time(),
                service=service,
                subject=f"ポート{config.port}のatk serve",
                next_action="そのまま使うか、動いているatk serveを止めてから再実行する",
            )
            with hold, _console_title.console_title(build_console_title(), stream=console):
                asyncio.run(
                    _serve(private_notes, config, agent_listing, weekly=True, stop_by_marker=service and os.name == "nt")
                )
    except Exception:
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
    excluded_by_config = not args.skip_serve and not _atk_serve_config.resident()
    if excluded_by_config and args.skip_agents_server:
        args.serve_parser.error("設定でatk serveが対象外のため、--skip-agents-serverを外してください。")
    repo = versions.comparison_checkout(pathlib.Path.cwd()) if comparison_json else versions.dotfiles_checkout(home)
    if repo is None:
        _next_action.report("dotfilesのチェックアウトを特定できません。", next_action="dotfilesの作業ツリーのatkで照会する")
        return 1
    serve_address = None
    if excluded_by_config and not comparison_json:
        print("atk serve: この端末に常駐させない設定（serve_service）のため照合の対象外")
    if not excluded_by_config and not args.skip_serve:
        config = _atk_serve_config.resolve_config(host=args.host, port=args.port)
        serve_address = (config.host, config.port)
    agents: tuple[bool, str | None] = (False, None)
    if not args.skip_agents_server:
        if agents_version:
            agents = agents_version()
        if not agents[0] and not comparison_json:
            print("agents_server: 担当ごとに起動した時のバージョンで動き、常駐しないため照合の対象外")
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
