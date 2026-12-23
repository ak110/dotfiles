"""会話を開かずに、起動待ちとAWIの構成・見送りを集計する。  pyfltr: allow-comment"""

from __future__ import annotations

import collections
import datetime
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_toolkit._atk.wi import frontmatter, layout, waits
from agent_toolkit._common import claude_quota_guard, wi_layout


def exhaustion(
    events: list[dict[str, Any]],
    since: float,
    until: float,
    *,
    block_intervals: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    spans: list[tuple[float, float, list[str]]] = []
    for index, event in enumerate(events):
        if not event["causes"]:
            continue
        end = events[index + 1]["at"] if index + 1 < len(events) else until
        start_c = max(float(event["at"]), since)
        end_c = min(float(end), until)
        if end_c > start_c:
            spans.append((start_c, end_c, list(event["causes"])))
    for interval in block_intervals or ():
        start_c = max(float(interval["start"]), since)
        end_c = min(float(interval["end"]), until)
        if end_c > start_c:
            spans.append((start_c, end_c, [str(interval["cause"])]))
    if not spans:
        return {"seconds": 0.0, "overlapping_seconds_by_cause": {}}
    points = sorted({point for start_c, end_c, _ in spans for point in (start_c, end_c)})
    by_cause: dict[str, float] = collections.defaultdict(float)
    total = 0.0
    for left, right in zip(points, points[1:], strict=False):
        if right <= left:
            continue
        active_causes: set[str] = set()
        for start_c, end_c, causes in spans:
            if start_c <= left and right <= end_c:
                active_causes.update(causes)
        if active_causes:
            elapsed = right - left
            total += elapsed
            for cause in active_causes:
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


def metrics(
    notes: Path,
    state: Path,
    since: datetime.datetime,
    until: datetime.datetime,
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    supervisor = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    counts = {"feature": 0, "bug": 0, "unknown": 0}
    groups: collections.Counter[tuple[str, str]] = collections.Counter()
    stalled = []
    undated = []
    headers = {path.name: data for path in layout.iter_entry_paths(notes) if (data := _header(path)).get("type") == "awi"}
    bundled = frontmatter.bundled_adoptions({name: data for name, data in headers.items() if data.get("state") == "adopted"})
    for name, data in headers.items():
        status = data.get("state")
        if status in ("inbox", "processing", "hold"):
            value = waits.deferral_count(data)
            if value >= 2:
                stalled.append({"wi": name, "state": status, "cooldown_count": value})
        if status != "adopted" or name in bundled or frontmatter.is_observation(data):
            continue
        try:
            at = datetime.datetime.fromisoformat(str(data["adopted_at"]))
        except KeyError, ValueError:
            # 導入前のWIは原調査と同じ起票日時で区切る。  pyfltr: allow-comment
            if not wi_layout.DATED_NAME.fullmatch(name):
                undated.append(name)
                continue
            try:
                at = datetime.datetime.strptime(name[:15], "%Y%m%d-%H%M%S")
            except ValueError:
                undated.append(name)
                continue
        if not since <= at.astimezone() < until:
            continue
        kind = data.get("kind")
        counts[kind if kind in ("feature", "bug") else "unknown"] += 1
        if kind != "feature":
            components = data.get("adopted_components")
            for component in set(map(str, components)) if isinstance(components, list) and components else {"不明"}:
                groups[str(data.get("source") or "不明"), component] += 1
    blocks = (
        claude_quota_guard.load_quota_blocks(since.timestamp(), until.timestamp(), state_root=state_dir)
        if state_dir is not None
        else []
    )
    last_3h_since = until.timestamp() - 10800
    last_3h_blocks = (
        claude_quota_guard.load_quota_blocks(last_3h_since, until.timestamp(), state_root=state_dir)
        if state_dir is not None
        else []
    )
    period_3h = (until - since).total_seconds() / 10800.0
    total_adopted = sum(counts.values())
    return {
        "kind": "efficiency",
        "since": since.isoformat(),
        "until": until.isoformat(),
        "scope": "採用日時（記録前は起票日時）、複数のAWIを束ねた代表を除く。見送りは現在未処理の全期間。",
        "exhaustion": exhaustion(
            supervisor.get("exhaustion", []), since.timestamp(), until.timestamp(), block_intervals=blocks
        ),
        "last_3h_exhaustion": exhaustion(
            supervisor.get("exhaustion", []), last_3h_since, until.timestamp(), block_intervals=last_3h_blocks
        ),
        "undated_adoptions": undated,
        "adopted": counts,
        "adopted_per_3h": round(total_adopted / period_3h, 3) if period_3h > 0 else None,
        "bugs_exceed_features": counts["bug"] + counts["unknown"] > counts["feature"],
        "top_bug_groups_including_unknown": [
            {"source": source, "component": component, "count": count} for (source, component), count in groups.most_common(5)
        ],
        "stalled": stalled,
    }
