"""Codexの管理daemonへの接続を判定し、接続がないときだけ再起動するCLI。 pyfltr: allow-comment"""

import argparse
import io
import json
import shutil
import sys

import argcomplete
from agent_toolkit._common import json_lines

from pytools._internal import codex_daemon_clients, codex_runtime, common

# nativeのoperation lock最大375秒と停止猶予最大300秒に余裕を足す。  # pyfltr: allow-comment
_RESTART_TIMEOUT = 720.0
_POSTPONED = 2


def main(argv: list[str] | None = None) -> int:
    """判定結果を表示し、接続がなければ再起動する。 pyfltr: allow-comment

    終了コードは、再起動した・不要・`--check`で接続なしが0、延期（接続あり・判定不能）が2、再起動の失敗が1。
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description=(
            "Codexの管理daemon（codex app-server daemon）への接続を判定し、接続が無い時だけ再起動する。"
            "新規接続を止め、進行中の作業が終わった後に実行する。"
            "終了コードは再起動した・不要・--checkで接続なしが0、延期が2、再起動の失敗が1。"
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
    return _restart()


def _restart() -> int:
    codex = shutil.which("codex")
    if codex is None:
        print("再起動の失敗: codexが見つからない。PATHを確認して再実行する。", file=sys.stderr)
        return 1
    result = common.run_subprocess(
        [codex, "app-server", "daemon", "restart"],
        timeout=_RESTART_TIMEOUT,
        tag="codex",
        env=codex_runtime.shared_daemon_environment(),
    )
    if result is None:
        print(
            "再起動の失敗: codexを起動できないか、時間内に終わらなかった。`codex app-server daemon version`で状態を確認する。",
            file=sys.stderr,
        )
        return 1
    status = _status(result.stdout)
    if result.returncode != 0 or status != "restarted":
        detail = (result.stderr or result.stdout).strip()[-2000:]
        print(
            f"再起動の失敗: 終了コード{result.returncode}、status={status}: {detail}。"
            "`codex app-server daemon version`で状態を確認し、停止したままなら`codex app-server daemon start`で起動する。",
            file=sys.stderr,
        )
        return 1
    print("再起動した: codex app-server daemon restart（status=restarted）")
    return 0


def _status(stdout: str) -> str | None:
    for line in reversed(json_lines.split_lines(stdout)):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("status"), str):
            return value["status"]
    return None


if __name__ == "__main__":
    raise SystemExit(main())
