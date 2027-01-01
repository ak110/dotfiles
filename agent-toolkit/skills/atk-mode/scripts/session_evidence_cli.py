from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Literal, NamedTuple

from agent_toolkit._agents_server import record_paths as _record_paths
from agent_toolkit._common import host_homes as _host_homes
from session_evidence_delivery import DELIVERY_CANDIDATE_KINDS
from session_evidence_extract import (
    _CollectedRecord,
    _default_events,
    _error_event,
    _referenced_provenance_events,
    _UnresolvedRecord,
    local_event,
)


def _print_events(events: list[dict[str, Any]], *, collected: list[_CollectedRecord] | None = None) -> None:
    seen_gaps = set()
    for event in [*(_referenced_provenance_events(collected, events) if collected is not None else []), *events]:
        if event.get("kind") == "record-gap":
            key = (event["record"], event["line"])
            if key in seen_gaps:
                continue
            seen_gaps.add(key)
        print(json.dumps(local_event(event), ensure_ascii=False))


def _summary_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    omitted = {
        "match",
        "context-match",
        "tool-call",
        "bundle-locator",
        "bundle-warning-group",
        *DELIVERY_CANDIDATE_KINDS,
    }
    selected = [
        {key: value for key, value in event.items() if key != "locators"} if event["kind"] == "fixed-string-summary" else event
        for event in events
        if event["kind"] not in omitted
    ]
    return selected


class _Query(NamedTuple):
    summary: bool
    catalog: bool
    scope: Literal["family", "main", "selected"]


_QUERY_OPTIONS = {
    "grep": _Query(True, True, "family"),
    "fixed_string": _Query(True, False, "family"),
    "context_at": _Query(True, False, "family"),
    "tool_calls": _Query(True, True, "family"),
    "bundle": _Query(True, False, "family"),
    "stats": _Query(True, False, "family"),
    "user_events": _Query(False, True, "main"),
    "detail": _Query(False, False, "selected"),
    "hook_notices": _Query(False, False, "family"),
    "delivery_reposts": _Query(True, True, "family"),
}


def _requested_records(args: argparse.Namespace, queries: list[str]) -> set[str] | None:
    if not queries or any(_QUERY_OPTIONS[name].scope == "family" for name in queries):
        return None
    return {
        locator.rsplit(":", 1)[0] if ":" in locator else "main"
        for name in queries
        if _QUERY_OPTIONS[name].scope == "selected"
        for locator in getattr(args, name)
    }


def _active_queries(args: argparse.Namespace) -> list[str]:
    return [name for name in _QUERY_OPTIONS if getattr(args, name) is not None and getattr(args, name) is not False]


def _options(*, summary: bool) -> str:
    return "・".join(f"--{name.replace('_', '-')}" for name, query in _QUERY_OPTIONS.items() if query.summary is summary)


def _query_option_names(names: list[str]) -> str:
    return "・".join(f"`--{name.replace('_', '-')}`" for name in names)


def _print_error(text: str, *, next_action: str) -> int:
    _print_events([_error_event(text, next_action=next_action)])
    return 2


