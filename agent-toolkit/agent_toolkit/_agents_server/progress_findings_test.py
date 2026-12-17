import datetime
import json
import pathlib
import sys

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_findings
from agent_toolkit._atk.wi import lease, listing
from agent_toolkit._atk.wi.formatters import NewWorkItem
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._testing import git_repository, subprocess_diagnostics
from agent_toolkit._testing.atk_support import _setup_notes, _write_awi_file


def test_classify_new_wis_uses_merge_branch_regardless_of_source() -> None:
    merge_other_source = NewWorkItem("20261206-000000-001.md", "add-awi-by-user", True)
    merge_implement = NewWorkItem("20261206-000000-002.md", "implement", True)
    regular_implement = NewWorkItem("20261206-000000-003.md", "implement", False)
    regular_other = NewWorkItem("20261206-000000-004.md", "session-review", False)
    tracked = NewWorkItem("20261206-000000-005.md", "process-loop", True, "processing")

    pending, regular, tracked_rows = progress_findings.classify_new_wis(
        [merge_other_source, merge_implement, regular_implement, regular_other, tracked]
    )

    assert pending == [merge_other_source, merge_implement]
    assert regular == [regular_implement, regular_other]
    assert tracked_rows == [tracked]


@pytest.mark.usefixtures("own_process_tree")
def test_queue_diagnostics_show_only_due_items(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "example.test/team/sandbox"
    checkout = git_repository.init_repository(tmp_path / "sandbox", origin=f"https://{repo}.git")
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({repo: {"edit": "allow", "path": str(checkout), "process_loop": True}})
    )
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("AI_AGENT", "1")
    now = datetime.datetime.now(datetime.UTC)
    future = (now + datetime.timedelta(days=1)).isoformat()
    past = (now - datetime.timedelta(days=1)).isoformat()
    cooling, scheduled, due = (f"20261210-00000{n}-001.md" for n in (1, 2, 3))
    for name, deadline in ((cooling, None), (scheduled, future), (due, past)):
        owner = lease.Owner("abcd" * 4, "other-host", lease.Kind.DELEGATE, name, None, now - datetime.timedelta(days=2))
        metadata = {"type": "awi", "state": "processing", "target_repo": repo, lease.KEY: owner.to_frontmatter()}
        body = "# WI\n"
        if deadline is None:
            metadata["cooldown_until"] = future
        else:
            body += (
                "\n## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る\n"
                f"- 観測できる最も早い時刻: 不明\n- 確認期限: {deadline}\n"
            )
        path = _write_awi_file(notes, name, target_repo=repo)
        path.write_text(serialize_frontmatter(metadata, body), encoding="utf-8")
    git_repository.commit_all(notes, "fixture")
    result = subprocess_diagnostics.run_with_timeout_diagnostics(
        [sys.executable, "-m", "agent_toolkit.atk", "status"],
        capture_output=True,
        timeout=30,
        encoding="utf-8",
        cwd=checkout,
        check=True,
    )
    status = json.loads(result.stdout)
    assert status["repositories"][0]["cooldown"] == 1
    assert [item["wi"] for item in status["attention"] if item["kind"] == "processing_long"] == [due]
    assert [item["wi"] for item in status["unconfirmed"] if item["source"] == "observation"] == [due]
    assert [(item["wi"], item["reason"]) for item in status["attention"] if item["kind"] == "observation_deadline"] == [
        (due, "expired")
    ]

    snapshot = listing.status_snapshot(notes, None, pull=False)
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: progress_evidence.Assignments(complete=True))
    categories, *_ = progress_findings.collect_progress_findings("fixture", snapshot, now.timestamp(), {})
    unknown = categories["unconfirmed"].items
    assert any(due in item for item in unknown)
    assert all(scheduled not in item for item in unknown)


@pytest.mark.parametrize(
    ("free", "unknown", "expected"),
    [
        (8, 0, 8),
        (12, 3, 12),
        (7, 0, 0),
        (1, 0, 0),
        (0, 0, 0),
        (7, 1, None),
        (0, 8, None),
        (3, 4, 0),
    ],
)
def test_new_lane_wis_needs_the_minimum_batch_while_lanes_run(free: int, unknown: int, expected: int | None) -> None:
    """稼働中のレーンがある時は、8件に満たない未割当WIで新しいレーンを促さない。  pyfltr: allow-comment"""
    names = tuple(f"20261218-000000-{n:03d}.md" for n in range(free))

    result = progress_findings.new_lane_wis(names, unknown)

    assert result == (None if expected is None else names[:expected])
