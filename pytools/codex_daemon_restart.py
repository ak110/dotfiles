import argparse
import sys

import argcomplete
from agent_toolkit._atk import outcome

from pytools._internal import codex_daemon_clients, restart_codex_daemon

_POSTPONED = 2


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(
        description=(
            "Codexの管理daemon（codex app-server daemon）への接続と実行中のturnを判定し、どちらも無い時だけ再起動する。"
            "終了コードは再起動した・不要・--checkで再起動できるが0、延期が2、再起動の失敗が1。"
        )
    )
    parser.add_argument("--check", action="store_true", help="判定だけを行い、再起動しない")
    argcomplete.autocomplete(parser)
    args = parser.parse_args(argv)
    judgement = codex_daemon_clients.judge()
    for line in codex_daemon_clients.describe(judgement):
        print(line)
    if judgement.verdict == "not-running":
        return 0
    if judgement.verdict != "no-clients":
        return _POSTPONED
    if args.check:
        print("`--check`のため再起動していない。再起動は`codex-daemon-restart`を実行する。")
        return 0
    if (failure := restart_codex_daemon.restart()) is not None:
        print(failure, file=sys.stderr)
        return 1
    print("再起動した: codex app-server daemon restart（status=restarted）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
