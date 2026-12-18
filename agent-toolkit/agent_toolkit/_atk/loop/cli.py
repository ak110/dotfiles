"""`atk wi process-loop`のスーパーバイザーの操作。  pyfltr: allow-comment

`run`・`status`・`snapshot`・`candidates`・`tell`・`handoff`・`exec`・`judgment`・`periodic-done`・`stop`を扱う。
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import pathlib
import re
import subprocess
import time
from typing import Any

import filelock

from agent_toolkit._atk import outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import (
    children,
    intake_status,
    judgment,
    message_box,
    orchestrator_identity,
    orchestrator_status,
    periodic,
    report_history,
    runner,
    selection,
    service,
    sessions,
    snapshot,
    state_file,
    supervisor_records,
)
from agent_toolkit._atk.wi import formatters, lease, listing_candidates
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import delegated_session, display_time, storage_locations
from agent_toolkit._common import private_notes as notes_location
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


def _count_text(value: int | None) -> str:
    return "未確認" if value is None else f"{value}件"


def print_throughput(private_notes: pathlib.Path, now: float) -> None:
    """process-loop画面と同じ定義の採用件数を書く。

    オーケストレーターと監査役が`exec`なしで読めるようにする。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.serve import process_loop_status, wi_operations  # noqa: PLC0415

    counts = process_loop_status.throughput(wi_operations.Operations(private_notes), now, judged=True)
    short, long = counts["windows"]
    print(
        f"採用（マージ用AWIを除く）: 直近3時間 {_count_text(long['adopted_regular'])}、"
        f"直近30分 {_count_text(short['adopted_regular'])}"
        f"（マージ用AWIを含めると直近3時間 {_count_text(long['adopted'])}）、"
        f"直近3時間の{process_loop_status.target_text(long['adopted_regular'], counts['backlog_regular'])}"
    )
    print(
        f"着手できる通常のAWI: 未着手（inbox） {_count_text(counts['ready_regular'])}、"
        f"処理中（processing）を含めると {_count_text(counts['ready_regular_with_processing'])}"
        "（どちらも依存先と一緒に処理できるAWIを含む）"
    )


def build_status_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "別のホストのatk serveが読む、このホストのスーパーバイザーの状況"
            "（稼働、レーン本数、直近30分の採用件数、停止）をJSONで出力する"
        ),
    )
    parser.add_argument("--at", type=float, help="--jsonの集計時刻（UNIX秒）。省略時は現在")
    parser.add_argument("--previous", type=int, help="旧版のatk serveとの互換のために受け取り、使わない")


def print_status_json(private_notes: pathlib.Path, args: argparse.Namespace) -> None:
    from agent_toolkit._atk.serve import process_loop_status, wi_operations  # noqa: PLC0415

    now = time.time() if args.at is None else args.at
    data = process_loop_status.collect(wi_operations.Operations(private_notes), runner.root(), now, args.previous)
    print(json.dumps(data, ensure_ascii=False))


_FOREGROUND_LOGS = "前景で起動した場合は起動元の端末でログを確かめる"


def cmd_logs(since: str | None = None, priority: str | None = None) -> int:
    if not service.supported():
        outcome.report_failure("systemdのユーザーサービスを照会できるLinux環境ではない", next_action=_FOREGROUND_LOGS)
        return 1
    status = service.diagnostic_status()
    journal = service.diagnostic_journal(since, priority)
    fields = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
    load, active, substate, result = (fields.get(key, "") for key in ("LoadState", "ActiveState", "SubState", "Result"))
    if load == "not-found":
        print(f"サービス: {service.UNIT} は見つからない。")
    elif load and active:
        details = [f"稼働状態: {active}"]
        if substate and substate != active:
            details.append(f"詳細: {substate}")
        if load != "loaded":
            details.append(f"読込状態: {load}")
        if result and result != "success":
            details.append(f"実行結果: {result}")
        print(f"サービス: {service.UNIT}（{'、'.join(details)}）")
    print(f"ログ: {service.UNIT}" if since else f"直近ログ: {service.UNIT}（最大80行）")
    if journal.stdout.strip() not in ("", "-- No entries --"):
        print(journal.stdout, end="" if journal.stdout.endswith("\n") else "\n")
    elif journal.returncode == 0:
        print(f"記録なし。{_FOREGROUND_LOGS}。" if load == "not-found" else "記録なし。")

    status_ok = (status.returncode == 0 and bool(load and active)) or load == "not-found"
    if not status_ok:
        why = (status.stderr or status.stdout).strip() or "状態が返らなかった"
        outcome.report_failure(
            f"サービスの状態を取得できない（終了{status.returncode}）: {why}",
            next_action="サービスを設定したホストを確かめ、systemdのユーザーバスに接続できる状態で再実行する",
        )
    if journal.returncode != 0:
        why = journal.stderr.strip() or "journalを取得できなかった"
        outcome.report_failure(
            f"直近ログを取得できない（終了{journal.returncode}）: {why}",
            next_action="サービスを設定したホストで、journalの読み取り権限を確かめる",
        )
    return 0 if status_ok and journal.returncode == 0 else 1


