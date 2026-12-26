from __future__ import annotations

from agent_toolkit._atk.loop import throughput
from agent_toolkit._atk.serve import process_loop_status as status


def test_uses_one_sample_per_bucket() -> None:
    calls: list[float] = []

    def collect(at: float) -> throughput.Throughput:
        calls.append(at)
        return {"windows": [], "ready": len(calls)}

    cache = status.Samples(collect)
    assert cache.get(18000) is cache.get(19799)
    cache.get(19800)
    assert calls == [18000, 19800]


def test_unreadable_sample_is_read_again_within_the_bucket() -> None:
    values = iter([None, 3])

    def collect(_at: float) -> throughput.Throughput:
        adopted = next(values)
        return {"windows": [{"adopted": adopted, "adopted_regular": adopted, "kinds": None}]}

    cache = status.Samples(collect)
    assert [cache.get(now)["windows"][0]["adopted"] for now in (18000, 18010, 18020)] == [None, 3, 3]
