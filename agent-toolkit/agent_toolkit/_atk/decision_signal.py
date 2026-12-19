"""確認の回答待ちと確定した事実を会話の判断対象へ結び付ける（`atk run-script decision-signal`）。  pyfltr: allow-comment

記録は会話のセッション状態に置き（`_common/decision_signals.py`）、PreToolUseが質問の送信と編集の前に参照する。
会話の識別子はホストがシェルへ渡す環境変数から解決し、解決できない環境では記録しない。
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Literal

from agent_toolkit._common import decision_signals, delegated_session, wi_layout
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
lazy from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES, WI_STATE_ADOPTED
lazy from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
lazy from agent_toolkit._atk.wi.layout import entry_path, entry_state_from_metadata
lazy from agent_toolkit._common.next_action import ActionableError

_UNJUDGED = (
    "未判定: 登録の無い質問・編集、ファイル編集ツール以外の書き込み、Codex・Antigravityでの編集、"
    "回答が問いに答えているかの意味、委譲先など別の会話の操作。"
)


def _read_uwi(filename: str) -> tuple[str, str] | None:
    root = _uwi_scan.private_notes_root()
    if root is None:
        return None
    try:
        path = entry_path(root, filename)
        text = path.read_text(encoding="utf-8")
        parsed = parse_frontmatter(text)
        if parsed is None:
            return None
        return entry_state_from_metadata(path, parsed[0]), text
    except ActionableError, OSError, UnicodeDecodeError:
        return None


def uwi_answered(filename: str) -> bool:
    read = _read_uwi(filename)
    if read is None:
        return False
    state, text = read
    return state == WI_STATE_ADOPTED or (state in WI_PROCESSABLE_STATES and _uwi_scan.is_uwi_answered(text))


def _uwi_report(filename: str) -> bool:
    read = _read_uwi(filename)
    return read is not None and _uwi_scan.is_report(read[1])


def _session_id() -> str:
    session_id = delegated_session.current_conversation_session_id(os.environ)
    if not session_id:
        raise ValueError(
            "この会話の識別子を環境から解決できない（CLAUDE_CODE_SESSION_ID・CODEX_THREAD_IDなど）。"
            "会話のシェルから実行してください"
        )
    return session_id


def _pending(args: argparse.Namespace, session_id: str) -> str:
    if args.uwi is not None:
        if wi_layout.DATED_NAME.fullmatch(args.uwi) is None:
            raise ValueError(
                Check.MISTAKE.explain(f"UWIはファイル名（例: 20261207-015558-001.md）で指定してください: {args.uwi}")
            )
        if _uwi_report(args.uwi):
            raise ValueError(
                Check.MISTAKE.explain(
                    f"{args.uwi}は回答を求めない報告のため、回答待ちに結び付けられない。"
                    "ユーザーの回答が要る時は、質問のUWIを作って結び付けてください"
                )
            )
        if uwi_answered(args.uwi):
            raise ValueError(
                Check.MISTAKE.explain(
                    f"{args.uwi}は既に回答済みか承認済みのため、この登録の回答に数えられない。"
                    "訂正や対象の変更で尋ね直す時は、新しい質問かUWIを結び付けてください"
                )
            )
    cwd = os.getcwd()
    targets = [decision_signals.resolve_target(raw, cwd) for raw in args.target]
    replaced = any(
        decision_signals.normalize_subject(entry.subject) == decision_signals.normalize_subject(args.subject)
        for entry in decision_signals.pending_entries(session_id)
    )
    if not decision_signals.register_pending(
        session_id, subject=args.subject, targets=targets, items=args.item or (), uwi=args.uwi
    ):
        raise ValueError("セッション状態へ書き込めない")
    lines = [f"回答待ちを登録した: {args.subject}"]
    if replaced:
        lines.append("同じ対象の以前の登録と回答は数えない。この登録より後の回答だけで再開する。")
    lines.append(
        "回答の出所: この後の`AskUserQuestion`で`確認区分: <区分>: "
        f"{args.subject}`の行を含む問いへの回答"
        + (f"、{args.uwi}への回答" if args.uwi else "")
        + "、または`answer --quote`で記録したユーザーの発話の逐語。"
    )
    return "\n".join(lines)


def _answer(args: argparse.Namespace, session_id: str) -> str:
    key = decision_signals.normalize_subject(args.subject)
    entry = next(
        (
            item
            for item in decision_signals.pending_entries(session_id)
            if decision_signals.normalize_subject(item.subject) == key
        ),
        None,
    )
    if entry is None:
        raise ValueError(
            Check.MISTAKE.explain(f"回答待ちに登録の無い対象: {args.subject}。`show`で登録済みの対象を確かめてください")
        )
    if entry.answer is not None:
        raise ValueError(
            Check.MISTAKE.explain(
                f"既に回答を記録済み: {args.subject}。訂正を受けた時は`pending`で登録し直してから記録してください"
            )
        )
    if not decision_signals.record_answer(session_id, args.subject, {"kind": "quote", "quote": args.quote}):
        raise ValueError("セッション状態へ書き込めない")
    return (
        f"回答の逐語を記録した: {args.subject}。"
        "編集の前に、登録より後のユーザーの発話にこの逐語があるかをセッション記録で確かめ、無ければ編集を止める。"
    )


def _fact(args: argparse.Namespace, session_id: str) -> str:
    if not decision_signals.register_fact(session_id, subject=args.subject, value=args.value, source=args.source):
        raise ValueError("セッション状態へ書き込めない")
    return (
        f"確定した事実を登録した: {args.subject}。"
        "認可と方針の認識合わせ以外の区分でこの対象を尋ねる`AskUserQuestion`の問いは送信の前に止まる。"
    )


def _remove(args: argparse.Namespace, session_id: str) -> str:
    section: Literal["pending", "facts"] = "pending" if args.kind == "pending" else "facts"
    if not decision_signals.remove(session_id, section, args.subject):
        raise ValueError(Check.MISTAKE.explain(f"登録の無い対象: {args.subject}"))
    return f"登録を外した: {args.subject}"


def _show(_args: argparse.Namespace, session_id: str) -> str:
    lines = ["回答待ち:"]
    entries = decision_signals.pending_entries(session_id)
    for entry in entries:
        targets = ", ".join(target.path + ("/" if target.directory else "") for target in entry.targets)
        items = f" 項目: {', '.join(entry.items)}" if entry.items else ""
        if entry.answer is None:
            status = f"未回答（UWI {entry.uwi}の回答で再開）" if entry.uwi else "未回答"
        elif entry.answer.get("kind") == "quote":
            status = "逐語を記録済み（編集の前に登録後の発話で確かめる）"
        else:
            status = f"回答済み（{entry.answer.get('source')}）"
        lines.append(f"- {entry.subject}: {status} 適用先: {targets}{items}")
    if not entries:
        lines.append("- なし")
    lines.append("確定した事実:")
    registered = decision_signals.facts(session_id)
    lines.extend(f"- {fact.subject}: {fact.value}（出所: {fact.source}）" for fact in registered.values())
    if not registered:
        lines.append("- なし")
    lines.append(_UNJUDGED)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script decision-signal --",
        description="確認の回答待ちと、調査で確定した事実を、この会話の判断対象（確認区分の対象）へ結び付ける。",
    )
    commands = parser.add_subparsers(dest="command", required=True, help="操作（pending・answer・fact・remove・show）")
    pending = commands.add_parser("pending", help="回答を要する変更単位を判断対象へ結び付ける（同じ対象は登録し直す）")
    pending.add_argument("--subject", required=True, help="判断対象。質問の`確認区分: <区分>: <対象>`の対象と同じ文字列")
    pending.add_argument(
        "--target", required=True, action="append", metavar="PATH", help="回答まで変えないファイルかディレクトリ（複数可）"
    )
    pending.add_argument(
        "--item", action="append", metavar="TEXT", help="適用先のうち、この文字列を含む行だけを回答待ちにする（複数可）"
    )
    pending.add_argument("--uwi", metavar="FILENAME", help="この確認を尋ねたUWIのファイル名。その回答で再開する")
    answer = commands.add_parser("answer", help="会話の発話で受けた回答の逐語を記録する")
    answer.add_argument("--subject", required=True, help="回答待ちに登録した判断対象")
    answer.add_argument("--quote", required=True, help="ユーザーの発話の逐語（登録より後の発話にあるものだけを数える）")
    fact = commands.add_parser("fact", help="調査で確定した事実を判断対象へ結び付ける（同じ対象は置き換える）")
    fact.add_argument("--subject", required=True, help="判断対象。質問の`確認区分: <区分>: <対象>`の対象と同じ文字列")
    fact.add_argument("--value", required=True, help="確定した値・条件")
    fact.add_argument("--source", required=True, help="値の出所（公式資料のURL、ファイルと行など）")
    remove = commands.add_parser("remove", help="登録を外す")
    remove.add_argument("--kind", required=True, choices=("pending", "fact"), help="外す登録の種類")
    remove.add_argument("--subject", required=True, help="外す判断対象")
    commands.add_parser("show", help="登録と判定の範囲を表示する")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"pending": _pending, "answer": _answer, "fact": _fact, "remove": _remove, "show": _show}
    try:
        print(handlers[args.command](args, _session_id()))
    except ValueError as error:
        print(f"decision-signal: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
