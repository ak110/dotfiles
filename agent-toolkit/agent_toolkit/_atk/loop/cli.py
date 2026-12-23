"""`atk wi process-loop`のスーパーバイザーの操作。  pyfltr: allow-comment

`run`・`status`・`snapshot`・`candidates`・`handoff`・`judgment`・`periodic-done`・`stop`を扱う。
"""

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
    drain,
    intake_status,
    judgment,
    neglect,
    orchestrator_identity,
    orchestrator_status,
    periodic,
    place_status,
    report_history,
    runner,
    selection,
    service,
    snapshot,
    state_file,
    supervisor_records,
)
from agent_toolkit._atk.wi import formatters, listing_candidates, unattended_returns
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import display_time, prevention_kinds, private_notes, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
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
    """process-loop画面と同じ定義の採用件数を書く。

    オーケストレーターと監査役が読む。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.serve import process_loop_status, wi_operations  # noqa: PLC0415

    counts = process_loop_status.throughput(wi_operations.Operations(private_notes), now)
    short, long = counts["windows"]
    print(
        f"採用（マージ用AWIを除く）: 直近3時間 {_count_text(long['adopted_regular'])}、"
        f"直近30分 {_count_text(short['adopted_regular'])}"
        f"（直近3時間の内訳は{process_loop_status.kinds_text(long['kinds'])}、"
        f"マージ用AWIを含めると{_count_text(long['adopted'])}）"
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
    parser.add_argument("--previous", type=int, help="旧版のatk serveとの互換のために受け取り、使わない")


def print_status_json(private_notes: pathlib.Path, args: argparse.Namespace) -> None:
    from agent_toolkit._atk.serve import entry_index, process_loop_status, wi_operations  # noqa: PLC0415

    now = time.time() if args.at is None else args.at
    data = process_loop_status.collect(wi_operations.Operations(private_notes), runner.root(), now, args.previous)
    running = state_file.is_running(runner.root())
    places = [
        {"place": str(place.current()), "local": True, "state": place_status.RUNNING if running else place_status.STOPPED}
    ]
    if not args.local:
        try:
            remotes = place_status.remote_states()
        except (OSError, ValueError) as error:
            outcome.report_warning(
                f"remote_hostsの設定を読めず、別の場所の稼働を確かめていない（{error}）",
                next_action="atk config get remote_hostsで値を確かめる",
            )
        else:
            places += [{"place": item.name, "local": False, "state": item.state, "remote_host": item.host} for item in remotes]
    result: dict[str, Any] = {**data, "places": places}
    if args.at is None:
        # 閉じたものを含む全WIを調べるため、保存済みの解析結果を使う。  pyfltr: allow-comment
        operations = wi_operations.Operations(private_notes, index_cache_path=entry_index.default_cache_path())
        result["repositories"] = process_loop_status.repositories(operations, now)
        # 工程ごとの「新しい作業の起動」と「外れる候補」は、`atk config usage`と同じ結果を使う。  pyfltr: allow-comment
        # 今の判定なので、集計時刻を指定した取得（`atk serve`の別の場所の画面）には付けない。  pyfltr: allow-comment
        result["stages"] = config_usage_view.stage_models_view()
    if not args.local:
        from agent_toolkit._atk.loop import publisher_status  # noqa: PLC0415

        result["publisher_notices"] = publisher_status.notices(lambda: snapshot.scan_entries(private_notes))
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


def drain_line(directory: pathlib.Path, state: dict[str, Any]) -> str | None:
    """終了待ちの間だけ、残りの担当の数と待っている理由を示す。  pyfltr: allow-comment"""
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
    if not local:
        print(f"別の場所のスーパーバイザー: {place_status.remote_text(local_running=running)}")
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
        print(f"スーパーバイザーのセッションID: {state['supervisor_id']}（担当・レーン・WIのリースの所有者）")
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
    print("工程別の候補（`atk config usage`と同じ判定）:")
    for line in config_usage_view.stage_model_lines():
        print(f"  {line}")
    if private_notes is not None:
        now = time.time()
        print_throughput(private_notes, now)
        entries = snapshot.scan_entries(private_notes)
        if not local:
            from agent_toolkit._atk.loop import publisher_status  # noqa: PLC0415

            for notice in publisher_status.notices(lambda: entries):
                print(notice)
        ready: set[str] = set()
        rows, incomplete = lane_presence.resources()
        queue = snapshot.scan_queue(private_notes, now, entries, actionable=ready, lane_rows=rows)
        print("リポジトリ・系統:" if queue is not None else "リポジトリ・系統: WIのキューを読めず、区分とレーン数は未取得")
        for row in [] if queue is None else queue["repositories"] or []:
            print(f"- {row['line']}")
        print(snapshot.merge_wait_line(queue, state, now))
        if waiting is None:
            observation = snapshot.observe_neglect(directory, entries, queue, rows, now)
            print(neglect.line(snapshot.neglect_summary(state, observation)))
        if local:
            for line in lane_presence.from_queue(entries, ready, unknown=queue is None or incomplete, rows=rows)[1]:
                print(line)
    print(intake_status.display_line())
    print(f"記録: {directory}")


def stop_request_line(directory: pathlib.Path) -> str | None:
    """`stop`を受け付けたまま、まだ止まっていないことを示す。  pyfltr: allow-comment"""
    try:
        at = display_time.format_display_time(json.loads((directory / "stop.json").read_text(encoding="utf-8"))["at"])
    except OSError, ValueError, KeyError, TypeError:
        return None
    return (
        f"停止の求め: {at}に受け付け、まだ止まっていない（オーケストレーターのturnの区切りで止まる。"
        "宛先のない新しい伝言は受け取らず、止まる前に受け取った伝言は次の起動で届ける）"
    )


def handoff_request_line(directory: pathlib.Path, state: dict[str, Any], *, supervised: bool = True) -> str | None:
    """今のオーケストレーターが求めて、まだ成立していない交代を示す。  pyfltr: allow-comment"""
    try:
        request = json.loads((directory / "handoff.json").read_text(encoding="utf-8"))
        if request["session_id"] != state.get("orchestrator"):
            return None
        at = display_time.format_display_time(request["at"])
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not supervised:
        return f"交代の求め: {at}に受け付け、未成立（スーパーバイザーが停止中のため、次の起動まで進まない）"
    return f"交代の求め: {at}に受け付け、未成立（今のセッションのturnとバックグラウンドの処理が終わると後任を起動する）"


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
    """オーケストレーターが動いているか、動いていなければ待っている理由と次に起動を試す時刻を1行で示す。  pyfltr: allow-comment

    交代の途中や起動の待ちでは、記録上のオーケストレーターの会話が終わっていても後任はまだいない。
    """
    orchestrator = state.get("orchestrator")
    name = f"{orchestrator}（第{state.get('generation', '?')}世代）" if orchestrator else "なし"
    waits = orchestrator_status.launch_waits(state)
    phase = orchestrator_status.classify(waits, status, usage_waiting=usage_wait is not None)
    if phase == "解除待ち" and usage_wait is not None:
        return f"オーケストレーター: {name}、{usage_wait}"
    if phase == "動作中":
        return f"オーケストレーター: {name}、動作中（turnを実行中）"
    if not supervised and phase is not None:
        return f"オーケストレーター: 動いていない（スーパーバイザーが停止中）。直前のセッション: {name}"
    if phase == "起動待ち":
        return f"オーケストレーター: 動いていない（{'。'.join(waits)}）。直前のセッション: {name}"
    if phase == "待機中" and status is not None:
        return f"オーケストレーター: {name}、turnの区切りで待機中（届いた伝言で再開する）"
    if phase is None:
        return f"オーケストレーター: {name}、セッションの状態を照会できない"
    if status is None:
        return (
            f"オーケストレーター: 動いていない（セッションはagents_serverの登録に無い。"
            f"スーパーバイザーが次の起こしで再開を試み、再開できなければ交代する）。直前のセッション: {name}"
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
    """オーケストレーターが自分の交代を求める。  pyfltr: allow-comment

    引き継ぎをスーパーバイザーの記録へコピーし、オーケストレーターのturnの終了でスーパーバイザーが後任を起動する。
    """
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
    target = directory / "handoffs" / f"{current}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, note)
    atomic_write(
        directory / "handoff.json",
        json.dumps({"session_id": current, "note": str(target), "at": time.time()}, ensure_ascii=False),
    )
    outcome.report_success(
        "交代の求めを受け付けた。残るバックグラウンドの処理を止めてturnを終えると、スーパーバイザーが後任を起動する。"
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
    mode.add_argument("--resume", action="store_true", help="終了待ちを解除し、通常の巡回に戻す")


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
        outcome.report_success("終了待ちを解除した。動いているスーパーバイザーは通常の巡回に戻る")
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
    message = "停止を求めた。新しいレーンを始めず、オーケストレーターのturnの区切りで止まる。担当とWIのリースはそのまま残る"
    if service.supported() and service.unit_path().exists():
        message += "。サービスは有効のままなので、PCの再起動後に再び起動する"
        message += f"（止めたままにするなら設定{service.SETTING}をfalseにする）"
    outcome.report_success(message)
    return 0


def build_judgment_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "field",
        choices=("lane-reason", "report", "selection"),
        help="その場所の段取り（lane-reason）、画面への点検報告（report）、割り当てなかったWIごとの判断（selection）",
    )
    value = parser.add_mutually_exclusive_group(required=True)
    value.add_argument("--text", help="lane-reasonの短い本文。記録を置き換える")
    parser.add_argument("--checked-at", help="reportの点検時刻（時差付きISO 8601）。省くと現在の時刻")
    value.add_argument("--file", type=pathlib.Path, help="reportのMarkdown本文（UTF-8、8000文字以内）か、selectionのJSON")
    value.add_argument("--clear", action="store_true", help="lane-reasonの記録を取り消す")


def cmd_judgment(args: argparse.Namespace, home: pathlib.Path | None = None) -> int:
    if args.field == "report":
        if not args.file:
            raise ValueError(Check.MISTAKE.explain("reportは本文を--fileで指定する"))
        now = datetime.datetime.now(datetime.UTC)
        checked = datetime.datetime.fromisoformat(args.checked_at) if args.checked_at else now
        if checked.tzinfo is None or not 0 < checked.timestamp() <= time.time():
            raise ValueError(Check.MISTAKE.explain("点検時刻は時差付きで現在までの時刻を指定する"))
        text = args.file.read_text(encoding="utf-8").strip()
        directory, session = runner.root(), _own_session()
        try:
            releases = snapshot.collect()["next_release"]
        except OSError, ValueError, subprocess.SubprocessError:
            releases = None
        for line, outside in formatters.markdown_body_lines(text):
            if (
                outside
                and (match := re.match(r"^[ \t*_-]*再発防止[:：](.*)", line))
                and prevention_kinds.temporary_only(match[1])
            ):
                raise ValueError(Check.MISTAKE.explain("一時指示は応急処置に分け、再発防止には別環境で働く成果物を書く"))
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
        if re.search(r"(?<![0-9])\d{8}-\d{6}-\d{3,}(?![0-9]|\.md)", text):
            outcome.report_warning(
                "点検報告に拡張子のないWI名がある",
                next_action="次の点検ではWI名を.mdまで書き、表題を添える",
                source="process-loop-report-format",
            )
        return 0
    if args.field == "selection":
        if not args.file or args.checked_at is not None:
            outcome.report_failure(
                "selectionは--fileだけを指定する",
                next_action="--file <JSON>だけを渡して再実行する。記録を取り消すWIは、JSONの値を空にする",
                check=Check.MISTAKE,
            )
            return USAGE_ERROR
        try:
            values = selection.parse_input(args.file.read_text(encoding="utf-8"))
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
    if args.file is not None or args.checked_at is not None:
        raise ValueError(Check.MISTAKE.explain("--fileはreportとselection、--checked-atはreportだけに使う"))
    text = "" if args.clear else args.text.strip()
    if not text and not args.clear:
        raise ValueError(Check.MISTAKE.explain("判断の本文を指定するか、--clearで記録を取り消す"))
    judgment.update_lane_reason(runner.root(), _own_session(), text)
    outcome.report_success("段取りの記録を更新した。交代の後の後任の契約に載る" if text else "段取りの記録を取り消した")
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
        help="全件を表題付きで出す（省略時は、セッションで最初の表では一部の表題を、2回目からは変わらない候補を省く）",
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
    assigned = frozenset().union(*(lanes or {}).values())
    print(
        selection.table(
            runner.root(),
            _own_session(),
            snapshots,
            assigned,
            datetime.datetime.now().astimezone(),
            show_all=args.show_all,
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
