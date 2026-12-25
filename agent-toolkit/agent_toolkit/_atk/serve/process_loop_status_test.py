from __future__ import annotations

from agent_toolkit._atk.loop import throughput
from agent_toolkit._atk.serve import process_loop_status as status


def test_uses_one_sample_per_bucket_and_only_exact_hour_old_backlog() -> None:
    calls: list[tuple[float, int | None]] = []

    def collect(at: float, previous: int | None) -> throughput.Throughput:
        calls.append((at, previous))
        return {"windows": [], "ready": len(calls)}

    cache = status.Samples(collect)
    assert cache.get(18000) is cache.get(19799)
    cache.get(19800)
    cache.get(21600)
    cache.get(27000)
    assert calls == [(18000, None), (19800, None), (21600, 1), (27000, None)]


def test_mid_bucket_restart_is_not_an_hour_old_sample() -> None:
    previous_values = []

    def collect(_at: float, previous: int | None) -> throughput.Throughput:
        previous_values.append(previous)
        return {"windows": [], "ready": 3}

    cache = status.Samples(collect)
    for now in (19740, 19800, 21600, 23400):
        cache.get(now)
    assert previous_values == [None, None, None, 3]


def test_unreadable_sample_is_read_again_within_the_bucket() -> None:
    values = iter([None, 3])

    def collect(_at: float, _previous: int | None) -> throughput.Throughput:
        adopted = next(values)
        return {"windows": [{"adopted": adopted, "adopted_regular": adopted, "kinds": None}]}

    cache = status.Samples(collect)
    assert [cache.get(now)["windows"][0]["adopted"] for now in (18000, 18010, 18020)] == [None, 3, 3]
