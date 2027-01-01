import datetime
import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

from agent_toolkit._agents_server import delegation_ownership, progress_evidence, shared_layout, shared_roots
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import listing, progress_source, snapshot
from agent_toolkit._common import session_registry, session_state
from agent_toolkit._hooks import rules_context
from agent_toolkit._testing import git_repository, legacy_registry
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file

_REPO = "github.com/example/foo"
_SESSION = "isolated-progress"
_FIRST = "20261203-050000-001.md"
_SECOND = "20261203-050000-002.md"


@pytest.fixture
def progress_notes(tmp_path, monkeypatch):
    repo = git_repository.init_repository(tmp_path / "code", origin=f"https://{_REPO}.git", commit_message="隔離したソース")
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main", commit_message="空のキュー")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: {"path": str(repo), "process_loop": True, "edit": "allow"}})
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    assert session_state.update_state(_SESSION, session_state.set_process_wi_invoked)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    started = _cli("wi", "list", "--skip-pull", "--count", "--status=processable", "--configured-repos")
    assert started.returncode == 0, started.stderr
    (source,) = snapshot.progress_sources(_SESSION).values()
    return notes, pathlib.Path(source["path"])


def _cli(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", *argv],
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def test_transferred_lane_is_confirmed_from_its_pid_projection(progress_notes, tmp_path, monkeypatch):
    notes, _ = progress_notes
    _write_awi_file(notes, _FIRST)
    git_repository.commit_all(notes, "担当するAWIを保存")
    predecessor, worker, lane = "previous-progress", "transferred-lane", "lane-01"
    repo = tmp_path / "code"
    lane_file = lane_records.record_directory(str(repo / ".git"), "develop") / f"{lane}.json"
    lane_file.parent.mkdir(parents=True)
    lane_file.write_text(
        json.dumps(
            {
                "lane": lane,
                "base_branch": "develop",
                "worktree": str(repo),
                "common_dir": str(repo / ".git"),
                "lane_started_at": "2026-12-03T05:00:00+00:00",
                "wis": [_FIRST],
                "processed_wis": [],
            }
        ),
        encoding="utf-8",
    )
    prompt = (
        f"役割: レーン実行タスク\n入力:\n担当種別: レーン担当\nレーン識別子: {lane}\n"
        f"所有登録: {lane_file}\n統合先branch: develop\n\n## 手順・参照資料\n"
    )
    process = session_registry.ProcessIdentity.of(os.getpid())
    assert process is not None
    legacy_registry.publish(
        worker,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=str(repo),
        owner_root_session_id=predecessor,
        processes=(process, process),
        turn_seq=1,
        launch_info=session_registry.LaunchInfo(task_role="exec.subagent.md", prompt=prompt),
    )
    stamp = datetime.datetime.now(datetime.UTC).isoformat()
    payload = {"version": 1, "heartbeat_at": stamp, "writer_process": session_registry.process_payload(process)}
    for owner, suffix, rows in (
        (_SESSION, "root.json", []),
        (predecessor, f"root-p{process.pid}.json", [{"session_id": worker, "status": "running", "updated_at": stamp}]),
    ):
        directory = shared_layout.status_directory(owner)
        directory.mkdir(parents=True)
        (directory / suffix).write_text(json.dumps({**payload, "sessions": rows}), encoding="utf-8")
        shared_roots.write_root_alias(owner, owner)
    alias = shared_layout.status_directory(predecessor) / f"root-p{process.pid}.json"
    assert delegation_ownership.move(worker, previous=predecessor, successor=_SESSION, source=(predecessor, "root.json"))
    assert session_state.update_state(
        predecessor, lambda state: {**state, "agents_server_sessions": {worker: {"owner_agent_id": "main"}}}
    )

    def assigned() -> dict[tuple[str, str], set[str]]:
        current = listing.status_snapshot(progress_notes[0], None, pull=False)
        state = session_state.read_state(_SESSION)
        return progress_evidence.assignments(_SESSION, current, state, time.time()).lane_pending

    assert assigned() == {(_REPO, worker): {_FIRST}}
    alias.rename(alias.with_name(f"root-p{process.pid + 1}.json"))
    assert not assigned()


def test_progress_and_hook_read_committed_state_while_separate_process_holds_lock(
    progress_notes, tmp_path, monkeypatch, capsys
):
    notes, _ = progress_notes
    _write_uwi_file(notes, _FIRST, answer="案Aを採用する。")
    git_repository.commit_all(notes, f"chore: add {_FIRST}")
    _write_uwi_file(notes, _SECOND, answer="書きかけの回答。")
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
            while not ready.exists() and holder.poll() is None:
                time.sleep(0.02)
            assert ready.exists() and holder.poll() is None
            assert listing.newly_answered_uwis(_SESSION) == (_FIRST,)
            monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
            assert (
                rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": _SESSION}))
                == 0
            )
            output = capsys.readouterr().out
            assert _FIRST in output and _SECOND not in output
            assert holder.poll() is None
        finally:
            _, err = holder.communicate()
            assert holder.returncode == 0, err
    assert listing.newly_answered_uwis(_SESSION) == (_FIRST,)
    git_repository.commit_all(notes, f"chore: add {_SECOND}")
    assert listing.newly_answered_uwis(_SESSION) == (_FIRST, _SECOND)


def test_pin_survives_new_commit_between_revision_resolution_and_enumeration(progress_notes, monkeypatch):
    notes, _ = progress_notes
    original = progress_source._entry_objects
    path = _write_uwi_file(notes, _FIRST, answer="初回の回答。")
    git_repository.commit_all(notes, "初回")
    subsequent = None

    def advance(root: pathlib.Path, revision: str):
        nonlocal subsequent
        if subsequent is None:
            path.unlink()
            _write_uwi_file(notes, _SECOND, answer="更新後の回答。")
            subsequent = git_repository.commit_all(notes, "更新")
        return original(root, revision)

    monkeypatch.setattr(progress_source, "_entry_objects", advance)
    assert listing.newly_answered_uwis(_SESSION) == (_FIRST,)
    assert listing.newly_answered_uwis(_SESSION) == (_SECOND,)


@pytest.mark.parametrize("unavailable", ["baseline", "branch"])
def test_answered_uwis_are_not_reported_from_unavailable_records(progress_notes, unavailable):
    notes, baseline = progress_notes
    _write_uwi_file(notes, _FIRST, answer="案Aを採用する。")
    head = git_repository.commit_all(notes, "回答を保存")
    assert listing.newly_answered_uwis(_SESSION) == (_FIRST,)
    if unavailable == "baseline":
        baseline.unlink()
    else:
        git_repository.run_git(notes, "checkout", "--detach", head)
    assert listing.newly_answered_uwis(_SESSION) == ()


def test_progress_reads_last_complete_branch_during_conflicted_rebase(progress_notes):
    notes, _ = progress_notes
    first = _write_uwi_file(notes, _FIRST, answer="案Aを採用する。")
    entry = first.read_text(encoding="utf-8")
    first.write_text(entry.replace("state: inbox", "state: hold"), encoding="utf-8")
    git_repository.commit_all(notes, "共通の状態")
    git_repository.run_git(notes, "branch", "external")

    first.write_text(entry, encoding="utf-8")
    git_repository.commit_all(notes, "ローカルでは未着手")
    git_repository.run_git(notes, "switch", "external")
    first.write_text(entry.replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, "外部では着手")
    git_repository.run_git(notes, "switch", "main")

    rebasing = git_repository.run_git(notes, "rebase", "external", check=False)
    assert rebasing.returncode == 1
    try:
        assert listing.newly_answered_uwis(_SESSION) == (_FIRST,)
    finally:
        git_repository.run_git(notes, "rebase", "--abort")