def print_status(private_notes: pathlib.Path | None = None) -> None:
    directory = runner.root()
    if state_file.is_running(directory):
        pid = (state_file.read_heartbeat(directory) or {}).get("pid", "不明")
        print(f"スーパーバイザー: 稼働中（このホスト {lease.host_name()}、PID {pid}）")
    else:
        print(f"スーパーバイザー: {_stopped_text()}")
    if (line := service.status_line()) is not None:
        print(line)
    state = state_file.read(directory) or {}
    if state.get("orchestrator") or state.get("pending_handoff"):
        print(orchestrator_line(state, _session_status(state["orchestrator"]) if state.get("orchestrator") else None))
    if isinstance(state.get("audit_started_at"), (int, float)):
        print(audit_status_line(state, directory))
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
    print(claude_guard_line(time.time()))
    if private_notes is not None:
        now = time.time()
        print_throughput(private_notes, now)
        queue = snapshot.scan_queue(private_notes, now, snapshot.scan_entries(private_notes), include_backlog=False)
        print(snapshot.merge_wait_line(queue, state, now))
    print(intake_status.display_line())
    print(f"記録: {directory}")


def claude_guard_line(now: float) -> str:
    from agent_toolkit._atk.serve import process_loop_status  # noqa: PLC0415

    guard = process_loop_status.claude_guard_state(now, explain_release=True)
    if isinstance(guard, str):
        text = f"新規起動を停止中。{guard}"
    elif guard is None:
        text = "不明（使用率の観測がないか古い。atk config usage --refreshで取り直して再実行する）"
    else:
        text = "新規起動を止めていない"
    return f"Claudeのペース保護: {text}"


def audit_status_line(state: dict[str, Any], directory: pathlib.Path) -> str:
    started = state["audit_started_at"]
    running = f"実行中 {state['audit_session']}" if state.get("audit_session") else "待機中"
    succeeded = state.get("audit_succeeded_at")
    succeeded_text = display_time.format_display_time(succeeded) if isinstance(succeeded, (int, float)) else "なし"
    last = directory / "audit" / "last.md"
    parts = [f"最後の起動 {display_time.format_display_time(started)}", f"最後の成功 {succeeded_text}"]
    failures = state.get("audit_failure_count")
    if isinstance(failures, int) and failures > 0:
        reason = state.get("audit_last_failure_reason") or "理由不明"
        next_try = display_time.format_display_time(started + supervisor_records.AUDIT_INTERVAL_SECONDS)
        parts.extend([f"失敗 {failures}件", f"最後の理由: {reason}", f"次の試行 {next_try}"])
    parts.append(f"結果 {last}")
    return f"監査役: {running}（{'、'.join(parts)}）"


def _session_status(session_id: str) -> str | None:
    """`atk agents show`の会話の状態を返す。agents_serverが知らない会話はNone。  pyfltr: allow-comment"""
    try:
        result = children.atk(["agents", "show", session_id], session_id=None, timeout=60)
    except OSError, subprocess.SubprocessError:
        return orchestrator_status.UNREACHABLE
    if result.returncode != 0:
        return None if sessions.UNKNOWN in result.stdout + result.stderr else orchestrator_status.UNREACHABLE
    try:
        return str(children.json_output(result).get("status") or "")
    except ValueError:
        return orchestrator_status.UNREACHABLE


def orchestrator_line(state: dict[str, Any], status: str | None) -> str:
    """オーケストレーターが動いているか、動いていなければ待っている理由と次に起動を試す時刻を1行で示す。  pyfltr: allow-comment

    交代の途中や起動の待ちでは、記録上のオーケストレーターの会話が終わっていても後任はまだいない。
    """
    orchestrator = state.get("orchestrator")
    name = f"{orchestrator}（第{state.get('generation', '?')}世代）" if orchestrator else "なし"
    waits = orchestrator_status.launch_waits(state)
    phase = orchestrator_status.classify(waits, status)
    if phase == "動作中":
        return f"オーケストレーター: {name}、動作中（turnを実行中）"
    if phase == "起動待ち":
        return f"オーケストレーター: 動いていない（{'。'.join(waits)}）。直前の会話: {name}"
    if phase == "待機中" and status is not None:
        return f"オーケストレーター: {name}、turnの区切りで待機中（届いた伝言で再開する）"
    if phase is None:
        return f"オーケストレーター: {name}、会話の状態を照会できない"
    if status is None:
        return (
            f"オーケストレーター: 動いていない（会話はagents_serverの登録に無い。"
            f"スーパーバイザーが次の起こしで再開を試み、再開できなければ交代する）。直前の会話: {name}"
        )
    return f"オーケストレーター: 動いていない（会話の状態: {status}。後任の起動の見込みは記録から示せない）。直前の会話: {name}"


