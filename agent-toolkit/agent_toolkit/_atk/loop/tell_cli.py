from __future__ import annotations

import argparse
import math
import os
import pathlib
import re
import subprocess
import time

import filelock

from agent_toolkit._atk import git_sync, git_sync_diagnostics, outcome, place
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import message_box, runner
from agent_toolkit._atk.loop_state import orchestrator_identity, place_status, state_file
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import delegated_session, display_time
from agent_toolkit._common import private_notes as notes_location
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check

USAGE_ERROR = 2
_FORMER_FLAGS = ("--said-at", "--keep", "--until", "--replace")


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", nargs="*", help=argparse.SUPPRESS)
    for flag in _FORMER_FLAGS:
        parser.add_argument(flag, nargs="?", const="", help=argparse.SUPPRESS)
    parser.add_argument(
        "--note",
        metavar="TEXT",
        help="送り手の注記・依頼（条文の引用・記録の所在などの事実と、送り手自身の依頼・判断）。"
        "ユーザーの指示として扱われず、採否をオーケストレーターが決める提案として1回だけ届く。"
        "ユーザーの指示は、atk wi addでAWIに登録する",
    )
    parser.add_argument(
        "--to",
        metavar="[USER@]HOST",
        help="届ける場所。statusが示す場所の名前を渡す（応答しない場所がSSHの別名で出ている時は、実際の<ユーザー>@<ホスト名>を渡す）。"
        "--releaseには渡さない（対象が届いた場所へ届く）",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--release", metavar="ID", help="送った伝言をIDで取り消す（エージェントは理由を--noteに書く）")
    target.add_argument(
        "--status", metavar="ID", help="伝言の配達の印を、private-notesを取得して示す（併せて渡せるのは--waitだけ）"
    )
    parser.add_argument(
        "--wait",
        type=_wait_seconds,
        metavar="SECONDS",
        help="--statusと一緒に渡し、入口からSECONDS秒以内に終えた照会で配達の印か取り下げを確かめる。"
        "1行目の語と終了コードで結果を分ける: 結果: 配達の印あり（0）、結果: 上限まで未配達（3）、"
        "結果: 取り下げ（4。配達の印が付く前に取り消した。待たずに終わる）、"
        "結果: 取り消し済み（0。取り消しの知らせで、対象がどこにも届いていない。待たずに終わる）、"
        "結果: 確認不能（5。同期に失敗したか、共有側の履歴を確かめられないか、上限までに照会を終えられなかった）",
    )


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"秒数を読めない: {value}")) from error
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"正の秒数を渡す: {value}"))
    return seconds


def tell_record(note: str | None, *, release: str | None = None, to: str | None = None) -> message_box.Message | str:
    record: message_box.Message = {"at": time.time()}
    note = (note or "").strip()
    if to is not None and release is not None:
        return "--toは--releaseと併せて渡さない（取り消しは、対象が届いた場所へ届く）"
    if to is not None and not re.fullmatch(r"[^\s@]+(@[^\s@]+)?", to):
        return f"宛先を読めない: {to}（--toに<ホスト>か<ユーザー>@<ホスト>を渡す）"
    if not note and release is None:
        return "伝える注記が空"
    if to is not None:
        record["to"] = to
    if note:
        record["note"] = note
    if release is not None:
        record["release"] = release
    return record


_UNKNOWN_IDENT = (
    "IDを確かめる。ここで調べられるのは、tellで送った伝言と、監査役の「別の場所への依頼」だけ。"
    "監査役の伝言（audit-<番号>）などスーパーバイザーが直接届けたものは、オーケストレーターのセッション記録で確かめる"
)
_STATUS_HINT = "atk wi process-loop tell --status {ident}で配達の印を確かめられる"


def _is_note_to_another_place(args: argparse.Namespace) -> bool:
    return args.to is not None and not place.addressed(args.to, place.current())


