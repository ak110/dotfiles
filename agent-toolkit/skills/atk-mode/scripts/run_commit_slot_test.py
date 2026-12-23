import os
import pathlib
import subprocess
import sys

import pytest
import run_commit
from agent_toolkit._testing import git_repository

_CONFIG = """repos:
  - repo: local
    hooks:
      - id: pyfltr
        name: pyfltr
        entry: uv run --project . --frozen python scripts/pyfltr_precommit.py --hook
        language: system
"""


@pytest.mark.skipif(os.name != "posix", reason="commit-with-timeoutはPOSIX専用")
@pytest.mark.parametrize("arguments", [(), ("--config", ".pre-commit-config.yaml")])
def test_commit_with_the_installed_prek_hook_does_not_wait_for_the_slot(
    tmp_path: pathlib.Path, arguments: tuple[str, ...]
) -> None:
    repository = git_repository.init_repository(tmp_path / "日本語 repo", files={".pre-commit-config.yaml": _CONFIG})
    subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
    prek = pathlib.Path(sys.executable).absolute().with_name("prek")
    subprocess.run(
        [str(prek), "install", "--hook-type", "pre-commit", *arguments],
        cwd=repository,
        env={**os.environ, "PREK_HOME": str(tmp_path / "prek")},
        check=True,
        capture_output=True,
    )

    assert run_commit._skip_outer_slot(["-m", "x"], repository)