def _stopped_text() -> str:
    """手元で止まっているときの稼働の行。  pyfltr: allow-comment

    remote_hostsのホストをatk serveの画面と同じ判定で照会し、確かめた範囲を示す。
    起動の案内は、すべてのremote_hostsが応答して動いていなかったときだけ出す。
    """
    from agent_toolkit._atk import config  # noqa: PLC0415
    from agent_toolkit._atk.serve import process_loop_remote  # noqa: PLC0415

    local = f"このホスト（{lease.host_name()}）では停止"
    try:
        hosts = config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))
    except (OSError, ValueError) as error:
        return f"{local}。remote_hostsの設定を読めず、他のホストの稼働は確かめていない（{error}）"
    if not hosts:
        return f"{local}。remote_hostsが空のため、他のホストの稼働は確かめていない"
    results = process_loop_remote.query_running(hosts)
    if running := [host for host, value in results.items() if value is True]:
        return f"{local}。{'・'.join(running)}で稼働中"
    if unknown := [host for host, value in results.items() if value is None]:
        return f"{local}。{'・'.join(unknown)}は応答せず、稼働を確かめていない"
    return f"{local}。remote_hosts（{'・'.join(hosts)}）でも停止（atk wi process-loop runで起動する）"


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "text",
        nargs="?",
        metavar="TEXT",
        help="ユーザーの指示の欄。ユーザーの発話の逐語だけを渡す。送り手の依頼は--noteへ入れる。注記だけの伝言では省く",
    )
    parser.add_argument(
        "--note",
        metavar="TEXT",
        help="送り手の注記・依頼（条文の引用・記録の所在などの事実と、送り手自身の依頼・判断）。"
        "ユーザーの指示として扱われず、採否をオーケストレーターが決める提案として1回だけ届く。"
        "TEXTを省くと注記だけの伝言になり、ユーザーに尋ねずに送れる",
    )
    parser.add_argument(
        "--said-at",
        metavar="TIME",
        help="ユーザーの発話か合意の時刻（ISO 8601。例: 2026-12-07T11:19。時差の無い値は手元の時刻）",
    )
    parser.add_argument("--keep", action="store_true", help="解除まで続けて守る指示にする。交代の後の全ての後任へ渡る")
    parser.add_argument(
        "--until",
        metavar="TEXT",
        help="--keepの指示を外す条件（反映を待つAWI、期限など）。24時間ごとの棚卸しが読む。エージェントは--keepに必ず付ける",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--release", metavar="ID", help="送った伝言をIDで取り消す（TEXTは渡さず、エージェントは理由を--noteに書く）"
    )
    target.add_argument("--replace", metavar="ID", help="送った伝言をIDで指し、TEXTの新しい伝言で置き換える")
    target.add_argument(
        "--status", metavar="ID", help="伝言の配達の印を、private-notesを取得して示す（併せて渡せるのは--waitだけ）"
    )
    parser.add_argument(
        "--wait",
        type=_wait_seconds,
        metavar="SECONDS",
        help="--statusと一緒に渡し、入口からSECONDS秒以内に終えた照会で配達の印か取り下げを確かめる。"
        "1行目の語と終了コードで結果を分ける: 結果: 配達の印あり（0）、結果: 上限まで未配達（3）、"
        "結果: 取り下げ（4）、"
        "結果: 確認不能（5。同期に失敗したか、共有側の履歴を確かめられないか、上限までに照会を終えられなかった）",
    )


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"秒数を読めない: {value}") from error
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(f"正の秒数を渡す: {value}")
    return seconds


def _said_at(value: str) -> float:
    stamp = datetime.datetime.fromisoformat(value)
    return (stamp if stamp.tzinfo is not None else stamp.astimezone()).timestamp()


def tell_record(
    text: str | None,
    *,
    note: str | None = None,
    said_at: str | None = None,
    keep: bool = False,
    until: str | None = None,
    release: str | None = None,
    replace: str | None = None,
) -> dict[str, object] | str:
    """`tell`の伝言の記録。指定の誤りは理由の文字列を返す。CLIとatk serveの画面が同じ形で作る。  pyfltr: allow-comment"""
    record: dict[str, object] = {"at": time.time()}
    text = (text or "").strip()
    note = (note or "").strip()
    until = (until or "").strip()
    if release is not None:
        if text or said_at or keep or until:
            return "取り消しには--note以外の指定を渡さない"
        record["release"] = release
        if note:
            record["note"] = note
        return record
    if not text and not note:
        return "伝える本文が空"
    if not text and (keep or said_at or replace):
        return "注記だけの伝言には--keep・--said-at・--replaceを渡さない"
    if until and not keep:
        return "--untilは--keepと一緒に渡す"
    if text:
        record["text"] = text
    if note:
        record["note"] = note
    if said_at:
        try:
            record["said_at"] = _said_at(said_at)
        except ValueError:
            return f"時刻を読めない: {said_at}（--said-atにISO 8601の時刻、例: 2026-12-07T11:19を渡す）"
    if keep:
        record["keep"] = True
    if until:
        record["until"] = until
    if replace is not None:
        record["replaces"] = replace
    return record


