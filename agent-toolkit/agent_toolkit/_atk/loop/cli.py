from __future__ import annotations

import argparse

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import runner


def cmd_run() -> int:
    return runner.run()


def print_status() -> None:
    directory = runner.root()
    if runner.is_running(directory):
        pid = (runner.read_heartbeat(directory) or {}).get("pid", "不明")
        print(f"監督: 稼働中（PID {pid}）")
    else:
        print("監督: 停止（atk wi process-loop runで起動する）")


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", metavar="TEXT", help="統括へ伝える本文（ユーザーと合意した内容）")


def build_handoff_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--file", required=True, metavar="PATH", help="後任への引き継ぎを書いたUTF-8のファイル")


def not_implemented(command: str, unit: str) -> int:
    outcome.report_failure(f"atk wi process-loop {command}は未実装（{unit}で実装）", next_action=f"{unit}が入った版で実行する")
    return runner.NOT_IMPLEMENTED
