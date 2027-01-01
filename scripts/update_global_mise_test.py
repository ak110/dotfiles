import os
import shutil
import subprocess
from pathlib import Path

import pytest
import update_global_mise


def test_lock_update_renders_full_and_preserves_host_mode(tmp_path, monkeypatch):
    source = tmp_path / ".chezmoi-source/dot_config/mise"
    source.mkdir(parents=True)
    (source / "config.toml.tmpl").write_text('[tools]\ndotnet = "10.0.1"\n')
    (source / "mise.lock").write_text("old lock")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", "minimal")
    calls = []

    def run(arguments, **kwargs):
        calls.append((arguments, kwargs))
        assert kwargs["env"]["AGENT_TOOLKIT_CONFIG_DOTFILES_MODE"] == "full"
        assert kwargs["env"]["DOTFILES_MISE_ALL_HOST_ROLES"] == "1"
        if arguments[0] == "chezmoi":
            return subprocess.CompletedProcess(arguments, 0, '[tools]\ndotnet = "10.0.1"\n', "")
        if arguments[1] == "trust":
            return subprocess.CompletedProcess(arguments, 0, "", "")
        directory = Path(kwargs["cwd"])
        if arguments[1] == "lock" and Path(kwargs["env"]["MISE_CONFIG_DIR"]) == directory and "--global" not in arguments:
            return subprocess.CompletedProcess(arguments, 0, "", "")
        configuration = directory / ("mise.toml" if (directory / "mise.toml").exists() else "config.toml")
        if arguments[1] == "upgrade":
            configuration.write_text('[tools]\ndotnet = "10.0.2"\n')
        else:
            (directory / "mise.lock").write_text("new lock")

            locks = directory / ("locks" if "--global" in arguments else ".mise/locks") / "npm-example" / "1.0.0"
            locks.mkdir(parents=True)
            (locks / "aube-lock.yaml").write_text("generated dependency graph\n")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(update_global_mise.process_tree, "run_with_timeout", run)
    update_global_mise.update(tmp_path)
    assert (source / "config.toml.tmpl").read_text() == '[tools]\ndotnet = "10.0.2"\n'
    assert (source / "mise.lock").read_text() == "new lock"
    assert (source / "dot_mise/locks/exact_npm-example/1.0.0/aube-lock.yaml").read_text() == "generated dependency graph\n"
    assert os.environ["AGENT_TOOLKIT_CONFIG_DOTFILES_MODE"] == "minimal"
    assert len(calls) == 4
    assert [options["timeout"] for _, options in calls] == [60, 60, 1200, 1200]
    assert all(options["check"] for _, options in calls)


@pytest.mark.skipif(shutil.which("mise") is None, reason="miseが未導入")
def test_lock_update_drops_tools_removed_from_the_distributed_settings(tmp_path, monkeypatch):
    source = tmp_path / ".chezmoi-source/dot_config/mise"
    source.mkdir(parents=True)
    rendered = '[tools]\ndotnet = "10.0.1"\n[settings]\nlockfile = true\nlockfile_auto_prune = false\n'
    (source / "config.toml.tmpl").write_text(rendered)
    (source / "mise.lock").write_text("old lock")
    effective = []

    def run(arguments, **kwargs):
        if arguments[0] == "chezmoi":
            return subprocess.CompletedProcess(arguments, 0, rendered, "")
        if arguments[1] != "trust":
            shown = subprocess.run(
                ["mise", "settings", "get", "lockfile_auto_prune"],
                cwd=kwargs["cwd"],
                env={**kwargs["env"], "MISE_TRUSTED_CONFIG_PATHS": str(kwargs["cwd"])},
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            effective.append((arguments[1], shown.stdout.strip()))
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(update_global_mise.process_tree, "run_with_timeout", run)
    update_global_mise.update(tmp_path)
    assert effective == [("upgrade", "true"), ("lock", "true")]


def test_failed_lock_update_preserves_sources(tmp_path, monkeypatch):
    source = tmp_path / ".chezmoi-source/dot_config/mise"
    source.mkdir(parents=True)
    (source / "config.toml.tmpl").write_text('[tools]\ndotnet = "10.0.1"\n')
    (source / "mise.lock").write_text("old lock")

    def run(arguments, **_kwargs):
        if arguments[0] == "chezmoi":
            return subprocess.CompletedProcess(arguments, 0, '[tools]\ndotnet = "10.0.1"\n', "")
        raise subprocess.CalledProcessError(1, arguments)

    monkeypatch.setattr(update_global_mise.process_tree, "run_with_timeout", run)
    with pytest.raises(subprocess.CalledProcessError):
        update_global_mise.update(tmp_path)
    assert (source / "config.toml.tmpl").read_text() == '[tools]\ndotnet = "10.0.1"\n'
    assert (source / "mise.lock").read_text() == "old lock"