_STATUS_HINT = "atk wi process-loop tell --status {ident}で配達の印を確かめられる"


def cmd_tell(args: argparse.Namespace, home: pathlib.Path) -> int:
    """伝言をprivate-notesの共有の受付へ書いてpushし、伝言のIDと配達の確かめ方を示す。  pyfltr: allow-comment

    どのホストのスーパーバイザーも受付を取得し、配達の印を最初にpushした1つだけがオーケストレーターのturnの区切りで届ける。
    取り消しと置き換えも受付を通し、未配達の対象は取り下げの印で配達させず、配達済みなら定型の知らせを送る。
    """
    inventory = args.release is not None and state_file.current(runner.root(), _own_session()) is not None
    if delegated_session.is_delegated(os.environ) and not inventory:
        outcome.report_failure(
            "オーケストレーターへ伝えられるのはユーザーが起動した会話だけ",
            next_action="ユーザーに/interveneの会話から伝えてもらう",
        )
        return USAGE_ERROR
    if args.wait is not None and args.status is None:
        outcome.report_failure("--waitは--statusと一緒に渡す", next_action="--status <ID> --wait <秒数>で渡す")
        return USAGE_ERROR
    if args.status is not None:
        if args.text or args.note or args.said_at or args.keep:
            outcome.report_failure(
                "配達の照会には--wait以外の指定を渡さない", next_action="--status <ID>だけか、--status <ID> --wait <秒数>で渡す"
            )
            return USAGE_ERROR
        if args.wait is not None:
            deadline = time.monotonic() + args.wait
            notes = notes_location.default_private_notes(home)
            if not notes.is_dir():
                return _report_unconfirmed(args.status, *_missing_storage(notes))
            return _tell_wait(notes, args.status, deadline)
        return _tell_status(wi_sync.ensure_environment(home), args.status)
    if args.release is not None and not (args.note or "").strip() and is_agent_environment():
        outcome.report_failure(
            "エージェントによる取り消しに理由が無い",
            next_action="ユーザーが指示を撤回したのか、規範へ反映したなど別の理由かを--noteに書いて実行し直す",
        )
        return USAGE_ERROR
    if args.keep and not (args.until or "").strip() and is_agent_environment():
        outcome.report_failure(
            "続けて守る指示に外す条件が無い",
            next_action="--untilに、規範への反映を待つAWIや期限など、外してよくなる条件を書いて実行し直す",
        )
        return USAGE_ERROR
    record = tell_record(
        args.text,
        note=args.note,
        said_at=args.said_at,
        keep=args.keep,
        until=args.until,
        release=args.release,
        replace=args.replace,
    )
    if isinstance(record, str):
        outcome.report_failure(
            record,
            next_action="伝えるユーザーの指示を本文に、送り手が決めた事実を--noteに渡す（取り消しは--releaseと--noteだけ）",
        )
        return USAGE_ERROR
    private_notes = wi_sync.ensure_environment(home)
    target = args.release or args.replace
    directory = runner.root()
    kept = (state_file.read(directory) or {}).get("kept")
    known = [str(row.get("id")) for row in kept if isinstance(row, dict)] if isinstance(kept, list) else []
    try:
        posted = message_box.post(private_notes, record, target=target, known=known)
    except ValueError as error:
        outcome.report_failure(str(error), next_action="tellが示したIDと、契約の「有効なユーザーの指示」の節のIDを確かめる")
        return USAGE_ERROR
    ident = message_box.ident_of(posted.stem, record)
    accepted = f"伝言{target}の取り消し{ident}を受け付けた" if args.release else f"伝言{ident}を受け付けた"
    local = (
        "このホストのスーパーバイザーが稼働中"
        if state_file.is_running(directory)
        else "このホストのスーパーバイザーは止まっている"
    )
    hint = _STATUS_HINT.format(ident=ident)
    if not posted.has_remote:
        outcome.report_warning(
            f"{accepted}。private-notesにremoteが無いので、このホストのスーパーバイザーにしか届かない（{local}）",
            next_action=f"他のホストのprocess-loopへ届けるにはprivate-notesのremoteを設定する。{hint}",
        )
    elif not posted.pushed:
        outcome.report_warning(
            f"{accepted}。private-notesへpushできていないので、他のホストのスーパーバイザーへはまだ届かない（{local}）",
            next_action=f"remoteとの通信を回復した後の同期（atk wi commitなど）でpushされる。{hint}",
        )
    else:
        outcome.report_success(
            f"{accepted}。private-notesへpushした。稼働中のスーパーバイザーのどれか1つが、"
            f"オーケストレーターのturnの区切りで届ける（{local}。どこでも止まっていれば次に起動したスーパーバイザーが届ける）。{hint}"
        )
    return 0


