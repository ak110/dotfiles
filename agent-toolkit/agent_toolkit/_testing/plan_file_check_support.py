import pathlib

import pytest

from agent_toolkit._testing import git_repository


@pytest.fixture(name="repo")
def fixture_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    git_repository.init_repository(tmp_path)
    git_repository.git_output(tmp_path, "config", "user.email", "test@example.com")
    git_repository.git_output(tmp_path, "config", "user.name", "Test")
    (tmp_path / "README.md").write_text("test\n", encoding="utf-8")
    git_repository.git_output(tmp_path, "add", "README.md")
    git_repository.git_output(tmp_path, "commit", "-qm", "base")
    return tmp_path, git_repository.git_output(tmp_path, "rev-parse", "HEAD")