def cmd_tell(args: argparse.Namespace, home: pathlib.Path) -> int:
    if args.text or any(getattr(args, flag[2:].replace("-", "_")) is not None for flag in _FORMER_FLAGS):
        outcome.report_failure(
            "tellではユーザーの指示を送れない（送れるのは--noteの注記だけ）",
            next_action="指示をファイルに書き、atk wi add --body-file <ファイル>でAWIに登録する（--body-file -で標準入力も読める）。"
            "数分でオーケストレーターが読み、続けて守る指示かどうかも決める。atk serveの画面からも登録できる",
            check=Check.MISTAKE,
        )
        return USAGE_ERROR
    delegated = delegated_session.is_delegated(os.environ) and args.status is None
    if delegated and state_file.current(runner.root(), orchestrator_identity.own_session()) is None:
        outcome.report_failure(
            "オーケストレーターへ伝えられるのは、ユーザーが起動したセッションと、別の場所のオーケストレーターだけ",
            next_action="`atk agents notify`か完了の返却で委譲元へ伝える（監査役は、返却の「別の場所への依頼」に書く）",
            check=Check.OWNER,
        )
        return USAGE_ERROR
    peer_note = delegated and args.release is None
    if peer_note and not _is_note_to_another_place(args):
        outcome.report_failure(
            "オーケストレーターが送れるのは、別の場所のオーケストレーターへの注記だけ",
            next_action="--to <ユーザー>@<ホスト>（atk wi process-loop statusが示す別の場所）と--noteだけを渡す",
            check=Check.MISTAKE,
        )
        return USAGE_ERROR
    if args.wait is not None and args.status is None:
        outcome.report_failure(
            "--waitは--statusと一緒に渡す", next_action="--status <ID> --wait <秒数>で渡す", check=Check.MISTAKE
        )
        return USAGE_ERROR
    if args.status is not None:
        if args.note or args.to:
            outcome.report_failure(
                "配達の照会には--wait以外の指定を渡さない",
                next_action="--status <ID>だけか、--status <ID> --wait <秒数>で渡す",
                check=Check.MISTAKE,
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
            check=Check.MISTAKE,
        )
        return USAGE_ERROR
    record = tell_record(args.note, release=args.release, to=args.to)
    if isinstance(record, str):
        outcome.report_failure(
            record,
            next_action="送り手の注記・依頼を--noteに渡す（取り消しは--releaseと--noteだけ）",
            check=Check.MISTAKE,
        )
        return USAGE_ERROR
    if peer_note:
        record["note"] = f"オーケストレーター（{place.current()}）の連絡・依頼: {record['note']}"
    private_notes = wi_sync.ensure_environment(home)
    target = args.release
    try:
        posted = message_box.post(private_notes, record, target=target)
    except git_sync.SharingUndecidedError:
        raise
    except ValueError as error:
        outcome.report_failure(
            str(error),
            next_action=for_error(error, known="tellが示したIDを確かめる"),
            check=Check.MISTAKE,
        )
        return USAGE_ERROR
    ident = message_box.ident_of(posted.stem, record)
    accepted = f"伝言{target}の取り消し{ident}を受け付けた" if args.release else f"伝言{ident}を受け付けた"
    elsewhere = args.to is not None and not place.addressed(args.to, place.current())
    running = "が稼働中" if state_file.is_running(runner.root()) else "は止まっている"
    local = "" if elsewhere else f"（このホストのスーパーバイザー{running}）"
    hint = _STATUS_HINT.format(ident=ident)
    if posted.outcome is message_box.Outcome.SETTLED:
        outcome.report_success(f"{accepted}。{_RELEASED_BEFORE_DELIVERY}。確かめ直しは要らない")
    elif not posted.committed:
        outcome.report_warning(
            f"{accepted}。コミットできずファイルだけが手元に残ったため、裏の同期では送られず、どこにもまだ届かない{local}",
            next_action=f"`atk wi commit`を実行すると届く。\n{hint}",
        )
    elif not posted.confirmed and (problem := git_sync.sync_problem(private_notes)) is not None:
        outcome.report_warning(
            f"{accepted}。手元だけに保存し、どのスーパーバイザーにもまだ届かない{local}。{problem.reason}",
            next_action=f"{git_sync_diagnostics.after_save(problem.next_action)}\n{hint}",
        )
    elif not posted.shared and not posted.confirmed:
        outcome.report_warning(
            f"{accepted}。private-notesのupstreamが無いので、どのスーパーバイザーにもまだ届かない{local}",
            next_action=f"{git_sync_diagnostics.missing_upstream_next_action(private_notes)}\n{hint}",
        )
    elif not posted.shared:
        outcome.report_warning(
            f"{accepted}。private-notesにリモートが無いので、このホストのスーパーバイザーにしか届かない{local}",
            next_action=f"他のホストのprocess-loopへ届けるにはprivate-notesのリモートを設定する。{hint}",
        )
    elif not posted.confirmed:
        outcome.report_warning(
            f"{accepted}。private-notesへプッシュできていないので、他のホストのスーパーバイザーへはまだ届かない{local}",
            next_action=f"リモートとの通信を回復した後の同期（atk wi commitなど）でプッシュされる。{hint}",
        )
    else:
        outcome.report_success(
            f"{accepted}。private-notesへプッシュした。{_receivers(record)}。"
            f"届けるのはオーケストレーターのターンの区切りで、止まっているスーパーバイザーは起動した後に届ける{local}。{hint}"
        )
    if elsewhere:
        _report_destination(args.to, ident)
    return 0


