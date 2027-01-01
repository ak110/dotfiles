from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import subprocess
import time
from typing import Any

from agent_toolkit._atk import outcome, place
from agent_toolkit._atk.loop import (
    claude_guard,
    intake_status,
    judgment,
    neglect,
    orchestrator_status,
    periodic,
    release_items,
    report_history,
    runner,
    selection,
    snapshot,
    supervisor_records,
    throughput,
)
from agent_toolkit._atk.loop_state import drain, orchestrator_identity, place_status, service, state_file
from agent_toolkit._atk.wi import assignments, formatters, listing_candidates, unattended_returns
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import agents_db, display_time, private_notes, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_usage_view
lazy from agent_toolkit._atk.loop import lane_presence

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
    counts = throughput.throughput(private_notes, now)
    short, long = counts["windows"]
    print(
        f"採用: 直近3時間 {_count_text(long['adopted_regular'])}、"
        f"直近30分 {_count_text(short['adopted_regular'])}"
        f"（直近3時間の内訳は{throughput.kinds_text(long['kinds'])}、"
        f"束ねた代表と公開後の確認を含めると{_count_text(long['adopted'])}）"
    )


def build_status_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "このホストのスーパーバイザーの状況（稼働、レーン本数、直近30分の採用件数、停止）と、"
            "remote_hostsを含む場所ごとの稼働（places）をJSONで出力する"
        ),
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="remote_hostsへ接続せず、このホストのスーパーバイザーの記録だけを示す",
    )
    parser.add_argument(
        "--at",
        type=float,
        help="--jsonの集計時刻（UNIX秒）。省略時は現在で、工程別の候補（stages）も出す",
    )
    parser.add_argument("--previous", type=int, help="旧バージョンのatk serveとの互換のために受け取り、使わない")


def print_status_json(private_notes: pathlib.Path, args: argparse.Namespace) -> None:
    from agent_toolkit._atk.loop import host_status, repository_counts  # noqa: PLC0415
    from agent_toolkit._atk.wi import constants, entry_index  # noqa: PLC0415

    now = time.time() if args.at is None else args.at
    data = host_status.collect(private_notes, runner.root(), now)
    running = state_file.is_running(runner.root())
    places = [
        {"place": str(place.current()), "local": True, "state": place_status.RUNNING if running else place_status.STOPPED}
    ]
    remotes: list[place_status.RemoteState] = []
    if not args.local:
        try:
            remotes = place_status.remote_states()
        except (OSError, ValueError) as error:
            outcome.report_warning(
                f"remote_hostsの設定を読めず、別の場所の稼働を確かめていない（{error}）",
                next_action=for_error(error, hint="値は`atk config get remote_hosts`で確かめる"),
            )
        else:
            places += [{"place": item.name, "local": False, "state": item.state, "remote_host": item.host} for item in remotes]
    result: dict[str, Any] = {**data, "places": places}
    entries: list[entry_index.IndexedEntry] | None = None

    def scan() -> tuple[list[entry_index.IndexedEntry], list[dict[str, str]]]:
        nonlocal entries
        index = entry_index.EntryIndex(private_notes, cache_path=entry_index.default_cache_path(), use_saved_text=True)
        rows, warnings = index.scan(constants.WI_STATES)
        if not warnings and private_notes.is_dir():
            entries = rows
        return rows, warnings

    if args.at is None:
        result["directory"] = str(runner.root())
        result["repositories"] = repository_counts.repositories(private_notes, scan, now)
        result["stages"] = config_usage_view.stage_models_view()
    if not args.local:
        from agent_toolkit._atk.loop import publisher_status  # noqa: PLC0415

        result["publisher_notices"] = publisher_status.notices(
            lambda: snapshot.scan_entries(private_notes) if args.at is not None else entries, remotes
        )
    print(json.dumps(result, ensure_ascii=False))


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
    print(f"ログ: {service.UNIT}" if since is not None else f"直近ログ: {service.UNIT}（最大80行）")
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
        why = journal.stderr.strip() or "ジャーナルを取得できなかった"
        outcome.report_failure(
            f"直近ログを取得できない（終了{journal.returncode}）: {why}",
            next_action=(
                "--sinceの日時の書式を確かめる（例: 2026-12-19T09:00:00+09:00、today）"
                if since is not None and "Failed to parse timestamp" in why
                else "サービスを設定したホストで、ジャーナルの読み取り権限を確かめる"
            ),
        )
    return 0 if status_ok and journal.returncode == 0 else 1


