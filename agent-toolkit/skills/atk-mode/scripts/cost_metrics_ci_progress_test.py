from __future__ import annotations

import threading
from typing import Any

import cost_metrics
import pytest


def test_ci_progress_collects_independent_runs_and_reuses_completed_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    both_started = threading.Barrier(2, timeout=5)
    fetched: list[str] = []

    def collect(url: str) -> dict[str, Any]:
        fetched.append(url)
        both_started.wait()
        return {"jobs": [{"job": url}]}

    def weeks(*urls: str) -> dict[str, dict[str, Any]]:
        return {
            "week": {"first_pass": [{"stage": "ci", "units": [{"first_outcome": "failure", "run_url": url} for url in urls]}]}
        }

    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    previous, current = weeks("one", "two", "one"), weeks("one")
    cache: dict[str, dict[str, Any]] = {}
    cost_metrics._add_ci_failure_evidence(previous, cache, progress=True)
    cost_metrics._add_ci_failure_evidence(current, cache, progress=True)

    assert sorted(fetched) == ["one", "two"]
    assert [unit["ci_failure_evidence"] for unit in cost_metrics._ci_units(previous)] == [
        {"jobs": [{"job": url}]} for url in ("one", "two", "one")
    ]
    assert cost_metrics._ci_units(current)[0]["ci_failure_evidence"] == cache["one"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "0/2 件" in captured.err and "2/2 件" in captured.err