def _tell_status(private_notes: pathlib.Path, ident: str) -> int:
    try:
        record, mark, followers = message_box.status(private_notes, ident)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.report_failure(f"private-notesを取得できない: {error}", next_action="remoteとの通信を確かめて再実行する")
        return 1
    if record is None:
        outcome.report_failure(f"伝言{ident}は共有の受付に無い", next_action="tellが示したIDを確かめる")
        return USAGE_ERROR
    print("\n".join(_status_lines(ident, mark, followers)))
    return 0


def _status_lines(ident: str, mark: message_box.Mark | None, followers: list[str]) -> list[str]:
    lines = [f"伝言: {ident}"]
    if mark is None:
        lines.append("状態: 未配達（どのスーパーバイザーも配達の印をpushしていない）")
    else:
        at = display_time.format_display_time(mark.at) if mark.at is not None else "時刻不明"
        who = f"{mark.host or 'ホスト不明'}のスーパーバイザー{mark.owner}"
        if mark.kind == message_box.DELIVERED:
            lines.append(f"状態: 配達の印あり（{who}、{at}）。その会話のオーケストレーターのturnの区切りで届く")
        else:
            lines.append(f"状態: 取り下げ（{who}、{at}）。配達されない")
    if followers:
        lines.append(f"取り消し・置き換え: {'、'.join(followers)}")
    return lines


WAIT_DELIVERED = 0
WAIT_UNDELIVERED = 3
WAIT_WITHDRAWN = 4
WAIT_UNCONFIRMED = 5
_WAIT_INTERVAL_SECONDS = 10.0
"""`--wait`の照会の間隔。照会の間は受付の排他を持たず、スーパーバイザーが印を書くのを妨げない。  pyfltr: allow-comment"""


def _report_unconfirmed(ident: str, reason: str, recovery: str) -> int:
    print("\n".join(["結果: 確認不能", f"伝言: {ident}", f"理由: {reason}"]))
    outcome.report_failure(f"伝言{ident}の配達の印の有無を確かめられない", next_action=recovery)
    return WAIT_UNCONFIRMED


def _missing_storage(root: pathlib.Path) -> tuple[str, str]:
    """保存先を読めず共有側を照会できない時の理由と次の操作。保存先は作らない。  pyfltr: allow-comment"""
    if notes_location.private_notes_override() is not None:
        return (
            f"環境変数AGENT_TOOLKIT_PRIVATE_NOTESが指すprivate-notesを読めない: {root}",
            "環境変数AGENT_TOOLKIT_PRIVATE_NOTESの値を実在するprivate-notesへ直すか未設定にしてから"
            "同じ--status --waitを再実行する。未配達とは報告しない",
        )
    return (
        f"このホストにprivate-notesが無い: {root}",
        "伝言を送ったホストで同じ--status --waitを実行するか、このホストでprivate-notesを用意してから再実行する。"
        "未配達とは報告しない",
    )


