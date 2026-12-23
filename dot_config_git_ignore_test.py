"""配布するグローバルなgit ignoreが、コアダンプだけを無視しソースを無視しないことを検証する。  pyfltr: allow-comment"""

import pathlib

from agent_toolkit._testing import git_repository

IGNORE = pathlib.Path(__file__).resolve().parent / ".chezmoi-source/dot_config/git/ignore"


def test_core_dumps_are_ignored_but_sources_named_core_are_not(tmp_path: pathlib.Path) -> None:
    names = ["core", "core.12345", "core.py", "core.ts", "src/core/a.py"]
    repository = git_repository.init_repository(tmp_path / "repo", files=dict.fromkeys(names, ""))
    listed = git_repository.git_output(
        repository, "-c", f"core.excludesFile={IGNORE}", "ls-files", "--others", "--exclude-standard"
    )
    assert listed.splitlines() == ["core.py", "core.ts", "src/core/a.py"]
