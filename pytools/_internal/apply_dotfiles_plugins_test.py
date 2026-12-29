import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.isolation import restore_host_environment

from pytools._internal import apply_dotfiles_plugins, common, connect_personal_norms


@pytest.fixture(name="plugin_root")
def _plugin_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    restore_host_environment(monkeypatch)
    chezmoi = shutil.which("chezmoi")
    assert chezmoi is not None
    if Path(chezmoi).parent in common.mise_shim_directories():
        mise_dirs = json.loads(subprocess.check_output(["mise", "doctor", "--json"], text=True, encoding="utf-8"))["dirs"]
        for name in ("cache", "config", "data", "state"):
            monkeypatch.setenv(f"MISE_{name.upper()}_DIR", mise_dirs[name])
    uv = common.resolve_uv_path()
    assert uv is not None
    home = tmp_path / "home"
    home.mkdir()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    for variable in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / variable))
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", os.environ["LOCALAPPDATA"])
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    root = tmp_path / "dotfiles"
    (root / ".chezmoi-source").mkdir(parents=True)
    (root / ".chezmoiroot").write_text(".chezmoi-source\n", encoding="utf-8")
    (root / ".chezmoi-source" / "dot_shared").write_text("main", encoding="utf-8")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "resolve_uv_path", lambda: uv)
    return root


def _plugin(root: Path, name: str, *, script_code: int = 0) -> Path:
    plugin = root / "plugins" / name
    source = plugin / ".chezmoi-source"
    source.mkdir(parents=True)
    (source / "dot_shared").write_text(name, encoding="utf-8")
    (plugin / "post_apply.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "with (Path.home() / 'order').open('a', encoding='utf-8') as stream:\n"
        "    stream.write(Path.cwd().name + ':' + (Path.home() / '.shared').read_text() + '\\n')\n"
        "print('plugin stdout')\n"
        "print('plugin stderr', file=sys.stderr)\n"
        f"raise SystemExit({script_code})\n",
        encoding="utf-8",
    )
    return plugin


@pytest.mark.real_host
def test_applies_plugins_in_order_with_separate_state(plugin_root: Path, caplog: pytest.LogCaptureFixture) -> None:
    _plugin(plugin_root, "20-last")
    _plugin(plugin_root, "10-first")
    caplog.set_level(logging.INFO, logger=apply_dotfiles_plugins.__name__)

    outcome = apply_dotfiles_plugins.run()

    assert outcome.failure is None
    assert outcome.changed
    assert (Path.home() / ".shared").read_text() == "20-last"
    assert (Path.home() / "order").read_text() == "10-first:10-first\n20-last:20-last\n"
    assert len(outcome.notices) == 2
    assert all(str(Path.home() / ".shared") in notice.message for notice in outcome.notices)
    assert "10-first" in outcome.notices[0].message
    state = Path(apply_dotfiles_plugins.platformdirs.user_state_dir("dotfiles", appauthor=False)) / "plugins"
    assert (state / "10-first" / "chezmoistate.boltdb").is_file()
    assert (state / "20-last" / "chezmoistate.boltdb").is_file()
    assert not (Path(os.environ["XDG_CONFIG_HOME"]) / "chezmoi" / "chezmoistate.boltdb").exists()
    assert "plugin stdout" in caplog.text
    assert "plugin stderr" in caplog.text


@pytest.mark.real_host
def test_failures_continue_other_plugins(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _plugin(plugin_root, "10-bad")
    _plugin(plugin_root, "20-script-failure", script_code=3)
    _plugin(plugin_root, "30-good")
    real_run = common.run_subprocess

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str] | None:
        if "apply" in argv and f"--source={bad / '.chezmoi-source'}" in argv:
            return subprocess.CompletedProcess(argv, 7, "", "apply failed")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", run)

    outcome = apply_dotfiles_plugins.run()

    assert outcome.failure is not None
    assert "10-bad" in outcome.failure
    assert "20-script-failure" in outcome.failure and "exit 3" in outcome.failure
    assert (Path.home() / "order").read_text() == "20-script-failure:20-script-failure\n30-good:30-good\n"
    assert (Path.home() / ".shared").read_text() == "30-good"