def _tell_wait(private_notes: pathlib.Path, ident: str, deadline: float) -> int:
    """配達の印か取り下げが付くまで、取得だけの照会を間隔を置いて繰り返す。  pyfltr: allow-comment

    照会は印の確認に要らない書き込み（未送信のcommitのpush、旧形式の移行）をしない。
    照会の間は前回の照会の所要を残して眠り、上限までに残りがあれば次の照会を試す。
    上限を過ぎてから終えた照会は数えない。
    上限に達した時は最後に終えた照会の結果で、確かめたうえで印が無い（未配達）か、確かめられなかった（確認不能）かを分ける。
    照会を1回も終えられなければ確認不能とする。
    """
    no_query = ("上限までに照会を終えられなかった", "上限を延ばして同じ--status --waitを再実行する。未配達とは報告しない")
    unconfirmed: tuple[str, str] | None = no_query
    followers: list[str] = []
    checked_at: float | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        began = time.monotonic()
        try:
            seen = message_box.observe(private_notes, ident)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, filelock.Timeout) as error:
            if time.monotonic() >= deadline:
                break
            unconfirmed = (
                f"private-notesを取得できない: {error}",
                "理由の同期の失敗を解消してから同じ--status --waitを再実行する。未配達とは報告しない",
            )
        else:
            if time.monotonic() > deadline:
                break
            if seen.record is None and seen.confirmed:
                outcome.report_failure(f"伝言{ident}は共有の受付に無い", next_action="tellが示したIDを確かめる")
                return USAGE_ERROR
            if seen.mark is not None:
                kind = "配達の印あり" if seen.mark.kind == message_box.DELIVERED else "取り下げ"
                print("\n".join([f"結果: {kind}", *_status_lines(ident, seen.mark, seen.followers)]))
                if seen.mark.kind == message_box.DELIVERED:
                    return WAIT_DELIVERED
                outcome.report_failure(
                    f"伝言{ident}は取り下げられ、配達されない", next_action="伝える内容が残っていれば新しい伝言を送る"
                )
                return WAIT_WITHDRAWN
            followers = seen.followers
            checked_at = time.time()
            unconfirmed = (
                None
                if seen.confirmed
                else (
                    "共有側の履歴を確かめられず、印の有無を判定できない",
                    "private-notesのupstreamと未送信のcommitを確かめてから同じ--status --waitを再実行する。"
                    "未配達とは報告しない",
                )
            )
        rest = deadline - time.monotonic()
        if rest <= 0:
            break
        time.sleep(min(_WAIT_INTERVAL_SECONDS, max(0.0, rest - (time.monotonic() - began))))
    if unconfirmed is not None:
        return _report_unconfirmed(ident, *unconfirmed)
    at = display_time.format_display_time(checked_at) if checked_at is not None else "時刻不明"
    print(
        "\n".join(
            [
                "結果: 上限まで未配達",
                *_status_lines(ident, None, followers),
                f"確認時刻: {at}（共有側の履歴で印が無かった最後の照会）",
            ]
        )
    )
    outcome.report_failure(
        f"伝言{ident}は上限までに配達の印が付かなかった",
        next_action="未配達と報告する。待ち続けるなら同じ--status --waitを再実行する"
        "（伝言は受付に残り、次に取得したスーパーバイザーが届ける）",
    )
    return WAIT_UNDELIVERED


def build_handoff_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--file", required=True, metavar="PATH", help="後任への引き継ぎを書いたUTF-8のファイル")


def _own_session() -> str | None:
    return orchestrator_identity.own_session()


def cmd_handoff(args: argparse.Namespace) -> int:
    """オーケストレーターが自分の交代を求める。  pyfltr: allow-comment

    引き継ぎをスーパーバイザーの記録へコピーし、オーケストレーターのturnの終了でスーパーバイザーが後任を起動する。
    """
    directory = runner.root()
    current = _own_session()
    if state_file.current(directory, current) is None:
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
    """オーケストレーターのatkの操作をスーパーバイザーの会話IDで実行する（互換の入口）。  pyfltr: allow-comment

    atkの入口が今のオーケストレーターの呼び出しを同じ形で実行し直すため、通常は付けなくてよい。
    """
    argv = args.argv[1:] if args.argv[:1] == ["--"] else list(args.argv)
    if not argv:
        outcome.report_failure("実行するatkの引数が無い", next_action="exec -- <サブコマンド> ...の形で渡す")
        return USAGE_ERROR
    if argv[:2] == ["wi", "process-loop"] or (exit_code := orchestrator_identity.rerun_as_supervisor(argv)) is None:
        outcome.report_failure(
            "スーパーバイザーの会話IDで実行できるのは今のオーケストレーターの会話からのatkの操作だけ",
            next_action="オーケストレーターの会話から実行する。今のオーケストレーターはatk wi process-loop statusで確かめる",
        )
        return USAGE_ERROR
    return exit_code


def cmd_stop() -> int:
    directory = runner.root()
    if not state_file.is_running(directory):
        outcome.report_success(
            "このホストのスーパーバイザーは止まっている。"
            "別のホストのスーパーバイザーを止めるには、tellでオーケストレーターに頼むか、そのホストでstopを実行する"
        )
        return 0
    atomic_write(directory / "stop.json", json.dumps({"at": time.time()}))
    message = "停止を求めた。スーパーバイザーはオーケストレーターのturnの区切りで止まる。担当とWIのリースはそのまま残る"
    if service.supported() and service.unit_path().exists():
        message += "。サービスは有効のままなので、PCの再起動後に再び起動する"
        message += f"（止めたままにするなら設定{service.SETTING}をfalseにする）"
    outcome.report_success(message)
    return 0


def build_judgment_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "field",
        choices=("lane-reason", "directive", "report", "selection"),
        help="レーンを増やさない理由、交代の後も有効な判断（directive）、画面への点検報告（report）、"
        "割り当てなかったWIごとの判断（selection）",
    )
    value = parser.add_mutually_exclusive_group(required=True)
    value.add_argument(
        "--text",
        help="lane-reasonかdirectiveの短い本文。directiveは記録を足し、取り消しに使うIDを示す。--replaceと併せると既存の判断を置き換える",
    )
    parser.add_argument("--checked-at", help="reportの点検時刻（時差付きISO 8601）。再試行は同じ時刻を使う")
    value.add_argument("--file", type=pathlib.Path, help="reportのMarkdown本文（UTF-8、8000文字以内）か、selectionのJSON")
    value.add_argument("--clear", action="store_true", help="記録を取り消す。directiveは--idで指した1件を外す")
    parser.add_argument("--id", dest="directive_id", help="--clearで外すdirectiveのID（dir-<番号>）")
    parser.add_argument(
        "--replace",
        dest="replace_id",
        metavar="ID",
        help=(
            "--textのdirectiveで、記録中の判断ID（dir-<番号>）を新しい判断へ1回の書き込みで置き換える。"
            "件数の上限に達していても使え、失敗した時は元の記録を変えない。新しいIDを示す"
        ),
    )


