import pathlib

import pytest

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import UPSTREAM


@pytest.fixture(name="remote_sync")
def _remote_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_atk_git_sync, "_local_sharing", lambda _notes: UPSTREAM)


_LEGACY_AWI = "---\ntarget_repo: github.com/example/repo\n---\n\n本文\n"


_LEGACY_UWI = "---\ntarget_repo: github.com/example/repo\nquestion_type: free-form\n---\n\n## 質問\n\nQ\n\n## 回答\n\n"


def _init_legacy_repo(root: pathlib.Path, entries: dict[str, str]) -> None:
    git_repository.init_repository(root, files=entries)
    git_repository.commit_all(root, "init")
