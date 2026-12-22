"""後回しの印が、着手の可否を変えないことを確かめる。

2026-12-21から22日に、印のない着手可能なWIが1件でも残る間は後回しのWIを始められず、レーンが空いていても止まり続けた。
pyfltr: allow-comment
"""

import datetime
import pathlib

import pytest

from agent_toolkit._atk.config_repositories import BranchSettings
from agent_toolkit._atk.wi import readiness
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi

_REPO = "github.com/example/repo"
_NOW = datetime.datetime(2026, 12, 18, tzinfo=datetime.UTC)
_BRANCHES = {_REPO: BranchSettings(("develop", "next"), "develop", {})}


def _add_fields(path: pathlib.Path, fields: str) -> None:
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("\n---\n", f"\n{fields}\n---\n", 1), encoding="utf-8")


def _readiness(notes: pathlib.Path, *, branch: str | None = None) -> readiness.ReadinessResult:
    return readiness.calculate_readiness(notes, _REPO, now=_NOW, branch_settings=_BRANCHES, target_branch=branch)


@pytest.mark.parametrize("other", ["same-branch", "other-branch", "answered-uwi"])
def test_marked_awi_is_ready_while_other_work_remains(tmp_path: pathlib.Path, other: str) -> None:
    _add_fields(write_awi(tmp_path, "minor.md"), "when_idle: true")
    if other == "answered-uwi":
        write_uwi(tmp_path, "question.md", answer="続けてください")
    else:
        normal = write_awi(tmp_path, "normal.md")
        if other == "other-branch":
            _add_fields(normal, "target_branch: next")
    result = _readiness(tmp_path, branch="develop")
    assert "minor.md" in result.ready
    assert "minor.md" not in result.blocked_reasons


def test_marked_awi_waits_only_for_its_own_conditions(tmp_path: pathlib.Path) -> None:
    write_awi(tmp_path, "normal.md")
    _add_fields(write_awi(tmp_path, "leaf.md"), "when_idle: true")
    _add_fields(write_awi(tmp_path, "dependent.md", depends_on=("leaf.md",)), "when_idle: true")
    _add_fields(write_awi(tmp_path, "cooling.md"), "when_idle: true\ncooldown_until: '2026-12-19T00:00:00+00:00'")
    result = _readiness(tmp_path)
    assert result.ready == ("leaf.md", "normal.md")
    assert result.blocked_reasons == {"cooling.md": "cooldown-until", "dependent.md": "dependency-unmet-internal"}
    assert result.startable_together == {"dependent.md"}
