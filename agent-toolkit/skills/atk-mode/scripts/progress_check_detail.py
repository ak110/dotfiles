from __future__ import annotations

import argparse
import json
import os
import time

from agent_toolkit._agents_server import progress_findings
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, progress_wi_snapshot
from agent_toolkit._common import next_action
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


def main(argv: list[str] | None = None) -> int:
    valid_text = ", ".join(progress_findings.VALID_CATEGORIES)
    parser = argparse.ArgumentParser(description="進捗点検の要対応項目の全件を読み取り専用で照会する。")
    parser.add_argument("--session-id", help="照会対象のセッションID。省略時は環境変数から解決する。")
    parser.add_argument(
        "--category",
        action="append",
        default=[],
        help=f"表示する種類を指定する（反復可）。有効値: {valid_text}",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON形式で出力する。")
    args = parser.parse_args(argv)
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
