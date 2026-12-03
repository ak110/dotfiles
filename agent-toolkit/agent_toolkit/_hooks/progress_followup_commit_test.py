import json
import pathlib
import subprocess
import sys
import time

import pytest

from agent_toolkit._atk.wi import listing, progress_source, snapshot
from agent_toolkit._common import session_state
from agent_toolkit._hooks import progress_self_check, rules_context
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file

_REPO = "github.com/example/foo"
_SESSION = "isolated-progress"
_FIRST = "20261203-050000-001.md"
_SECOND = "20261203-050000-002.md"
_QUESTION = "20261203-050000-003.md"


@pytest.fixture
def progress_notes(tmp_path, monkeypatch):
    repo = git_repository.init_repository(tmp_path / "code", origin=f"https://{_REPO}.git", commit_message="隔離したソース")
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main", commit_message="空のキュー")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: {"path": str(repo), "process_loop": True, "edit": "allow"}})
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", _SESSION)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    baseline = tmp_path / "start.json"
    source = {
        "repo": _REPO,
        "branch": None,
        "path": str(baseline),
        "notes": str(notes),
        "digest": snapshot.save(baseline, ()),
    }
    assert session_state.update_state(_SESSION, lambda state: {**state, "process_loop_progress_snapshots": {_REPO: source}})
    return notes, baseline


def _cli(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", *argv],
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=15,
    )


