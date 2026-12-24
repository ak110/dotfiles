"""`atk wi process-loop tell`の操作。伝言の送信と、配達の印の照会を扱う。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import math
import os
import pathlib
import re
import subprocess
import time

import filelock

from agent_toolkit._atk import outcome, place
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import message_box, runner
from agent_toolkit._atk.loop_state import orchestrator_identity, place_status, state_file
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import delegated_session, display_time
from agent_toolkit._common import private_notes as notes_location
from agent_toolkit._common.rejection import Check

USAGE_ERROR = 2


def build_tell_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "text",
        nargs="?",
        metavar="TEXT",
        help="ユーザーの指示の欄。単発は逐語。継続指示の仲介は置き換えも含めて「要約」と明記し、本文だけで判断できるようにする。送り手の依頼は--noteへ入れる。注記だけの伝言では省く",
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
    parser.add_argument(
        "--keep",
        action="store_true",
        help="解除まで続けて守る指示にする。動いている全部の場所と後から動かし始めた場所へ届き、交代の後の全ての後任へ渡る",
    )
    parser.add_argument(
        "--until",
        metavar="TEXT",
        help="--keepの指示を外す条件（反映を待つAWI、期限など）。契約の指示に並ぶ。エージェントは--keepに必ず付ける",
    )
    parser.add_argument(
        "--to",
        metavar="[USER@]HOST",
        help="届ける場所。statusが示す場所の名前を渡す（応答しない場所がSSHの別名で出ている時は、実際の<ユーザー>@<ホスト名>を渡す）。--keepに付けると、その場所のスーパーバイザーだけへ届ける。"
        "--releaseと--replaceには渡さない（対象が届いた場所へ届く）",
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
        "結果: 取り下げ（4。配達の印が付く前に取り消したか置き換えた。待たずに終わる）、"
        "結果: 取り消し済み（0。取り消しの知らせで、対象がどこにも届いていない。待たずに終わる）、"
        "結果: 確認不能（5。同期に失敗したか、共有側の履歴を確かめられないか、上限までに照会を終えられなかった）。"
        "全部の場所へ届く伝言（--toの無い--keepと、その取り消し・置き換え）でも、最初の1か所の印で終わる。"
        "残りの場所は、動いている場所をstatusで確かめてから--status <ID>で照会し直す",
    )


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"秒数を読めない: {value}")) from error
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"正の秒数を渡す: {value}"))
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
    to: str | None = None,
) -> message_box.Message | str:
    """`tell`の伝言の記録。指定の誤りは理由の文字列を返す。CLIとatk serveの画面が同じ形で作る。  pyfltr: allow-comment"""
    record: message_box.Message = {"at": time.time()}
    if to is not None:
        record["to"] = to
    text = (text or "").strip()
    note = (note or "").strip()
    until = (until or "").strip()
    if to is not None and (release is not None or replace is not None):
        return "--toは--release・--replaceと併せて渡さない（取り消しと置き換えは、対象が届いた場所へ届く）"
    if to is not None and not re.fullmatch(r"[^\s@]+(@[^\s@]+)?", to):
        return f"宛先を読めない: {to}（--toに<ホスト>か<ユーザー>@<ホスト>を渡す）"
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

    どの場所のスーパーバイザーも受付を取得し、続けて守る指示は全部が、1回限りの伝言は配達の印を最初にpushした1つだけが、
    オーケストレーターのturnの区切りで届ける。
    取り消しと置き換えも受付を通し、未配達の対象は取り下げの印で配達させず、配達済みなら定型の知らせを送る。
    """
    inventory = args.release is not None and state_file.current(runner.root(), orchestrator_identity.own_session()) is not None
    # 配達の照会は何も届けないため、監査役などの委譲先にも許す。  # pyfltr: allow-comment
    if delegated_session.is_delegated(os.environ) and args.status is None and not inventory:
        outcome.report_failure(
            "オーケストレーターへ伝えられるのはユーザーが起動したセッションだけ",
            next_action="ユーザーに/interveneのセッションから伝えてもらう",
            check=Check.AUTHORITY,
        )
        return USAGE_ERROR
    if args.wait is not None and args.status is None:
        outcome.report_failure(
            "--waitは--statusと一緒に渡す", next_action="--status <ID> --wait <秒数>で渡す", check=Check.MISTAKE
        )
        return USAGE_ERROR
    if args.status is not None:
        if args.text or args.note or args.said_at or args.keep or args.to:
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
    if args.keep and not (args.until or "").strip() and is_agent_environment():
        outcome.report_failure(
            "続けて守る指示に外す条件が無い",
            next_action="--untilに、規範への反映を待つAWIや期限など、外してよくなる条件を書いて実行し直す",
            check=Check.MISTAKE,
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
        to=args.to,
    )
    if isinstance(record, str):
        outcome.report_failure(
            record,
            next_action="伝えるユーザーの指示を本文に、送り手が決めた事実を--noteに渡す（取り消しは--releaseと--noteだけ）",
            check=Check.MISTAKE,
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
        outcome.report_failure(
            str(error), next_action="tellが示したIDと、契約の「有効なユーザーの指示」の節のIDを確かめる", check=Check.MISTAKE
        )
        return USAGE_ERROR
    ident = message_box.ident_of(posted.stem, record)
    accepted = f"伝言{target}の取り消し{ident}を受け付けた" if args.release else f"伝言{ident}を受け付けた"
    elsewhere = args.to is not None and not place.addressed(args.to, place.current())
    running = "が稼働中" if state_file.is_running(directory) else "は止まっている"
    # 別の場所が宛先の時にこのホストの稼働を示すと、宛先の稼働と読み違える。  # pyfltr: allow-comment
    local = "" if elsewhere else f"（このホストのスーパーバイザー{running}）"
    hint = _STATUS_HINT.format(ident=ident)
    if posted.outcome is message_box.Outcome.SETTLED:
        outcome.report_success(f"{accepted}。{_RELEASED_BEFORE_DELIVERY}。確かめ直しは要らない")
    elif not posted.has_remote:
        outcome.report_warning(
            f"{accepted}。private-notesにremoteが無いので、このホストのスーパーバイザーにしか届かない{local}",
            next_action=f"他のホストのprocess-loopへ届けるにはprivate-notesのremoteを設定する。{hint}",
        )
    elif not posted.pushed:
        outcome.report_warning(
            f"{accepted}。private-notesへpushできていないので、他のホストのスーパーバイザーへはまだ届かない{local}",
            next_action=f"remoteとの通信を回復した後の同期（atk wi commitなど）でpushされる。{hint}",
        )
    else:
        outcome.report_success(
            f"{accepted}。private-notesへpushした。{_receivers(record)}。"
            f"届けるのはオーケストレーターのturnの区切りで、止まっているスーパーバイザーは起動した後に届ける{local}。{hint}"
        )
    if elsewhere:
        _report_destination(args.to, ident)
    return 0


def _report_destination(target: str, ident: str) -> None:
    """保存した伝言の宛先の稼働を示す。当たる場所を確かめられなければ警告する。  pyfltr: allow-comment"""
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
    """伝言を届けるスーパーバイザーの説明。  pyfltr: allow-comment"""
    if message_box.target_of(record) is not None:
        undelivered = "対象を届けない" if "release" in record else "対象の代わりに届ける"
        return f"対象を受け取ったスーパーバイザーが届ける（まだ受け取っていない場所では、{undelivered}）"
    if "to" in record:
        return f"{record['to']}のスーパーバイザーだけが届ける"
    if record.get("keep"):
        return "動いている全部の場所と、後から動かし始めた場所のスーパーバイザーが届ける"
    return "動いているスーパーバイザーのどれか1つが届ける"


def _tell_status(private_notes: pathlib.Path, ident: str) -> int:
    try:
        seen = message_box.status(private_notes, ident)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.report_failure(f"private-notesを取得できない: {error}", next_action="remoteとの通信を確かめて再実行する")
        return 1
    if seen.record is None:
        outcome.report_failure(f"伝言{ident}は共有の受付に無い", next_action="tellが示したIDを確かめる", check=Check.MISTAKE)
        return USAGE_ERROR
    print("\n".join(_status_lines(ident, seen)))
    return 0


def _status_lines(ident: str, seen: message_box.Observation) -> list[str]:
    lines = [f"伝言: {ident}"]
    if not seen.marks:
        settled = _settled_text(seen)
        text = "未配達（届けるスーパーバイザーが、まだ配達の印をpushしていない）" if settled is None else "。".join(settled)
        lines.append(f"状態: {text}")
        if settled is None and seen.destination is not None:
            lines.append(f"宛先: {seen.destination}")
    for mark in seen.marks:
        at = display_time.format_display_time(mark.at) if mark.at is not None else "時刻不明"
        who = f"{mark.where}のスーパーバイザー{mark.owner}"
        if mark.kind == message_box.DELIVERED:
            lines.append(f"状態: 配達の印あり（{who}、{at}）。そのセッションのオーケストレーターのturnの区切りで届く")
        else:
            lines.append(f"状態: 取り下げ（{who}、{at}）。配達されない")
    if seen.everywhere and seen.outcome is message_box.Outcome.DELIVERED:
        lines.append(
            "届く場所: 動いている全部の場所へ届く伝言で、上に無い場所には後から届く。"
            "動いている場所をatk wi process-loop statusで確かめ、上に無ければ照会し直す"
        )
    if seen.followers:
        lines.append(f"取り消し・置き換え: {'、'.join(seen.followers)}")
    return lines


_CROSSED = "入れ違いに受け取った場所があれば、そこへは{action}も続けて届く"


def _settled_text(seen: message_box.Observation) -> tuple[str, str] | None:
    """印を待たずに決まった結果の、状態の文と次の操作。待つ余地がある伝言はNone。  pyfltr: allow-comment"""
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
"""待つのを終える結果の、1行目の語と終了コード。  pyfltr: allow-comment"""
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
                "理由の同期の失敗を解消してから同じ--status --waitを再実行する。未配達とは報告しない",
            )
        else:
            if time.monotonic() > deadline:
                break
            if seen.record is None and seen.confirmed:
                outcome.report_failure(
                    f"伝言{ident}は共有の受付に無い", next_action="tellが示したIDを確かめる", check=Check.MISTAKE
                )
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
                    "private-notesのupstreamと未送信のcommitを確かめてから同じ--status --waitを再実行する。"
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
