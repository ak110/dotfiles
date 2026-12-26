"""保存済みの実行レビュー指摘管理表から、指摘の採用・不採用を期間ごとに集計する。

振り返りのバッチが、不採用の多いlevelや、同じ理由の不採用の反復を改善候補にするための入力を返す。
表の読込と期間の割当は`cost_metrics.saved_review_tables`を共有する。
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
from pathlib import Path
from typing import Any

from agent_toolkit._common import private_notes
from agent_toolkit._common.next_action import for_error, next_action_line
from agent_toolkit._review import review_table_format
from cost_metrics import _history, saved_review_tables
from session_evidence_stats import _parse_cli_timestamp

_LOCATION, _LEVEL, _NO_RESPONSE = 2, 4, 6


def _empty_counts() -> dict[str, int]:
    return {"adopted": 0, "rejected": 0, "transferred": 0, "unanswered": 0}


def _period_events(
    period: str,
    since: datetime.datetime,
    until: datetime.datetime,
    tables: list[Any],
) -> list[dict[str, Any]]:
    summary: dict[str, Any] = {
        "kind": "review-adoption-period",
        "period": period,
        "since": since.astimezone().isoformat(),
        "until": until.astimezone().isoformat(),
        "table_count": len(tables),
        "excluded_judgment_count": 0,
        "excluded_judgments": [],
        **_empty_counts(),
        "by_level": collections.defaultdict(_empty_counts),
        "by_reason": collections.Counter(),
    }
    rejections: list[dict[str, Any]] = []
    for table in tables:
        summary["excluded_judgment_count"] += len(table.judgment_rows)
        summary["excluded_judgments"].extend({"table": str(table.path), "row": number} for number, _ in table.judgment_rows)
        for number, row in table.rows:
            state = review_table_format.response_state(row)
            level = row[_LEVEL] or "未記録"
            for counts in (summary, summary["by_level"][level]):
                counts[state] += 1
            if state == "rejected":
                reason = review_table_format.rejection_reason_class(row[_NO_RESPONSE])
                summary["by_reason"][reason] += 1
                rejections.append(
                    {
                        "kind": "review-adoption-rejection",
                        "period": period,
                        "table": str(table.path),
                        "row": number,
                        "level": level,
                        "reason_class": reason,
                        "location": row[_LOCATION],
                    }
                )
    summary["by_level"] = dict(sorted(summary["by_level"].items()))
    summary["by_reason"] = dict(sorted(summary["by_reason"].items()))
    return [summary, *rejections]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atk run-script review-adoption", description=__doc__)
    parser.add_argument("--since", required=True, metavar="DATE", help="今回の期間の開始日時（必須）。時差なしはローカル時刻。")
    parser.add_argument(
        "--until",
        metavar="DATE",
        help='今回の期間の終了日時。省略時は実行時刻。直前の同じ長さの期間も period: "previous" の行として出力する。',
    )
    parser.add_argument(
        "--private-notes",
        type=Path,
        metavar="DIR",
        help="private-notesのGit作業ツリー。省略時はatk config get private_notesと同じ解決。",
    )
    args = parser.parse_args(argv)
    try:
        since = _parse_cli_timestamp(args.since)
        until = _parse_cli_timestamp(args.until) if args.until else datetime.datetime.now().astimezone()
        if since >= until:
            raise ValueError("開始が終了以後である")
        previous_since = since - (until - since)
        notes = (args.private_notes or private_notes.default_private_notes()).expanduser().resolve()
        history = _history(notes)
        current = saved_review_tables(notes, history, since, until)
        previous = saved_review_tables(notes, history, previous_since, since - datetime.timedelta(microseconds=1))
    except (ValueError, OSError) as error:
        print(
            json.dumps(
                {
                    "kind": "error",
                    "text": str(error),
                    "next_action": next_action_line(for_error(error, hint="日時とprivate-notesの所在も確かめる")),
                },
                ensure_ascii=False,
            )
        )
        return 2
    events = [
        *_period_events("previous", previous_since, since, previous.tables),
        *_period_events("current", since, until, current.tables),
        {
            "kind": "review-adoption-coverage",
            "unreadable_table_count": current.unreadable,
            "tables_without_history_count": current.without_history,
        },
    ]
    for event in events:
        print(json.dumps(event, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
