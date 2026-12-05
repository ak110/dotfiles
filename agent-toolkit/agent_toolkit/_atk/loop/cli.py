from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import typing
import uuid

from agent_toolkit._atk import environment, outcome
from agent_toolkit._atk.loop import judgments, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.run_skill_state import RUN_ID_ENV
from agent_toolkit._common import display_time, skill_modes

_RESUBMIT = (
    "誤りを直した結果を同じコマンドで出し直す。形は`atk wi process-loop decision-submit --judgment <ID> --schema`で確かめる"
)


def build_decision_submit_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--judgment", required=True, metavar="ID", help="担当する判断の識別子。")
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--file", metavar="PATH", help="結果のJSONを書いたUTF-8のファイル。`-`は標準入力から読む。")
    operation.add_argument("--schema", action="store_true", help="入力の所在と結果のJSON Schemaを表示する。")


def cmd_decision_submit(args: argparse.Namespace) -> int:
    assigned = os.environ.get(skill_modes.PROCESS_LOOP_JUDGMENT_ENV)
    if assigned and assigned != args.judgment:
        outcome.report_failure(
            f"この会話が担当する判断は{assigned}で、{args.judgment}の結果は出せない",
            next_action=f"--judgment {assigned}を指定する",
        )
        return 2
    try:
        if args.schema:
            source = judgments.read_input(args.judgment)
            print(
                json.dumps(
                    {
                        "judgment_id": args.judgment,
                        "kind": source.kind,
                        "input": str(judgments.input_path(args.judgment)),
                        "result_schema": judgments.result_schema(source.kind),
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        text = sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).read_text(encoding="utf-8")
    except judgments.DecisionError as error:
        outcome.report_failure(str(error), next_action=_RESUBMIT)
        return 1
    except OSError as error:
        outcome.report_failure(f"結果のファイルを読めない: {error}", next_action="--fileへ実在するファイルを指定する")
        return 1
    try:
        path = judgments.submit(args.judgment, text, run_id=os.environ.get(RUN_ID_ENV) or None)
    except judgments.DecisionError as error:
        outcome.report_failure(str(error), next_action=_RESUBMIT)
        return 1
    except OSError as error:
        outcome.report_failure(
            f"判断{args.judgment}の結果を保存できない（{judgments.result_path(args.judgment)}）: {error}",
            next_action="保存先の権限と空き容量を確かめ、同じコマンドを再実行する",
        )
        return 1
    print(json.dumps({"judgment_id": args.judgment, "result": str(path)}, ensure_ascii=False))
    return 0


def build_run_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--once",
        action="store_true",
        help="起動の時に選定し、選定できるWIが無く、レーン・判断・要求・公開が全て終わったら停止する。",
    )
    parser.add_argument("--comment", metavar="TEXT", help="起動の時に受付箱へ置くコメント（最初の周期で判断する）。")
    parser.add_argument("--urgent", action="store_true", help="--commentを急ぎのコメントにする。")


def cmd_run(args: argparse.Namespace) -> int:
    if args.urgent and args.comment is None:
        outcome.report_failure("--urgentは--commentと一緒に指定する", next_action="--commentでコメントの本文を渡す")
        return 2
    # 配布物の世代の変化で起動し直した時は同じ引数で来るので、コメントを置き直さない。  # pyfltr: allow-comment
    if args.comment is not None and runner.RESTARTED_ENV not in os.environ:
        if environment.is_agent_environment() or not environment.is_human_terminal():
            outcome.report_failure(
                "--commentはユーザーの発言として記録するため、エージェント環境でない対話端末でだけ受け付ける",
                next_action="エージェントからの依頼はWIに書くか、ユーザーへ画面（atk serve）からのコメントを頼む",
            )
            return 2
        if not args.comment.strip():
            outcome.report_failure("--commentの本文が空である", next_action="本文を書いて再実行する")
            return 2
        request_id = submit("comment", body=args.comment, urgent=args.urgent)
        print(f"コメントを受付箱へ置いた（{request_id}）", flush=True)
    return runner.run(once=args.once)


def submit(kind: typing.Literal["comment", "abort", "abort_cancel"], *, body: str = "", urgent: bool = False) -> str:
    """CLIの要求を受付箱`inbox/cli/`へ1件置き、要求IDを返す。  pyfltr: allow-comment

    取り込みはスケジューラーの次の周期で行う。
    """
    now = time.time()
    request = m.InboxRequest(request_id=f"cli-{int(now)}-{uuid.uuid4().hex[:8]}", at=now, kind=kind, body=body, urgent=urgent)
    loop_store.submit_request(loop_store.root(), request, channel="cli")
    return request.request_id


def cmd_abort() -> int:
    request_id = submit("abort")
    outcome.report_success(f"常駐スケジューラーへ中断を要求した（{request_id}）。統合中のレーンと公開の終了を待って止まる")
    return 0


def cmd_abort_cancel() -> int:
    request_id = submit("abort_cancel")
    outcome.report_success(
        f"常駐スケジューラーへ中断の取消を要求した（{request_id}）。処置は`atk wi process-loop status`で確かめる"
    )
    return 0


def print_status() -> None:
    directory = loop_store.root()
    if not (directory / "events.jsonl").exists() and not (directory / "base.json").exists():
        print("常駐スケジューラー: 記録なし（atk wi process-loop runで起動する）")
        return
    heartbeat = loop_store.read_heartbeat(directory) or {}
    if runner.is_running(directory):
        cycle = heartbeat.get("cycle_at")
        last = _clock(cycle) if isinstance(cycle, (int, float)) else "不明"
        pid, version = heartbeat.get("pid", "不明"), heartbeat.get("version")
        print(f"常駐スケジューラー: 稼働中（PID {pid}、最後の周期 {last}、バージョン {version}）")
    else:
        print("常駐スケジューラー: 停止")
    try:
        store = loop_store.Store(directory, writer=False)
    except (OSError, ValueError) as error:
        print(f"常駐スケジューラーの記録を読めない: {error}")
        return
    state = store.state
    print(
        f"状態: {state.mode}、選定{'停止中' if state.selection_paused else '稼働'}、レーン{len(state.lanes)}本、"
        f"判断中{len(state.judgments)}件、未処置の要求{len(state.requests)}件、記録{state.last_seq}件"
    )
    for lane in state.lanes.values():
        print(f"  {lane.lane_id} {lane.repo} {lane.phase} {_clock(lane.phase_since)}〜 {', '.join(lane.wis)}")
    try:
        copy = m.LoopState.model_validate_json(store.state_path.read_bytes())
        replayed, _ = store.replay()
    except (OSError, ValueError) as error:
        print(f"写しの照合: できない（{error}）")
    else:
        if copy.last_seq != replayed.last_seq:
            print(f"写しの照合: 写しは記録{copy.last_seq}件まで（記録は{replayed.last_seq}件。次の周期で写しへ反映する）")
        else:
            print("写しの照合: " + ("一致" if copy == replayed else "不一致（state.jsonを消すと次の起動で記録から作り直す）"))
    reports = store.read_reports(limit=1)
    if reports:
        print(f"最新の報告: {reports[0].report_id} {reports[0].headline}")


def _clock(stamp: float) -> str:
    return display_time.format_display_time(stamp)
