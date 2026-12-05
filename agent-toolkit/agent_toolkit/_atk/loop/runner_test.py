"""配布物の世代の変化で通常のランチャー経由で起動し直すことを、Gitの作業ツリーとexecの引数で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._testing.git_repository import commit_all, init_repository


@pytest.fixture(name="distribution")
def _distribution(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = init_repository(
        tmp_path / "dist",
        files={
            ".claude-plugin/plugin.json": json.dumps({"version": "2.0.0"}),
            "scripts/launch.py.lock": "a==1\n",
            "agent_toolkit/code.py": "x = 1\n",
        },
        commit_message="init",
    )
    monkeypatch.setattr(runner, "_ROOT", root)
    return root


def test_generation_changes_with_the_code_or_the_dependencies_even_without_a_version_bump(distribution: pathlib.Path) -> None:
    first = runner.generation(distribution)
    (distribution / "agent_toolkit/code.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(distribution, "code")
    code_changed = runner.generation(distribution)
    assert code_changed != first and code_changed.endswith(first.rsplit("+", 1)[1])
    (distribution / "scripts/launch.py.lock").write_text("a==2\n", encoding="utf-8")
    commit_all(distribution, "deps")
    assert runner.generation(distribution).rsplit("+", 1)[1] != first.rsplit("+", 1)[1]


def test_generation_of_a_distribution_outside_git_changes_with_the_code_of_the_same_version(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "cache" / "2.0.0"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text(json.dumps({"version": "2.0.0"}), encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/launch.py.lock").write_text("a==1\n", encoding="utf-8")
    (root / "agent_toolkit").mkdir()
    (root / "agent_toolkit/code.py").write_text("x = 1\n", encoding="utf-8")
    first = runner.generation(root)
    (root / "agent_toolkit/code.py").write_text("x = 2\n", encoding="utf-8")
    assert runner.generation(root) != first
    (root / "agent_toolkit/code.py").write_text("x = 1\n", encoding="utf-8")
    assert runner.generation(root) == first


def test_restart_goes_through_the_launcher_and_is_not_repeated_for_a_target_it_could_not_load(
    distribution: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.loop_store, "root", lambda: tmp_path / "state")
    executed: list[list[str]] = []
    monkeypatch.setattr(runner.os, "execv", lambda path, argv: executed.append([path, *argv]))
    monkeypatch.setattr(runner.sys, "argv", ["/x/agent_toolkit/atk.py", "wi", "process-loop", "run", "--selection"])
    before = runner.generation(distribution)
    (distribution / "agent_toolkit/code.py").write_text("x = 3\n", encoding="utf-8")
    commit_all(distribution, "code")
    target = runner.generation(distribution)

    def loop(self: runner._Runner) -> int:  # pylint: disable=protected-access
        assert self.generation == target
        self.generation = before
        self.generation_checked_at = 0
        assert self._generation_changed()  # pylint: disable=protected-access
        return 0

    monkeypatch.setattr(runner._Runner, "loop", loop)  # pylint: disable=protected-access
    monkeypatch.setenv(runner.RESTARTED_ENV, "")
    monkeypatch.delenv(runner.RESTARTED_ENV)
    assert runner.run(selection=True) == 0
    ((path, *argv),) = executed
    if os.name != "nt":
        assert path == argv[0] == str(distribution / "scripts" / "atk")
    assert argv[-4:] == ["wi", "process-loop", "run", "--selection"]
    assert json.loads(os.environ[runner.RESTARTED_ENV]) == {"from": before, "to": target}

    # 後継が目標の世代を読み込めなかった時は、同じ目標へ起動し直さない。  # pyfltr: allow-comment
    monkeypatch.setattr(runner, "generation", lambda root: before)
    restarted = runner._Runner(tmp_path / "state", selection=True, restarted_from=before, restart_target=target)  # pylint: disable=protected-access
    monkeypatch.setattr(runner, "generation", lambda root: target)
    restarted.generation_checked_at = 0
    assert restarted.refused == target and not restarted._generation_changed()  # pylint: disable=protected-access
    monkeypatch.setattr(runner, "generation", lambda root: "newer")
    restarted.generation_checked_at = 0
    assert restarted._generation_changed() and restarted.restart_to == "newer"  # pylint: disable=protected-access
