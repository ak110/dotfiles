from __future__ import annotations

import argparse
import json
import os
import time

from agent_toolkit._agents_server import progress_findings
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, progress_wi_snapshot
from agent_toolkit._common import next_action, progress_service_load, service_load
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.output_policy import rules
from agent_toolkit._common.session_state import read_state


def _resolve_session_id(explicit: str | None) -> str:
    if explicit:
        return explicit
    for env_key in ("CLAUDE_CODE_SESSION_ID",):
        value = os.environ.get(env_key)
        if value:
            return value
    raise ActionableError(
        "セッションIDを特定できない。",
        next_action="`--session-id <セッションID>` を指定して再実行する。",
    )


def _collect_all(session_id: str, now: float) -> tuple[dict[str, progress_findings.ProgressCategory], ProgressWiSnapshot]:
    state = read_state(session_id)
    progress = progress_wi_snapshot(session_id, track_merges=True, include_current=True)
    if progress is None:
        raise ActionableError(
            "進捗点検の候補を取得できない（候補取得なし）。",
            next_action="`atk wi list --configured-repos` で対象設定とキューの状態を確認する。",
        )
    categories: dict[str, progress_findings.ProgressCategory] = {}
    groups = progress_findings.classify_new_wis(progress.new_wis or ())
    omit_defaults = rules()["omit_defaults"]
    for key, rows in zip(("pending_merge", "new_wi", "tracked_merge"), groups, strict=True):
        items = tuple(row.label(omit_defaults=omit_defaults) for row in rows)
        categories[key] = progress_findings.ProgressCategory(
            key, progress_findings.CATEGORY_LABELS[key], items, items[0] if items else ""
        )
    findings, _, _, _, _ = progress_findings.collect_progress_findings(session_id, progress, now, state)
    categories.update(findings)
    return categories, progress


def _load_detail(args: argparse.Namespace) -> int:
    try:
        directory = progress_service_load.current_directory(os.environ)
        _, sample = service_load.read_current(directory, now=time.time())
    except OSError, ValueError:
        sample = None
    reason = None
    rows = []
    if sample is None:
        reason = "現役世代の負荷を取得できない"
    elif (sample.generation, sample.process) != (args.generation, args.process):
        reason = "指定の世代・起動は現在の受付先ではない"
    else:
        rows = [row for row in sample.windows if args.first <= row.sequence <= args.last]
        if len(rows) != args.last - args.first + 1:
            reason = "指定した範囲の一部または全部が保持範囲外か未計測"
        elif any(row.status() == "unmeasured" for row in rows):
            reason = "指定範囲に未計測の区間がある"
    excessive = sum(bool(row.exceeded_metrics()) for row in rows)
    if args.as_json:
        print(
            json.dumps(
                {
                    "service_load": {
                        "generation": args.generation,
                        "process": args.process,
                        "first": args.first,
                        "last": args.last,
                        "count": None if reason else excessive,
                        "confirmed_count": excessive,
                        "unconfirmed": reason,
                        "windows": [row.model_dump() for row in rows],
                    }
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"世代 {args.generation}、起動 {args.process}、区間 {args.first}〜{args.last}")
        print(f"未確認: {reason}（確認分の過大{excessive}件）" if reason else f"過大{excessive}件")
        for row in rows:
            print(f"- {progress_service_load.format_window(row)}")
    return 1 if reason else 0


def main(argv: list[str] | None = None) -> int:
    valid_text = ", ".join((*progress_findings.VALID_CATEGORIES, "service_load"))
    parser = argparse.ArgumentParser(description="進捗点検の要対応項目の全件を読み取り専用で照会する。")
    parser.add_argument("--session-id", help="照会対象のセッションID。省略時は環境変数から解決する。")
    parser.add_argument(
        "--category",
        action="append",
        default=[],
        help=f"表示する種類を指定する（反復可）。有効値: {valid_text}",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON形式で出力する。")
    parser.add_argument("--generation", help="負荷通知の世代。")
    parser.add_argument("--process", help="負荷通知の起動識別子。")
    parser.add_argument("--first", type=int, help="照会する最初の負荷区間。")
    parser.add_argument("--last", type=int, help="照会する最後の負荷区間。")
    args = parser.parse_args(argv)
    load_args = (args.generation, args.process, args.first, args.last)
    if "service_load" in args.category:
        if args.category != ["service_load"] or not all(load_args) or not 1 <= args.first <= args.last:
            parser.error("service_load だけを選び、負荷通知の世代・起動・区間範囲を指定してください。")
        return _load_detail(args)
    if any(value is not None for value in load_args):
        parser.error("負荷区間の指定は --category service_load と一緒に使用してください。")
    unknown = [key for key in args.category if key not in progress_findings.CATEGORY_LABELS]
    if unknown:
        next_action.report_failure(
            f"未知の種類が指定された: {', '.join(unknown)}",
            next_action=f"有効値（{valid_text}）から指定して再実行する。",
            preview_reason="未知の種類が指定された",
        )
        return 2
    try:
        session_id = _resolve_session_id(args.session_id)
        categories, progress = _collect_all(session_id, time.time())
    except ActionableError as error:
        next_action.report_failure(error.message, next_action=error.next_action)
        return 2
    selected: dict[str, progress_findings.ProgressCategory]
    selected = {key: categories[key] for key in args.category if key in categories} if args.category else categories
    if args.as_json:
        payload: dict[str, dict[str, object]] = {
            key: {"label": cat.label, "count": len(cat.items), "items": list(cat.items)} for key, cat in selected.items()
        }
        for key, cat in selected.items():
            if reasons := progress.unconfirmed.get(key):
                payload[key].update(count=None, confirmed_count=len(cat.items), unconfirmed=list(reasons))
        payload["snapshot"] = {"revision": progress.revision, "freshness": progress.freshness}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(progress.freshness)
    if not selected:
        print("該当する要対応項目はない。")
        return 0
    for key, cat in selected.items():
        if reasons := progress.unconfirmed.get(key):
            print(f"[{key}] {cat.label}（未確認、確認分{len(cat.items)}件）")
            for reason in reasons:
                print(f"- 未確認: {reason}")
        else:
            print(f"[{key}] {cat.label}（{len(cat.items)}件）")
        for item in cat.items:
            print(f"- {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
