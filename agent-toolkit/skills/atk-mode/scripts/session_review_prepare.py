"""セッション振り返りの入力を抽出し、会話・比較材料・候補・統計を作業ディレクトリへ書く。

1回の実行で証拠bundleを抽出し、会話の流れ・比較材料・問題候補・統計を書いて、所在を1行のJSONで返す。
会話の流れはメインのユーザー発話ごとの時系列と委譲先ごとの活動概要を、詳細の記録位置とともに示した文書であり、
メインが最初に全体を通読する。
原因と対策の確定、AWIの起草と投入はメインが自身のコンテキストで行うため、本スクリプトはキューを変更しない。
`candidates.md`は1候補を1行の要約と、記録の由来（役割文書、起動mode、起動元）を添えた記録位置で示す。全文が要る候補だけを、
メインが`atk run-script session-review-evidence`の`--detail`で照会する。

本スクリプトはデータ取得を目的とし、合否を判定しないため、
`agent-basics:coding-standards/SKILL.md`「機械チェックスクリプト」が定める「成功時無出力」規定は適用せず、
引数誤用と準備項目を取得できない実行前エラーを終了コード2とする区分だけを踏襲する。
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import hashlib
import io
import json
import pathlib
import shlex
import sys
from typing import Any

import session_conversation
import session_evidence_execution
import session_review_evidence
from agent_toolkit._atk import managed_temp, phase_costs, run_script
from agent_toolkit._common import background_priority, send_misdetection, session_record_paths, session_registry, session_review
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._git import command as _git_command
from session_conversation_arrivals import ARRIVAL_KIND
from session_review_prepare_candidates import (
    _SIMILAR_RECORD_KINDS,
    _candidate_bodies,
    _candidates_document,
    _past_wi_sections,
    _PastIndex,
    _similar_records,
    is_mandatory,
)
from session_review_prepare_conversation import _CONVERSATION_MAX_BYTES, UTTERANCES_FILENAME, _conversation_document
from session_review_prepare_failures import _select_repeated_failures
from session_review_prepare_stats import _stats_document
from session_review_prepare_text import _clip_utf8, _comparison_document, _parse_jsonl, _read_jsonl
from session_review_prepare_timings import _hook_timing_stats

CONVERSATION_FILENAME = "conversation.md"


CANDIDATES_FILENAME = "candidates.md"


STATS_FILENAME = "stats.md"


COMPARISON_FILENAME = "comparison-materials.md"


_DIGEST_MAX_BYTES = 30_000
"""発話要約の上限を指定しない場合に使う値。会話圧縮後の最初の読取で、依頼と直近の報告を全て読める量にする。"""


_CANDIDATES_MAX_BYTES = 70_000


_STATS_MAX_BYTES = 30_000


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--phase-reference",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        default=[],
        help="同条件で健全に完了した振り返りのconversation.jsonl。工程内操作の比較基準に使う。",
    )
    parser.add_argument(
        "--phase-handoff", type=pathlib.Path, metavar="PATH", action="append", default=[], help="対象の既存の引き継ぎ記録。"
    )
    parser.add_argument(
        "--phase-run",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        default=[],
        help="既存の検証record.jsonか実行レビューの状態JSON。",
    )
    parser.add_argument(
        "--phase-conversation", type=pathlib.Path, metavar="PATH", action="append", default=[], help="取得済みの会話JSONL。"
    )
    parser.add_argument(
        "--phase-reference-handoff",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        default=[],
        help="同条件で健全に完了した引き継ぎ記録。工程時間の比較基準に使う。",
    )
    parser.add_argument("--allow-partial-records", action="store_true", help="欠測付きの正常行を取得する。")
    session = parser.add_mutually_exclusive_group(required=True)
    session.add_argument("--phase-only", action="store_true", help="取得済み記録で工程だけを集計する。")
    session.add_argument("--transcript", metavar="PATH", help="Claude Codeのtranscriptパス。")
    session.add_argument("--codex-thread-id", metavar="ID", help="Codexのthread ID。")
    parser.add_argument(
        "--codex-home", type=pathlib.Path, metavar="DIR", help="Codexの記録の保存先。省略時はCODEX_HOMEか~/.codex。"
    )
    session.add_argument("--agy-session-id", metavar="ID", help="Antigravityの会話ID。")
    session.add_argument("--opencode-session-id", metavar="ID", help="OpenCodeのses_で始まるセッションID。")
    session.add_argument("--agents-session-id", metavar="ID", help="agents_serverが起動した委譲先のsession ID。")
    parser.add_argument(
        "--opencode-db",
        metavar="PATH",
        help="OpenCodeのSQLite記録。--opencode-session-idと併用する。省略時はXDG_DATA_HOMEか~/.local/shareのopencode/opencode.db。",
    )
    parser.add_argument(
        "--work-dir",
        metavar="PATH",
        help="作成済みの出力ディレクトリの絶対パス。省略時は対象セッションのmanaged-temp内へ実行ごとの領域を確保する。",
    )
    parser.add_argument(
        "--target-repo",
        metavar="PATH",
        help="振り返り対象のリポジトリ。対象リポジトリ固有の振り返り参照文書の解決に使う。",
    )
    parser.add_argument(
        "--conversation-only",
        action="store_true",
        help="引き継ぎ用の会話の流れと原本範囲を保存する。全量分析・候補文書・統計・failure ledgerは生成・更新しない。",
    )
    extent = parser.add_mutually_exclusive_group()
    extent.add_argument("--after", metavar="PATH", help="前回範囲に使うscope JSONを明示する。")
    extent.add_argument("--full", action="store_true", help="前回確定済みの範囲を使わず全量を分析する。")
    parser.add_argument(
        "--observation-boundary",
        type=session_conversation.timestamp,
        metavar="TIME",
        help="この日時を超える最初の行より前だけを準備する。タイムゾーン付きISO 8601で指定する。",
    )
    parser.add_argument("--conversation-window", action="store_true", help="会話を少量表示する。候補・統計は更新しない。")
    parser.add_argument(
        "--conversation-digest",
        action="store_true",
        help="メイン担当の発話と、届いた委譲先の結果、最後の発話より後の操作を示す。会話圧縮後の復元に使う。候補・統計は更新しない。",
    )
    parser.add_argument("--conversation-record", action="append", default=None, help="対象の正規記録ID。複数指定可。")
    parser.add_argument(
        "--conversation-since",
        type=session_conversation.timestamp,
        help="開始日時（timezone付きISO8601、境界を含む）。",
    )
    parser.add_argument(
        "--conversation-until",
        type=session_conversation.timestamp,
        help="終了日時（timezone付きISO8601、境界を含む）。",
    )
    parser.add_argument(
        "--conversation-recent",
        type=session_conversation.positive_integer,
        help="全担当の既知時刻から直近の正整数件。同時刻は元の抽出順。未知時刻は件数を示して除外する。",
    )
    parser.add_argument(
        "--conversation-after",
        type=session_conversation.nonnegative_integer,
        help="同じwork-dirの保存bundleから定まる時系列順のイベント位置より後。未知時刻は末尾の別区分。0は先頭。",
    )
    parser.add_argument(
        "--conversation-max-bytes",
        type=session_conversation.positive_integer,
        default=16000,
        help="少量表示・発話要約の文書全体のUTF-8上限（省略時は少量表示16000、発話要約30000）。",
    )
    return parser


_MISSING_NEXT_ACTIONS = {
    "phase": (
        "`--phase-only`で工程を点検する場合は読み取れる既存記録を"
        "`--phase-handoff`・`--phase-run`・`--phase-conversation`のいずれかへ指定する。"
        "通常の準備では`--phase-conversation`を外して再実行する"
    ),
    "evidence_script": (
        recover_from_failure(
            component="`atk run-script session-review-prepare` の導入",
            evidence="診断に示されたスクリプトと導入先",
            first_step="導入済みの配布物にスクリプトがあるか確かめる",
            retry="導入を修復し、`atk run-script session-review-prepare -- <引数>` で準備を再試行する",
        )
    ),
    "work_dir": (
        "通知されたセッションのmanaged-temp内に`mktemp -d '<親>/session-review-XXXXXXXX'`で作成した"
        "ディレクトリの絶対パスを`--work-dir`へ渡して再実行する"
    ),
    "transcript_path": (
        "`--transcript`へClaude Codeの記録、Codexでは`--codex-thread-id`、OpenCodeでは`--opencode-session-id`を渡す"
    ),
    "bundle": (
        "表示した原因と入力引数を確かめ、記録を持つホストで再実行する。"
        "OpenCodeでは`--opencode-session-id`と`--opencode-db`の値・読取権限・schemaを確認する"
    ),
}
"""準備項目ごとの取得方法。項目名は標準エラーの`不足:`行と一致させる。"""


def _missing(item: str, detail: str | None = None) -> int:
    summary = f"不足: {item}"
    reason = f"{summary}\n{detail}" if detail else summary
    if detail and _next_action.NEXT_ACTION_PREFIX in detail:
        print(reason, file=sys.stderr)
        _next_action.record_failure(summary, next_action="保存先の詳細にある次の操作を確認する")
    else:
        _next_action.report_failure(reason, preview_reason=summary, next_action=_MISSING_NEXT_ACTIONS[item])
    return 2


def _reference_document(target_repo: pathlib.Path | None, *, codex: bool) -> pathlib.Path | None:
    if target_repo is None:
        return None
    try:
        result = _git_command.run(
            ["-C", str(target_repo), "rev-parse", "--git-common-dir"], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 1:
        return None
    common_dir = pathlib.Path(lines[0])
    if not common_dir.is_absolute():
        common_dir = target_repo / common_dir
    repository_name = common_dir.resolve().parent.name
    home = _host_homes.codex_home() if codex else _host_homes.claude_config_dir()
    path = home / "docs" / f"session-review-{repository_name}.md"
    return path if path.is_file() else None


_SCOPE_EVENT_KINDS = frozenset({"unresolved-record", "unresolved-delegation", "recovered-record-line", "record-gap"})


def _extract_bundle(
    session_arguments: list[str],
    bundle_dir: pathlib.Path,
    *,
    conversation_output: list[dict[str, Any]],
    conversation_only: bool,
    conversation_main_only: bool = False,
    conversation_scope: pathlib.Path | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        exit_code = session_review_evidence.main(
            [*session_arguments, "--bundle", str(bundle_dir)],
            conversation_output=conversation_output,
            conversation_scope=conversation_scope,
            conversation_only=conversation_only,
            conversation_main_only=conversation_main_only,
        )
    if exit_code != 0:
        return captured.getvalue() or f"atk run-script session-review-evidenceの終了コード: {exit_code}", []
    try:
        events = _parse_jsonl(captured.getvalue(), f"抽出標準出力（入力={shlex.join(session_arguments)}, bundle={bundle_dir}）")
    except ValueError as error:
        return str(error), []
    return None, [event for event in events if event.get("kind") in _SCOPE_EVENT_KINDS]


def _recovered_line(event: dict[str, Any]) -> str:
    method = event.get("method")
    if method in ("joined-fragment-superseded", "joined-fragment-lost"):
        complete = f"{event['superseded_by']}行目" if event.get("superseded_by") is not None else "同じ記録に完全な本文なし"
        return f"- {event['record']}: {event['line']}行目の断片{event['length']}バイトを除外（完全な本文: {complete}）"
    return (
        f"- {event['record']}: {event['line']}行目 → {event['superseded_by']}行目"
        f"（ordinal={event['ordinal']}、type={event['entry_type']}"
        f"{'、除外' if method == 'zero-filled-skipped' else ''}）"
    )


def _unconfirmed_lines(events: list[dict[str, Any]], recovered: list[dict[str, Any]]) -> list[str]:
    lines = ["", "## 未確認範囲", ""]
    if not events:
        lines.append("未解決の対象は無い。")
    else:
        lines.extend(
            [
                f"未解決{len(events)}件。全件はbundle/unconfirmed.jsonlへ保持する。以下は先頭10件の概要である。",
                *(f"- {event['kind']}: {_clip_utf8(json.dumps(event, ensure_ascii=False), 200)}" for event in events[:10]),
            ]
        )
    if recovered:
        lines.extend(
            [
                "",
                f"回復した記録行{len(recovered)}件。JSONとして成立しない行を、直後にある同じordinalとtypeの完全な行で置き換えた。"
                "NULで始まる断片の行は、前後の完全な行のordinalが連続する場合だけ解析対象から除いた（除外と表示する）。"
                "途切れた断片と完全な記録が連結された行は、断片だけを除いて後半の記録を同じ行番号で読んだ"
                "（断片に対応する完全な本文が同じ記録にあればその行番号、無ければ「同じ記録に完全な本文なし」と表示する）。"
                "原本は変更していない。全件はbundle/recovered.jsonlへ保持する。",
                *(_recovered_line(event) for event in recovered[:10]),
            ]
        )
    return [*lines, ""]


@session_evidence_execution.shell_parse_scope()
def _phase_report(
    args: argparse.Namespace, conversation: list[dict[str, Any]], observed_at: datetime.datetime
) -> phase_costs.Report:
    reference = [event for source in args.phase_reference for event in _read_jsonl(source)]
    handoffs = {str(path): path.read_text(encoding="utf-8") for path in dict.fromkeys(args.phase_handoff)}
    closed_reference = [path.read_text(encoding="utf-8") for path in dict.fromkeys(args.phase_reference_handoff)]
    runs = {str(path): json.loads(path.read_text(encoding="utf-8")) for path in dict.fromkeys(args.phase_run)}
    if any(not isinstance(run, dict) for run in runs.values()):
        raise ValueError("--phase-runには検証のJSON objectを指定してください")
    phase_operations = phase_costs.report(conversation, reference=reference)
    if handoffs or runs:
        phase_operations["phase_intervals"] = phase_costs.handoff_report(
            handoffs, closed_reference, observed_at=observed_at, recorded_runs=runs
        )
    return phase_operations


def main(argv: list[str] | None = None, *, now: datetime.datetime | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.phase_only:
        if not (args.phase_handoff or args.phase_run or args.phase_conversation):
            return _missing("phase", "--phase-handoff・--phase-run・--phase-conversationで既存の原本を指定する")
        try:
            events = [event for source in args.phase_conversation for event in _read_jsonl(source)]
            summary = _phase_report(args, events, now or datetime.datetime.now(datetime.UTC))
        except (OSError, ValueError, TypeError) as error:
            return _missing("phase", f"工程の記録を取得できない: {error}")
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    if args.phase_conversation:
        return _missing("phase", "--phase-conversationは--phase-onlyと併用する")
    if args.agy_session_id is not None:
        record = session_record_paths.find_session_record(args.agy_session_id)
        if record is None or record.engine != "agy" or len(record.paths) != 1:
            return _missing("transcript_path", f"Antigravityのセッション記録を一意に解決できない: {args.agy_session_id}")
        args.transcript = str(record.paths[0])
    if args.agents_session_id is not None:
        try:
            resolution = session_registry.resolve(args.agents_session_id)
            info = resolution.resume_info or resolution.handoff_info
            if info is None:
                raise ValueError("session登録簿から実行エンジンを解決できない")
            record = session_record_paths.find_session_record(args.agents_session_id, codex_home=args.codex_home)
            if record is None or len(record.paths) != 1 or record.engine != info.engine:
                raise ValueError("登録済みsessionのセッション記録を一意に解決できない")
            if info.engine in {"claude", "agy"}:
                # Antigravityの記録も単一ファイルのtranscriptとして証拠抽出が読めるため、同じ入力で渡す。
                args.transcript = str(record.paths[0])
            elif info.engine == "codex":
                args.codex_thread_id = args.agents_session_id
            elif info.engine == "opencode":
                args.opencode_session_id = args.agents_session_id
            else:
                raise ValueError(f"この抜粋取得では対応していない実行エンジン: {info.engine}")
        except (OSError, ValueError) as error:
            return _missing(
                "bundle",
                f"--agents-session-id {args.agents_session_id}: {error}。"
                "`atk agents show <session_id>`と`atk agents logs <session_id>`で登録と記録の所在を確認する",
            )
    if not args.conversation_window and (
        args.conversation_record
        or args.conversation_since
        or args.conversation_until
        or args.conversation_recent is not None
        or args.conversation_after is not None
        or args.conversation_max_bytes != 16000
        and not args.conversation_digest
    ):
        return _missing("bundle", "会話の選択条件は--conversation-windowと併用する")
    if args.conversation_digest and args.conversation_window:
        return _missing("bundle", "--conversation-digestと--conversation-windowは併用できない。どちらか一方を指定する")
    if args.conversation_since and args.conversation_until and args.conversation_since > args.conversation_until:
        return _missing("bundle", "開始日時が終了日時より後。--conversation-sinceと--conversation-untilを確認する")
    if args.conversation_after is not None and args.work_dir is None:
        return _missing("bundle", "--conversation-afterには同じbundleを持つ--work-dirを指定する")
    if args.codex_home is not None and args.codex_thread_id is None:
        return _missing("bundle", "--codex-homeはCodexの記録の取得と併用する")
    if args.opencode_db is not None and args.opencode_session_id is None:
        return _missing("bundle", "--opencode-dbは--opencode-session-idと併用する")
    local_evidence_script = pathlib.Path(__file__).resolve().with_name("session_review_evidence.py")
    try:
        evidence_script = run_script.registered_script_path("session-review-evidence")
    except ValueError:
        return _missing("evidence_script")
    if local_evidence_script != evidence_script:
        return _missing("evidence_script")

    transcript_path = pathlib.Path(args.transcript).expanduser().resolve() if args.transcript is not None else None
    if transcript_path is not None and not transcript_path.is_file():
        return _missing("transcript_path")
    target_repo = pathlib.Path(args.target_repo).expanduser().resolve() if args.target_repo is not None else None
    if args.agy_session_id is not None:
        host, session_id = "agy", args.agy_session_id
    elif transcript_path is not None:
        host, session_id = "claude", transcript_path.stem
    elif args.codex_thread_id is not None:
        host, session_id = "codex", args.codex_thread_id
    else:
        host, session_id = "opencode", str(args.opencode_session_id)
    identity = session_review.prepare_identity(host, session_id)
    if args.work_dir is not None:
        work_dir = pathlib.Path(args.work_dir).expanduser()
        if not work_dir.is_absolute() or not work_dir.is_dir():
            return _missing("work_dir", f"既存の絶対ディレクトリではない: {work_dir}")
    else:
        try:
            session_root = managed_temp.resolve_session_temp(session_id)
            work_dir = managed_temp.create_session_temp("session-review", session_root)
        except (managed_temp.ManagedTempError, OSError) as error:
            return _missing("work_dir", str(error))

    if transcript_path is not None:
        session_arguments = [str(transcript_path)]
    elif args.opencode_session_id is not None:
        session_arguments = ["--opencode-session-id", args.opencode_session_id]
        if args.opencode_db is not None:
            session_arguments.extend(["--opencode-db", str(pathlib.Path(args.opencode_db).expanduser().resolve())])
    else:
        session_arguments = ["--codex-thread-id", args.codex_thread_id]
        if args.codex_home is not None:
            session_arguments.extend(["--codex-home", str(args.codex_home.expanduser().resolve())])
    lightweight = args.conversation_only or args.conversation_window or args.conversation_digest
    after = args.after
    if after is None and not args.full and not lightweight:
        previous = session_review.previous_scope(identity)
        after = str(previous) if previous is not None else None
    if after is not None:
        session_arguments.extend(["--after", after])
    if args.observation_boundary is not None:
        session_arguments.extend(["--observation-boundary", args.observation_boundary.astimezone().isoformat()])
    if args.allow_partial_records:
        session_arguments.append("--allow-partial-records")
    bundle_dir = work_dir / "bundle"
    bundle_dir.mkdir(exist_ok=True)
    source_path = bundle_dir / "conversation-source.json"
    current = now if now is not None else datetime.datetime.now(datetime.UTC)
    observed_at = current.astimezone().isoformat()
    conversation_output: list[dict[str, Any]] = []
    if args.conversation_after is not None:
        try:
            source = json.loads(source_path.read_text(encoding="utf-8"))
            if not isinstance(source, dict) or not isinstance(source.get("observed_at"), str):
                raise ValueError("保存bundleの会話入力情報が不正")
            if source["session_arguments"] != session_arguments:
                raise ValueError("保存bundleの入力指定が異なる。同じ入力と--work-dirを指定する")
            observed_at = source["observed_at"]
            scope_events = [*_read_jsonl(bundle_dir / "unconfirmed.jsonl"), *_read_jsonl(bundle_dir / "recovered.jsonl")]
        except (OSError, ValueError, KeyError) as error:
            return _missing("bundle", f"継続用bundleを読めない: {error}。--conversation-afterを外して初回取得する")
        failure, _ = _extract_bundle(
            session_arguments,
            bundle_dir,
            conversation_output=conversation_output,
            conversation_scope=bundle_dir / "scope.json",
            conversation_only=True,
        )
    else:
        failure, scope_events = _extract_bundle(
            session_arguments,
            bundle_dir,
            conversation_output=conversation_output,
            conversation_only=lightweight,
            conversation_main_only=args.conversation_digest,
        )
    unresolved = [event for event in scope_events if event["kind"] != "recovered-record-line"]
    recovered = [event for event in scope_events if event["kind"] == "recovered-record-line"]
    if failure is not None:
        return _missing("bundle", f"{failure}\n診断用に保持した作業領域: {work_dir}")
    try:
        candidate_rows = [] if lightweight else _read_jsonl(bundle_dir / "candidates.jsonl")
        stats = [] if lightweight else _read_jsonl(bundle_dir / "stats.jsonl")
        if not lightweight:
            stats.extend(_read_jsonl(bundle_dir / "resource-usage.jsonl"))
        timeline = conversation_output if lightweight else _read_jsonl(bundle_dir / "timeline.jsonl")
        conversation = [
            event
            for event in conversation_output
            if event.get("kind")
            in {
                "utterance",
                "tool-call",
                "tool-result",
                "tool-failure",
                "delegation-request",
                *((ARRIVAL_KIND,) if args.conversation_digest else ()),
            }
        ]
        comparison = [] if lightweight else _read_jsonl(bundle_dir / "comparison-materials.jsonl")
        candidates = [row for row in candidate_rows if row.get("kind") == "candidate"]
        summary = next((row for row in candidate_rows if row.get("kind") == "candidate-summary"), {})
        evidence_index = [] if lightweight else _read_jsonl(bundle_dir / "candidate-evidence.jsonl")
    except (OSError, ValueError, KeyError) as error:
        return _missing("bundle", str(error))
    first_window = args.conversation_window and args.conversation_after is None
    if first_window or (not lightweight and unresolved):
        (bundle_dir / "unconfirmed.jsonl").write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in unresolved), encoding="utf-8"
        )
    if first_window or (not lightweight and recovered):
        (bundle_dir / "recovered.jsonl").write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in recovered), encoding="utf-8"
        )
    if first_window:
        source_path.write_text(
            json.dumps({"session_arguments": session_arguments, "observed_at": observed_at}, ensure_ascii=False),
            encoding="utf-8",
        )

    detail_command = "atk run-script session-review-evidence -- " + shlex.join(session_arguments)
    conversation_path = work_dir / CONVERSATION_FILENAME
    candidates_path = work_dir / CANDIDATES_FILENAME
    stats_path = work_dir / STATS_FILENAME
    comparison_path = work_dir / COMPARISON_FILENAME
    main_record = next(
        (item.get("record") for item in timeline if item.get("kind") == "record-provenance" and item.get("role") == "main"),
        None,
    )
    conversation_text, utterances, inline_over_budget = (
        (None, None, 0)
        if args.conversation_window or args.conversation_digest
        else _conversation_document(
            [*conversation, *(event for event in timeline if event.get("fork_lines"))],
            detail_command,
            str(main_record) if main_record else None,
        )
    )
    conversation_limit = args.conversation_max_bytes if args.conversation_window else _CONVERSATION_MAX_BYTES
    if args.conversation_digest:
        conversation_limit = args.conversation_max_bytes if args.conversation_max_bytes != 16000 else _DIGEST_MAX_BYTES
    conversation_window: dict[str, Any] | None = None
    try:
        if args.conversation_digest:
            conversation_text, conversation_window = session_conversation.digest_document(
                conversation,
                main_record=str(main_record) if main_record else None,
                detail_command=detail_command,
                max_bytes=conversation_limit,
                partial=bool(unresolved),
            )
        elif conversation_text is None:
            continue_arguments = ["--transcript", *session_arguments] if transcript_path else list(session_arguments)
            continue_arguments.extend(["--work-dir", str(work_dir)])
            conversation_text, conversation_window = session_conversation.window_document(
                conversation,
                args=args,
                observed_at=observed_at,
                main_record=str(main_record) if main_record else None,
                unresolved_count=len(unresolved),
                recovered_count=len(recovered),
                detail_command=detail_command,
                continue_command="atk run-script session-review-prepare -- " + shlex.join(continue_arguments),
                max_bytes=conversation_limit,
            )
    except ValueError as error:
        return _missing("bundle", str(error))
    conversation_path.write_text(conversation_text, encoding="utf-8", newline="\n")
    utterances_path = work_dir / UTTERANCES_FILENAME
    if utterances is not None:
        utterances_path.write_text(utterances, encoding="utf-8", newline="\n")
    elif not (args.conversation_window or args.conversation_digest):
        utterances_path.unlink(missing_ok=True)
    conversation_utterances_path = str(utterances_path) if utterances is not None else None
    conversation_bytes = len(conversation_text.encode("utf-8"))
    if args.conversation_only or args.conversation_window or args.conversation_digest:
        print(
            json.dumps(
                {
                    "work_dir": str(work_dir),
                    "conversation_path": str(conversation_path),
                    "conversation_utterances_path": conversation_utterances_path,
                    "conversation_utf8_bytes": conversation_bytes,
                    "conversation_over_budget_bytes": max(0, conversation_bytes - conversation_limit),
                    "conversation_inline_over_budget_bytes": inline_over_budget,
                    "conversation_limit_bytes": conversation_limit,
                    "conversation_window": conversation_window,
                    "unconfirmed_scope": unresolved,
                    "partial": any(event["kind"] == "record-gap" for event in unresolved),
                    "recovered_record_lines": recovered,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 0
    comparison_path.write_text(_comparison_document(comparison, detail_command), encoding="utf-8")
    current = now if now is not None else datetime.datetime.now(datetime.UTC)
    session_id = transcript_path.stem if transcript_path is not None else str(args.codex_thread_id or args.opencode_session_id)
    candidates, single_failures, summary, ledger_skipped = _select_repeated_failures(candidates, summary, session_id, current)
    similar_targets = [item for item in candidates if item["candidate_kind"] in _SIMILAR_RECORD_KINDS]
    similar_ids = {str(item["candidate_id"]) for item in similar_targets}
    try:
        evidence_by_id = {
            str(row["candidate_id"]): json.loads((bundle_dir / row["path"]).read_text(encoding="utf-8"))
            for row in evidence_index
            if str(row["candidate_id"]) in similar_ids
        }
    except (OSError, ValueError, KeyError) as error:
        return _missing("bundle", str(error))
    past = _past_wi_sections() if similar_targets else _PastIndex([])
    similar_by_id = {
        str(item["candidate_id"]): _similar_records(
            "\n".join(_candidate_bodies(item, evidence_by_id.get(str(item["candidate_id"]), {}))[0])
            or str(item.get("text", "")),
            past,
            exclude=item.get("wi_file"),
        )
        for item in similar_targets
    }
    evidence_paths = {str(item["candidate_id"]): item["path"] for item in evidence_index}
    (bundle_dir / "review-index.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "candidate_id": item["candidate_id"],
                    "candidate_kind": item["candidate_kind"],
                    "mandatory": is_mandatory(item),
                    "state": state,
                    "locators": item.get("locators", []),
                    "evidence_path": evidence_paths.get(str(item["candidate_id"])),
                    "failure_session_count": item.get("failure_session_count"),
                    "occurrence_count": item.get("occurrence_count", item.get("count", 1)),
                    "similar_records": similar_by_id.get(str(item["candidate_id"]), []),
                },
                ensure_ascii=False,
            )
            + "\n"
            for state, items in (("candidate", candidates), ("single-failure", single_failures))
            for item in items
        ),
        encoding="utf-8",
    )
    unconfirmed_text = "\n".join(_unconfirmed_lines(unresolved, recovered))
    improvement_rows = [
        f"- {event['record']}:{event['line']}: {line}" for event in timeline for line in event.get("reported_improvements", [])
    ]
    improvement_text = (
        f"\n## 取り込んだ改善点\n\n{len(improvement_rows)}件。全量はbundle/timeline.jsonlのreported_improvements。\n"
        + "\n".join(_clip_utf8(row, 150) for row in improvement_rows[:10])
        + "\n"
        if improvement_rows
        else ""
    )
    reflection_rows = [
        (event["record"], event["line"], line) for event in timeline for line in event.get("reported_reflection_candidates", ())
    ]
    reflection_text = (
        f"\n## 取り込んだ振り返り候補\n\n{len(reflection_rows)}件。"
        "全量はbundle/timeline.jsonlのreported_reflection_candidates。\n"
        + "\n".join(_clip_utf8(f"- {record}:{line}: {body}", 150) for record, line, body in reflection_rows[:10])
        + "\n"
        if reflection_rows
        else ""
    )
    candidate_text = (
        _candidates_document(candidates, summary, timeline, detail_command, single_failures)
        + unconfirmed_text
        + improvement_text
        + reflection_text
    )
    hook_timings = _hook_timing_stats(session_id, identity)
    hook_timings_path = bundle_dir / "hook-timings.jsonl"
    hook_timings_path.write_text(json.dumps(hook_timings, ensure_ascii=False) + "\n", encoding="utf-8")
    stats.append(hook_timings)
    try:
        phase_operations = _phase_report(args, conversation, datetime.datetime.fromisoformat(observed_at))
    except (OSError, ValueError) as error:
        return _missing("bundle", f"工程比較の基準を取得できない: {error}")
    if phase_operations["by_phase"] or phase_operations["unobserved_calls"] or "phase_intervals" in phase_operations:
        (bundle_dir / "wi-phase-operations.json").write_text(
            json.dumps(phase_operations, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        stats.append(dict(phase_operations))
    stats_text = _stats_document(stats) + unconfirmed_text
    claims = send_misdetection.summary(session_id)
    if len((stats_text + claims).encode("utf-8")) <= _STATS_MAX_BYTES:
        stats_text += claims
    elif claims:
        (work_dir / "send-misdetection.md").write_text(claims, encoding="utf-8")
    if len(candidate_text.encode("utf-8")) > _CANDIDATES_MAX_BYTES or len(stats_text.encode("utf-8")) > _STATS_MAX_BYTES:
        return _missing("bundle", "候補または統計の初回表示が表示予算を超えた。全量の証拠はbundleへ保持した。")
    candidates_path.write_text(candidate_text, encoding="utf-8")
    stats_path.write_text(stats_text, encoding="utf-8")

    reference_document = _reference_document(target_repo, codex=args.codex_thread_id is not None)
    total = next((event for event in stats if event.get("kind") == "stats-total"), {})
    compaction = next((event for event in stats if event.get("kind") == "stats-compaction-total"), {})
    role_counts = collections.Counter(
        str(item["role"]) for item in conversation if item.get("kind", "utterance") == "utterance"
    )
    record = {
        **identity,
        "scope_path": str(bundle_dir / "scope.json"),
        "disposable_bundle_files": {
            name: hashlib.sha256((bundle_dir / name).read_bytes()).hexdigest()
            for name in (
                "timeline.jsonl",
                "warnings.jsonl",
                "hook-notices.jsonl",
                "conversation.jsonl",
                "resource-usage.jsonl",
                "comparison-materials.jsonl",
            )
        },
        "work_dir": str(work_dir),
        "conversation_path": str(conversation_path),
        "conversation_utterances_path": conversation_utterances_path,
        "conversation_utf8_bytes": conversation_bytes,
        "conversation_over_budget_bytes": max(0, conversation_bytes - conversation_limit),
        "conversation_inline_over_budget_bytes": inline_over_budget,
        "conversation_limit_bytes": conversation_limit,
        "conversation_window": conversation_window,
        "comparison_materials_path": str(comparison_path),
        "candidates_path": str(candidates_path),
        "stats_path": str(stats_path),
        "hook_timings_path": str(hook_timings_path),
        "candidates_utf8_bytes": len(candidate_text.encode("utf-8")),
        "stats_utf8_bytes": len(stats_text.encode("utf-8")),
        "review_index_path": str(bundle_dir / "review-index.jsonl"),
        "reference_document": str(reference_document) if reference_document is not None else None,
        "prepared_at": current.astimezone().isoformat(timespec="seconds"),
        "utterance_counts": {"user": role_counts.get("user", 0), "assistant": role_counts.get("assistant", 0)},
        "candidate_total": len(candidates),
        "candidate_counts": dict(sorted(collections.Counter(str(item["candidate_kind"]) for item in candidates).items())),
        "excluded_counts": dict(sorted(summary.get("excluded", {}).items())),
        "mandatory_candidates": [str(item["candidate_id"]) for item in candidates if is_mandatory(item)],
        "similar_records": {
            candidate_id: [filename for filename, _state, _title in records] for candidate_id, records in similar_by_id.items()
        },
        "failure_ledger_skipped": ledger_skipped,
        "unconfirmed_scope": unresolved,
        "partial": any(event["kind"] == "record-gap" for event in unresolved),
        "recovered_record_lines": recovered,
        "improvement_lines": list(dict.fromkeys(line for event in timeline for line in event.get("reported_improvements", []))),
        "reflection_candidate_lines": list(dict.fromkeys(body for _, _, body in reflection_rows)),
        "elapsed_seconds": total.get("elapsed_seconds"),
        "compaction_count": compaction.get("count", 0),
    }
    print(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    sys.exit(main())