def _codex_transcript(thread_id: str, codex_home: str | None) -> Path:
    root = Path(codex_home) if codex_home else _host_homes.codex_home()
    candidates = _record_paths.find_codex_records(thread_id, codex_home=root)
    if not candidates:
        raise ValueError(
            f"対象記録を解決できない: CodexスレッドID {thread_id}に一致するrolloutが"
            f"{root / 'sessions'}配下と{root / 'archived_sessions'}直下に無い"
        )
    first, *others = candidates
    if others:
        joined = ", ".join(str(path) for path in candidates)
        raise ValueError(f"対象記録を解決できない: CodexスレッドID {thread_id}に一致するrolloutが複数ある: {joined}")
    return first


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script session-review-evidence",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="セッション記録から、発話・ツール呼び出し・集計を取り出す。結果はJSON Linesで返す。\n"
        "記録は--claude-session-id・--codex-thread-id・--transcriptのどれか1つで指す（委譲元の記録は--delegation-record）。",
        epilog="よく使う照会:\n"
        "  ユーザーの発話: atk run-script session-review-evidence -- --claude-session-id <ID> --user-events\n"
        "  語句の検索: atk run-script session-review-evidence -- --claude-session-id <ID> --grep '<正規表現>'\n"
        "  全会話から語句の検索: atk run-script session-review-evidence -- --scan-all --grep '<正規表現>' --since <時刻>\n"
        "  範囲の通読: atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<開始行>-<終了行>\n"
        "  1件の全文: atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<行番号>\n"
        "  複数の会話を横断: atk run-script session-review-evidence -- --catalog-claude-project <記録のディレクトリ> "
        "--since <時刻> --user-events\n"
        "  件数と時間の集計: atk run-script session-review-evidence -- --claude-session-id <ID> --stats --summary-only",
    )
    parser.add_argument("--failure-fixed-string", help="失敗したツール結果に含まれる固定の文字列で絞る。--tool-callsと併用する")
    parser.add_argument(
        "--saved-plan", action="append", metavar="GLOB", help="--statsで集計する保存済みのレーン計画（複数指定可）。"
    )
    parser.add_argument(
        "--saved-rollout", action="append", metavar="GLOB", help="--statsで集計する同期間のCodex記録（複数指定可）。"
    )
    scan = parser.add_mutually_exclusive_group()
    scan.add_argument(
        "--scan-all",
        action="store_true",
        help="このホストのClaude CodeとCodexの全会話。本文を探すなら--grepと--sinceを付ける（その期間に更新された記録だけを読む）。"
        "ユーザーの発話だけなら--user-eventsを付け、語句（--user-match-fixed・--user-match-regex）と"
        "期間（--since・--observation-boundary）の少なくとも一方で絞る（初回は発話の索引を作る）",
    )
    scan_requirements = "失敗したツール呼び出しを返す。--tool-callsと--sinceが必須で、ほかの対象の指定や照会とは併用できない"
    scan.add_argument(
        "--scan-claude-projects",
        metavar="DIR",
        help=f"Claudeの複数projectを収納する絶対ディレクトリ。{scan_requirements}",
    )
    scan.add_argument(
        "--scan-codex-history",
        metavar="DIR",
        help=f"Codexの履歴を収納する絶対ディレクトリ。{scan_requirements}",
    )
    parser.add_argument(
        "transcript_path",
        nargs="?",
        help="記録の絶対パス（--transcriptと同じ）",
    )
    parser.add_argument(
        "--transcript",
        metavar="PATH",
        help="記録の絶対パス",
    )
    parser.add_argument(
        "--claude-session-id",
        metavar="SESSION_ID",
        help="Claude CodeのセッションID",
    )
    parser.add_argument(
        "--codex-thread-id",
        metavar="THREAD_ID",
        help="CodexのスレッドID",
    )
    parser.add_argument(
        "--opencode-session-id",
        metavar="SESSION_ID",
        help="OpenCodeのセッションID（ses_で始まる）",
    )
    parser.add_argument(
        "--opencode-db",
        metavar="PATH",
        help="OpenCodeの記録のDB。省略時は標準の場所",
    )
    parser.add_argument(
        "--codex-home",
        metavar="DIR",
        help="Codexの記録の保存先。省略時はCODEX_HOMEか~/.codex",
    )
    parser.add_argument(
        "--delegation-record",
        choices=("parent", "root"),
        help="委譲先の環境から、直接の委譲元（parent）か最上位の会話（root）の記録を引く",
    )
    catalog_group = parser.add_mutually_exclusive_group()
    catalog_group.add_argument(
        "--catalog-claude-project",
        metavar="DIR",
        help="1つのプロジェクトの記録のディレクトリ（~/.claude/projects/<プロジェクト>）の会話を横断する。--sinceが必須",
    )
    catalog_group.add_argument(
        "--catalog-codex-history",
        metavar="DIR",
        help="このディレクトリのCodexの会話を横断する。--sinceが必須",
    )
    parser.add_argument("--after", metavar="PATH", help="前回のscope.json。バンドルの分析範囲を処理済み位置より後へ限定する。")
    parser.add_argument(
        "--observation-boundary",
        metavar="TIMESTAMP",
        help="この時刻より後の記録を対象から外す。省略時は現在まで（ISO 8601。時差を省くとローカル時刻）",
    )
    parser.add_argument(
        "--grep",
        metavar="REGEX",
        help="本文（フックの通知と委譲先を含む）を正規表現で探す。何も出力しなかったフックは記録に残らないので、0件でも動かなかったとは言えない",
    )
    parser.add_argument(
        "--detail",
        action="append",
        default=None,
        metavar="RECORD:LINE[-LINE]",
        help="指定した記録と行の全文を返す（行番号だけならメインの記録。反復可）。"
        "開始行-終了行なら、その間の発話・本文・ツールの入力と結果を順に抜粋で返す",
    )
    parser.add_argument(
        "--fixed-string",
        action="append",
        default=None,
        metavar="TEXT",
        help="固定の文字列ごとに、一致した件数と位置だけを返す（反復可）",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="経過時間・トークン・ツール・委譲先・圧縮の集計を返す",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help=f"件数・判定・保存先だけを返す。{_options(summary=True)}のどれかと併用する（{_options(summary=False)}と、照会の指定がない時は使えない）",
    )
    parser.add_argument(
        "--delivery-reposts",
        action="store_true",
        help="send_to_userで届けた本文を、応答でも書き直した疑いのある箇所を返す",
    )
    parser.add_argument(
        "--hook-notices",
        action="store_true",
        help="フックの通知を種類ごとに数える。何も出力しなかったフックは記録に残らない",
    )
    parser.add_argument(
        "--context-at",
        metavar="RECORD:LINE",
        help="この記録と行の時点で、--phraseの語が会話に入っていたかを返す（present・dropped-by-compaction・absent）",
    )
    parser.add_argument(
        "--phrase",
        action="append",
        default=None,
        help="--context-atで調べる固定の文字列。1行に収まる範囲で選ぶ（反復可）",
    )
    parser.add_argument(
        "--user-events",
        action="store_true",
        help="人が入力した発話と確認への回答を全文で返す",
    )
    parser.add_argument("--user-match-fixed", metavar="TEXT", help="--user-eventsを固定の文字列で絞る")
    parser.add_argument("--user-match-regex", metavar="REGEX", help="--user-eventsを正規表現で絞る")
    parser.add_argument(
        "--with-preceding-assistant",
        action="store_true",
        help="--user-eventsの各件に、直前のアシスタントの発話を添える",
    )
    parser.add_argument(
        "--user-events-file",
        metavar="PATH",
        help="保存済みの--user-eventsの出力。--user-event-atと組で使う",
    )
    parser.add_argument(
        "--user-event-at",
        metavar="RECORD:LINE",
        help="保存済みの出力から取り出す、recordとlineの値の組",
    )
    parser.add_argument(
        "--since",
        metavar="TIMESTAMP",
        help="この時刻より後だけを対象にする（ISO 8601。時差を省くとローカル時刻）。"
        "--grep・--user-events・--delivery-reposts・--tool-calls・--catalog-*・--scan-*のどれかが必須",
    )
    parser.add_argument(
        "--tool-calls",
        action="store_true",
        help="ツールの呼び出しを、委譲先の分も含めて時刻順に返す。結果の全文は、返った記録と行を--detailへ渡して読む",
    )
    parser.add_argument(
        "--tool",
        action="append",
        default=None,
        metavar="NAME",
        help="--tool-callsをツール名で絞る（完全一致。反復可）",
    )
    parser.add_argument(
        "--input-regex",
        metavar="REGEX",
        help="--tool-callsを、入力の全体への正規表現で絞る（^は入力の先頭だけに一致する）",
    )
    parser.add_argument(
        "--bundle",
        metavar="DIR",
        help=("集計・通知・問題の候補・会話の流れをまとめて、この実在するディレクトリへ保存する。ほかの照会とは併用できない"),
    )
    return parser


def _write_query_events(
    args: argparse.Namespace,
    active_queries: list[str],
    collected: list[_CollectedRecord],
    events: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    exit_code: int,
    unresolved: list[_UnresolvedRecord],
) -> int:
    if active_queries:
        seen = set()
        unique = []
        for event in events:
            if event.get("kind") in {"unresolved-record", "unresolved-delegation"}:
                key = json.dumps(event, sort_keys=True)
                if key in seen:
                    continue
                seen.add(key)
            unique.append(event)
        provenance = (
            args.grep is not None
            or args.fixed_string is not None
            or args.stats
            or args.hook_notices
            or args.tool_calls
            or args.delivery_reposts
            or args.user_events
            and args.delegation_record is not None
        )
        provenance_events = _referenced_provenance_events(collected, unique) if provenance else []
        if args.summary_only:
            unique = _summary_events(unique)
        _print_events([{**event, **({"partial": True} if gaps else {})} for event in [*provenance_events, *unique, *gaps]])
        return exit_code

    _print_events([{**event, **({"partial": True} if gaps else {})} for event in _default_events(collected, unresolved)])
    return 0
