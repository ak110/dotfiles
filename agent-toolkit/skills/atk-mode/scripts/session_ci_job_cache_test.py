import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import session_ci_failure_evidence as evidence
import session_ci_job_cache as storage

_URL = "https://github.com/example/project/actions/runs/21"
_COMMIT = "a" * 40


def _job(identifier: int) -> dict[str, Any]:
    return {
        "job": "pytest-root",
        "job_id": identifier,
        "steps": ["pytest"],
        "conclusion": "failure",
        "started_at": "2026-12-16T00:01:00Z",
        "completed_at": "2026-12-16T00:02:00Z",
        "junit": {"artifact_id": 42, "node_ids": ["tests/test_app.py::test_app"], "unresolved_node_count": 0},
    }


def test_cache_replays_only_verified_first_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    calls = []
    attempt = {"status": "completed", "conclusion": "failure", "id": 21, "head_sha": _COMMIT, "run_attempt": 1}
    job = _job(9)

    def github(path: str, *, paginate: bool = False) -> object:
        if not paginate:
            return attempt
        calls.append(path)
        raw = {**job, "id": 9, "name": job["job"], "head_sha": _COMMIT, "steps": [{"name": "pytest", "conclusion": "failure"}]}
        return [{"jobs": [raw], "total_count": 1}]

    def add(_repo: str, _run: str, jobs: list[dict[str, Any]]) -> None:
        jobs[0]["junit"] = job["junit"]

    monkeypatch.setattr(evidence, "_github", github)
    monkeypatch.setattr(evidence, "_add_junit", add)
    monkeypatch.setattr(evidence, "_hook_configuration", lambda *_: {"hooks": [{"args": ["CONFIG_MARKER"]}]})
    cold = evidence.collect(_URL, job_cache=storage.JobCache(1))
    warm = evidence.collect(_URL, job_cache=storage.JobCache(1))
    assert cold == warm and len(calls) == 1
    (path,) = tmp_path.rglob("*.json")
    assert "CONFIG_MARKER" not in path.read_text()
    assert evidence.collect(_URL, job_cache=storage.JobCache(2)) == cold and len(calls) == 2
    monkeypatch.setattr(storage, "_VERSION", 2)
    assert evidence.collect(_URL, job_cache=storage.JobCache(1)) == cold and len(calls) == 3
    path.write_text("{")
    assert evidence.collect(_URL, job_cache=storage.JobCache(1)) == cold and len(calls) == 4
    attempt["status"] = "in_progress"
    evidence.collect(_URL, job_cache=storage.JobCache(3))
    assert storage.JobCache(3).read(_URL, _COMMIT) is None
    attempt["status"] = "completed"
    job["junit"] = {"missing": "unavailable"}
    evidence.collect(_URL, job_cache=storage.JobCache(3))
    assert storage.JobCache(3).read(_URL, _COMMIT) is None


def test_atomic_results_exclude_parameters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    job = _job(1)
    job["junit"]["node_ids"] = ["tests/test_app.py::test_app[PRIVATE_MARKER]"]
    storage.JobCache(1).save(_URL, _COMMIT, {"jobs": [job], "aggregation_jobs": []})
    assert not list(tmp_path.iterdir())

    def save(number: int) -> None:
        storage.JobCache(1).save(_URL, _COMMIT, {"jobs": [_job(number)], "aggregation_jobs": []})

    save(1)
    expected = [{"jobs": [_job(number)], "aggregation_jobs": []} for number in [1, 2]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(save, number) for number in [1, 2]]
        observed = storage.JobCache(1).read(_URL, _COMMIT)
        assert observed is None or observed in expected
        for future in pending:
            future.result()
    (path,) = tmp_path.rglob("*.json")
    result = json.loads(path.read_bytes())["result"]
    assert result in expected
    assert storage.JobCache(1).read(_URL, _COMMIT) == result
    assert storage.JobCache(1).read(_URL, "b" * 40) is None