def _detail(*args: str) -> str:
    result = _cli("run-script", "progress-check-detail", "--", "--session-id", _SESSION, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_progress_cli_and_hook_read_committed_state_while_separate_process_holds_lock(
    progress_notes, tmp_path, monkeypatch, capsys
):
    notes, _ = progress_notes
    _write_awi_file(notes, _FIRST)
    _write_uwi_file(notes, _QUESTION, answer="案Aを採用する。")
    revision = git_repository.commit_all(notes, f"chore: add {_FIRST}")
    # 共有ロックの保持者が書いた未確定の本文は、候補にも件数にも入れない。  # pyfltr: allow-comment
    _write_awi_file(notes, _SECOND)
    ready = tmp_path / "lock-ready"
    lock = (
        "from pathlib import Path\n"
        "import sys\n"
        "from agent_toolkit._atk.wi.sync import repo_lock\n"
        "with repo_lock(Path(sys.argv[1]), timeout=1):\n"
        "    Path(sys.argv[2]).touch()\n"
        "    sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", lock, str(notes), str(ready)], stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as holder:
        try:
            deadline = time.monotonic() + 8
            while not ready.exists() and holder.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists() and holder.poll() is None
            data = json.loads(_detail("--json"))
            assert data["snapshot"]["revision"] == revision
            assert data["new_wi"]["count"] == 1 and _FIRST in data["new_wi"]["items"][0]
            assert _SECOND not in str(data)
            point, answered = progress_self_check._new_wi_text(  # pylint: disable=protected-access
                _SESSION, _SESSION, time.time(), {}
            )
            assert revision in point and "同期先の最新版かは未確認" in point
            assert all(label in point for label in ("adopted ", "統合済み（観測待ち）", "新規", "処理可能の残り", "律速の観測"))
            assert _QUESTION in answered
            assert _QUESTION in {row.filename for row in listing.progress_new_wis(_SESSION) or () if row.answered_inbox}
            monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
            assert (
                rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": _SESSION}))
                == 0
            )
            assert _QUESTION in capsys.readouterr().out
            assert holder.poll() is None
        finally:
            _, err = holder.communicate(timeout=5)
            assert holder.returncode == 0, err
    assert json.loads(_detail("--json")) == data
    git_repository.commit_all(notes, f"chore: add {_SECOND}")
    assert json.loads(_detail("--json"))["new_wi"]["count"] == 2


def test_pin_survives_new_commit_between_revision_resolution_and_enumeration(progress_notes, monkeypatch):
    notes, _ = progress_notes
    original = progress_source._entry_objects  # pylint: disable=protected-access
    path = _write_awi_file(notes, _FIRST)
    first = git_repository.commit_all(notes, "初回")
    subsequent = None

    def advance(root: pathlib.Path, revision: str):
        nonlocal subsequent
        if subsequent is None:
            path.unlink()
            _write_awi_file(notes, _SECOND)
            subsequent = git_repository.commit_all(notes, "更新")
        return original(root, revision)

    monkeypatch.setattr(progress_source, "_entry_objects", advance)
    current = listing.progress_wi_snapshot(_SESSION, include_current=True)
    assert current is not None and current.revision == first and [row.filename for row in current.new_wis or ()] == [_FIRST]
    next_read = listing.progress_wi_snapshot(_SESSION, include_current=True)
    assert next_read is not None and next_read.revision == subsequent
    assert [row.filename for row in next_read.new_wis or ()] == [_SECOND]


def test_progress_distinguishes_zero_and_unavailable_snapshots(progress_notes):
    notes, baseline = progress_notes
    zero = json.loads(_detail("--json", "--category", "new_wi"))
    assert zero["new_wi"]["count"] == 0
    assert "（0件）" in _detail("--category", "new_wi")
    baseline.unlink()
    missing = json.loads(_detail("--json"))
    assert missing["new_wi"]["count"] is None and "開始時集合を読めない" in str(missing["new_wi"]["unconfirmed"])
    outside_branch = git_repository.git_output(notes, "rev-parse", "HEAD")
    git_repository.run_git(notes, "checkout", "--detach", outside_branch)
    assert "確定版を読めない" in _detail("--category", "new_wi")
    unavailable = json.loads(_detail("--json"))
    assert unavailable["snapshot"]["revision"] is None and unavailable["new_wi"]["count"] is None
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == outside_branch


def test_progress_preserves_independent_counts_until_claim_is_recorded(progress_notes):
    notes, _ = progress_notes
    first = _write_awi_file(notes, _FIRST, source="implement")
    first.write_text(
        first.read_text(encoding="utf-8").replace("state: inbox", "state: inbox\nmerge_branch: feature/git"), encoding="utf-8"
    )
    _write_awi_file(notes, _SECOND)
    git_repository.commit_all(notes, "着手前")
    claim = "1" * 32
    first.write_text(first.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, f"chore: start processing 1 entry\n\nWI-Claim: {claim}")
    gap = json.loads(_detail("--json"))
    assert gap["pending_merge"]["count"] is None and gap["tracked_merge"]["count"] is None
    assert gap["new_wi"]["count"] == 1 and _SECOND in gap["new_wi"]["items"][0]
    assert "着手記録を照合できない" in _detail("--category", "tracked_merge")
    snapshot.remember_processing_started(notes, [_FIRST], claim)
    recorded = json.loads(_detail("--json"))
    assert recorded["tracked_merge"]["count"] == 1 and _FIRST in recorded["tracked_merge"]["items"][0]
    assert recorded["pending_merge"]["count"] == 0


def test_progress_preserves_claim_through_observation_but_not_a_different_claim(progress_notes, tmp_path, monkeypatch):
    notes, _ = progress_notes
    first = _write_awi_file(notes, _FIRST, source="implement")
    first.write_text(
        first.read_text(encoding="utf-8").replace("state: inbox", "state: inbox\nmerge_branch: feature/git"), encoding="utf-8"
    )
    git_repository.commit_all(notes, "着手前")
    started = _cli("wi", "start-processing", _FIRST, "--target-repo", _REPO)
    assert started.returncode == 0, started.stderr
    details = tmp_path / "observation.md"
    details.write_text("- 観測内容: 記録だけを追記する。\n", encoding="utf-8")
    observed = _cli("wi", "record-observation", _FIRST, "needs-verify", "--body-file", str(details), "--target-repo", _REPO)
    assert observed.returncode == 0, observed.stderr

    data = json.loads(_detail("--json"))
    assert data["pending_merge"]["count"] == 0
    assert data["tracked_merge"]["count"] == 1 and _FIRST in data["tracked_merge"]["items"][0]
    detail = _detail("--category", "tracked_merge")
    assert "（1件）" in detail and _FIRST in detail
    point, _ = progress_self_check._new_wi_text(_SESSION, _SESSION, time.time(), {})  # pylint: disable=protected-access
    assert f"取り込み結果待ち（再割当不要）: {_FIRST}" in point

    returned = _cli("wi", "return-to-inbox", _FIRST, "--target-repo", _REPO)
    assert returned.returncode == 0, returned.stderr
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other-progress-session")
    restarted = _cli("wi", "start-processing", _FIRST, "--target-repo", _REPO)
    assert restarted.returncode == 0, restarted.stderr
    newer = json.loads(_detail("--json"))
    assert newer["pending_merge"]["count"] is None and newer["tracked_merge"]["count"] is None
    assert newer["new_wi"]["count"] == 0


def test_progress_reads_last_complete_branch_during_conflicted_rebase(progress_notes):
    notes, _ = progress_notes
    first = _write_awi_file(notes, _FIRST)
    git_repository.commit_all(notes, "共通の状態")
    git_repository.run_git(notes, "branch", "external")

    entry = first.read_text(encoding="utf-8")
    first.write_text(entry.replace("state: inbox", "state: hold"), encoding="utf-8")
    local = git_repository.commit_all(notes, "ローカルでは保留")
    git_repository.run_git(notes, "switch", "external")
    first.write_text(entry.replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, "外部では着手")
    git_repository.run_git(notes, "switch", "main")

    rebasing = git_repository.run_git(notes, "rebase", "external", check=False)
    assert rebasing.returncode == 1
    try:
        current = listing.progress_wi_snapshot(_SESSION, include_current=True)
        assert current is not None and current.revision == local
        assert current.repositories[0].entries[0][3] == "hold"
        assert current.new_wis == ()
        assert not current.unconfirmed
    finally:
        git_repository.run_git(notes, "rebase", "--abort")
