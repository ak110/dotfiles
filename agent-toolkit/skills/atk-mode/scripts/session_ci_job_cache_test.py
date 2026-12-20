import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import session_ci_failure_evidence as evidence
import session_ci_job_cache as storage
import session_ci_node_source as source

_URL = "https://github.com/ak110/dotfiles/actions/runs/21"
_COMMIT = "a" * 40


@pytest.fixture
def _declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    def known(commit: str, module: str) -> dict[str, str]:
        if commit != _COMMIT or module != "tests/test_app.py":
            return {}
        return {hashlib.sha256(b"test_app").hexdigest(): "test_app"}

    monkeypatch.setattr(source, "_declarations", known)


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


@pytest.mark.usefixtures("_declarations")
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
    monkeypatch.setattr(storage, "_VERSION", storage._VERSION + 1)
    assert evidence.collect(_URL, job_cache=storage.JobCache(1)) == cold and len(calls) == 3
    path.write_text("{")
    assert evidence.collect(_URL, job_cache=storage.JobCache(1)) == cold and len(calls) == 4
    attempt["status"] = "in_progress"
    evidence.collect(_URL, job_cache=storage.JobCache(3))
    assert storage.JobCache(3).read(_URL, _COMMIT) is None
    attempt["status"] = "completed"
    for name, junit in [
        ("pytest-root", {"missing": "unavailable"}),
        ("pytest-root", None),
        ("bad\nname", _job(9)["junit"]),
        ("x" * 513, _job(9)["junit"]),
    ]:
        calls.clear()
        job.update(job=name, junit=junit)
        for _ in range(2):
            result = evidence.collect(_URL, job_cache=storage.JobCache(3))
            assert result["jobs"][0]["job"] == name
        assert len(calls) == 2
        assert storage.JobCache(3).read(_URL, _COMMIT) is None


@pytest.mark.usefixtures("_declarations")
def test_atomic_results_exclude_parameters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    job = _job(1)
    job["junit"]["node_ids"] = ["tests/test_app.py::test_app[PRIVATE_MARKER]"]
    storage.JobCache(1).save(_URL, _COMMIT, {"jobs": [job], "aggregation_jobs": []})
    job["junit"]["node_ids"] = ["tests/test_app.py::test_private_marker"]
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
    assert result["jobs"][0]["job_id"] in (1, 2)
    assert "::test_app" not in path.read_text()
    assert storage.JobCache(1).read(_URL, _COMMIT) in expected
    assert storage.JobCache(1).read(_URL, "b" * 40) is None


def test_known_lint_job_needs_no_test_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    job = _job(1)
    del job["junit"]
    job.update(job="python-lint-other (3.15)", steps=["Python 3.15 pytest以外の検査"])
    result = {"jobs": [job], "aggregation_jobs": ["python-lint (3.15)"]}
    storage.JobCache(1).save(_URL, _COMMIT, result)
    assert storage.JobCache(1).read(_URL, _COMMIT) == result


def test_installed_plugin_checks_origin_and_exact_tracked_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "dotfiles"
    repo.mkdir()
    marker = repo / "libexec/update_dotfiles.py"
    marker.parent.mkdir()
    marker.touch()
    monkeypatch.setattr(source.versions, "package_checkout", lambda: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(source, "_dotfiles", source._dotfiles.__wrapped__)
    monkeypatch.setattr(source, "_declarations", source._declarations.__wrapped__)

    def git(*args: str) -> str:
        return source.command.run(args, cwd=repo, text=True, capture_output=True, check=True).stdout.strip()

    git("init", "-q")
    git("remote", "add", "origin", "https://github.com/ak110/dotfiles.git")
    module = repo / "test_app.py"
    module.write_text("def test_app(): pass\n")
    git("add", "test_app.py")
    git("-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture", "commit", "-qm", "fixture")
    commit = git("rev-parse", "HEAD")
    module.write_text("def test_untrusted(): pass\n")
    assert source.verified_node(commit, "test_app.py::test_untrusted", reading=False) is None
    node = "test_app.py::test_app"
    saved = source.verified_node(commit, node, reading=False)
    assert saved and source.verified_node(commit, saved, reading=True) == node
    assert source.verified_node("b" * 40, node, reading=False) is None
    git("remote", "set-url", "origin", "https://github.com/example/other.git")
    assert source.verified_node(commit, node, reading=False) is None


@pytest.mark.usefixtures("_declarations")
def test_mixed_failure_jobs_round_trip() -> None:
    browser, upgrade, windows = map(_job, (1, 2, 3))
    del browser["junit"], upgrade["junit"]
    browser.update(job="browser-e2e (2/4)", steps=["試" * 512])
    upgrade.update(job="update-dotfiles-upgrade (windows)")
    windows.update(job="test-windows (tests)", steps=["Run ./dotfiles/.github/actions/ci-test-windows"])
    result = {"jobs": [browser, upgrade, windows], "aggregation_jobs": ["test-linux"]}
    storage.JobCache(1).save(_URL, _COMMIT, result)
    assert storage.JobCache(1).read(_URL, _COMMIT) == result


@pytest.mark.parametrize("name", ["a\x00b", "a\x7fb", "a\x9fb", "a\nb", "a\u2028b", "a\u2029b", "試" * 513])
@pytest.mark.parametrize("field", ["job", "steps", "aggregation_jobs"])
def test_invalid_name_is_not_cached(name: str, field: str) -> None:
    job = _job(1)
    del job["junit"]
    job["job"] = "python-lint-other (3.15)"
    result = {"jobs": [job], "aggregation_jobs": []}
    if field == "aggregation_jobs":
        result[field] = [name]
    else:
        job[field] = name if field == "job" else [name]
    storage.JobCache(1).save(_URL, _COMMIT, result)
    assert storage.JobCache(1).read(_URL, _COMMIT) is None
