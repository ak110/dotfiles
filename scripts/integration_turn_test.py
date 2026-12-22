"""統合へ進んだレーンが、1本ずつ、最新の統合先でCI全体を通すことを、実Gitの作業ツリーで確かめる。  pyfltr: allow-comment"""

import dataclasses
import json
import os
import pathlib
import subprocess
import time

import ci_candidate
import integration_turn
import pytest
from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._testing.git_repository import commit_all, git_output, init_bare_repository, init_repository, run_git
from agent_toolkit._testing.isolation import TEST_GIT_ENVIRONMENT_NAME

_TIMEOUT = ci_candidate.wait_ci.EXIT_TIMEOUT
_FAILED = ci_candidate.wait_ci.EXIT_CI_FAILED


@dataclasses.dataclass
class _Place:
    repo: pathlib.Path
    monkeypatch: pytest.MonkeyPatch
    working: set[str]
    results: list[int]
    runs: list[str] = dataclasses.field(default_factory=list)

    def lane(self, name: str, path: str) -> pathlib.Path:
        tree = self.repo.parent / name
        run_git(self.repo, "worktree", "add", "-b", name, str(tree), "develop")
        record = lane_records.lanes_root() / "place" / f"{name}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        content = {"lane": name, "worktree": str(tree), "base_branch": "develop", "lane_started_at": "2026-12-22"}
        record.write_text(json.dumps(content), encoding="utf-8")
        self.working.add(name)
        self.commit(tree, path)
        return tree

    def commit(self, tree: pathlib.Path, path: str, text: str = "1\n") -> None:
        (tree / path).write_text(text, encoding="utf-8")
        commit_all(tree, path)

    def verify(self, tree: pathlib.Path) -> int:
        self.monkeypatch.chdir(tree)
        return ci_candidate.main(["--timeout", "0"])

    def integrate(self, tree: pathlib.Path) -> None:
        run_git(self.repo, "merge", "--ff-only", git_output(tree, "rev-parse", "HEAD"))

    def take_in(self, tree: pathlib.Path) -> None:
        run_git(tree, "merge", "--no-edit", "develop")

    def history(self) -> list[tuple[str, str]]:
        path = self.repo / ".git" / "dotfiles-verification-records" / "integration-turns.json"
        rows = json.loads(path.read_text(encoding="utf-8"))["develop"]["history"]
        return [(pathlib.Path(row["record"]).stem, row["reason"]) for row in rows]


@pytest.fixture(name="place")
def _place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Place:
    # このスクリプトは統合する場所だけで動くため、配布物の対応の下限のGitではなく、環境のGitで試す。  pyfltr: allow-comment
    if os.environ.get(TEST_GIT_ENVIRONMENT_NAME):
        monkeypatch.setenv("PATH", os.environ["PATH"].partition(os.pathsep)[2])
    origin = init_bare_repository(tmp_path / "origin")
    repo = init_repository(tmp_path / "repo", initial_branch="develop", origin=str(origin), commit_message="初期状態")
    place = _Place(repo, monkeypatch, set(), [])

    def wait(argv: list[str]) -> int:
        if argv[0] == "--write-baseline":
            return 0
        place.runs.append(git_output(pathlib.Path.cwd(), "rev-parse", "--abbrev-ref", "HEAD"))
        return place.results.pop(0) if place.results else 0

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda *_args: None)
    monkeypatch.setattr(ci_candidate.git_remote, "resolve_repo_identifier", lambda _path: None)
    monkeypatch.setattr(integration_turn, "recorded_processes", lambda _ticket: ())
    monkeypatch.setattr(integration_turn.lane_workers, "is_working", lambda lane: lane.record_path.stem in place.working)
    return place