def drain_line(directory: pathlib.Path, state: dict[str, Any]) -> str | None:
    view = drain.view(directory, state)
    return None if view is None else drain.line(view)


def print_status(private_notes: pathlib.Path | None = None, *, local: bool = False) -> None:
    directory = runner.root()
    running = state_file.is_running(directory)
    if running:
        pid = (state_file.read_heartbeat(directory) or {}).get("pid", "不明")
        print(f"スーパーバイザー: 稼働中（このホスト {place.current()}、PID {pid}）")
    else:
        print(f"スーパーバイザー: このホスト（{place.current()}）では停止")
    remotes: list[place_status.RemoteState] = []
    if not local:
        try:
            remotes = place_status.remote_states()
        except (OSError, ValueError) as error:
            text = f"remote_hostsの設定を読めず、稼働を確かめていない（{error}）"
        else:
            text = place_status.remote_text(remotes, local_running=running)
        print(f"別の場所のスーパーバイザー: {text}")
    if (line := service.status_line()) is not None:
        print(line)
    state = state_file.read(directory) or {}
    if (waiting := drain_line(directory, state)) is not None:
        print(waiting)
    if running and (line := stop_request_line(directory)) is not None:
        print(line)
    if state.get("orchestrator") or state.get("pending_handoff"):
        status, entry = orchestrator_status.session_state(state)
        usage_wait = None if entry is None else orchestrator_status.usage_wait(entry)
        print(orchestrator_line(state, status, usage_wait, supervised=running))
        if (line := handoff_request_line(directory, state, supervised=running)) is not None:
            print(line)
    if state.get("audit_deferred_to") or isinstance(state.get("audit_started_at"), (int, float)):
        print(audit_status_line(state, directory, supervised=running))
    if state.get("supervisor_id"):
        print(f"スーパーバイザーのセッションID: {state['supervisor_id']}（担当・レーン・処理中のWIの所有者）")
    try:
        stopped = json.loads((directory / "stopped.json").read_text(encoding="utf-8"))
        if isinstance(resume := stopped.get("resume_at"), (int, float)):
            if running:
                resume_text = display_time.format_display_time(resume)
                print(f"オーケストレーターの起動を休止中: {stopped.get('detail')}（{resume_text}に再び試す）")
        else:
            print(f"止まった理由: {stopped.get('detail')}")
    except OSError, ValueError, AttributeError:
        pass
    print(claude_guard_line(time.time()))
    if blocked := config_usage_view.blocked_stage_lines():
        print("起動できないか、判定できない工程（全工程の候補は`atk config usage`）:")
        for line in blocked:
            print(f"  {line}")
    if state.get("supervisor_id") and drain.read(directory) is None:
        from agent_toolkit._atk.loop import surplus  # noqa: PLC0415

        print("\n".join(surplus.status_lines(state["supervisor_id"])))
    if private_notes is not None:
        now = time.time()
        print_throughput(private_notes, now)
        entries = snapshot.scan_entries(private_notes)
        if not local:
            from agent_toolkit._atk.loop import publisher_status  # noqa: PLC0415

            for notice in publisher_status.notices(lambda: entries, remotes):
                print(notice)
        ready: set[str] = set()
        rows, incomplete = lane_presence.resources()
        queue = snapshot.scan_queue(private_notes, now, entries, actionable=ready, lane_rows=rows)
        print(
            "リポジトリ・ブランチ:" if queue is not None else "リポジトリ・ブランチ: WIのキューを読めず、区分とレーン数は未取得"
        )
        for line in snapshot.repository_lines([] if queue is None else queue["repositories"] or []):
            print(f"- {line}")
        if waiting is None:
            observation = snapshot.observe_neglect(directory, entries, queue, rows, now)
            print(neglect.line(snapshot.neglect_summary(state, observation)))
        if local:
            for line in lane_presence.from_queue(entries, ready, unknown=queue is None or incomplete, rows=rows)[1]:
                print(line)
    print(intake_status.display_line())
    print(f"記録: {directory}")


