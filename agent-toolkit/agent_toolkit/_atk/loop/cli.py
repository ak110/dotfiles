"""`atk wi process-loop`の監督の操作。  pyfltr: allow-comment

`run`・`status`・`tell`・`handoff`・`exec`・`judgment`・`periodic-done`・`stop`を扱う。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import time

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import children, judgment, periodic, runner, service
from agent_toolkit._common import delegated_session
from agent_toolkit._common.atomic_file import atomic_write

USAGE_ERROR = 2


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
    if (line := service.status_line()) is not None:
        print(line)
    state = _state(directory)
    if state.get("orchestrator"):
        print(f"統括: {state['orchestrator']}（第{state.get('generation', '?')}世代）")
    if state.get("supervisor_id"):
        print(f"監督の会話ID: {state['supervisor_id']}（担当・レーン・WIのリースの所有者）")
    try:
        stopped = json.loads((directory / "stopped.json").read_text(encoding="utf-8"))
        print(f"止まった理由: {stopped.get('detail')}")
    except OSError, ValueError, AttributeError:
        pass
    print(f"記録: {directory}")


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", metavar="TEXT", help="統括へ伝える本文（ユーザーと合意した内容）")


def cmd_tell(args: argparse.Namespace) -> int:
    """ユーザーと合意した内容を監督の受付箱へ置く。監督は統括のturnの区切りで次の伝言に含めて送る。  pyfltr: allow-comment"""
    if delegated_session.is_delegated(os.environ):
        outcome.report_failure(
            "統括へ伝えられるのはユーザーが起動した会話だけ",
            next_action="ユーザーに/interveneの会話から伝えてもらう",
        )
        return USAGE_ERROR
    text = args.text.strip()
    if not text:
        outcome.report_failure("伝える本文が空", next_action="ユーザーと合意した内容を本文に渡す")
        return USAGE_ERROR
    directory = runner.root()
    target = directory / "inbox" / f"{time.time_ns()}-{os.getpid()}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, json.dumps({"at": time.time(), "text": text}, ensure_ascii=False))
    if runner.is_running(directory):
        outcome.report_success(f"統括へ伝える内容を受け付けた。統括のturnの区切りで届く（{target}）")
    else:
        outcome.report_success(f"監督が止まっているので、次のatk wi process-loop runの後に届く（{target}）")
    return 0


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
        return USAGE_ERROR
    source = pathlib.Path(args.file).expanduser().absolute()
    try:
        note = source.read_text(encoding="utf-8")
    except OSError as error:
        outcome.report_failure(f"引き継ぎを読めない: {error}", next_action="引き継ぎを書いたファイルの絶対パスを渡す")
        return USAGE_ERROR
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
        return USAGE_ERROR
    argv = args.argv[1:] if args.argv[:1] == ["--"] else list(args.argv)
    if not argv:
        outcome.report_failure("実行するatkの引数が無い", next_action="exec -- <サブコマンド> ...の形で渡す")
        return USAGE_ERROR
    completed = subprocess.run(children.argv(argv), env=children.environment(state["supervisor_id"]), check=False)
    return completed.returncode


def cmd_stop() -> int:
    directory = runner.root()
    if not runner.is_running(directory):
        outcome.report_success("監督は止まっている")
        return 0
    atomic_write(directory / "stop.json", json.dumps({"at": time.time()}))
    message = "停止を求めた。監督は統括のturnの区切りで止まる。担当とWIのリースはそのまま残る"
    if service.supported() and service.unit_path().exists():
        message += "。サービスは有効のままなので、PCの再起動後に再び起動する"
        message += f"（止めたままにするなら設定{service.SETTING}をfalseにする）"
    outcome.report_success(message)
    return 0


def build_judgment_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("field", choices=("lane-reason", "action"), help="増やさない理由か、判断が要る打ち手")
    value = parser.add_mutually_exclusive_group(required=True)
    value.add_argument("--text", help="表示する短い本文")
    value.add_argument("--clear", action="store_true", help="記録を取り消す")


def cmd_judgment(args: argparse.Namespace) -> int:
    text = "" if args.clear else args.text.strip()
    if not text and not args.clear:
        raise ValueError("判断の本文を指定するか、--clearで記録を取り消す")
    judgment.update(runner.root(), _own_session(), args.field.replace("-", "_"), text)
    outcome.report_success("判断の記録を更新した")
    return 0


def build_periodic_done_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "jobs", nargs="+", choices=periodic.KEYS, metavar="JOB", help=f"済ませた定期の仕事（{'・'.join(periodic.KEYS)}）"
    )


def cmd_periodic_done(args: argparse.Namespace) -> int:
    """統括が済ませた定期の仕事を記録する。監督はこの時刻から次の期日を数える。  pyfltr: allow-comment"""
    periodic.record(runner.root(), _own_session(), list(args.jobs))
    outcome.report_success(f"定期の仕事の実施を記録した（{'・'.join(args.jobs)}）。次の期日は今から30分後")
    return 0
