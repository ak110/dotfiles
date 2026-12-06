"""`atk wi process-loop`の監督の操作（`run`・`status`・`handoff`・`stop`）。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import time

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import children, runner
from agent_toolkit._common import delegated_session
from agent_toolkit._common.atomic_file import atomic_write

NOT_IMPLEMENTED = 2


def cmd_run() -> int:
    return runner.run()


def _state(directory: pathlib.Path) -> dict:
    try:
        value = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def print_status() -> None:
    directory = runner.root()
    if runner.is_running(directory):
        pid = (runner.read_heartbeat(directory) or {}).get("pid", "不明")
        print(f"監督: 稼働中（PID {pid}）")
    else:
        print("監督: 停止（atk wi process-loop runで起動する）")
    state = _state(directory)
    if state.get("orchestrator"):
        print(f"統括: {state['orchestrator']}（第{state.get('generation', '?')}世代）")
    try:
        stopped = json.loads((directory / "stopped.json").read_text(encoding="utf-8"))
        print(f"止まった理由: {stopped.get('detail')}")
    except OSError, ValueError, AttributeError:
        pass
    print(f"記録: {directory}")


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", metavar="TEXT", help="統括へ伝える本文（ユーザーと合意した内容）")


def build_handoff_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--file", required=True, metavar="PATH", help="後任への引き継ぎを書いたUTF-8のファイル")


def _own_session() -> str | None:
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        if value := os.environ.get(name):
            return value
    return None


def cmd_handoff(args: argparse.Namespace) -> int:
    """統括が自分の交代を求める。引き継ぎを監督の記録へ写し、統括のturnの終了で監督が後任を起動する。  pyfltr: allow-comment"""
    directory = runner.root()
    current = _state(directory).get("orchestrator")
    session = _own_session()
    if not current or session != current:
        outcome.report_failure(
            "交代を求められるのは今の統括の会話だけ",
            next_action="統括の会話から実行する。今の統括はatk wi process-loop statusで確かめる",
        )
        return NOT_IMPLEMENTED
    source = pathlib.Path(args.file).expanduser().absolute()
    try:
        note = source.read_text(encoding="utf-8")
    except OSError as error:
        outcome.report_failure(f"引き継ぎを読めない: {error}", next_action="引き継ぎを書いたファイルの絶対パスを渡す")
        return NOT_IMPLEMENTED
    target = directory / "handoffs" / f"{current}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, note)
    atomic_write(
        directory / "handoff.json",
        json.dumps({"session_id": current, "note": str(target), "at": time.time()}, ensure_ascii=False),
    )
    outcome.report_success(f"交代を求めた。turnを終えると監督が後任を起動する（引き継ぎ: {target}）")
    return 0


def build_exec_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("argv", nargs=argparse.REMAINDER, metavar="ATK_ARGS", help="監督の会話IDで実行するatkの引数（--の後）")


def cmd_exec(args: argparse.Namespace) -> int:
    """統括のatkの操作を監督の会話IDで実行する。担当・レーン・WIのリースの所有を交代で失わないため。  pyfltr: allow-comment"""
    directory = runner.root()
    state = _state(directory)
    current = state.get("orchestrator")
    if not current or _own_session() != current:
        outcome.report_failure(
            "監督の会話IDで実行できるのは今の統括の会話だけ",
            next_action="統括の会話から実行する。今の統括はatk wi process-loop statusで確かめる",
        )
        return NOT_IMPLEMENTED
    argv = args.argv[1:] if args.argv[:1] == ["--"] else list(args.argv)
    if not argv:
        outcome.report_failure("実行するatkの引数が無い", next_action="exec -- <サブコマンド> ...の形で渡す")
        return NOT_IMPLEMENTED
    completed = subprocess.run(children.argv(argv), env=children.environment(state["supervisor_id"]), check=False)
    return completed.returncode


def cmd_stop() -> int:
    directory = runner.root()
    if not runner.is_running(directory):
        outcome.report_success("監督は止まっている")
        return 0
    atomic_write(directory / "stop.json", json.dumps({"at": time.time()}))
    outcome.report_success("停止を求めた。監督は統括のturnの区切りで止まる。担当とWIのリースはそのまま残る")
    return 0


def not_implemented(command: str, unit: str) -> int:
    outcome.report_failure(f"atk wi process-loop {command}は未実装（{unit}で実装）", next_action=f"{unit}が入った版で実行する")
    return NOT_IMPLEMENTED
