from __future__ import annotations

import http.client
import urllib.error
from typing import Any

import pytest

from agent_toolkit._atk import codex_global_resets

_FORECAST = {
    "generatedAt": "2026-12-14T06:50:57.677Z",
    "lastResetAt": "2026-12-12T04:01:44.000Z",
    "next24Hours": {"probability": 0.176, "low": 0.066, "high": 0.363},
    "nearTerm": {"hours": 6, "probability": 0.015, "low": 0.01, "high": 0.055, "extra": "ignored"},
    "comparisons": {"withoutHints": {"sixHours": 0.015, "twentyFourHours": 0.12}},
    "headline": "not passed",
}
_STATS = {
    "resetsLast30Days": 4,
    "gaps": {"meanDays": 6.1, "recentMeanDays": 3.6, "recentMedianDays": 2.6},
    "banked": {"count": 14, "lastAt": "2026-11-26T05:49:19.000Z"},
}


def _serve(monkeypatch: pytest.MonkeyPatch, paths: list[str], error: Exception | None = None) -> None:
    def get(path: str) -> dict[str, Any]:
        paths.append(path)
        if error is not None:
            raise error
        return _FORECAST if path == "/forecast" else _STATS

    monkeypatch.setattr(codex_global_resets, "_get", get)


def test_read_keeps_probabilities_and_gap_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    """予測の確率・予告を除いた確率・間隔の統計だけを渡し、見出しなどの文章は渡さない。  pyfltr: allow-comment"""
    paths: list[str] = []
    _serve(monkeypatch, paths)
    assert codex_global_resets.read(now=1000.0) == {
        "source": codex_global_resets.SOURCE,
        "generated_at": "2026-12-14T06:50:57.677Z",
        "last_reset_at": "2026-12-12T04:01:44.000Z",
        "next_24_hours": {"probability": 0.176, "low": 0.066, "high": 0.363},
        "near_term": {"hours": 6.0, "probability": 0.015, "low": 0.01, "high": 0.055},
        "without_hints": {"six_hours": 0.015, "twenty_four_hours": 0.12},
        "recent_median_gap_days": 2.6,
        "recent_mean_gap_days": 3.6,
        "resets_last_30_days": 4.0,
        "banked_count": 14.0,
        "banked_last_at": "2026-11-26T05:49:19.000Z",
    }
    assert paths == ["/forecast", "/stats"]


@pytest.mark.parametrize(
    "error",
    [
        None,
        urllib.error.URLError("down"),
        TimeoutError(),
        ValueError("not json"),
        http.client.IncompleteRead(b"{"),
        http.client.BadStatusLine("garbage"),
    ],
)
def test_read_reuses_the_last_result_for_300_seconds(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> None:
    """成功も失敗も300秒は保存した結果を使い、外部へ取り直さない。失敗は未取得（None）として返す。  pyfltr: allow-comment"""
    paths: list[str] = []
    _serve(monkeypatch, paths, error)
    first = codex_global_resets.read(now=1000.0)
    assert (first is None) is (error is not None)
    fetched = len(paths)
    assert codex_global_resets.read(now=1299.0) == first
    assert len(paths) == fetched
    codex_global_resets.read(now=1300.0)
    assert len(paths) > fetched
