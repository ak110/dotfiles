import datetime
import pathlib

import pytest

from agent_toolkit._atk.config_repositories import BranchSettings
from agent_toolkit._atk.wi import readiness
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi

_REPO = "github.com/example/repo"
_NOW = datetime.datetime(2026, 12, 18, tzinfo=datetime.UTC)
_BRANCHES = {_REPO: BranchSettings(("develop", "next"), "develop", {})}


def _add_fields(path: pathlib.Path, fields: str) -> None:
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("\n---\n", f"\n{fields}\n---\n", 1), encoding="utf-8")


def _eligible(notes: pathlib.Path, *, branch: str | None = None) -> readiness.ReadinessResult:
    return readiness.calculate_readiness(notes, _REPO, now=_NOW, branch_settings=_BRANCHES, target_branch=branch)


def test_ready_awi_from_another_branch_pauses_idle_awi(tmp_path: pathlib.Path) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    normal = write_awi(tmp_path, "next.md")
    _add_fields(normal, "target_branch: next")
    write_awi(tmp_path, "other-repo.md", target_repo="github.com/example/other")

    result = _eligible(tmp_path, branch="develop")
    assert result.ready == ()
    assert result.blocked_reasons == {"minor.md": "when-idle"}
    assert result.actionable_count == 0

    normal.unlink()
    assert _eligible(tmp_path, branch="develop").ready == ("minor.md",)


@pytest.mark.parametrize(
    ("state", "fields", "stops"),
    [
        ("inbox", "", True),
        ("inbox", "merge_branch: fix/ready", True),
        ("inbox", "when_idle: true", False),
        ("inbox", "depends_on: [missing.md]", False),
        ("inbox", "cooldown_until: '2026-12-19T00:00:00+00:00'", False),
        ("processing", "merge_branch: fix/observation", False),
        ("hold", "", False),
    ],
)
def test_other_awi_counts_only_when_ready_and_inbox(tmp_path: pathlib.Path, state: str, fields: str, stops: bool) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    other = write_awi(tmp_path, "other.md", state=state)
    if fields:
        _add_fields(other, fields)
    assert (_eligible(tmp_path).blocked_reasons.get("minor.md") == "when-idle") is stops


@pytest.mark.parametrize(("answer", "stops"), [("", False), ("続けてください", True)])
def test_other_uwi_counts_pending_user_post(tmp_path: pathlib.Path, answer: str, stops: bool) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    write_uwi(tmp_path, "question.md", answer=answer)
    assert (_eligible(tmp_path).blocked_reasons.get("minor.md") == "when-idle") is stops


@pytest.mark.parametrize("exception", ["processing", "merge", "unmarked-dependent"])
def test_when_idle_exceptions_are_ready_with_other_work(tmp_path: pathlib.Path, exception: str) -> None:
    state = "processing" if exception == "processing" else "inbox"
    todo = write_awi(tmp_path, "minor.md", state=state)
    _add_fields(todo, "when_idle: true\nmerge_branch: fix/merge" if exception == "merge" else "when_idle: true")
    if exception == "unmarked-dependent":
        write_awi(tmp_path, "dependent.md", state="hold", depends_on=("minor.md",))
    write_awi(tmp_path, "normal.md")
    assert _eligible(tmp_path).ready == ("minor.md", "normal.md")


@pytest.mark.parametrize(("state", "report"), [("processing", False), ("hold", False), ("inbox", True)])
def test_answer_in_processing_hold_or_report_does_not_pause(tmp_path: pathlib.Path, state: str, report: bool) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    write_uwi(tmp_path, "question.md", state=state, answer="確認")
    if report:
        _add_fields(tmp_path / "2026/10/question.md", "question_type: report")
    assert "minor.md" in _eligible(tmp_path).ready


def test_when_idle_preserves_dependency_wait_and_marks_independent_idle_work(tmp_path: pathlib.Path) -> None:
    _add_fields(write_awi(tmp_path, "pending.md"), "when_idle: true")
    _add_fields(write_awi(tmp_path, "minor.md", depends_on=("pending.md",)), "when_idle: true")
    write_awi(tmp_path, "normal.md")
    result = _eligible(tmp_path)
    assert result.ready == ("normal.md",)
    assert result.internal_dependency_waits == ()
    assert result.blocked_reasons == {"minor.md": "when-idle", "pending.md": "when-idle"}


def test_hold_in_other_repo_with_same_local_prerequisite_keeps_local_matching(tmp_path: pathlib.Path) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    write_awi(tmp_path, "normal.md")
    other = "github.com/example/other"
    write_awi(tmp_path, "minor.md", state="hold", target_repo=other, legacy_layout=True)
    write_awi(tmp_path, "other-dep.md", state="hold", target_repo=other, depends_on=("minor.md",))
    assert _eligible(tmp_path).blocked_reasons == {"minor.md": "when-idle"}


def test_transitive_dependency_chain_stays_available_to_normal_work(tmp_path: pathlib.Path) -> None:
    _add_fields(write_awi(tmp_path, "c.md"), "when_idle: true")
    _add_fields(write_awi(tmp_path, "a.md", depends_on=("c.md",)), "when_idle: true")
    write_awi(tmp_path, "b.md", depends_on=("a.md",))
    write_awi(tmp_path, "x.md")
    result = _eligible(tmp_path)
    assert result.ready == ("c.md", "x.md")
    assert result.when_idle_pending == ()
    assert result.internal_dependency_waits == ("a.md", "b.md")
    assert result.internal_prerequisites == (("a.md", ("c.md",)), ("b.md", ("a.md",)))
