from collections.abc import Iterable, Mapping

from agent_toolkit._atk import lane_records


def _record_lanes(lanes: Mapping[str, Iterable[str]]) -> None:
    """レーンごとの割当のWIを、隔離した状態の場所へ実際のレーン登録として書く。  pyfltr: allow-comment

    画面はレーンの読み取りの経路（`judgment.lanes`など）を通して登録を読むため、経路の不整合を試験で隠さない。
    呼び出し側は`state_paths.state_dir`を試験の一時領域へ向けておく。同じ名前のレーンは登録を上書きする。
    """
    directory = lane_records.record_directory("/browser-test/.git", "develop")
    directory.mkdir(parents=True, exist_ok=True)
    for lane, wis in lanes.items():
        record = {"lane": lane, "ready": True, "created_at": "2026-12-07T00:00:00+00:00", "wis": sorted(wis)}
        lane_records.save(directory / f"lane-{lane}.json", record)
