"""所有の解放と、ほかのホストの更新が重なった時の結果を確かめる。  pyfltr: allow-comment"""

import dataclasses
import datetime
import pathlib
import typing

import pytest

from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.lease_test import _NAME, _NOW, _clones, _ended, _local_observer, _owner, _remote_state, _write
from agent_toolkit._testing import git_repository


def test_release_loses_to_a_concurrent_reclaim(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = _ended()
    remote, host_a, host_b = _clones(tmp_path, held)
    reclaimed = dataclasses.replace(held, id="b" * 32, session="session-b")
    original = lease._apply

    def reclaim_elsewhere_first(*arguments: typing.Any) -> bytes:
        _write(host_b, reclaimed)
        git_repository.commit_all(host_b, "chore: start processing 1 entry")
        git_repository.run_git(host_b, "push", "--quiet")
        return original(*arguments)

    monkeypatch.setattr(lease, "_apply", reclaim_elsewhere_first)
    assert lease.reconcile(host_a, now=_NOW, observer=_local_observer()) is None
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == reclaimed.id
    assert git_repository.git_output(host_a, "status", "--porcelain") == ""


def test_release_loses_to_a_concurrent_progress_note(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """生死の分からない会話を時間で戻す直前に、別のホストで進捗が書かれたら、所有を残す。  pyfltr: allow-comment"""
    monkeypatch.setenv("GIT_COMMITTER_DATE", _NOW.isoformat())
    held = _owner(host=lease.host_name(), process=None)
    remote, host_a, host_b = _clones(tmp_path, held)
    original = lease._apply

    def note_progress_first(*arguments: typing.Any) -> bytes:
        monkeypatch.setenv("GIT_COMMITTER_DATE", (_NOW + datetime.timedelta(hours=23)).isoformat())
        note = host_b / "attachments" / pathlib.Path(_NAME).stem / "note.md"
        note.parent.mkdir(parents=True)
        note.write_text("進捗\n", encoding="utf-8")
        git_repository.commit_all(host_b, "chore: note progress")
        git_repository.run_git(host_b, "push", "--quiet")
        return original(*arguments)

    monkeypatch.setattr(lease, "_apply", note_progress_first)
    assert lease.reconcile(host_a, now=_NOW + datetime.timedelta(hours=24), observer=_local_observer()) is None
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == held.id
