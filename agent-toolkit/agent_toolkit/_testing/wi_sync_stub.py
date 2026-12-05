"""WI試験でprivate-notesのGit同期（排他・pull・commit/push）を無効にする。"""

import contextlib

import pytest

from agent_toolkit._atk.wi import sync as _wi_sync


def disable_git_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """排他をno-opにし、pullとcommit_and_pushを何もしない関数へ差し替える。"""
    monkeypatch.setattr(_wi_sync, "repo_lock", lambda *_args, **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