def stop_request_line(directory: pathlib.Path) -> str | None:
    try:
        at = display_time.format_display_time(json.loads((directory / "stop.json").read_text(encoding="utf-8"))["at"])
    except OSError, ValueError, KeyError, TypeError:
        return None
    return (
        f"停止の求め: {at}に受け付け、まだ止まっていない（オーケストレーターのターンの区切りで止まる。"
        "宛先のない新しい伝言は受け取らず、止まる前に受け取った伝言は次の起動で届ける）"
    )


def handoff_request_line(directory: pathlib.Path, state: dict[str, Any], *, supervised: bool = True) -> str | None:
    try:
        request = json.loads((directory / "handoff.json").read_text(encoding="utf-8"))
        if not orchestrator_identity.requested_by_current(request, state, directory.parent.parent):
            return None
        at = display_time.format_display_time(request["at"])
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not supervised:
        return f"交代の求め: {at}に受け付け、未成立（スーパーバイザーが停止中のため、次の起動まで進まない）"
    return f"交代の求め: {at}に受け付け、未成立（今のセッションのターンとバックグラウンドの処理が終わると後任を起動する）"


def claude_guard_line(now: float) -> str:
    guard = claude_guard.claude_guard_state(now, explain_release=True)
    if isinstance(guard, str):
        text = f"新規起動を停止中。{guard}"
    elif guard is None:
        text = "不明（使用率の観測がないか古い。atk config usage --refreshで取り直して再実行する）"
    else:
        text = "新規起動を止めていない"
    return f"Claudeのペース保護: {text}"


def audit_status_line(state: dict[str, Any], directory: pathlib.Path, *, supervised: bool = True) -> str:
    if remote := state.get("audit_deferred_to"):
        return f"監査役: {remote}の監査に任せて見送り"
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
        parts.extend([f"失敗 {failures}件", f"最後の理由: {reason}"])
        if supervised:
            parts.append(f"次の試行 {next_try}")
    parts.append(f"結果 {last}")
    return f"監査役: {running}（{'、'.join(parts)}）"


def orchestrator_line(
    state: dict[str, Any], status: str | None, usage_wait: str | None = None, *, supervised: bool = True
) -> str:
    orchestrator = state.get("orchestrator")
    name = f"{orchestrator}（第{state.get('generation', '?')}世代）" if orchestrator else "なし"
    waits = orchestrator_status.launch_waits(state)
    phase = orchestrator_status.classify(waits, status, usage_waiting=usage_wait is not None)
    if phase == "解除待ち" and usage_wait is not None:
        return f"オーケストレーター: {name}、{usage_wait}"
    if phase == "動作中":
        return f"オーケストレーター: {name}、動作中（ターンを実行中）"
    if not supervised and phase is not None:
        return f"オーケストレーター: 動いていない（スーパーバイザーが停止中）。直前のセッション: {name}"
    if phase == "起動待ち":
        return f"オーケストレーター: 動いていない（{'。'.join(waits)}）。直前のセッション: {name}"
    if phase == "待機中" and status is not None:
        return f"オーケストレーター: {name}、ターンの区切りで待機中（届いた伝言で再開する）"
    if phase is None:
        return f"オーケストレーター: {name}、セッションの状態を照会できない"
    if status is None:
        return (
            f"オーケストレーター: {name}、待機中（セッションはagents_serverの登録に無い。"
            "スーパーバイザーが次の起こしで再開を試み、再開できなければ交代する）"
        )
    return (
        f"オーケストレーター: 動いていない（セッションの状態: {status}。後任の起動の見込みは記録から示せない）。"
        f"直前のセッション: {name}"
    )


