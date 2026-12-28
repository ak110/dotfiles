import dataclasses
import functools
import json
import logging
import subprocess
from pathlib import Path

import pytest
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository

from pytools import post_apply
from pytools._internal import common, post_apply_cache, post_apply_outcome, setup_mise, setup_mise_tools, setup_tmux_plugins
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log

_PUBLISHED_HEAD = "UPDATE_DOTFILES_PUBLISHED_HEAD"
_DAY = 24 * 60 * 60
_DAILY_TARGETS = {"Codex CLI", "Claude Code CLI", "Antigravity CLI", "Herdr CLI", "miseとmiseが管理するツール"}
_logger = logging.getLogger(__name__)


@dataclasses.dataclass
class _Host:
    now: float = 1_000_000.0
    usable: bool = True
    installed: bool = True
    warns: bool = False
    lock: str | None = "ロック1"
    updated: list[str] = dataclasses.field(default_factory=list)

    def update(self, target: str) -> post_apply_outcome.PostApplyOutcome:
        self.updated.append(target)
        if self.warns:
            _logger.warning("更新に失敗")
        return post_apply_outcome.PostApplyOutcome()

    def run(self) -> set[str]:
        self.updated.clear()
        results, _ = post_apply.run(self.steps())
        assert all(result.ok for result in results)
        return set(self.updated)

    def steps(self) -> list[post_apply._StepSpec]:  # noqa: SLF001
        steps = []
        for step in post_apply.DEFAULT_STEPS:
            if not isinstance(step.run, functools.partial):
                continue
            spec = step.run.args[0]
            replaced = dataclasses.replace(
                spec,
                update=functools.partial(self.update, spec.target),
                is_installed=lambda: self.installed,
                is_usable=lambda: self.usable,
                postponed_notices=tuple,
                daily_key=(lambda: self.lock) if spec.daily_key is setup_mise.update_key else spec.daily_key,
            )
            run = functools.partial(step.run.func, replaced)
            steps.append(dataclasses.replace(step, run=run, after=(), platforms=(), full_only=False))
        return steps


@pytest.fixture(name="host")
def _host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    host = _Host()
    monkeypatch.setattr(post_apply_cache.time, "time", lambda: host.now)
    monkeypatch.setenv(_PUBLISHED_HEAD, "a" * 40)
    return host


def test_automatic_update_refreshes_each_tool_once_a_day(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    every_time = {"Git for Windows"}
    assert host.run() == _DAILY_TARGETS | every_time
    host.now += _DAY - 1
    assert host.run() == every_time

    monkeypatch.delenv(_PUBLISHED_HEAD)
    assert host.run() == host.run() == _DAILY_TARGETS | every_time

    monkeypatch.setenv(_PUBLISHED_HEAD, "b" * 40)
    host.now += _DAY - 1
    assert host.run() == every_time
    host.now += 1
    assert host.run() == _DAILY_TARGETS | every_time


@pytest.mark.parametrize("missing", ["installed", "usable"])
def test_automatic_update_repairs_an_unusable_tool_immediately(host: _Host, missing: str) -> None:
    host.run()
    setattr(host, missing, False)
    assert host.run() >= _DAILY_TARGETS


def test_changed_mise_inputs_update_only_mise(host: _Host) -> None:
    host.run()
    host.lock = "ロック2"
    assert host.run() & _DAILY_TARGETS == {"miseとmiseが管理するツール"}
    assert not host.run() & _DAILY_TARGETS
    host.lock = None
    assert host.run() & _DAILY_TARGETS == {"miseとmiseが管理するツール"}


def test_manual_warning_invalidates_earlier_success(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.run()
    monkeypatch.delenv(_PUBLISHED_HEAD)
    host.warns = True
    host.run()
    monkeypatch.setenv(_PUBLISHED_HEAD, "b" * 40)
    host.warns = False
    assert host.run() >= _DAILY_TARGETS


def test_update_that_warned_is_retried(host: _Host) -> None:
    host.warns = True
    host.run()
    host.warns = False
    assert host.run() >= _DAILY_TARGETS
    assert not host.run() & _DAILY_TARGETS


def test_mise_update_key_follows_configuration_and_shipped_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home, root = tmp_path / "home", tmp_path / "dotfiles"
    config = home / ".config" / "mise" / "config.toml"
    shipped = root / ".chezmoi-source" / "dot_config" / "mise" / "mise.lock"
    project = root / "mise.toml"
    for path in (config, shipped, project):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("初期", encoding="utf-8")
    listing = json.dumps([{"path": str(config)}, {"path": str(project)}])
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: tmp_path / "mise")
    monkeypatch.setattr(
        setup_mise_tools.setup_mise_common,
        "run_mise",
        lambda _bin, args, **_kwargs: subprocess.CompletedProcess(args, 0, listing, ""),
    )

    key = setup_mise.update_key()
    assert key is not None
    (config.parent / "mise.lock").write_text("導入済みのバージョンに替えた内容", encoding="utf-8")
    assert setup_mise.update_key() == key
    for path in (config, shipped, project, root / "mise.lock"):
        path.write_text("変更", encoding="utf-8")
        changed = setup_mise.update_key()
        assert changed is not None and changed != key
        key = changed


@pytest.mark.parametrize("failed_fetch", [True, False])
def test_tmux_plugins_are_fetched_once_a_day_unless_missing_or_repinned(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed_fetch: bool
) -> None:
    remote = init_repository(tmp_path / "remote", initial_branch="master", files={"plugin": "1"}, commit_message="初期状態")
    plugin = setup_tmux_plugins._Plugin(tmp_path / "plugin", remote.as_uri(), "master", False)  # noqa: SLF001
    monkeypatch.setattr(setup_tmux_plugins, "_PLUGINS", (plugin,))
    monkeypatch.delenv("DOTFILES_TMUX_PLUGIN_ORIGIN_BASE", raising=False)

    def advance(text: str) -> str:
        (remote / "plugin").write_text(text, encoding="utf-8")
        return commit_all(remote, text)

    def head() -> str:
        return git_output(plugin.dest, "rev-parse", "HEAD")

    assert setup_tmux_plugins.run().changed
    before = head()
    second = advance("2")
    assert not setup_tmux_plugins.run().changed
    assert head() == before
    monkeypatch.delenv(_PUBLISHED_HEAD)
    assert setup_tmux_plugins.run().changed
    assert head() == second

    monkeypatch.setenv(_PUBLISHED_HEAD, "a" * 40)
    third = advance("3")
    if failed_fetch:
        monkeypatch.setattr(setup_tmux_plugins, "_PLUGINS", (dataclasses.replace(plugin, pin="missing", pin_is_tag=True),))
        assert not setup_tmux_plugins.run().changed
        monkeypatch.setattr(setup_tmux_plugins, "_PLUGINS", (plugin,))
    else:
        host.now += _DAY
    assert setup_tmux_plugins.run().changed
    assert head() == third

    fourth = advance("4")
    monkeypatch.setattr(setup_tmux_plugins, "_PLUGINS", (dataclasses.replace(plugin, pin=fourth, pin_is_tag=True),))
    assert setup_tmux_plugins.run().changed
    assert head() == fourth
