import json
import pathlib
import subprocess
import typing

import ci_annotations
import ci_candidate
import ci_failure_details
import pytest
from agent_toolkit import wait_ci
from agent_toolkit._testing.git_repository import init_repository

_REPOSITORY = "example/dotfiles"
_PREVIOUS = "a" * 40
_EXIT = {
    "path": ".github",
    "start_line": 9,
    "annotation_level": "failure",
    "title": "",
    "message": "Process completed with exit code 1.",
}


def _annotation(title: str, message: str, **location: object) -> dict[str, typing.Any]:
    return {"path": ".github", "start_line": 1, "annotation_level": "failure", "title": title, "message": message, **location}


def _failed_test(name: str) -> dict[str, typing.Any]:
    return _annotation(f"pytest failure: {name}", f"{name}\nassert False")


class _GitHub:
    """`gh api`の応答。値が例外なら送出する。 pyfltr: allow-comment(外部制約)"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.annotations: dict[int, list[dict[str, typing.Any]] | Exception] = {}
        self.logs: dict[int, bytes | Exception] = {}
        self.fetched_logs: list[int] = []
        monkeypatch.setattr(ci_failure_details.wait_ci_failed_tests, "fetch_with_gh", self._fetch)

    def _fetch(self, command: typing.Sequence[str], _timeout: float) -> bytes:
        parts = command[2].split("/")
        job_id = int(parts[-2])
        if parts[-1].startswith("annotations"):
            found: object = self.annotations.get(job_id, [_EXIT])
        else:
            self.fetched_logs.append(job_id)
            found = self.logs[job_id]
        if isinstance(found, Exception):
            raise found
        return found if isinstance(found, bytes) else json.dumps(found).encode()


@pytest.fixture(name="github")
def _github(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    monkeypatch.chdir(init_repository(tmp_path / "repo", commit_message="候補"))
    return _GitHub(monkeypatch)


def _previous_run(monkeypatch: pytest.MonkeyPatch, *job_ids: int) -> None:
    jobs = [{"databaseId": job_id, "name": f"job-{job_id}", "conclusion": "failure"} for job_id in job_ids]
    monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [{"databaseId": 7, "url": "https://example.org/7"}])
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda *_args: {"jobs": jobs})


def _check() -> int:
    return ci_candidate._check_previous_failures(_REPOSITORY, "b" * 40)


def test_annotated_failures_are_shown_without_fetching_the_log(
    github: _GitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _previous_run(monkeypatch, 101)
    ci_candidate._record_pending_run(ci_candidate.LANE_PREFIX, _PREVIOUS)
    github.annotations[101] = [
        _failed_test("a_test::test_a"),
        _annotation("ruff: E501", "Line too long", path="a.py", start_line=3),
        _EXIT,
        {**_annotation("警告", "warned"), "annotation_level": "warning"},
    ]
    assert _check() == wait_ci.EXIT_CI_FAILED
    shown = capsys.readouterr().out
    assert "a_test::test_a: assert False" in shown and "a.py:3: ruff: E501: Line too long" in shown
    assert "actions/jobs/101/logs" in shown
    assert "Process completed" not in shown and "warned" not in shown and "ほかにも" not in shown
    assert github.fetched_logs == []
    assert _check() == 0


def test_truncated_annotations_say_that_more_tests_may_have_failed(
    github: _GitHub, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = "".join(f'<testcase classname="a_test" name="test_{n}"><failure message="x"/></testcase>' for n in range(12))
    messages = [line.partition("::error ")[2].partition("::")[2] for line in ci_annotations.from_junit(f"<s>{cases}</s>")]
    github.annotations[101] = [_annotation("pytest", message.replace("%0A", "\n")) for message in messages]
    assert ci_failure_details.show_and_list_described(
        _REPOSITORY, tmp_path, [{"databaseId": 101, "conclusion": "failure"}]
    ) == {101}
    shown = capsys.readouterr().out
    assert "12件の試験が失敗した" in shown and "a_test::test_8" in shown and "a_test::test_9" not in shown
    assert "ほかにも失敗がありうる" in shown


@pytest.mark.parametrize("kind", ["none", "unreadable", "no-record", "query-failed"])
def test_job_without_useful_annotations_is_described_from_its_log(
    github: _GitHub, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    result = tmp_path / "result.xml"
    if kind == "query-failed":
        github.annotations[101] = OSError("HTTP 502")
    elif kind != "none":
        result.write_text("<s/>" if kind == "no-record" else "<s", encoding="utf-8")
        ci_annotations.main(["junit", str(result)])
        github.annotations[101] = [_annotation("junit", capsys.readouterr().out.strip().rpartition("::")[2]), _EXIT]
    github.logs[101] = b"FAILED a_test.py::test_a - assert False\n"
    assert ci_failure_details.show_and_list_described(
        _REPOSITORY, tmp_path, [{"databaseId": 101, "conclusion": "failure"}]
    ) == {101}
    assert "失敗した試験: a_test.py::test_a" in capsys.readouterr().out


def test_undescribed_failure_is_shown_again_until_its_content_is_known(
    github: _GitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _previous_run(monkeypatch, 101, 102)
    ci_candidate._record_pending_run(ci_candidate.LANE_PREFIX, _PREVIOUS)
    github.annotations[101] = [_failed_test("a_test::test_a")]
    github.logs[102] = subprocess.TimeoutExpired("gh", 180)
    assert _check() == wait_ci.EXIT_CI_FAILED
    assert "job-101" in capsys.readouterr().out
    assert _check() == wait_ci.EXIT_CI_FAILED
    shown = capsys.readouterr().out
    log = ci_candidate._logs_dir(ci_candidate.LANE_PREFIX, _PREVIOUS) / "job-102.log"
    assert "job-101" not in shown and "job-102" in shown and str(log) in shown

    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("依存の取得に失敗した", encoding="utf-8")
    assert _check() == wait_ci.EXIT_CI_FAILED
    assert _check() == 0


def test_failure_whose_log_was_not_saved_while_waiting_is_shown_by_the_next_submission(
    github: _GitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _previous_run(monkeypatch, 101)
    ci_candidate._record_last_failure(_REPOSITORY, ci_candidate.LANE_PREFIX, _PREVIOUS)
    github.annotations[101] = [_failed_test("a_test::test_a")]
    assert _check() == wait_ci.EXIT_CI_FAILED
    assert "a_test::test_a" in capsys.readouterr().out
    assert _check() == 0


def test_undescribed_failure_after_a_rerun_is_shown_by_the_next_submission(
    github: _GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = {"attempt": 2, "status": "completed", "conclusion": "failure", "url": "https://example.org/7"}
    jobs = [{"databaseId": job_id, "name": f"job-{job_id}", "conclusion": "failure"} for job_id in (101, 102)]
    _previous_run(monkeypatch, 101, 102)
    monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [{"databaseId": 7, **run}])
    monkeypatch.setattr(ci_candidate, "_settled", lambda *_args: {**run, "jobs": jobs})
    marker = ci_candidate._baseline(ci_candidate.LANE_PREFIX, _PREVIOUS).with_suffix(".rerun.json")
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"run": 7, "attempt": 2}), encoding="utf-8")
    github.annotations[101] = [_failed_test("a_test::test_a")]
    github.logs[102] = OSError("HTTP 502")
    code = ci_candidate._rerun_failed(_REPOSITORY, ci_candidate.LANE_PREFIX, _PREVIOUS, 60, record_failure=True)
    assert code == wait_ci.EXIT_CI_FAILED
    record = json.loads(ci_candidate._last_failure_path(ci_candidate.LANE_PREFIX).read_text(encoding="utf-8"))
    assert record["shown_job_ids"] == [101]
