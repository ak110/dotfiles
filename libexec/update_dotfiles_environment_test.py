import os
import pathlib

import update_dotfiles
import update_dotfiles_runtime


def test_child_env_removes_parent_virtual_environment(monkeypatch) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/parent-venv")
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(parent)")
    monkeypatch.setenv("PRESERVED_VALUE", "kept")

    child_env = update_dotfiles.child_env()

    assert "VIRTUAL_ENV" not in child_env
    assert "VIRTUAL_ENV_PROMPT" not in child_env
    assert child_env["PRESERVED_VALUE"] == "kept"
    assert str(pathlib.Path.home() / ".local" / "bin") in child_env["PATH"].split(os.pathsep)


def test_child_env_passes_only_current_published_head(monkeypatch) -> None:
    monkeypatch.setenv("UPDATE_DOTFILES_PUBLISHED_HEAD", "b" * 40)
    monkeypatch.setattr(update_dotfiles_runtime, "published_head", None)
    assert "UPDATE_DOTFILES_PUBLISHED_HEAD" not in update_dotfiles.child_env()

    monkeypatch.setattr(update_dotfiles_runtime, "published_head", "a" * 40)
    assert update_dotfiles.child_env()["UPDATE_DOTFILES_PUBLISHED_HEAD"] == "a" * 40


def test_child_env_forwards_only_current_explicit_prune(monkeypatch):
    monkeypatch.setenv("UPDATE_DOTFILES_FORCE_PRUNE", "1")
    monkeypatch.setattr(update_dotfiles_runtime, "force_prune", False)
    assert "UPDATE_DOTFILES_FORCE_PRUNE" not in update_dotfiles.child_env()
    monkeypatch.setattr(update_dotfiles_runtime, "force_prune", True)
    assert update_dotfiles.child_env()["UPDATE_DOTFILES_FORCE_PRUNE"] == "1"
