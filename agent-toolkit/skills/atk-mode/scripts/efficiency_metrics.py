"""会話を開かずに、起動待ちとAWIの構成・見送りを集計する。  pyfltr: allow-comment"""

from __future__ import annotations

import collections
import datetime
import json
from pathlib import Path
from typing import Any

from agent_toolkit._atk.wi import frontmatter, layout, waits
from agent_toolkit._common import wi_layout


def exhaustion(events: list[dict[str, Any]], since: float, until: float) -> dict[str, Any]:
    by_cause: dict[str, float] = collections.defaultdict(float)
    total = 0.0
    for index, event in enumerate(events):
        if not event["causes"]:
            continue
        end = events[index + 1]["at"] if index + 1 < len(events) else until
        elapsed = max(0, min(end, until) - max(event["at"], since))
        if elapsed:
            total += elapsed
            for cause in event["causes"]:
                by_cause[cause] += elapsed
    return {"seconds": total, "overlapping_seconds_by_cause": dict(by_cause)}


def _header(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8-sig") as stream:
        if stream.readline().strip() != "---":
            return {}
        lines = ["---\n"]
        for line in stream:
            lines.append(line)
            if line.rstrip() == "---":
                break
    parsed = frontmatter.parse_frontmatter("".join(lines))
    return parsed[0] if parsed else {}


def metrics(notes: Path, state: Path, since: datetime.datetime, until: datetime.datetime) -> dict[str, Any]:
    supervisor = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    counts = {"feature": 0, "bug": 0, "unknown": 0}
    groups: collections.Counter[tuple[str, str]] = collections.Counter()
    stalled = []
    undated = []
    for path in layout.iter_entry_paths(notes):
        data = _header(path)
        if data.get("type") != "awi":
            continue
        status = data.get("state")
        if status in ("inbox", "processing", "hold"):
            value = waits.deferral_count(data)
            if value >= 2:
                stalled.append({"wi": path.name, "state": status, "cooldown_count": value})
        if status != "adopted" or frontmatter.has_merge_branch(data):
            continue
        try:
            at = datetime.datetime.fromisoformat(str(data["adopted_at"]))
        except KeyError, ValueError:
            # 導入前のWIは原調査と同じ起票日時で区切る。  pyfltr: allow-comment
            if not wi_layout.DATED_NAME.fullmatch(path.name):
                undated.append(path.name)
                continue
            try:
                at = datetime.datetime.strptime(path.name[:15], "%Y%m%d-%H%M%S")
            except ValueError:
                undated.append(path.name)
                continue
        if not since <= at.astimezone() < until:
            continue
        kind = data.get("kind")
        counts[kind if kind in ("feature", "bug") else "unknown"] += 1
        if kind != "feature":
            components = data.get("adopted_components")
            for component in set(map(str, components)) if isinstance(components, list) and components else {"不明"}:
                groups[str(data.get("source") or "不明"), component] += 1
    return {
        "kind": "efficiency",
        "since": since.isoformat(),
        "until": until.isoformat(),
        "scope": "採用日時（記録前は起票日時）、マージ用を除く。見送りは現在未処理の全期間。",
        "exhaustion": exhaustion(supervisor.get("exhaustion", []), since.timestamp(), until.timestamp()),
        "last_3h_exhaustion": exhaustion(supervisor.get("exhaustion", []), until.timestamp() - 10800, until.timestamp()),
        "undated_adoptions": undated,
        "adopted": counts,
        "bugs_exceed_features": counts["bug"] + counts["unknown"] > counts["feature"],
        "top_bug_groups_including_unknown": [
            {"source": source, "component": component, "count": count} for (source, component), count in groups.most_common(5)
        ],
        "stalled": stalled,
    }
