"""`atk wi process-loop`のスーパーバイザーの操作。  pyfltr: allow-comment

`run`・`status`・`snapshot`・`tell`・`handoff`・`exec`・`judgment`・`periodic-done`・`stop`を扱う。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import time

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import children, judgment, periodic, runner, service, snapshot
from agent_toolkit._common import delegated_session, display_time
from agent_toolkit._common.atomic_file import atomic_write

USAGE_ERROR = 2


def build_run_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--launched-code",
        action="store_true",
        help="公開中の配布物へ移らず、起動したコードのまま動く（作業ツリーのコードでの試走用）",
    )


def cmd_run(args: argparse.Namespace) -> int:
    return runner.run(launched_code=args.launched_code)


def _state(directory: pathlib.Path) -> dict:
    try:
        value = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _count_text(value: int | None) -> str:
    return "未確認" if value is None else f"{value}件"


def print_throughput(private_notes: pathlib.Path, now: float) -> None:
    """process-loop画面と同じ定義の採用件数を書く。

    オーケストレーターと監査役が`exec`なしで読めるようにする。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.serve import process_loop_status, wi_operations  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    counts = process_loop_status.throughput(wi_operations.Operations(private_notes), now)
    short, long = counts["windows"]
    print(
        f"採用（マージ用AWIを除く）: 直近3時間 {_count_text(long['adopted_regular'])}、"
        f"直近30分 {_count_text(short['adopted_regular'])}"
        f"（マージ用AWIを含めると直近3時間 {_count_text(long['adopted'])}）"
    )
    print(f"着手できる通常のAWI: {_count_text(counts['ready_regular'])}")


def print_status(private_notes: pathlib.Path | None = None) -> None:
    directory = runner.root()
    if runner.is_running(directory):
        pid = (runner.read_heartbeat(directory) or {}).get("pid", "不明")
        print(f"スーパーバイザー: 稼働中（PID {pid}）")
    else:
        print("スーパーバイザー: 停止（atk wi process-loop runで起動する）")
    if (line := service.status_line()) is not None:
        print(line)
    state = _state(directory)
    if state.get("orchestrator"):
        print(f"オーケストレーター: {state['orchestrator']}（第{state.get('generation', '?')}世代）")
    if isinstance(started := state.get("audit_started_at"), (int, float)):
        running = f"実行中 {state['audit_session']}" if state.get("audit_session") else "待機中"
        last = directory / "audit" / "last.md"
        print(f"監査役: {running}（最後の起動 {display_time.format_display_time(started)}、結果 {last}）")
    if state.get("supervisor_id"):
        print(f"スーパーバイザーの会話ID: {state['supervisor_id']}（担当・レーン・WIのリースの所有者）")
    try:
        stopped = json.loads((directory / "stopped.json").read_text(encoding="utf-8"))
        if isinstance(resume := stopped.get("resume_at"), (int, float)):
            resume_text = display_time.format_display_time(resume)
            print(f"オーケストレーターの起動を休止中: {stopped.get('detail')}（{resume_text}に再び試す）")
        else:
            print(f"止まった理由: {stopped.get('detail')}")
    except OSError, ValueError, AttributeError:
        pass
    if private_notes is not None:
        print_throughput(private_notes, time.time())
    print(f"記録: {directory}")


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", metavar="TEXT", help="オーケストレーターへ伝える本文（ユーザーと合意した内容）")


def cmd_tell(args: argparse.Namespace) -> int:
    """ユーザーと合意した内容をスーパーバイザーの受付箱へ置く。  pyfltr: allow-comment

    スーパーバイザーはオーケストレーターのturnの区切りで次の伝言に含めて送る。
    """
    if delegated_session.is_delegated(os.environ):
        outcome.report_failure(
            "オーケストレーターへ伝えられるのはユーザーが起動した会話だけ",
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
        outcome.report_success(
            f"オーケストレーターへ伝える内容を受け付けた。オーケストレーターのturnの区切りで届く（{target}）"
        )
    else:
        outcome.report_success(f"スーパーバイザーが止まっているので、次のatk wi process-loop runの後に届く（{target}）")
    return 0


def build_handoff_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--file", required=True, metavar="PATH", help="後任への引き継ぎを書いたUTF-8のファイル")


def _own_session() -> str | None:
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        if value := os.environ.get(name):
            return value
    return None


def cmd_handoff(args: argparse.Namespace) -> int:
    """オーケストレーターが自分の交代を求める。  pyfltr: allow-comment

    引き継ぎをスーパーバイザーの記録へ写し、オーケストレーターのturnの終了でスーパーバイザーが後任を起動する。
    """
    directory = runner.root()
    current = _state(directory).get("orchestrator")
    session = _own_session()
    if not current or session != current:
        outcome.report_failure(
            "交代を求められるのは今のオーケストレーターの会話だけ",
            next_action="オーケストレーターの会話から実行する。今のオーケストレーターはatk wi process-loop statusで確かめる",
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
    outcome.report_success(f"交代を求めた。turnを終えるとスーパーバイザーが後任を起動する（引き継ぎ: {target}）")
    return 0


def build_exec_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "argv", nargs=argparse.REMAINDER, metavar="ATK_ARGS", help="スーパーバイザーの会話IDで実行するatkの引数（--の後）"
    )


def cmd_exec(args: argparse.Namespace) -> int:
    """オーケストレーターのatkの操作をスーパーバイザーの会話IDで実行する。  pyfltr: allow-comment

    担当・レーン・WIのリースの所有を交代で失わないため。
    """
    directory = runner.root()
    state = _state(directory)
    current = state.get("orchestrator")
    if not current or _own_session() != current:
        outcome.report_failure(
            "スーパーバイザーの会話IDで実行できるのは今のオーケストレーターの会話だけ",
            next_action="オーケストレーターの会話から実行する。今のオーケストレーターはatk wi process-loop statusで確かめる",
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
        outcome.report_success("スーパーバイザーは止まっている")
        return 0
    atomic_write(directory / "stop.json", json.dumps({"at": time.time()}))
    message = "停止を求めた。スーパーバイザーはオーケストレーターのturnの区切りで止まる。担当とWIのリースはそのまま残る"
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
    """オーケストレーターが済ませた定期の仕事を記録する。  pyfltr: allow-comment

    スーパーバイザーはこの時刻から次の期日を数える。
    """
    periodic.record(runner.root(), _own_session(), list(args.jobs))
    outcome.report_success(f"定期の仕事の実施を記録した（{'・'.join(args.jobs)}）。次の期日は今から30分後")
    return 0


def build_snapshot_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="機械可読なJSONで出力する")


def cmd_snapshot(args: argparse.Namespace) -> int:
    """process-loopの処理量・滞留・レーン・負荷のスナップショットを出力する。  pyfltr: allow-comment"""
    data = snapshot.collect()
    print(snapshot.dumps_json(data) if args.json else snapshot.format_text(data))
    return 0
