"""診断を残さずに終了した振り返りbatchを中断と判定し、原因の調査に使う判定時の状態を実行記録へ残す。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from typing import Any, TypedDict

from agent_toolkit._common import display_time, session_registry, session_review


def earlier_runs(runs: pathlib.Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """同じ対象の同じ世代を、先に中断として再試行へ戻した実行記録を開始順に返す。  pyfltr: allow-comment

    中断の回数は実行記録だけから数え、待ち記録へ状態を足さない。対象が活動を再開して世代が変わった後の中断は1回目として扱う。
    """
    current = {(item["key"], item["generation"]) for item in manifest["targets"]}
    earlier = []
    for path in runs.glob("*.json"):
        other = session_review.read(path)
        if other.get("run_id") == manifest["run_id"] or not other.get("interrupted_retry"):
            continue
        if current & {(item.get("key"), item.get("generation")) for item in other.get("targets", [])}:
            earlier.append(other)
    return sorted(earlier, key=lambda item: display_time.iso_sort_key(item.get("started_at")))


class _Judgment(TypedDict):
    judged_at: str
    launcher_alive: bool | None


def judge(path: pathlib.Path) -> dict[str, Any]:
    with session_review.locked():
        manifest = session_review.read(path)
        launcher = manifest.get("launcher")
        judgment: _Judgment = {
            "judged_at": session_review.timestamp(),
            "launcher_alive": session_registry.ProcessIdentity.from_payload(launcher).exists()
            if isinstance(launcher, dict)
            else None,
        }
        manifest["interruption"] = judgment
        session_review.write(path, manifest)
    return session_review.BatchWriter(path).load().model_dump(mode="json", exclude_unset=True)