def cmd_judgment(args: argparse.Namespace, home: pathlib.Path | None = None) -> int:
    if args.field == "report":
        if not args.file or not args.checked_at or args.directive_id is not None or args.replace_id is not None:
            raise ValueError("reportは--checked-atと--fileだけを指定する")
        checked = datetime.datetime.fromisoformat(args.checked_at)
        if checked.tzinfo is None or not 0 < checked.timestamp() <= time.time():
            raise ValueError("点検時刻は時差付きで現在までの時刻を指定する")
        text = args.file.read_text(encoding="utf-8").strip()
        directory, session = runner.root(), _own_session()
        try:
            releases = snapshot.collect()["next_release"]
        except OSError, ValueError, subprocess.SubprocessError:
            releases = None
        report_history.record(directory, session, int(checked.timestamp()), text, next_release=releases)
        outcome.report_success("process-loop画面の点検報告を記録した")
        headings = ["次のリリース", "前回の報告から使えるようになったもの", "進行中の変更"]
        lines = [line for line, outside in formatters.markdown_body_lines(text) if outside]
        if [line[3:].strip() for line in lines if line.startswith("## ")] != headings:
            outcome.report_warning(
                "点検報告の見出しが書式と異なる",
                next_action="次の点検では## に続けて" + "、".join(headings) + "の順に書く",
                source="process-loop-report-format",
            )
        if re.search(r"(?<![0-9])\d{8}-\d{6}-\d{3,}(?![0-9]|\.md)", text):
            outcome.report_warning(
                "点検報告に拡張子のないWI名がある",
                next_action="次の点検ではWI名を.mdまで書き、表題を添える",
                source="process-loop-report-format",
            )
        return 0
    if args.field == "selection":
        if not args.file or args.checked_at is not None or args.directive_id is not None or args.replace_id is not None:
            outcome.report_failure(
                "selectionは--fileだけを指定する",
                next_action="--file <JSON>だけを渡して再実行する。記録を取り消すWIは、JSONの値を空にする",
            )
            return USAGE_ERROR
        try:
            values = selection.parse_input(args.file.read_text(encoding="utf-8"))
            notes = None
            if any(value.startswith("後回し") for value in values.values()) or selection.has_pending_mark(runner.root()):
                judgment.require_current(runner.root(), _own_session())
                notes = wi_sync.ensure_environment(storage_locations.home() if home is None else home)
            written, removed, reasons = selection.judge(runner.root(), _own_session(), values, private_notes=notes)
        except selection.InvalidInput as error:
            outcome.report_failure(str(error), next_action=error.next_action)
            return USAGE_ERROR
        outcome.report_success(f"選定の判断を{written}件記録し、{removed}件を消した。atk wi process-loop candidatesの表に載る")
        for name, reason in reasons.items():
            print(f"{name}: 判断を記録。{reason}。")
        return 0
    if args.file is not None or args.checked_at is not None:
        raise ValueError("--fileはreportとselection、--checked-atはreportだけに使う")
    text = "" if args.clear else args.text.strip()
    if not text and not args.clear:
        raise ValueError("判断の本文を指定するか、--clearで記録を取り消す")
    if args.replace_id is not None and (args.field != "directive" or args.clear):
        raise ValueError("--replaceはdirectiveの--textと併せて使う")
    if args.field != "directive":
        if args.directive_id is not None:
            raise ValueError("--idはdirectiveの取り消しだけに使う")
        judgment.update_lane_reason(runner.root(), _own_session(), text)
        outcome.report_success("判断の記録を更新した")
        return 0
    if args.clear:
        if not args.directive_id:
            raise ValueError("外すdirectiveを--id <ID>で指定する")
        released = judgment.release_directive(runner.root(), _own_session(), args.directive_id)
        outcome.report_success(f"判断{args.directive_id}を外した（{_summary(released)}）。次の後任の契約から消える")
        return 0
    if args.replace_id is not None:
        if args.directive_id is not None:
            raise ValueError("--idは--clearで外す時だけに使い、置き換える判断は--replace <ID>で指す")
        ident, replaced = judgment.replace_directive(runner.root(), _own_session(), args.replace_id, text)
        outcome.report_success(
            f"判断{args.replace_id}（{_summary(replaced)}）を判断{ident}（{_summary(text)}）に置き換えた。"
            "交代の後の後任の契約には新しい判断が載る"
        )
        return 0
    ident = judgment.add_directive(runner.root(), _own_session(), text)
    outcome.report_success(f"判断{ident}を記録した（{_summary(text)}）。交代の後の後任の契約に載る")
    return 0


