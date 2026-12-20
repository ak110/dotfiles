import io
import json
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import session_ci_failure_evidence as evidence
import session_ci_job_cache as storage

_COMMIT = "a" * 40


def _url(repo: str = "ak110/dotfiles") -> str:
    return f"https://github.com/{repo}/actions/runs/21"


def _job(identifier: int, node: str = "tests/test_app.py::test_app") -> dict[str, Any]:
    return {
        "job": "pytest-root",
        "job_id": identifier,
        "steps": ["pytest"],
        "conclusion": "failure",
        "started_at": "2026-12-16T00:01:00Z",
        "completed_at": "2026-12-16T00:02:00Z",
        "junit": {"artifact_id": 42, "node_ids": [node], "unresolved_node_count": 0},
    }


def _github(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, job: str, artifact: str, node: str = "tests/test_app.py::test_app"
) -> tuple[list[str], dict[str, Any]]:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.xml", f"<testsuite><testcase name='x'><failure>FAILED {node}</failure></testcase></testsuite>")
    data = buffer.getvalue()
    calls: list[str] = []
    state: dict[str, Any] = {"status": "completed", "jobs": "ok", "listing": "ok", "archive": "ok"}
    raw = {
        "id": 9,
        "name": job,
        "head_sha": _COMMIT,
        "conclusion": "failure",
        "started_at": "2026-12-16T00:01:00Z",
        "completed_at": "2026-12-16T00:02:00Z",
        "steps": [{"name": "試験", "conclusion": "failure"}],
    }

    def github(endpoint: str, *, paginate: bool = False) -> object:
        if not paginate:
            return {"status": state["status"], "conclusion": "failure", "id": 21, "head_sha": _COMMIT, "run_attempt": 1}
        calls.append(endpoint)
        if "/jobs?" in endpoint:
            return [{"jobs": [raw], "total_count": 2 if state["jobs"] == "missing-page" else 1}]
        created = "2026-12-16T00:01:30Z"
        item = {"id": 41, "name": artifact, "size_in_bytes": len(data), "expired": False, "created_at": created}
        match state["listing"]:
            case "error":
                raise subprocess.CalledProcessError(1, "gh")
            case "no-pages":
                return []
            case "missing-page":
                return [{"total_count": 101, "artifacts": [item]}]
            case "empty":
                return [{"total_count": 0, "artifacts": []}]
        return [{"total_count": 1, "artifacts": [item]}]

    def download(args: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(args[-1])
        if state["archive"] == "error":
            raise subprocess.CalledProcessError(1, "gh")
        if state["archive"] == "corrupt":
            broken = bytearray(data)
            offset = broken.index(b"report.xml") + len("report.xml")
            broken[offset : offset + 8] = bytes(byte ^ 0xFF for byte in broken[offset : offset + 8])
            return SimpleNamespace(stdout=bytes(broken))
        return SimpleNamespace(stdout=data)

    monkeypatch.setattr(evidence, "_github", github)
    monkeypatch.setattr(evidence.process_tree, "run_with_timeout", download)
    monkeypatch.setattr(evidence, "_hook_configuration", lambda *_: {"hooks": [{"args": ["CONFIG_MARKER"]}]})
    return calls, state


def _no_hooks(*_args: object) -> dict[str, Any]:
    raise ValueError("設定を取得できない")


@pytest.mark.parametrize(
    ("repo", "job", "artifact", "node", "hooks"),
    [
        ("ak110/dotfiles", "browser-e2e (1/3)", "browser-e2e-junit-1-of-3", "serve/page_test.py::test_page", None),
        ("ak110/dotfiles", "update-dotfiles-upgrade (windows)", "", "", None),
        ("ak110/dotfiles", "pytest-root", "pytest-root-junit", "tests/test_app.py::test_app[PRIVATE-1]", None),
        ("ak110/dotfiles", "pytest-root", "pytest-root-junit", "診断のみ", None),
        ("owner/project", "pytest-root", "pytest-root-junit", "tests/test_app.py::test_app", None),
        ("ak110/dotfiles", "pytest-root", "pytest-root-junit", "tests/test_app.py::test_app", _no_hooks),
        (
            "ak110/dotfiles",
            "pytest-root",
            "pytest-root-junit",
            "tests/test_app.py::test_app",
            lambda *_: {"pyfltr": {"missing": "commit時点のpyfltr設定を取得できない"}},
        ),
    ],
)
def test_second_collect_reuses_completed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: str, job: str, artifact: str, node: str, hooks: Any
) -> None:
    calls, _ = _github(monkeypatch, tmp_path, job, artifact, node)
    if hooks:
        monkeypatch.setattr(evidence, "_hook_configuration", hooks)
    cold = evidence.collect(_url(repo), job_cache=storage.JobCache(1))
    fetched = list(calls)
    warm = evidence.collect(_url(repo), job_cache=storage.JobCache(1))
    assert cold == warm and calls == fetched
    assert any("/jobs?" in call for call in calls)
    if "::" in node:
        assert cold["jobs"][0]["junit"]["node_ids"] == [node]
    elif node:
        assert cold["jobs"][0]["junit"]["unresolved_node_count"] == 1 and "missing" in cold["jobs"][0]["junit"]
    (path,) = tmp_path.rglob("*.json")
    saved = path.read_text()
    assert not [marker for marker in ("CONFIG_MARKER", "pre_commit", "FAILED ", "<testsuite") if marker in saved]


def test_complete_empty_artifact_list_is_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, state = _github(monkeypatch, tmp_path, "pytest-root", "pytest-root-junit")
    state["listing"] = "empty"
    cold = evidence.collect(_url(), job_cache=storage.JobCache(1))
    assert cold["jobs"][0]["junit"] == {"missing": "JUnitの成果物が見つからない"}
    fetched = list(calls)
    assert evidence.collect(_url(), job_cache=storage.JobCache(1)) == cold and calls == fetched


