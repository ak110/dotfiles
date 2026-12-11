"""通常の統合の入口で合成候補の未公開コミットを検査する。pyfltr: allow-comment"""

import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, allow_lanes

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_check_only_rejects_message_violations_from_composed_candidate(tmp_path, monkeypatch, capsys):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    source = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    remote = git_repository.init_bare_repository(tmp_path / "public.git")
    git_repository.run_git(repo, "remote", "add", "publication", str(remote))
    git_repository.run_git(repo, "push", "-u", "publication", "main")
    allow_lanes(monkeypatch, 3)
    code, candidate, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    tree = pathlib.Path(candidate["worktree"])
    stamp = "Co-Authored-By: テスト用モデル <noreply@example.com>"
    first = git_repository.commit_all(tree, f"fix: 付帯成果\n\n本文に 20261023-000000-008.md を記す。\n\n{stamp}")
    second = git_repository.commit_all(
        tree, f"fix: 別の付帯成果\n\nWI: 20261023-000000-007.md\n\n末尾より前に識別子がある。\n\n{stamp}"
    )
    git_repository.commit_all(source, f"fix: 代表の成果\n\nWI: 20261023-000000-001.md\n{stamp}")
    git_repository.run_git(source, "merge", "--no-edit", second)
    head = git_repository.git_output(source, "rev-parse", "HEAD")
    manifest = _write_empty_finalization_manifest(tmp_path)
    args = _integration_args(record, repo, manifest, head)
    code, _, stderr = _invoke(capsys, *args, "--check-only")
    assert code != 0
    assert first[:12] in stderr and second[:12] in stderr
    assert "書式に誤り" in stderr and "trailer`として読まれない" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base

    plugin = pathlib.Path(__file__).resolve().parents[2]
    hook = plugin / "agent_toolkit/_hooks/git_commit_msg.py"
    refs = f"HEAD {head} refs/heads/main {base}\n"
    pushed = subprocess.run(
        [sys.executable, str(hook), str(tmp_path / "hooks"), "pre-push", str(source), "publication", str(remote)],
        input=refs,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
        env={**os.environ, "PYTHONPATH": str(plugin), "CODEX_THREAD_ID": "test"},
    )
    assert pushed.returncode == 1, pushed.stderr
    push_output = pushed.stderr
    notes = [line for line in stderr.splitlines() if line.startswith("- ")]
    assert len(notes) == 2
    assert notes == [line for line in push_output.splitlines() if line.startswith("- ")]
    code, outcome, stderr = _invoke(capsys, *args, "--check-only", "--no-merge")
    assert code == 0, stderr
    assert outcome["publication_commit_format"]["status"] == "not_applicable"

    git_repository.run_git(repo, "update-ref", "refs/remotes/publication/main", second)
    code, outcome, stderr = _invoke(capsys, *args, "--check-only")
    assert code == 0, stderr
    assert outcome["publication_commit_format"] == {
        "status": "passed",
        "tracking_ref": "refs/remotes/publication/main",
        "base": second,
        "candidate": head,
    }