def build_handoff_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--file", required=True, metavar="PATH", help="後任への引き継ぎを書いたUTF-8のファイル")


def _own_session() -> str | None:
    return orchestrator_identity.own_session()


def cmd_handoff(args: argparse.Namespace) -> int:
    directory = runner.root()
    state = state_file.current(directory, _own_session())
    if state is None:
        outcome.report_failure(
            "交代を求められるのは今のオーケストレーターのセッションだけ",
            next_action="オーケストレーターのセッションから実行する。"
            "今のオーケストレーターはatk wi process-loop statusで確かめる",
            check=Check.OWNER,
        )
        return USAGE_ERROR
    source = pathlib.Path(args.file).expanduser().absolute()
    try:
        note = source.read_text(encoding="utf-8")
    except OSError as error:
        outcome.report_failure(f"引き継ぎを読めない: {error}", next_action="引き継ぎを書いたファイルの絶対パスを渡す")
        return USAGE_ERROR
    current = state["orchestrator"]
    conversation = (agents_db.read(current, directory.parent.parent) or {}).get("conversation_id")
    target = directory / "handoffs" / f"{conversation or current}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, note)
    atomic_write(
        directory / "handoff.json",
        json.dumps(
            {"session_id": current, "conversation_id": conversation, "note": str(target), "at": time.time()}, ensure_ascii=False
        ),
    )
    outcome.report_success(
        "交代の求めを受け付けた。残るバックグラウンドの処理を止めてターンを終えると、スーパーバイザーが後任を起動する。"
        f"処理が残る間は交代が始まらない（引き継ぎ: {target}）"
    )
    return 0


def build_stop_parser(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--drain",
        action="store_true",
        help="終了待ちにする。新しい仕事を受け付けず、着手済みの仕事が終わったら止まり、PCの再起動後も起動しない",
    )
    mode.add_argument("--resume", action="store_true", help="終了待ちを解除し、通常の動作に戻す")


def _deliver_held_notices() -> None:
    from agent_toolkit._atk.wi import notices  # noqa: PLC0415

    try:
        notices.deliver(private_notes.default_private_notes(), datetime.datetime.now(datetime.UTC), stopping=True)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"ためていた通知を届けられなかった: {error}",
            next_action=for_error(
                error, hint="private-notesのprocess-loop/notices/に残っている。再開すると、次の5:00の後に届く"
            ),
        )


def _cmd_drain(directory: pathlib.Path) -> int:
    if not state_file.is_running(directory):
        outcome.report_failure(
            "このホストのスーパーバイザーは止まっているため、終了待ちにしなかった",
            next_action="動いている場所をatk wi process-loop statusで確かめ、そのホストで実行するか、"
            "atk serveのprocess-loop画面で場所を選んで操作する",
        )
        return USAGE_ERROR
    from agent_toolkit._atk.loop import drain_remains  # noqa: PLC0415

    started = drain_remains.read_started(directory, private_notes.default_private_notes())
    if not drain.request(directory, time.time(), started):
        outcome.report_success(f"既に終了待ちになっている。解除は{drain.RESUME_COMMAND}")
        return 0
    message = (
        f"この場所（{place.current()}）を終了待ちにした。新しい仕事を受け付けず、動いている担当が着手中のWIを終えたら止まり、"
        f"PCの再起動後も起動しない。残りはatk wi process-loop statusで確かめる。解除は{drain.RESUME_COMMAND}"
    )
    outcome.report_success(message)
    _deliver_held_notices()
    if published := drain.published_here():
        print(drain.publisher_notice(published))
    return 0