def _report_destination(target: str, ident: str) -> None:
    destination = place_status.find_destination(target)
    if destination.found:
        print(f"宛先: {'、'.join(map(str, destination.found))}")
        if all(item.state == place_status.UNANSWERED for item in destination.found):
            print(
                "応答しないため、宛先の名前は確かめていない。宛先がSSHの別名なら、この伝言は届かない。"
                f"その時はatk wi process-loop tell --release {ident} --note <理由>で取り消し、"
                "その場所の<ユーザー>@<ホスト名>を--toに渡して送り直す"
            )
        return
    outcome.report_warning(
        f"{destination.problem}。伝言は受け付けてあり、宛先の場所が受付を取得すれば届く",
        next_action=f"宛先が誤りならatk wi process-loop tell --release {ident} --note <理由>で取り消し、"
        "atk wi process-loop statusが示す場所の名前を--toに渡して送り直す",
    )


def _receivers(record: message_box.Message) -> str:
    if message_box.target_of(record) is not None:
        return "対象を受け取ったスーパーバイザーが届ける（まだ受け取っていなければ、対象を届けない）"
    if "to" in record:
        return f"{record['to']}のスーパーバイザーだけが届ける"
    return "動いているスーパーバイザーのどれか1つが届ける"


def _tell_status(private_notes: pathlib.Path, ident: str) -> int:
    try:
        seen = message_box.status(private_notes, ident)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.report_failure(f"private-notesを取得できない: {error}", next_action=for_error(error))
        return 1
    if seen.record is None and not seen.confirmed:
        outcome.report_failure(
            f"伝言{ident}は手元に無く、共有先の受付は確かめられない", next_action="`atk wi pull`で同期してから照会し直す"
        )
        return 1
    if seen.record is None:
        outcome.report_failure(f"伝言{ident}は共有の受付に無い", next_action=_UNKNOWN_IDENT, check=Check.MISTAKE)
        return USAGE_ERROR
    print("\n".join(_status_lines(ident, seen)))
    return 0


def _status_lines(ident: str, seen: message_box.Observation) -> list[str]:
    lines = [f"伝言: {ident}"]
    if not seen.confirmed:
        lines.append("状態: 確認不能（共有側の履歴を確かめられず、配達の印の有無が分からない）")
    elif not seen.marks:
        settled = _settled_text(seen)
        text = "未配達（届けるスーパーバイザーが、まだ配達の印をプッシュしていない）" if settled is None else "。".join(settled)
        lines.append(f"状態: {text}")
        if settled is None and seen.destination is not None:
            lines.append(f"宛先: {seen.destination}")
    for mark in seen.marks:
        at = display_time.format_display_time(mark.at) if mark.at is not None else "時刻不明"
        who = f"{mark.where}のスーパーバイザー{mark.owner}"
        if mark.kind == message_box.DELIVERED:
            lines.append(f"状態: 配達の印あり（{who}、{at}）。そのセッションのオーケストレーターのターンの区切りで届く")
        else:
            lines.append(f"状態: 取り下げ（{who}、{at}）。配達されない")
    if seen.followers:
        lines.append(f"取り消し・置き換え: {'、'.join(seen.followers)}")
    return lines


_CROSSED = "入れ違いに受け取った場所があれば、そこへは{action}も続けて届く"


