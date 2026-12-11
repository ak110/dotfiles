"""通常の統合の入口で合成候補の未公開コミットを検査する。pyfltr: allow-comment"""

import json
import os
import pathlib
import subprocess
import sys

import pytest
import yaml

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, allow_lanes

pytestmark = pytest.mark.usefixtures("own_process_tree")

_FIRST_WI = "20261023-000000-001.md"
_SECOND_WI = "20261023-000000-002.md"
_STAMP = "Co-Authored-By: テスト用モデル <noreply@example.com>"


def _configure_publication(repo, tmp_path):
    remote = git_repository.init_bare_repository(tmp_path / "public.git")
    git_repository.run_git(repo, "remote", "add", "publication", str(remote))
    git_repository.run_git(repo, "push", "-u", "publication", "main")
    return remote


def _both_adoptions(selected, manifest):
    selection = yaml.safe_load(selected.read_text(encoding="utf-8"))
    row = selection["選定"][0]
    selection["選定"].append({**row, "WI": _SECOND_WI})
    selected.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    original = next((selected.parent / "notes").rglob(_FIRST_WI))
    original.with_name(_SECOND_WI).write_bytes(original.read_bytes())
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["wis"] = [{"name": wi, "commands": [["atk", "wi", "adopt", wi]]} for wi in (_FIRST_WI, _SECOND_WI)]
    manifest.write_text(json.dumps(data), encoding="utf-8")


def test_check_only_rejects_message_violations_from_composed_candidate(tmp_path, monkeypatch, capsys):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    source = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    remote = _configure_publication(repo, tmp_path)
    allow_lanes(monkeypatch, 3)
    code, candidate, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    tree = pathlib.Path(candidate["worktree"])
    first = git_repository.commit_all(
        tree, f"fix: 付帯成果\n\n本文に 20261023-000000-008.md を記す。\n\nWI: {_SECOND_WI}\n{_STAMP}"
    )
    second = git_repository.commit_all(
        tree, f"fix: 別の付帯成果\n\nWI: 20261023-000000-007.md\n\n末尾より前に識別子がある。\n\n{_STAMP}"
    )
    without_trailer = git_repository.commit_all(source, f"fix: 別の成果\n\n{_STAMP}")
    manifest = _write_empty_finalization_manifest(tmp_path)
    _both_adoptions(selected, manifest)
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, without_trailer), "--check-only")
    assert code == 2 and "WI: trailerが無い" in stderr and _FIRST_WI in stderr and _SECOND_WI in stderr

    git_repository.commit_all(source, f"fix: 代表の成果\n\nWI: {_FIRST_WI}\n{_STAMP}")
    git_repository.run_git(source, "merge", "--no-edit", second)
    head = git_repository.git_output(source, "rev-parse", "HEAD")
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


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("upstream_status", ["valid", "bad", "unknown-base"])
def test_recomposed_candidate_checks_publication_before_verification(tmp_path, monkeypatch, capsys, auto, upstream_status):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    tree = pathlib.Path(record["worktree"])
    _configure_publication(repo, tmp_path)
    reviewed = git_repository.commit_all(tree, f"fix: 検収済み\n\n{_STAMP}")
    manifest = _write_empty_finalization_manifest(tmp_path)
    marker = tmp_path / "started"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["verification"] = [[sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    args = _integration_args(record, repo, manifest, reviewed)
    assert _invoke(capsys, *args, "--check-only")[1]["publication_commit_format"]["status"] == "passed"
    message = "fix: 不正\n空行なし" if upstream_status == "bad" else "fix: 先行成果\n"
    upstream = git_repository.commit_all(repo, f"{message}\n\n{_STAMP}")
    if upstream_status == "unknown-base":
        git_repository.run_git(repo, "branch", "--unset-upstream", "main")
    flags = ["--run-verification"] if auto else []
    code, outcome, stderr = _invoke(capsys, *args, *flags)
    if upstream_status == "bad":
        assert code == 2 and upstream[:12] in stderr and "書式に誤りがある" in stderr
        assert not marker.exists()
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream
    else:
        assert code == (0 if auto else 1), stderr
        assert outcome["new_head"] == git_repository.git_output(tree, "rev-parse", "HEAD")
        assert outcome["publication_commit_format"]["status"] == ("passed" if upstream_status == "valid" else "unverified")
        assert marker.exists() is auto
