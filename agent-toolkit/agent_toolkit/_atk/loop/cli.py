from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import typing
import uuid

import pydantic

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import judgments, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.run_skill_state import RUN_ID_ENV
from agent_toolkit._common import display_time, skill_modes

WAIT_SECONDS = 60.0
_POLL_SECONDS = 0.5
_LANE_OPERATIONS = ("pause", "resume", "abandon", "message")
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


def cmd_run(args: argparse.Namespace) -> int:
    return runner.run(once=args.once)


def submit(
    kind: typing.Literal["action", "abort", "abort_cancel"],
    *,
    action: m.Action | None = None,
    lane: m.LaneRef | None = None,
) -> str:
    """要求を受付箱`inbox/`へ1件置き、要求IDを返す。  pyfltr: allow-comment

    取り込みはスケジューラーの次の周期で行う。
    """
    now = time.time()
    request = m.InboxRequest(request_id=f"cli-{int(now)}-{uuid.uuid4().hex[:8]}", at=now, kind=kind, action=action, lane=lane)
    loop_store.submit_request(loop_store.root(), request)
    return request.request_id


class _Refused(Exception):
    def __init__(self, message: str, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


def _add_wait(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--wait",
        type=float,
        default=WAIT_SECONDS,
        metavar="SECONDS",
        help=f"処置を待つ秒数（既定{int(WAIT_SECONDS)}）。0は待たずに要求IDを返す。",
    )


def build_lane_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("operation", choices=_LANE_OPERATIONS, help="pause・resume・abandon・message")
    parser.add_argument("lane_id", metavar="LANE", help="対象のレーン（lane-01など。statusで確かめる）")
    parser.add_argument("--uid", required=True, help="合意の前にstatusで確かめたレーンのuid。実体が変わっていたら適用しない")
    parser.add_argument(
        "--generation",
        type=int,
        help="合意の前にstatusで確かめたレーンの世代（resumeとmessageでは必須）。相が進んでいたら適用しない",
    )
    parser.add_argument("--reason", help="abandonの理由（abandonでは必須）")
    parser.add_argument("--text", help="messageで作業中の担当へ送る本文（messageでは必須）")
    _add_wait(parser)


def build_selection_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("operation", choices=("pause", "resume"), help="pauseで新しい選定を止め、resumeで再開する")
    _add_wait(parser)


def build_capacity_cap_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("max", metavar="MAX", help="並行レーン数の上限（1以上の整数）。noneで上限を外す")
    _add_wait(parser)


def build_set_priority_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", metavar="FILENAME", help="キューのWIのファイル名")
    parser.add_argument("level", choices=("urgent", "normal"), help="urgentかnormal")
    parser.add_argument("--reason", required=True, help="優先区分を変える理由")
    _add_wait(parser)


def cmd_request(args: argparse.Namespace) -> int:
    """ユーザーと合意した操作を要求として受付箱へ書き、処置を待って結果を返す。  pyfltr: allow-comment"""
    try:
        action, lane = _action(args)
    except _Refused as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        return 2
    except pydantic.ValidationError as error:
        outcome.report_failure(f"操作の形が誤っている: {error}", next_action="--helpで引数を確かめて再実行する")
        return 2
    return _await_response(submit("action", action=action, lane=lane), args.wait)


def _action(args: argparse.Namespace) -> tuple[typing.Any, m.LaneRef | None]:
    command = args.process_loop_subcommand
    if command == "selection":
        kind = f"{args.operation}_selection"
        return m.ACTION.validate_python({"kind": kind}), None
    if command == "capacity-cap":
        limit = None if args.max == "none" else _positive(args.max)
        return m.SetCapacityCap(kind="set_capacity_cap", max=limit), None
    if command == "set-priority":
        return m.SetPriority(kind="set_priority", file=args.file, level=args.level, reason=args.reason), None
    fields: dict[str, typing.Any] = {"kind": f"{args.operation}_lane", "lane_id": args.lane_id}
    for name, operation in (("reason", "abandon"), ("text", "message")):
        value = getattr(args, name)
        if (args.operation == operation) != (value is not None):
            raise _Refused(
                f"--{name}は{operation}の時だけ指定する（{operation}では必須）", next_action="引数を直して再実行する"
            )
        if value is not None:
            fields[name] = value
    if args.operation in ("resume", "message") and args.generation is None:
        raise _Refused(f"{args.operation}では--generationが必須", next_action="statusでレーンの世代を確かめて再実行する")
    return m.ACTION.validate_python(fields), _lane_ref(args.lane_id, args.uid, args.generation)


def _positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise _Refused(f"MAXは1以上の整数かnoneで指定する（{text}）", next_action="値を直して再実行する")
    return value


def _lane_ref(lane_id: str, uid: str, generation: int | None) -> m.LaneRef:
    """合意した時点のレーンの実体と相。スケジューラーは受付時に今のレーンと照合し、別の実体へ適用しない。  pyfltr: allow-comment

    世代を省いた操作（pauseとabandon）は世代を照合しないので、今の世代を添える。
    """
    try:
        state = m.LoopState.model_validate_json((loop_store.root() / "state.json").read_bytes())
    except (OSError, ValueError) as error:
        raise _Refused(
            f"常駐スケジューラーの状態を読めない: {error}", next_action="atk wi process-loop statusで記録を確かめる"
        ) from None
    lane = state.lanes.get(lane_id)
    if lane is None:
        running = "、".join(state.lanes) or "なし"
        raise _Refused(
            f"{lane_id}は稼働中のレーンに無い（稼働中: {running}）", next_action="atk wi process-loop statusでレーンを確かめる"
        )
    seen = m.LaneRef(uid=uid, generation=lane.generation if generation is None else generation)
    if lane.ref() != seen:
        raise _Refused(
            f"{lane_id}は合意した時点（uid {seen.uid}{'' if generation is None else f'、世代 {generation}'}）と変わった"
            f"（今はuid {lane.uid}、世代 {lane.generation}、{lane.phase}）",
            next_action="atk wi process-loop statusで今のレーンを確かめ、ユーザーと合意し直す",
        )
    return seen


def _await_response(request_id: str, wait: float) -> int:
    directory = loop_store.root()
    path = directory / "responses" / f"{request_id}.json"
    running = runner.is_running(directory)
    deadline = time.monotonic() + max(wait, 0.0)
    while running and not path.exists() and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
    try:
        response = m.Response.model_validate_json(path.read_bytes())
    except OSError, ValueError:
        detail = "待つ時間内に処置が無い" if running else "常駐スケジューラーが停止中で、次の起動で取り込む"
        print(
            json.dumps(
                {"request_id": request_id, "status": "pending", "detail": detail, "response": str(path)}, ensure_ascii=False
            )
        )
        return 0
    result = {"request_id": request_id, **response.model_dump(mode="json", include={"status", "text", "actions"})}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if response.status == "handled" else 1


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
    except loop_store.UnreadableRecord as error:
        print(f"常駐スケジューラーの記録を読めない: {error}。{error.next_action}")
        return
    except (OSError, ValueError) as error:
        print(f"常駐スケジューラーの記録を読めない: {error}")
        return
    state = store.state
    print(
        f"状態: {state.mode}、選定{'停止中' if state.selection_paused else '稼働'}、レーン{len(state.lanes)}本、"
        f"判断中{len(state.judgments)}件、処置待ちの要求{len(state.waiting_responses)}件、記録{state.last_seq}件"
    )
    for lane in state.lanes.values():
        print(
            f"  {lane.lane_id} {lane.repo} {lane.phase} {_clock(lane.phase_since)}〜 {', '.join(lane.wis)}"
            f"（uid {lane.uid}、世代 {lane.generation}）"
        )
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
