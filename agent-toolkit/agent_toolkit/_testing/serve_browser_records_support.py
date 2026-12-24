from collections.abc import Iterable, Mapping

from agent_toolkit._atk import lane_records


def _record_lanes(lanes: Mapping[str, Iterable[str]]) -> None:
    directory = lane_records.record_directory("/browser-test/.git", "develop")
    directory.mkdir(parents=True, exist_ok=True)
    for lane, wis in lanes.items():
        record = {"lane": lane, "ready": True, "created_at": "2026-12-07T00:00:00+00:00", "wis": sorted(wis)}
        lane_records.save(directory / f"lane-{lane}.json", record)
