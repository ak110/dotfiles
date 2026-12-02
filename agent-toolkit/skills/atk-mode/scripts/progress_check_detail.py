from __future__ import annotations

import argparse
import json
import os
import sys
import time

from agent_toolkit._atk.wi.listing import progress_wi_snapshot
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks import progress_self_check

_NEW_WI_CATEGORIES = {
    "pending_merge": "取り込み前のマージ用AWI",
    "new_wi": "処理可能な新着WI",
    "tracked_merge": "取り込み結果待ち（再割当不要）",
}


def _resolve_session_id(explicit: str | None) -> str:
    if explicit:
        return explicit
    for env_key in ("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        value = os.environ.get(env_key)
        if value:
            return value
    raise ActionableError(
        "セッションIDを特定できない。",
        next_action="`--session-id <セッションID>` を指定して再実行する。",
    )


def _collect_all(session_id: str, now: float) -> dict[str, progress_self_check.ProgressCategory]:
    state = read_state(session_id)
    progress = progress_wi_snapshot(session_id, track_merges=True, include_current=True)
    if progress is None:
        raise ActionableError(
            "進捗点検の候補を取得できない（候補取得なし）。",
            next_action="`atk wi list --configured-repos` で対象設定とキューの状態を確認する。",
        )
    categories: dict[str, progress_self_check.ProgressCategory] = {}
    if progress.new_wis is not None:
        pending_merges = [
            row
            for row in progress.new_wis
            if row.merge_pending != "processing" and (row.merge_pending or (row.source == "implement" and row.has_merge_branch))
        ]
        tracked = [row for row in progress.new_wis if row.merge_pending == "processing"]
        regular = [row for row in progress.new_wis if row not in pending_merges and row not in tracked]
        if pending_merges:
            items = tuple(row.label(omit_defaults=True) for row in pending_merges)
            categories["pending_merge"] = progress_self_check.ProgressCategory(
                "pending_merge", _NEW_WI_CATEGORIES["pending_merge"], items, items[0]
            )
        if regular:
            items = tuple(row.label(omit_defaults=True) for row in regular)
            categories["new_wi"] = progress_self_check.ProgressCategory("new_wi", _NEW_WI_CATEGORIES["new_wi"], items, items[0])
        if tracked:
            items = tuple(row.label(omit_defaults=True) for row in tracked)
            categories["tracked_merge"] = progress_self_check.ProgressCategory(
                "tracked_merge", _NEW_WI_CATEGORIES["tracked_merge"], items, items[0]
            )
    findings, _, _, _, _ = progress_self_check.collect_progress_findings(session_id, progress, now, state)
    categories.update(findings)
    return categories


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="進捗点検の要対応項目の全件を読み取り専用で照会する。")
    parser.add_argument("--session-id", help="照会対象のセッションID。省略時は環境変数から解決する。")
    parser.add_argument("--category", action="append", default=[], help="表示する種類を指定する（反復可）。")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON形式で出力する。")
    args = parser.parse_args(argv)
    try:
        session_id = _resolve_session_id(args.session_id)
        categories = _collect_all(session_id, time.time())
    except ActionableError as error:
        print(f"{error.message}\n次の操作: {error.next_action}", file=sys.stderr)
        return 2
    selected: dict[str, progress_self_check.ProgressCategory]
    selected = {key: categories[key] for key in args.category if key in categories} if args.category else categories
    if args.as_json:
        payload = {
            key: {"label": cat.label, "count": len(cat.items), "items": list(cat.items)} for key, cat in selected.items()
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not selected:
        print("該当する要対応項目はない。")
        return 0
    for key, cat in selected.items():
        print(f"[{key}] {cat.label}（{len(cat.items)}件）")
        for item in cat.items:
            print(f"- {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
