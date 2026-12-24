"""共通pytestプラグインを外した実行が、起動の指定によらずホスト全体で1つずつ動くことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import pathlib
import re
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_toolkit._atk import run_command
from agent_toolkit._common import short_pytest
from agent_toolkit._testing import unshared_slot
from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest

_ROOT = pathlib.Path(__file__).resolve().parents[3]


def _config(*, plugin: bool = False, collectonly: bool = False, worker: bool = False) -> tuple[pytest.Config, list[Any]]:
    cleanups: list[Any] = []
    config = SimpleNamespace(
        stash=pytest.Stash(),
        option=SimpleNamespace(collectonly=collectonly),
        pluginmanager=SimpleNamespace(hasplugin=lambda name: plugin and name == unshared_slot.SHARED_PLUGIN),
        add_cleanup=cleanups.append,
        **({"workerinput": {}} if worker else {}),
    )
    return cast(pytest.Config, config), cleanups


@pytest.fixture(name="locks")
def _locks(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setattr(short_pytest, "exhaustive_lock_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(short_pytest, "ancestor_slot_directory", lambda: None)
    _forget_own_slot(monkeypatch)
    return tmp_path / "locks"


def _forget_own_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """同じthreadが持つ枠を継ぐ扱いを外し、別のプロセスの実行として枠を取らせる。  pyfltr: allow-comment"""
    monkeypatch.setattr(short_pytest.execution_slot, "_local", threading.local())


def _holders(locks: pathlib.Path) -> int:
    return sum(owner.is_alive() for owner in short_pytest.execution_slot.read_owners(locks))


def test_run_without_the_shared_plugin_holds_one_slot_until_it_ends(
    locks: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, cleanups = _config()
    unshared_slot.pytest_configure(config)
    unshared_slot.pytest_configure(config)
    assert _holders(locks) == 1 and len(cleanups) == 1
    waiting = []

    def refuse() -> bool:
        waiting.append(True)
        return True

    _forget_own_slot(monkeypatch)
    with pytest.raises(short_pytest.execution_slot.WaitAborted), short_pytest.hold(should_abort=refuse, directory=locks):
        pytest.fail("保持者がいる間に2つ目の実行が始まった")
    cleanups[0]()
    assert waiting and _holders(locks) == 0


@pytest.mark.parametrize("options", [{"plugin": True}, {"collectonly": True}, {"worker": True}])
def test_runs_covered_elsewhere_do_not_take_the_slot(locks: pathlib.Path, options: dict[str, bool]) -> None:
    config, cleanups = _config(**options)
    unshared_slot.pytest_configure(config)
    assert not cleanups and _holders(locks) == 0


def test_nested_run_uses_the_slot_of_its_ancestor(locks: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(short_pytest, "ancestor_slot_directory", lambda: locks)
    config, cleanups = _config()
    unshared_slot.pytest_configure(config)
    assert not cleanups


def test_documented_exhaustive_checks_load_a_conftest_that_registers_the_slot() -> None:
    """手順書が共通プラグインを外して起動する試験は、枠を登録したconftestの下にある。  pyfltr: allow-comment"""
    targets = []
    for skill in sorted((_ROOT / ".claude/skills").glob("*-interleavings/SKILL.md")):
        for line in skill.read_text(encoding="utf-8").splitlines():
            if "pytest" in line and "addopts=''" in line and (found := re.search(r"\S+_test\.py$", line)):
                targets.append(found.group())
    assert targets
    for target in targets:
        assert target.startswith("agent-toolkit/"), target
    for conftest in ("conftest.py", "agent-toolkit/conftest.py"):
        assert "pytest_configure = unshared_slot.pytest_configure" in (_ROOT / conftest).read_text(encoding="utf-8")


@pytest.mark.parametrize("exhaustive", [True, False])
def test_exhaustive_run_with_the_shared_plugin_leaves_the_shared_slot_free(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, exhaustive: bool
) -> None:
    """共通プラグインを読む起動形の網羅検査も、短い検査の枠でなく網羅検査の枠を取る。  pyfltr: allow-comment"""
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        "from pyfltr.command import execution_slot\n"
        "from agent_toolkit._common import short_pytest\n"
        "def test_probe():\n"
        f"    assert len(execution_slot.read_owners()) == {int(not exhaustive)}\n"
        f"    assert len(execution_slot.read_owners(short_pytest.exhaustive_lock_dir())) == {int(exhaustive)}\n",
        encoding="utf-8",
    )
    if exhaustive:
        monkeypatch.setenv("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all")
    result = _run_child_pytest(tmp_path, str(probe))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("command", "environment", "directory"),
    [
        ("pytest a_test.py package", {}, "locks"),
        ("pytest a_test.py package", {"AGENT_TOOLKIT_LANE_INTERLEAVINGS": "all"}, "unshared-pytest"),
        ("pytest -o addopts= a_test.py package", {}, "unshared-pytest"),
        ("pytest -o addopts= -p agent_toolkit._testing.pytest_plugin a_test.py package", {}, "locks"),
        ("env AGENT_TOOLKIT_LANE_INTERLEAVINGS=all uv run --frozen pytest -n0 a_test.py", {}, "unshared-pytest"),
        ("uv run --frozen python scripts/run_interleaving_mutants.py no-owner-check", {}, "unshared-pytest"),
        ("uv run --frozen pyfltr run -- scripts/run_interleaving_mutants.py", {}, "locks"),
        ("uv run --frozen python scripts/interleaving_checks.py run --full runner-agent", {}, None),
    ],
)
def test_wrapped_exhaustive_run_uses_the_same_slot(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    environment: dict[str, str],
    directory: str | None,
) -> None:
    """`verify-command`などで包んで起動しても、網羅検査は同じ枠に並ぶ。区切りごとに取り直す起動では外側が取らない。

    pyfltr: allow-comment
    """
    held: list[pathlib.Path] = []

    def hold(*, lock_dir: pathlib.Path | None = None, **_options: Any) -> contextlib.AbstractContextManager[None]:
        held.append(lock_dir or short_pytest.execution_slot.default_lock_dir())
        return contextlib.nullcontext()

    monkeypatch.setattr(short_pytest, "ancestor_slot_directory", lambda: None)
    monkeypatch.setattr(run_command.execution_slot, "hold", hold)
    monkeypatch.setattr(run_command, "_execute", lambda *_a, **_kw: (None, 0, None))
    with contextlib.suppress(Exception):
        run_command.execute(command.split(), tmp_path, 30, verification=True, extra_env=environment)
    assert [path.name for path in held] == ([] if directory is None else [directory])
