from __future__ import annotations

import pathlib

PYPROJECT = """\
[tool.agent-toolkit.scheduled-release]
slots = [03:00:00, 08:00:00, 12:00:00, 17:00:00, 22:00:00]
cutoff-minutes = 60
guide = "docs/scheduled.md"
source = "develop"
target = "master"
branch = "release/%Y-%m-%d-%H"
"""


def configure(repo: pathlib.Path) -> pathlib.Path:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    return repo