def _cmd_resume(directory: pathlib.Path) -> int:
    result = drain.resume(directory, running=state_file.is_running(directory))
    if result is drain.Resumed.STOPPING:
        outcome.report_failure(
            "終了待ちの仕事が終わって止まり始めているため、解除できない",
            next_action="止まったことをatk wi process-loop statusで確かめ、atk wi process-loop runか"
            f"設定{service.SETTING}のtrueの保存で再開する",
        )
        return 1
    if result is drain.Resumed.ABSENT:
        outcome.report_success("終了待ちではないため、何も変えなかった")
    else:
        outcome.report_success("終了待ちを解除した。動いているスーパーバイザーは通常の動作に戻る")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    directory = runner.root()
    if args.drain or args.resume:
        if drain.from_resident(directory):
            outcome.report_failure(
                "終了待ちの指定と解除は、常駐のオーケストレーターとその担当からは行えない",
                next_action="ユーザーが端末かatk serveのprocess-loop画面で操作する",
                check=Check.AUTHORITY,
            )
            return USAGE_ERROR
        return _cmd_drain(directory) if args.drain else _cmd_resume(directory)
    if not state_file.is_running(directory):
        outcome.report_success(
            "このホストのスーパーバイザーは止まっている。"
            "別のホストのスーパーバイザーを止めるには、tellでオーケストレーターに頼むか、そのホストでstopを実行する"
        )
        return 0
    atomic_write(directory / "stop.json", json.dumps({"at": time.time()}))
    message = (
        "停止を求めた。新しいレーンを始めず、オーケストレーターのターンの区切りで止まる。"
        "担当と、WIの所有（`processing`のまま）は残り、次のrunで続く"
    )
    if service.supported() and service.unit_path().exists():
        message += "。サービスは有効のままなので、PCの再起動後に再び起動する"
        message += f"（止めたままにするなら設定{service.SETTING}をfalseにする）"
    outcome.report_success(message)
    return 0


def build_judgment_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "field",
        choices=("lane-reason", "report", "selection"),
        help="その場所の段取り（lane-reason）、点検報告（report）、割り当てなかったWIごとの判断（selection）",
    )
    value = parser.add_mutually_exclusive_group(required=True)
    value.add_argument("--text", help="本文。lane-reasonでは、--partの部分か、省くと記録の全体を置き換える")
    parser.add_argument(
        "--part", metavar="NAME", help="lane-reasonのうち、書き直すか--clearで消す部分の名前。ほかの部分は変えない"
    )
    parser.add_argument("--checked-at", help="reportの点検時刻（ISO 8601。時差を省くとこのホストの時刻）。省くと現在の時刻")
    value.add_argument(
        "--file", type=pathlib.Path, help="本文のファイル（UTF-8）。reportはMarkdown（8000文字以内）、selectionはJSON"
    )
    value.add_argument("--clear", action="store_true", help="lane-reasonの記録の全体か、--partの部分を取り消す")
    value.add_argument(
        "--show",
        metavar="PREFIX",
        help="lane-reasonのうち、名前がPREFIXで始まる部分を、新しい順に出す（空文字列なら全部）。何も変えない",
    )


def _show_lane_reason(prefix: str) -> int:
    reason = judgment.lane_reason(runner.root())
    parts = {} if reason is None else judgment.parts_of(reason)
    times = {} if reason is None else judgment.part_times(reason)
    names = sorted((name for name in parts if name.startswith(prefix)), key=lambda name: -times[name])
    for name in names:
        print(f"【{name or '名前なし'}】（{display_time.format_display_time(times[name])}）\n{parts[name]}\n")
    if not names:
        print("該当する部分はない。" + (f"ある部分: {'、'.join(name or '名前なし' for name in parts)}" if parts else ""))
    return 0