def _summary(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def build_periodic_done_parser(parser: argparse.ArgumentParser) -> None:
    manual = tuple(job.key for job in periodic.JOBS if not job.command)
    parser.add_argument("jobs", nargs="+", choices=manual, metavar="JOB", help=f"済ませた定期の仕事（{'・'.join(manual)}）")
    parser.add_argument(
        "--wi",
        metavar="FILENAME",
        help="効率の点検（efficiency）でつないだWIのファイル名。次のefficiencyの記録で置き換わる",
    )


def cmd_periodic_done(args: argparse.Namespace) -> int:
    """オーケストレーターが済ませた定期の仕事を記録する。  pyfltr: allow-comment

    コマンドで進める仕事はスーパーバイザーが記録するので受け付けない。スーパーバイザーはこの時刻から次の期日を数える。
    """
    periodic.record(runner.root(), _own_session(), list(args.jobs), wi=args.wi)
    linked = f"、つないだWI: {args.wi}" if args.wi else ""
    outcome.report_success(
        f"定期の仕事の実施を記録した（{'・'.join(args.jobs)}{linked}）。次の期日は今から{periodic.interval_text(list(args.jobs))}"
    )
    return 0


def build_snapshot_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="機械可読なJSONで出力する")


def cmd_snapshot(args: argparse.Namespace) -> int:
    """process-loopの処理量・滞留・レーン・負荷のスナップショットを出力する。  pyfltr: allow-comment"""
    data = snapshot.collect()
    print(snapshot.dumps_json(data) if args.json else snapshot.format_text(data))
    return 0


def build_candidates_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pull", action="store_true", help="private-notesを取得してから表示する")
    parser.add_argument(
        "--all",
        action="store_true",
        dest="show_all",
        help="全件を表題付きで出す（省略時は、会話で最初の表では一部の表題を、2回目からは変わらない候補を省く）",
    )


def cmd_candidates(args: argparse.Namespace, home: pathlib.Path) -> int:
    """未割当の選定候補を、前回の判断とともに1件1行で出力する。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import listing  # noqa: PLC0415

    notes = wi_sync.ensure_environment(home)
    listing.refresh(notes, skip_pull=False, force_pull=args.pull)
    snapshots = listing_candidates.configured_repo_snapshot(notes)
    if not snapshots:
        outcome.report_warning("巡回の対象として登録したリポジトリがない", next_action="atk config repos listで登録を確かめる")
    lanes = judgment.lane_wis()
    if lanes is None:
        outcome.report_warning(
            "レーンの登録を読めないため、割り当て済みのWIも表に含めた",
            next_action="atk lane listで割り当て済みのWIを確かめてから割り当てる",
        )
    print(
        selection.table(
            runner.root(),
            _own_session(),
            snapshots,
            frozenset().union(*(lanes or {}).values()),
            datetime.datetime.now().astimezone(),
            show_all=args.show_all,
        )
    )
    return 0


def build_dotfiles_candidate_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        type=pathlib.Path,
        default=None,
        help="dotfilesのローカル作業ツリーのパス（省略時は~/dotfiles）",
    )
    parser.add_argument("--no-fetch", action="store_true", help="git fetchを省略して手元の追跡refから選定する")
    parser.add_argument(
        "--no-versions",
        action="store_true",
        help="atk serve versionsによる現行配布物との比較を省略する（省略時、候補があれば状態はupdateになる）",
    )
    parser.add_argument("--json", action="store_true", help="機械可読なJSONで出力する")


def cmd_dotfiles_candidate(args: argparse.Namespace) -> int:
    """自ホストのdotfilesの検収済み公開候補を選定して出力する。  pyfltr: allow-comment"""
    from agent_toolkit._atk.loop import dotfiles_update  # noqa: PLC0415
    from agent_toolkit._common import storage_locations  # noqa: PLC0415

    repo = (args.repo or (storage_locations.home() / "dotfiles")).expanduser()
    result = dotfiles_update.select_candidate(
        repo,
        fetch=not args.no_fetch,
        check_versions=not args.no_versions,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "status": result.status,
                    "candidate": result.candidate,
                    "branch": result.branch,
                    "reason": result.reason,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"状態: {result.status}")
        if result.branch:
            print(f"系統: {result.branch}")
        if result.candidate:
            print(f"候補: {result.candidate}")
        if result.reason:
            print(f"理由: {result.reason}")
    if result.status == "error":
        outcome.report_failure(
            result.reason or "自ホストのdotfilesの公開候補を選定できない",
            next_action="対象の作業ツリーのupstreamとghの認証を確かめて再実行する",
        )
        return 1
    return 0