@pytest.mark.parametrize(
    ("field", "failure"),
    [("listing", "error"), ("listing", "no-pages"), ("listing", "missing-page"), ("archive", "error"), ("archive", "corrupt")],
)
def test_junit_fetch_failures_are_fetched_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, failure: str
) -> None:
    calls, state = _github(monkeypatch, tmp_path, "pytest-root", "pytest-root-junit")
    state[field] = failure
    reason = "JUnitの成果物一覧を取得できない" if field == "listing" else "JUnitを読み取れない"
    assert evidence.collect(_url(), job_cache=storage.JobCache(1))["jobs"][0]["junit"] == {"missing": reason}
    assert not list(tmp_path.rglob("*.json"))
    state[field] = "ok"
    calls.clear()
    assert evidence.collect(_url(), job_cache=storage.JobCache(1))["jobs"][0]["junit"]["node_ids"]
    assert any("/jobs?" in call for call in calls) and any(call.endswith("/zip") for call in calls)


def test_incomplete_job_list_is_fetched_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, state = _github(monkeypatch, tmp_path, "pytest-root", "pytest-root-junit")
    state["jobs"] = "missing-page"
    assert "missing" in evidence.collect(_url(), job_cache=storage.JobCache(1))
    assert not list(tmp_path.rglob("*.json"))
    state["jobs"] = "ok"
    calls.clear()
    assert evidence.collect(_url(), job_cache=storage.JobCache(1))["jobs"][0]["junit"]["node_ids"]
    assert any("/jobs?" in call for call in calls)


def test_cache_rejects_other_keys_versions_and_shapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, state = _github(monkeypatch, tmp_path, "pytest-root", "pytest-root-junit")

    def jobs_calls() -> int:
        return sum("/jobs?" in call for call in calls)

    cold = evidence.collect(_url(), job_cache=storage.JobCache(1))
    (path,) = tmp_path.rglob("*.json")
    assert "CONFIG_MARKER" not in path.read_text()
    assert evidence.collect(_url(), job_cache=storage.JobCache(2)) == cold and jobs_calls() == 2
    monkeypatch.setattr(storage, "_VERSION", storage._VERSION + 1)
    assert evidence.collect(_url(), job_cache=storage.JobCache(1)) == cold and jobs_calls() == 3
    row = json.loads(path.read_text())
    row["result"]["jobs"][0]["job_id"] = "9"
    path.write_text(json.dumps(row))
    assert evidence.collect(_url(), job_cache=storage.JobCache(1)) == cold and jobs_calls() == 4
    path.write_text("{")
    assert evidence.collect(_url(), job_cache=storage.JobCache(1)) == cold and jobs_calls() == 5
    state["status"] = "in_progress"
    files = {item: item.read_bytes() for item in tmp_path.rglob("*.json")}
    assert evidence.collect(_url(), job_cache=storage.JobCache(1)) == cold and jobs_calls() == 6
    evidence.collect(_url(), job_cache=storage.JobCache(3))
    assert {item: item.read_bytes() for item in tmp_path.rglob("*.json")} == files


def test_null_junit_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    job = _job(1)
    job["junit"] = None
    storage.JobCache(1).save(_url(), _COMMIT, {"jobs": [job], "aggregation_jobs": []})
    assert storage.JobCache(1).read(_url(), _COMMIT) is None


def test_concurrent_saves_keep_one_whole_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)

    def save(number: int) -> None:
        storage.JobCache(1).save(
            _url(), _COMMIT, {"jobs": [_job(number, f"t_test.py::test[{number}]")], "aggregation_jobs": []}
        )

    save(1)
    expected = [{"jobs": [_job(number, f"t_test.py::test[{number}]")], "aggregation_jobs": []} for number in [1, 2]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(save, number) for number in [1, 2]]
        observed = storage.JobCache(1).read(_url(), _COMMIT)
        assert observed is None or observed in expected
        for future in pending:
            future.result()
    assert storage.JobCache(1).read(_url(), _COMMIT) in expected
    assert storage.JobCache(1).read(_url(), "b" * 40) is None


def test_mixed_failure_jobs_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    browser, upgrade, windows = map(_job, (1, 2, 3))
    del browser["junit"], upgrade["junit"]
    browser.update(job="browser-e2e (2/4)", steps=["試" * 512])
    upgrade.update(job="update-dotfiles-upgrade (windows)")
    windows.update(job="test-windows (tests)", steps=["Run ./dotfiles/.github/actions/ci-test-windows"])
    result = {"jobs": [browser, upgrade, windows], "aggregation_jobs": ["test-linux"]}
    storage.JobCache(1).save(_url(), _COMMIT, result)
    assert storage.JobCache(1).read(_url(), _COMMIT) == result


@pytest.mark.parametrize("name", ["a\x00b", "a\x7fb", "a\x9fb", "a\nb", "a\u2028b", "a\u2029b", "試" * 513])
@pytest.mark.parametrize("field", ["job", "steps", "aggregation_jobs"])
def test_invalid_name_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, field: str) -> None:
    monkeypatch.setattr(storage.state_paths, "state_dir", lambda: tmp_path)
    job = _job(1)
    del job["junit"]
    job["job"] = "python-lint-other (3.15)"
    result = {"jobs": [job], "aggregation_jobs": []}
    if field == "aggregation_jobs":
        result[field] = [name]
    else:
        job[field] = name if field == "job" else [name]
    storage.JobCache(1).save(_url(), _COMMIT, result)
    assert storage.JobCache(1).read(_url(), _COMMIT) is None