def cmd_judgment(args: argparse.Namespace, home: pathlib.Path | None = None) -> int:
    given = args.file.read_text(encoding="utf-8") if args.file else args.text or ""
    text = "" if args.clear else given.strip()
    if args.checked_at is not None and args.field != "report":
        raise ValueError(Check.MISTAKE.explain("--checked-atはreportだけに使う"))
    if args.clear and args.field != "lane-reason":
        raise ValueError(Check.MISTAKE.explain("--clearはlane-reasonだけに使う"))
    if args.part is not None and args.field != "lane-reason":
        raise ValueError(Check.MISTAKE.explain("--partはlane-reasonだけに使う"))
    if args.show is not None:
        if args.field != "lane-reason" or args.part is not None:
            raise ValueError(Check.MISTAKE.explain("--showはlane-reasonだけに、--partを付けずに使う"))
        return _show_lane_reason(args.show)
    if args.field == "report":
        now = datetime.datetime.now(datetime.UTC)
        checked = datetime.datetime.fromisoformat(args.checked_at) if args.checked_at else now
        checked = min(checked.astimezone(datetime.UTC), now)
        directory, session = runner.root(), _own_session()
        try:
            entries = snapshot.scan_entries(private_notes.default_private_notes())
            releases = None if entries is None else release_items.collect(entries)
        except OSError, ValueError, subprocess.SubprocessError:
            releases = None
        bare_wi_name = re.search(r"(?<![0-9])(?<!lane-)\d{8}-\d{6}-\d{3,}(?![0-9]|\.md)", text)
        text = lane_presence.report(text, *lane_presence.collect())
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
        if bare_wi_name:
            outcome.report_warning(
                "点検報告に拡張子のないWI名がある",
                next_action="次の点検ではWI名を.mdまで書き、表題を添える",
                source="process-loop-report-format",
            )
        return 0
    if args.field == "selection":
        try:
            values = selection.parse_input(text)
            notes = None
            if any(value.startswith(selection.LOW) for value in values.values()) or selection.has_pending_mark(runner.root()):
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
    if not text and not args.clear:
        raise ValueError(Check.MISTAKE.explain("判断の本文を指定するか、--clearで記録を取り消す"))
    part = None if args.part is None else " ".join(args.part.split())
    parts = judgment.update_lane_reason(runner.root(), _own_session(), text, part=part)
    if parts is None:
        outcome.report_warning(
            f"「{part or '名前なし'}」という部分はなく、何も消していない",
            next_action="名前は`atk wi process-loop judgment lane-reason --show ''`で確かめる",
            source="process-loop-lane-reason",
        )
        return 0
    if not parts:
        outcome.report_success("段取りの記録を取り消した")
        return 0
    target = "" if part is None else f"の「{part or '名前なし'}」"
    done = f"段取りの記録{target}を{'消した' if args.clear else '更新した'}（残る部分は{len(parts)}件）"
    if args.clear:
        outcome.report_success(done)
    else:
        outcome.report_success(f"{done}。後任の起動の依頼に載る")
    if running := judgment.running_agents(text, _own_session()):
        outcome.report_warning(
            f"段取りに、動いている担当のIDか進み具合がある: {'、'.join(running)}",
            next_action="この記録は有効なので、書き直さない。担当とその進み具合は後任へ自動で届く。"
            "次からは、返却の後にすることだけを、起動か追送と同じコマンドの中で、`<リポジトリ> <表示名>`で担当を指して書く",
            source="process-loop-lane-reason",
        )
    if ended := judgment.ended_references(text, private_notes.default_private_notes()):
        outcome.report_warning(
            f"段取りに、終わったWIか担当がある: {'、'.join(ended)}",
            next_action="この記録は有効。済んだ待ち条件なら、次にこの部分を直す時に消す",
            source="process-loop-lane-reason",
        )
    if "" in parts and len(parts) > 1:
        outcome.report_warning(
            "名前のない段取りが残り、部分ごとの記録と重なるおそれがある",
            next_action="今も当てはまる内容を--partの部分へ移し、--clear --part ''で名前のない段取りを消す",
            source="process-loop-lane-reason",
        )
    return 0


def build_surveys_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--show",
        metavar="QUERY",
        help="題材・ラベル・リポジトリ・セッションID・本文に一致する調査の返却全文を新しい順に出す",
    )
    parser.add_argument("--query", metavar="QUERY", help="一覧を題材・ラベル・リポジトリ・本文の語で絞る")
    parser.add_argument("--days", type=int, default=30, help="対象にする日数（既定30日）")
    parser.add_argument("--limit", type=int, default=None, help="表示件数の上限（一覧は既定60主題、--showは既定5件）")