def _settled_text(seen: message_box.Observation) -> tuple[str, str] | None:
    if seen.outcome is message_box.Outcome.SETTLED:
        return _RELEASED_BEFORE_DELIVERY, "確かめ直しは要らない"
    if seen.outcome is not message_box.Outcome.REVOKED:
        return None
    if seen.successor is None:
        return (
            f"取り消し済み。配達の印が付く前に取り消した。{_CROSSED.format(action='取り消し')}",
            "確かめ直しは要らない。伝える内容が残っていれば新しい伝言を送る",
        )
    return (
        f"置き換え済み。配達の印が付く前に置き換え、代わりに{seen.successor}が届く。{_CROSSED.format(action='置き換え')}",
        f"この伝言の確かめ直しは要らない。代わりの伝言は--status {seen.successor}で確かめる",
    )


_RELEASED_BEFORE_DELIVERY = (
    "取り消しは済んでいる。対象に配達の印が付く前に取り消したので、この知らせの配達を待つ必要は無い。"
    f"{_CROSSED.format(action='この知らせ')}"
)


WAIT_DELIVERED = 0
WAIT_UNDELIVERED = 3
WAIT_WITHDRAWN = 4
WAIT_UNCONFIRMED = 5
_WAIT_RESULTS = {
    message_box.Outcome.DELIVERED: ("配達の印あり", WAIT_DELIVERED),
    message_box.Outcome.WITHDRAWN: ("取り下げ", WAIT_WITHDRAWN),
    message_box.Outcome.REVOKED: ("取り下げ", WAIT_WITHDRAWN),
    message_box.Outcome.SETTLED: ("取り消し済み", WAIT_DELIVERED),
}
_WAIT_INTERVAL_SECONDS = 10.0


def _report_unconfirmed(ident: str, reason: str, recovery: str) -> int:
    print("\n".join(["結果: 確認不能", f"伝言: {ident}", f"理由: {reason}"]))
    outcome.report_failure(f"伝言{ident}の配達の印の有無を確かめられない", next_action=recovery)
    return WAIT_UNCONFIRMED


def _missing_storage(root: pathlib.Path) -> tuple[str, str]:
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
    no_query = ("上限までに照会を終えられなかった", "上限を延ばして同じ--status --waitを再実行する。未配達とは報告しない")
    unconfirmed: tuple[str, str] | None = no_query
    last: message_box.Observation | None = None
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
                f"{for_error(error, known='理由の同期の失敗を解消する')}。"
                "その後、同じ--status --waitを再実行する。未配達とは報告しない",
            )
        else:
            if time.monotonic() > deadline:
                break
            if seen.record is None and seen.confirmed:
                outcome.report_failure(f"伝言{ident}は共有の受付に無い", next_action=_UNKNOWN_IDENT, check=Check.MISTAKE)
                return USAGE_ERROR
            if seen.outcome is not message_box.Outcome.PENDING:
                word, code = _WAIT_RESULTS[seen.outcome]
                print("\n".join([f"結果: {word}", *_status_lines(ident, seen)]))
                if code == WAIT_WITHDRAWN:
                    settled = _settled_text(seen)
                    outcome.report_failure(
                        f"伝言{ident}は、配達の印が付く前に取り消されたか置き換えられた",
                        next_action="伝える内容が残っていれば新しい伝言を送る" if settled is None else settled[1],
                    )
                return code
            last = seen
            checked_at = time.time()
            unconfirmed = (
                None
                if seen.confirmed
                else (
                    "共有側の履歴を確かめられず、印の有無を判定できない",
                    "private-notesのupstreamと未送信のコミットを確かめてから同じ--status --waitを再実行する。"
                    "未配達とは報告しない",
                )
            )
        rest = deadline - time.monotonic()
        if rest <= 0:
            break
        time.sleep(min(_WAIT_INTERVAL_SECONDS, max(0.0, rest - (time.monotonic() - began))))
    if unconfirmed is not None or last is None:
        return _report_unconfirmed(ident, *(unconfirmed or no_query))
    at = display_time.format_display_time(checked_at) if checked_at is not None else "時刻不明"
    print(
        "\n".join(
            [
                "結果: 上限まで未配達",
                *_status_lines(ident, last),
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