@pytest.mark.parametrize("empty", [False, True])
def test_missing_plugins_succeeds(plugin_root: Path, empty: bool) -> None:
    if empty:
        (plugin_root / "plugins").mkdir()
        (plugin_root / "plugins" / "README").write_text("ignored", encoding="utf-8")
    outcome = apply_dotfiles_plugins.run()
    assert outcome.failure is None
    assert not outcome.changed


@pytest.mark.parametrize("transient", [False, True])
def test_retries_only_uv_dependency_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transient: bool) -> None:
    plugin = tmp_path / "plugins" / "local"
    plugin.mkdir(parents=True)
    (plugin / "post_apply.py").touch()
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(common, "resolve_uv_path", lambda: Path("uv"))
    monkeypatch.setattr(shutil, "which", lambda _command: "chezmoi")
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    timeouts: list[float] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs["timeout"])
        if len(timeouts) > 1:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        diagnostic = (
            "error: Request failed after 3 retries\n"
            "  cause: Failed to fetch: http://127.0.0.1:1/simple/pkg/\n"
            "  cause: Connection reset by peer\n"
            if transient
            else "Traceback (most recent call last):\nConnectionResetError: Connection reset by peer\n"
        )
        return subprocess.CompletedProcess(cmd, 2, "", diagnostic)

    monkeypatch.setattr(common, "run_subprocess", run)
    result = apply_dotfiles_plugins.run()
    assert len(timeouts) == (2 if transient else 1)
    assert result.changed is transient
    if transient:
        assert 0 < timeouts[1] < timeouts[0] <= 180
        assert result.failure is None
    else:
        assert result.failure is not None and "ConnectionResetError" in result.failure


@pytest.mark.windows
@pytest.mark.real_host
@pytest.mark.skipif(shutil.which("chezmoi") is None, reason="chezmoi未インストール")
def test_plugin_distributing_the_name_of_a_connected_skill_keeps_the_body(plugin_root: Path) -> None:
    body = Path.home() / connect_personal_norms.SKILLS / "sample/SKILL.md"
    body.parent.mkdir(parents=True)
    body.write_text("共通のスキル\n", encoding="utf-8")
    assert connect_personal_norms.run().failure is None
    source = _plugin(plugin_root, "work") / ".chezmoi-source/dot_claude/skills/sample/SKILL.md"
    source.parent.mkdir(parents=True)
    source.write_text("プラグインのスキル\n", encoding="utf-8")

    assert apply_dotfiles_plugins.run().failure is None

    assert body.read_text(encoding="utf-8") == "共通のスキル\n"
    assert (Path.home() / ".claude/skills/sample/SKILL.md").read_text(encoding="utf-8") == "プラグインのスキル\n"
    (notice,) = connect_personal_norms.run().notices
    assert "sample" in notice.message


@pytest.mark.real_host
def test_conflicted_plugin_is_skipped_until_resolved(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    plugin = _plugin(plugin_root, "bad")
    _plugin(plugin_root, "good")
    demo = plugin / ".chezmoi-source/dot_demo"
    demo.write_bytes(b"base\n")
    git_repository.init_repository(plugin, initial_branch="upstream", commit_message="base")
    git_repository.run_git(plugin, "branch", "local")
    demo.write_bytes(b"upstream\n")
    git_repository.commit_all(plugin, "incoming")
    git_repository.run_git(plugin, "switch", "local")
    demo.write_bytes(b"local\n")
    git_repository.commit_all(plugin, "local")
    target = Path.home() / ".demo"
    target.write_bytes(b"working")
    assert git_repository.run_git(plugin, "rebase", "upstream", check=False).returncode == 1
    assert "UU .chezmoi-source/dot_demo" in git_repository.git_output(plugin, "status", "--short")
    for _ in range(2):
        result = apply_dotfiles_plugins.run()
        assert target.read_bytes() == b"working"
        assert result.failure and "bad" in result.failure
    order = Path.home() / "order"
    assert order.read_text() == "good:good\ngood:good\n"
    demo.write_bytes(b"resolved")
    git_repository.run_git(plugin, "add", ".")
    git_repository.run_git(plugin, "-c", "core.editor=true", "rebase", "--continue")
    assert apply_dotfiles_plugins.run().failure is None
    assert target.read_bytes() == b"resolved"
    assert order.read_text().endswith("bad:bad\ngood:good\n")