def test_second_lane_starts_ci_after_the_first_is_integrated(place: _Place, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    assert place.verify(first) == 0
    assert place.verify(second) == _TIMEOUT
    assert "前に1レーン" in capsys.readouterr().out
    assert place.runs == ["lane-01"]
    place.integrate(first)
    assert place.verify(second) == _TIMEOUT
    assert "取り込み" in capsys.readouterr().out
    assert place.runs == ["lane-01"]
    place.take_in(second)
    assert place.verify(second) == 0
    place.integrate(second)
    # どちらも1回のCIで統合先へ入る。  pyfltr: allow-comment
    assert place.runs == ["lane-01", "lane-02"]


def test_ended_worker_hands_the_turn_to_the_next_lane(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    assert place.verify(first) == 0
    assert place.verify(second) == _TIMEOUT
    place.working.remove("lane-01")
    assert place.verify(second) == 0
    assert place.history() == [("lane-01", "担当の終了")]


def test_failed_ci_returns_the_turn_and_the_fix_queues_again(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    place.results = [_FAILED]
    assert place.verify(first) == _FAILED
    assert place.verify(second) == 0
    place.commit(first, "a.py", "2\n")
    assert place.verify(first) == _TIMEOUT
    assert place.runs == ["lane-01", "lane-02"]


def test_fix_after_success_returns_the_turn_and_queues_again(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    assert place.verify(first) == 0
    place.commit(first, "a.py", "2\n")
    assert place.verify(second) == 0
    assert place.history() == [("lane-01", "候補の直し")]
    assert place.verify(first) == _TIMEOUT
    place.integrate(second)
    place.take_in(first)
    assert place.verify(first) == 0
    assert place.runs == ["lane-01", "lane-02", "lane-01"]


@pytest.mark.parametrize(("fixed", "result"), [(None, _TIMEOUT), (".claude/skills/example/SKILL.md", _TIMEOUT), ("a.py", 0)])
def test_only_a_fix_after_taking_in_the_target_returns_the_turn(place: _Place, fixed: str | None, result: int) -> None:
    first, second, other = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py"), place.lane("lane-03", "README.md")
    place.integrate(other)
    assert place.verify(first) == _TIMEOUT
    place.take_in(first)
    place.take_in(second)
    if fixed is not None:
        (first / fixed).parent.mkdir(parents=True, exist_ok=True)
        place.commit(first, fixed, "2\n")
    assert place.verify(second) == result


@pytest.mark.parametrize(
    ("mine", "theirs", "resolved", "result"),
    [
        ("mine\n2\n3\n", "theirs\n2\n3\n", "both\n2\n3\n", 0),
        ("mine\n2\n3\n", "theirs\n2\n3\n", "mine\n2\n3\n", 0),
        ("mine\n2\n3\n", "theirs\n2\n3\n", "theirs\n2\n3\n", 0),
        ("mine\n2\n3\n", "1\n2\ntheirs\n", None, _TIMEOUT),
    ],
    ids=["both", "ours", "theirs", "clean"],
)
def test_only_a_resolved_conflict_returns_the_turn(
    place: _Place, mine: str, theirs: str, resolved: str | None, result: int
) -> None:
    place.commit(place.repo, "shared.py", "1\n2\n3\n")
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    place.commit(first, "shared.py", mine)
    place.commit(place.repo, "shared.py", theirs)
    assert place.verify(first) == _TIMEOUT
    if resolved is None:
        place.take_in(first)
    else:
        with pytest.raises(subprocess.CalledProcessError):
            place.take_in(first)
        place.commit(first, "shared.py", resolved)
    place.take_in(second)
    assert place.verify(second) == result


def test_blocked_report_returns_the_turn(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    assert place.verify(first) == 0
    reports = lane_report.reports_directory(lane_records.lanes_root() / "place" / "lane-01.json")
    reports.mkdir()
    (reports / f"lane-01-{time.time_ns()}-blocked.json").touch()
    assert place.verify(second) == 0
    assert place.history() == [("lane-01", "blocked")]


def test_interrupted_ci_keeps_the_turn(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "b.py")
    place.results = [_TIMEOUT]
    assert place.verify(first) == _TIMEOUT
    assert place.verify(second) == _TIMEOUT
    assert place.verify(first) == 0


def test_document_change_does_not_queue_or_repeat_the_ci_of_the_holder(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "README.md")
    assert place.verify(first) == 0
    assert place.verify(second) == 0
    place.integrate(second)
    place.take_in(first)
    assert place.verify(first) == 0
    assert place.runs == ["lane-01"]


def test_lane_that_hands_over_to_another_place_runs_no_candidate_ci(place: _Place) -> None:
    tree = place.lane("lane-01", "a.py")
    place.monkeypatch.setattr(ci_candidate.git_remote, "resolve_repo_identifier", lambda _path: "github.com/example/repo")
    place.monkeypatch.setattr(ci_candidate.publisher_gate, "can_publish", lambda _repo: False)
    assert place.verify(tree) == 0
    assert place.runs == []


def test_change_that_only_ci_can_check_runs_before_the_review_without_a_turn(place: _Place) -> None:
    first, second = place.lane("lane-01", "a.py"), place.lane("lane-02", "setup.ps1")
    assert place.verify(first) == 0
    place.monkeypatch.chdir(second)
    assert ci_candidate.main(["--required-only", git_output(place.repo, "rev-parse", "develop")]) == 0
    assert place.runs == ["lane-01", "lane-02"]
