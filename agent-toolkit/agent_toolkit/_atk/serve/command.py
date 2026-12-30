from __future__ import annotations

import argparse
import importlib
import pathlib
import sys
from typing import TYPE_CHECKING

from agent_toolkit._atk import child_atk as _child_atk
from agent_toolkit._atk import cli_support as _cli_support
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import published_distribution as _published_distribution

if TYPE_CHECKING:
    from agent_toolkit._atk.serve.agent_routes import AgentListing
    from agent_toolkit._atk.service_versions import AgentsVersion, IsolatedAgentsVersion


def _port_type(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise _cli_support.argument_type_error(
            f"portが整数ではない: {value}", "portは1から65535までの整数で指定する"
        ) from error
    if not 1 <= port <= 65535:
        raise _cli_support.argument_type_error(f"portが範囲外である: {value}", "portは1から65535までの整数で指定する")
    return port


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "serve_action",
        nargs="?",
        choices=("start", "stop", "logs", "versions"),
        help="サービスの起動・停止、ログの表示、または公開バージョンとの照合と共有索引で確認した非受付世代の生存数の表示",
    )
    parser.add_argument("--since", help="logsの開始日時（時差付きISO 8601かjournalctl形式、指定時は行数制限なし）")
    parser.add_argument("--priority", help="logsの重大度（例: err）")
    parser.add_argument("-f", "--follow", action="store_true", help="直近100行を表示して追従")
    parser.add_argument("--published", help="検収する公開コミットの完全OID（省略時はdotfilesのupstreamの公開先を照会）")
    parser.add_argument("--published-branch", choices=("develop", "master"), help="--publishedの配布経路")
    parser.add_argument("--skip-serve", action="store_true", help="atk serveが未導入のホストでversionsの対象から外す")
    parser.add_argument(
        "--skip-agents-server",
        action="store_true",
        help="versionsの表示から、agents_serverの行と残っている古い管理サービスの行を省く",
    )
    parser.add_argument("--comparison-json", action="store_true", help=argparse.SUPPRESS)
    parser.set_defaults(serve_parser=parser)
    parser.add_argument(
        "--host",
        default=None,
        help="待受ホスト（環境変数 AGENT_TOOLKIT_SERVE_HOST、atk configのserve_hostからも参照）",
    )
    parser.add_argument(
        "--port",
        default=None,
        type=_port_type,
        help="待受ポート（環境変数 AGENT_TOOLKIT_SERVE_PORT、atk configのserve_portからも参照）",
    )
    parser.add_argument(
        "--launched-code",
        action="store_true",
        help="公開中の配布物へ移らず、起動したコードのまま動く（作業ツリーのコードでの試走用）",
    )


def _move_to_published_distribution() -> int | None:
    launched = _child_atk.PLUGIN_ROOT
    target = _published_distribution.serving_root(launched)
    if target == launched:
        return None
    print(f"公開中の配布物{target}で起動し直す（起動したコードは{launched}）", file=sys.stderr, flush=True)
    return _published_distribution.restart_in_foreground(target, sys.argv[1:])


def _control_service(args: argparse.Namespace) -> int:
    if args.follow or args.host is not None or args.port is not None:
        args.serve_parser.error(
            f"`atk serve {args.serve_action}`は、待受を`atk config`のserve_host・serve_portから決めるため、"
            "--host・--port・--followを受け取らない。"
        )
    service = importlib.import_module("agent_toolkit._atk.serve_service")
    try:
        if args.serve_action == "start":
            config = service.start(lambda limit: _outcome.report_info(f"atk serveの応答を待っている（最大{limit:.0f}秒）"))
            _outcome.report_success(f"atk serveをサービスとして起動した（http://{config.host}:{config.port}/）")
        else:
            stopped = service.stop()
            if stopped.kept_until is not None:
                note = f"。`atk serve start`か{stopped.kept_until}まで、更新でも起動しない"
            elif stopped.was_running:
                note = "。常駐させない設定のため、次の`update-dotfiles`でサービスの登録も消える"
            else:
                note = ""
            if stopped.was_running:
                _outcome.report_success(f"atk serveのサービスを止めた{note}")
            else:
                _outcome.report_info(f"atk serveのサービスは動いていない{note}")
    except service.OperationFailedError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        return 1
    except ValueError as error:
        _cli_support.report_rejected(args, error)
        return 1
    return 0


def dispatch(
    args: argparse.Namespace,
    *,
    home: pathlib.Path,
    agent_listing: AgentListing | None = None,
    agents_version: AgentsVersion | None = None,
    isolated_agents_version: IsolatedAgentsVersion | None = None,
) -> int:
    if args.serve_action != "logs" and (args.since or args.priority):
        args.serve_parser.error("--since・--priorityは`atk serve logs`で指定してください。")
    if args.serve_action is not None and args.launched_code:
        args.serve_parser.error("--launched-codeは、start・stop・logs・versionsを付けない`atk serve`で指定してください。")
    if args.serve_action == "versions":
        if args.follow:
            args.serve_parser.error("--followは`atk serve logs`で指定してください。")
        if args.skip_serve and args.skip_agents_server:
            args.serve_parser.error("照合するサービスを1つ以上指定してください。")
        serve_cli = importlib.import_module("agent_toolkit._atk.serve.cli")
        return serve_cli.show_versions(
            args, home=home, agents_version=agents_version, isolated_agents_version=isolated_agents_version
        )
    if args.comparison_json:
        args.serve_parser.error("--comparison-jsonは`atk serve versions`で指定してください。")
    if args.published is not None or args.published_branch is not None or args.skip_serve or args.skip_agents_server:
        args.serve_parser.error(
            "--published・--published-branch・--skip-serve・--skip-agents-serverは`atk serve versions`で指定してください。"
        )
    if args.serve_action in ("start", "stop"):
        return _control_service(args)
    if args.serve_action is None and not args.launched_code and (moved := _move_to_published_distribution()) is not None:
        return moved
    serve_cli = importlib.import_module("agent_toolkit._atk.serve.cli")
    if args.serve_action == "logs":
        return serve_cli.show_logs(follow=args.follow, since=args.since, priority=args.priority)
    if args.follow:
        args.serve_parser.error("--followは`atk serve logs`で指定してください。")
    try:
        serve_cli.run(host=args.host, port=args.port, home=home, agent_listing=agent_listing)
    except ValueError as error:
        _cli_support.report_rejected(args, error)
        return 1
    return 0
