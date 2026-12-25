import datetime
import json
import os
import pathlib
import sys

import pytest

from agent_toolkit._agents_server import progress_findings
from agent_toolkit._atk import place
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.formatters import NewWorkItem
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._common.process_identity import ProcessIdentity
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
    cooling, due = (f"20261210-00000{n}-001.md" for n in (1, 2))
    for name in (cooling, due):
        here = place.current()
        owner = lease.Owner(
            "abcd" * 4,
            here.host,
            lease.Kind.CONVERSATION,
            name,
            ProcessIdentity.of(os.getpid()),
            now - datetime.timedelta(days=2),
            here.user,
            here.system,
        )
        metadata = {"type": "awi", "state": "processing", "target_repo": repo, lease.KEY: owner.to_frontmatter()}
        if name == cooling:
            metadata["cooldown_until"] = future
        path = _write_awi_file(notes, name, target_repo=repo)
        path.write_text(serialize_frontmatter(metadata, "# WI\n"), encoding="utf-8")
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
