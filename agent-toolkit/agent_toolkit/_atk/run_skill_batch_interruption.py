from __future__ import annotations

import pathlib
from typing import Any, TypedDict

from agent_toolkit._common import display_time, session_registry, session_review


def earlier_runs(runs: pathlib.Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    current = {(item["key"], item["generation"]) for item in manifest["targets"]}
    lines = set(manifest.get("line_ids") or ()) if not current else set()
    earlier = []
    for path in runs.glob("*.json"):
        other = session_review.read(path)
        if other.get("run_id") == manifest["run_id"] or not other.get("interrupted_retry"):
            continue
        targets = {(item.get("key"), item.get("generation")) for item in other.get("targets", [])}
        if current & targets or (not targets and lines & set(other.get("line_ids") or ())):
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