def cmd_surveys(args: argparse.Namespace) -> int:
    from agent_toolkit._atk.loop import surveys  # noqa: PLC0415

    if args.show is not None:
        print(surveys.format_details(args.show, days=args.days, limit=5 if args.limit is None else args.limit))
    else:
        print(surveys.format_summary(query=args.query, days=args.days, limit=60 if args.limit is None else args.limit))
    return 0


def build_periodic_done_parser(parser: argparse.ArgumentParser) -> None:
    manual = tuple(job.key for job in periodic.JOBS if not job.command)
    parser.add_argument("jobs", nargs="+", choices=manual, metavar="JOB", help=f"済ませた定期の仕事（{'・'.join(manual)}）")
    parser.add_argument(
        "--wi",
        metavar="FILENAME",
        help="効率の点検（efficiency）でつないだWIのファイル名。次のefficiencyの記録で置き換わる",
    )


def cmd_periodic_done(args: argparse.Namespace) -> int:
    periodic.record(runner.root(), _own_session(), list(args.jobs), wi=args.wi)
    linked = f"、つないだWI: {args.wi}" if args.wi else ""
    outcome.report_success(
        f"定期の仕事の実施を記録した（{'・'.join(args.jobs)}{linked}）。次の期日は今から{periodic.interval_text(list(args.jobs))}"
    )
    return 0


def build_snapshot_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="機械可読なJSONで出力する")


def cmd_snapshot(args: argparse.Namespace) -> int:
    data = snapshot.collect()
    print(snapshot.dumps_json(data) if args.json else snapshot.format_text(data))
    return 0


def build_candidates_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pull", action="store_true", help="private-notesを取得してから表示する")
    parser.add_argument(
        "--all",
        action="store_true",
        dest="show_all",
        help="全件を表題付きで出す（省略時は、セッションで最初の表では一部の表題を、2回目からは変わらない候補を省く）",
    )


def cmd_candidates(args: argparse.Namespace, home: pathlib.Path) -> int:
    from agent_toolkit._atk import config  # noqa: PLC0415
    from agent_toolkit._atk.wi import constants, entries, listing  # noqa: PLC0415

    notes = wi_sync.ensure_environment(home)
    scan = listing.refresh(notes, skip_pull=False, force_pull=args.pull)
    assert scan is not None
    rows = [] if scan.warnings else scan.rows
    targets = config.resolve_configured_repositories()
    if targets:
        records = entries.iter_entries(notes, constants.WI_STATES, None, indexed=scan, archive_states=())
        snapshots = listing_candidates.configured_repo_snapshot(notes, targets, entries=tuple(records))
    else:
        snapshots = ()
        outcome.report_warning(
            "process-loopの対象として登録したリポジトリがない", next_action="atk config repos listで登録を確かめる"
        )
    lanes = assignments.lane_wis()
    if lanes is None:
        outcome.report_warning(
            "レーンの登録を読めないため、割り当て済みのWIも表に含めた",
            next_action="atk lane listで割り当て済みのWIを確かめてから割り当てる",
        )
    assigned = frozenset().union(*(lanes or {}).values())
    print(
        selection.table(
            runner.root(),
            _own_session(),
            snapshots,
            assigned,
            datetime.datetime.now().astimezone(),
            show_all=args.show_all,
            undecided=snapshot.undecided_names(rows, selection.observer(runner.root()).supervisor_id),
        )
    )
    unattended_returns.warn(snapshots, assigned)
    return 0


def build_dotfiles_candidate_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        type=pathlib.Path,
        default=None,
        help="dotfilesのローカル作業ツリーのパス（省略時は~/dotfiles）",
    )
    parser.add_argument("--json", action="store_true", help="機械可読なJSONで出力する")


def cmd_dotfiles_candidate(args: argparse.Namespace) -> int:
    from agent_toolkit._atk.loop import dotfiles_update  # noqa: PLC0415
    from agent_toolkit._common import storage_locations  # noqa: PLC0415

    repo = (args.repo or (storage_locations.home() / "dotfiles")).expanduser()
    result = dotfiles_update.select_candidate(repo)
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
            print(f"ブランチ: {result.branch}")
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
